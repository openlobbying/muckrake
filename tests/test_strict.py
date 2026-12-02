"""Strict-crawling helpers: ``audit_data`` and ``assert_hash`` (#109)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml
from lxml import html

from muckrake.crawl import run_crawl
from muckrake.dataset import Dataset
from muckrake.runs import get_latest_crawl_run
from muckrake.strict import SourceChanged, content_hash


@pytest.fixture
def dataset(tmp_path: Path) -> Dataset:
    config_path = tmp_path / "config.yml"
    config_path.write_text(yaml.safe_dump({"name": "strict", "title": "Strict"}))
    return Dataset(config_path, object())


def warnings(dataset: Dataset) -> list[dict[str, Any]]:
    return dataset.units.all_warnings()


def test_unmapped_field_is_warned_about(dataset: Dataset) -> None:
    row = {"id": "1", "name": "Acme Ltd", "founded": "2001", "fax": "", "notes": None}
    row.pop("name")
    row.pop("id")

    dataset.audit_data(row, record="1")

    # Empty leftovers ("fax", "notes") carry nothing to map.
    assert warnings(dataset) == [
        {"reason": "unmapped source field", "field": "founded", "value": "2001", "record": "1"}
    ]
    assert dataset.units.incomplete


def test_fully_mapped_or_ignored_record_raises_no_warning(dataset: Dataset) -> None:
    row = {"name": "Acme Ltd", "hair_colour": "brown"}
    row.pop("name")

    dataset.audit_data(row, ignore=["hair_colour"])

    assert warnings(dataset) == []
    assert not dataset.units.incomplete


def test_nested_records_are_audited_by_dotted_path(dataset: Dataset) -> None:
    row: dict[str, Any] = {
        "address": {"street": "1 Main St", "city": "Chisinau", "geo": {"lat": 47.0}},
        "meta": {"updated": "2026-01-01", "source": "x"},
        "tags": ["a", "b"],
    }
    row["address"].pop("street")

    dataset.audit_data(row, ignore=["address.geo", "meta"])

    assert [(w["field"], w["value"]) for w in warnings(dataset)] == [
        ("address.city", "Chisinau"),
        ("tags", "['a', 'b']"),
    ]


def test_hash_match_passes(dataset: Dataset) -> None:
    assert dataset.assert_hash("Programme 2026", content_hash("Programme 2026"))
    assert warnings(dataset) == []


def test_changed_hash_warns(dataset: Dataset) -> None:
    expected = content_hash("Programme 2026")

    assert not dataset.assert_hash("Programme 2027", expected, url="https://example.org")

    (warning,) = warnings(dataset)
    assert warning == {
        "reason": "source changed",
        "expected": expected,
        "actual": content_hash("Programme 2027"),
        "url": "https://example.org",
    }


def test_changed_hash_raises_with_raise_exc(dataset: Dataset) -> None:
    expected = content_hash("Programme 2026")

    with pytest.raises(SourceChanged, match="example.org"):
        dataset.assert_hash("Programme 2027", expected, raise_exc=True, url="https://example.org")
    assert warnings(dataset) == []


def test_file_hash(dataset: Dataset, tmp_path: Path) -> None:
    path = tmp_path / "list.pdf"
    path.write_bytes(b"%PDF-1.7 version one")
    expected = content_hash(path)
    assert expected == content_hash(b"%PDF-1.7 version one")
    assert dataset.assert_hash(path, expected)

    path.write_bytes(b"%PDF-1.7 version two")
    assert not dataset.assert_hash(path, expected)
    (warning,) = warnings(dataset)
    assert warning["path"] == str(path)


def test_html_hash_text_only_ignores_markup(dataset: Dataset) -> None:
    page = html.fromstring('<div><p class="a">Sanctioned:  <b>Acme</b></p></div>')
    restyled = html.fromstring('<div><p class="b">Sanctioned: <i>Acme</i></p>\n</div>')
    changed = html.fromstring("<div><p>Sanctioned: Acme, Beta</p></div>")

    expected = content_hash(page, text_only=True)
    assert dataset.assert_hash(restyled, expected, text_only=True)
    assert not dataset.assert_hash(changed, expected, text_only=True)
    # Without text_only, markup is part of what's watched.
    assert not dataset.assert_hash(restyled, content_hash(page))


CRAWLER = """
def crawl(dataset):
    row = {"name": "Acme Ltd", "founded": "2001"}
    row.pop("name")
    dataset.audit_data(row)
"""


def test_unmapped_field_makes_the_run_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "datasets"
    name = f"strict_{uuid.uuid4().hex[:8]}"
    (root / name).mkdir(parents=True)
    config = root / name / "config.yml"
    config.write_text(yaml.safe_dump({"name": name, "title": name}))
    (root / name / "crawler.py").write_text(CRAWLER)
    monkeypatch.setenv("MUCKRAKE_DATASET_PATHS", str(root))

    run_crawl(config)

    run = get_latest_crawl_run(name)
    assert run is not None and run.status == "partial" and run.stats_json
    stats = json.loads(run.stats_json)
    assert stats["units"]["warnings_by_reason"] == {"unmapped source field": 1}
