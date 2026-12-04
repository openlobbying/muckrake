import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from muckrake.extract.fetch import cache_window, fetch_file, fetch_text, get_session, make_session


class Handler(BaseHTTPRequestHandler):
    failures_remaining = 0
    seen_user_agents: list[str] = []
    request_times: list[float] = []

    def do_GET(self):
        Handler.seen_user_agents.append(self.headers.get("User-Agent", ""))
        Handler.request_times.append(time.monotonic())
        if Handler.failures_remaining > 0:
            Handler.failures_remaining -= 1
            self.send_response(503)
            self.end_headers()
            return
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    Handler.failures_remaining = 0
    Handler.seen_user_agents = []
    Handler.request_times = []
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


def test_retries_transient_statuses(server_url):
    Handler.failures_remaining = 2
    session = make_session(retries=3, backoff_factor=0.01)
    assert fetch_text(server_url, session=session) == "ok"
    assert len(Handler.request_times) == 3


def test_exhausted_retries_raise(server_url):
    Handler.failures_remaining = 10
    session = make_session(retries=2, backoff_factor=0.01)
    with pytest.raises(requests.exceptions.RequestException):
        fetch_text(server_url, session=session)


def test_default_session_sets_user_agent(server_url):
    assert fetch_text(server_url) == "ok"
    assert Handler.seen_user_agents[-1].startswith("muckrake/")


def test_per_host_min_interval(server_url, monkeypatch):
    monkeypatch.setenv("MUCKRAKE_HTTP_MIN_INTERVAL", "0.3")
    fetch_text(server_url, params={"q": "1"})
    fetch_text(server_url, params={"q": "2"})
    assert Handler.request_times[1] - Handler.request_times[0] >= 0.25


def test_shared_session_is_reused():
    assert get_session() is get_session()


def _age(path, days: float) -> None:
    then = time.time() - days * 86400
    os.utime(path, (then, then))


def test_fetch_file_reuses_a_file_younger_than_its_window(server_url, tmp_path):
    path = fetch_file(server_url, "a.txt", tmp_path, cache_days=7)
    assert path.read_text() == "ok"
    path.write_text("cached")
    _age(path, 3)
    assert fetch_file(server_url, "a.txt", tmp_path, cache_days=7).read_text() == "cached"
    assert len(Handler.request_times) == 1


def test_fetch_file_fetches_an_older_file_again(server_url, tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("stale")
    _age(path, 10)
    assert fetch_file(server_url, "a.txt", tmp_path, cache_days=7).read_text() == "ok"
    assert len(Handler.request_times) == 1


def test_fetch_file_without_a_window_keeps_the_file(server_url, tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("old")
    _age(path, 1000)
    assert fetch_file(server_url, "a.txt", tmp_path).read_text() == "old"
    assert Handler.request_times == []


def test_cache_max_age_only_lengthens_a_window(server_url, tmp_path, monkeypatch):
    path = tmp_path / "a.txt"
    path.write_text("cached")
    _age(path, 10)
    monkeypatch.setenv("MUCKRAKE_CACHE_MAX_AGE_DAYS", "365")
    assert fetch_file(server_url, "a.txt", tmp_path, cache_days=7).read_text() == "cached"
    # Set shorter than the crawler's window, it changes nothing.
    monkeypatch.setenv("MUCKRAKE_CACHE_MAX_AGE_DAYS", "1")
    assert fetch_file(server_url, "a.txt", tmp_path, cache_days=30).read_text() == "cached"
    assert Handler.request_times == []
    assert cache_window(None) is None
    assert cache_window(30) == 30


def test_a_failed_download_leaves_no_file(server_url, tmp_path):
    Handler.failures_remaining = 10
    session = make_session(retries=0, backoff_factor=0.01)
    with pytest.raises(requests.exceptions.HTTPError):
        fetch_file(server_url, "a.txt", tmp_path, session=session)
    assert list(tmp_path.iterdir()) == []
