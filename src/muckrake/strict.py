"""Helpers for strict crawlers: unmapped source fields and source change detection.

``Dataset.audit_data`` and ``Dataset.assert_hash`` wrap these and record what
they find as completeness warnings. See ``docs/strict-crawling.md``.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping
from hashlib import sha256
from pathlib import Path
from typing import Any

from lxml import etree

# A hashable source: text, raw bytes, a file, or a parsed HTML/XML element.
type HashSource = str | bytes | Path | etree._Element


class SourceChanged(Exception):
    """A source no longer matches the hash a maintainer reviewed."""


def is_empty(value: Any) -> bool:
    """Whether a leftover field holds nothing worth mapping (None, blank, empty)."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, Collection) and not isinstance(value, bytes):
        return len(value) == 0
    return False


def unmapped_fields(
    record: Mapping[Any, Any], ignore: Collection[str] = ()
) -> Iterator[tuple[str, Any]]:
    """Yield ``(path, value)`` for every non-empty field left in ``record``.

    Nested mappings are walked, and their fields named by dotted paths
    (``address.street``), so a crawler can pop fields from a nested record in
    place and audit the whole record once. ``ignore`` holds field paths to skip;
    ignoring a path skips everything below it.
    """
    yield from _unmapped(record, ignore, ())


def _unmapped(
    record: Mapping[Any, Any], ignore: Collection[str], prefix: tuple[str, ...]
) -> Iterator[tuple[str, Any]]:
    for key, value in record.items():
        path = ".".join((*prefix, str(key)))
        if path in ignore or is_empty(value):
            continue
        if isinstance(value, Mapping):
            yield from _unmapped(value, ignore, (*prefix, str(key)))
        else:
            yield path, value


def content_hash(source: HashSource, text_only: bool = False) -> str:
    """The SHA-256 hex digest that ``Dataset.assert_hash`` compares.

    ``str`` is hashed as UTF-8 and ``bytes`` as given; a ``Path`` is hashed by
    its file's bytes. An lxml element (from ``fetch_html``, say) is hashed by its
    canonical (C14N) serialisation, or with ``text_only`` by its text alone,
    whitespace collapsed, so markup and layout changes don't count. Use this to
    compute the expected hash of a source you've reviewed.
    """
    digest = sha256()
    if isinstance(source, Path):
        with source.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 16), b""):
                digest.update(chunk)
    elif isinstance(source, bytes):
        digest.update(source)
    elif isinstance(source, str):
        digest.update(source.encode("utf-8"))
    elif text_only:
        digest.update(" ".join("".join(source.itertext()).split()).encode("utf-8"))
    else:
        digest.update(etree.tostring(source, method="c14n"))
    return digest.hexdigest()
