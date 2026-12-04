import json
import logging
import os
import threading
import time
from functools import cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import urlparse

import requests
from banal import hash_data
from lxml import html
from lxml.html import HtmlElement
from requests.adapters import HTTPAdapter
from rigour.urls import build_url
from urllib3.util.retry import Retry

if TYPE_CHECKING:
    from nomenklatura.cache import Cache

log = logging.getLogger(__name__)

RETRY_STATUSES = (429, 500, 502, 503, 504)


def _user_agent() -> str:
    try:
        pkg_version = version("muckrake")
    except PackageNotFoundError:
        pkg_version = "dev"
    return f"muckrake/{pkg_version} (+https://github.com/openlobbying/muckrake)"


def make_session(retries: int = 5, backoff_factor: float = 1.0) -> requests.Session:
    """A polite HTTP session: connection pooling, a muckrake User-Agent, and
    retry with exponential backoff on transient failures (connection errors
    and 429/5xx statuses, honouring Retry-After). Only idempotent methods
    (GET/HEAD) are retried — a failed POST is raised immediately."""
    session = requests.Session()
    retry = Retry(
        total=retries,
        backoff_factor=backoff_factor,
        status_forcelist=RETRY_STATUSES,
        allowed_methods=("GET", "HEAD"),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers["User-Agent"] = _user_agent()
    return session


@cache
def get_session() -> requests.Session:
    """The shared session used whenever a caller does not supply one."""
    return make_session()


_throttle_lock = threading.Lock()
_next_request_at: dict[str, float] = {}


def _throttle(url: str) -> None:
    """Enforce a minimum interval between requests to the same host
    (MUCKRAKE_HTTP_MIN_INTERVAL, seconds; off by default)."""
    interval = float(os.getenv("MUCKRAKE_HTTP_MIN_INTERVAL") or 0)
    if interval <= 0:
        return
    host = urlparse(url).netloc
    with _throttle_lock:
        now = time.monotonic()
        wait = _next_request_at.get(host, now) - now
        _next_request_at[host] = max(now, _next_request_at.get(host, now)) + interval
    if wait > 0:
        time.sleep(wait)


def cache_window(cache_days: int | None) -> int | None:
    """A fetcher's cache window in days, lengthened to MUCKRAKE_CACHE_MAX_AGE_DAYS
    when that is longer: to re-run crawls from an old cache while developing.

    The setting only ever lengthens a window, so a mis-set value can't send a crawl
    back to its sources more often than its crawler asks, and it never turns
    caching on where a crawler has none (``None``).
    """
    override = os.getenv("MUCKRAKE_CACHE_MAX_AGE_DAYS")
    if cache_days is None or not override:
        return cache_days
    return max(cache_days, int(override))


def request_hash(
    url: str,
    auth: Any | None = None,
    method: str = "GET",
    data: Any = None,
) -> str:
    """Generate a unique fingerprint for an HTTP request."""
    hsh = hash_data((auth, method, data))
    return f"{url}[{hsh}]"


def fetch_file(
    url: str,
    name: str,
    data_path: Path,
    session: requests.Session | None = None,
    auth: Any | None = None,
    headers: Any | None = None,
    method: str = "GET",
    data: Any | None = None,
    verify: bool = True,
    timeout: float = 120,
    cache_days: int | None = None,
) -> Path:
    """Fetch a file via HTTP to ``data_path / name``, reusing the file already there.

    With ``cache_days``, a file older than that (by its modification time) is
    downloaded again. Without, it is kept for ever: right when ``name`` changes
    with the content (a dated or versioned file), wrong for a URL whose content
    changes, which would be re-crawled from its first download for good.
    """
    out_path = data_path.joinpath(name)
    max_age = cache_window(cache_days)
    if out_path.exists():
        age_days = (time.time() - out_path.stat().st_mtime) / 86400
        if max_age is None or age_days < max_age:
            return out_path
        log.info("Cached file is %.0f days old, fetching it again: %s", age_days, out_path)

    log.info("Fetching file from %s", url)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    requester = (session or get_session()).request
    _throttle(url)

    # Written beside the file and moved into place, so a failed download never
    # leaves a truncated file that later runs would take for the whole one.
    part_path = out_path.with_name(f"{out_path.name}.part")
    try:
        with requester(
            method=method,
            url=url,
            auth=auth,
            headers=headers,
            stream=True,
            data=data,
            timeout=timeout,
            verify=verify,
        ) as res:
            res.raise_for_status()
            with open(part_path, "wb") as fh:
                for chunk in res.iter_content(chunk_size=8192 * 10):
                    fh.write(chunk)
        part_path.replace(out_path)
    except BaseException:
        part_path.unlink(missing_ok=True)
        raise

    return out_path


def fetch_text(
    url: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    session: requests.Session | None = None,
    auth: Any | None = None,
    method: str = "GET",
    data: Any | None = None,
    cache: Optional["Cache"] = None,
    cache_days: int | None = None,
    sleep: float | None = None,
    verify: bool = True,
    timeout: float = 120,
) -> str | None:
    """Execute an HTTP request and return the response text."""
    url = build_url(url, params)
    fingerprint = request_hash(url, auth=auth, method=method, data=data)

    cache_days = cache_window(cache_days)
    if cache is not None and cache_days is not None:
        text = cache.get(fingerprint, max_age=cache_days)
        if text is not None:
            log.debug("HTTP cache hit: %s", url)
            return text
        if text is None and sleep is not None and sleep > 0:
            time.sleep(sleep)

    log.debug("HTTP %s: %s", method, url)
    requester = (session or get_session()).request
    _throttle(url)
    response = requester(
        method=method,
        url=url,
        headers=headers,
        auth=auth,
        data=data,
        timeout=timeout,
        verify=verify,
    )
    response.raise_for_status()
    text = response.text

    if cache is not None and cache_days is not None and text is not None:
        cache.set(fingerprint, text)

    return text


def fetch_json(
    url: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    session: requests.Session | None = None,
    auth: Any | None = None,
    method: str = "GET",
    data: Any | None = None,
    cache: Optional["Cache"] = None,
    cache_days: int | None = None,
    sleep: float | None = None,
    verify: bool = True,
    timeout: float = 120,
) -> Any:
    """Execute an HTTP request and return a JSON-decoded object."""
    text = fetch_text(
        url,
        params=params,
        headers=headers,
        session=session,
        auth=auth,
        method=method,
        data=data,
        cache=cache,
        cache_days=cache_days,
        sleep=sleep,
        verify=verify,
        timeout=timeout,
    )
    if text is not None and len(text.strip()):
        return json.loads(text)
    return None


def fetch_html(
    url: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    session: requests.Session | None = None,
    auth: Any | None = None,
    method: str = "GET",
    data: Any | None = None,
    absolute_links: bool = False,
    cache: Optional["Cache"] = None,
    cache_days: int | None = None,
    sleep: float | None = None,
    verify: bool = True,
    timeout: float = 120,
) -> HtmlElement:
    """Execute an HTTP request and return an lxml HTML element."""
    full_url = build_url(url, params)
    text = fetch_text(
        url,
        params=params,
        headers=headers,
        session=session,
        auth=auth,
        method=method,
        data=data,
        cache=cache,
        cache_days=cache_days,
        sleep=sleep,
        verify=verify,
        timeout=timeout,
    )
    if text is None or len(text.strip()) == 0:
        raise ValueError(f"Invalid HTML document from {url}")

    doc = html.fromstring(text)
    if absolute_links and isinstance(doc, html.HtmlElement):
        doc.make_links_absolute(full_url)
    return doc
