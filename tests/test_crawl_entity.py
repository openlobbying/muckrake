"""Entities from ``Dataset.make`` report the values they drop (#105)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from followthemoney.statement import Statement

from muckrake.crawl import run_crawl
from muckrake.dataset import Dataset
from muckrake.entity import LOOKUP, REJECTED, TOO_LONG
from muckrake.runs import get_latest_crawl_run


class ListWriter:
    def __init__(self) -> None:
        self.statements: list[Statement] = []

    def write(self, stmt: Statement) -> None:
        self.statements.append(stmt)


@pytest.fixture
def dataset(tmp_path: Path) -> Dataset:
    config_path = tmp_path / "config.yml"
    config_path.write_text(yaml.safe_dump({"name": "values", "title": "Values"}))
    return Dataset(config_path, ListWriter())


def warnings(dataset: Dataset) -> list[dict[str, Any]]:
    return dataset.units.all_warnings()


def test_rejected_value_is_warned_about(dataset: Dataset) -> None:
    person = dataset.make("Person")
    person.id = "p1"
    person.add("name", "Jane Doe")
    person.add("birthDate", "31.02.2020")

    assert person.get("birthDate") == []
    assert person.get("name") == ["Jane Doe"]
    assert warnings(dataset) == [
        {
            "reason": REJECTED,
            "entity": "p1",
            "schema": "Person",
            "prop": "birthDate",
            "type": "date",
            "value": "31.02.2020",
        }
    ]
    assert dataset.units.incomplete


def test_values_the_type_accepts_raise_no_warning(dataset: Dataset) -> None:
    person = dataset.make("Person")
    person.id = "p1"
    person.add("birthDate", ["2020-02-28", None, ""])
    person.add("email", "jane@example.org")
    person.add("nationality", "Moldova")

    assert person.get("birthDate") == ["2020-02-28"]
    assert person.get("nationality") == ["md"]
    # The raw value is kept where cleaning changed it.
    (stmt,) = person.get_statements("nationality")
    assert stmt.original_value == "Moldova"
    assert warnings(dataset) == []
    assert not dataset.units.incomplete


def test_too_long_value_is_warned_about_and_dropped(dataset: Dataset) -> None:
    company = dataset.make("Company")
    company.id = "c1"
    company.add("notes", "x" * 70_000)

    # Dropped, so the published database never sees a value it would refuse.
    assert company.get("notes") == []
    (warning,) = warnings(dataset)
    assert warning["reason"] == TOO_LONG
    assert warning["prop"] == "notes"
    assert warning["length"] == 70_000
    assert warning["max_length"] == 65_000
    # The warning quotes the value, not all of it.
    assert len(warning["value"]) < 1_000


def test_already_cleaned_values_are_checked_for_length(dataset: Dataset) -> None:
    company = dataset.make("Company")
    company.id = "c1"
    company.add("notes", "x" * 70_000, cleaned=True)

    assert company.get("notes") == []
    assert [w["reason"] for w in warnings(dataset)] == [TOO_LONG]


def test_strict_false_drops_rejected_values_silently(dataset: Dataset) -> None:
    entity = dataset.make("LegalEntity")
    entity.id = "e1"
    # The type as a filter: keep only the tokens that are email addresses.
    entity.add("email", "write to jane@example.org today".split(), strict=False)
    entity.set("website", "not a url", strict=False)

    assert entity.get("email") == ["jane@example.org"]
    assert entity.get("website") == []
    assert warnings(dataset) == []

    # Over-long values are still reported: no crawler means to drop those.
    entity.add("notes", "x" * 70_000, strict=False)
    assert [w["reason"] for w in warnings(dataset)] == [TOO_LONG]


def test_set_warns_like_add(dataset: Dataset) -> None:
    person = dataset.make("Person")
    person.id = "p1"
    person.add("birthDate", "2020-02-28")
    person.set("birthDate", "31.02.2020")

    assert person.get("birthDate") == []
    assert [w["reason"] for w in warnings(dataset)] == [REJECTED]


def test_clone_keeps_reporting(dataset: Dataset) -> None:
    person = dataset.make("Person")
    person.id = "p1"
    clone = person.clone()
    clone.add("birthDate", "31.02.2020")

    assert [w["reason"] for w in warnings(dataset)] == [REJECTED]


CRAWLER = """
def crawl(dataset):
    person = dataset.make("Person")
    person.id = dataset.make_id("jane")
    person.add("name", "Jane Doe")
    person.add("birthDate", "31.02.2020")
    dataset.emit(person)
"""


def test_rejected_value_makes_the_run_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "datasets"
    name = f"values_{uuid.uuid4().hex[:8]}"
    (root / name).mkdir(parents=True)
    config = root / name / "config.yml"
    config.write_text(yaml.safe_dump({"name": name, "title": name}))
    (root / name / "crawler.py").write_text(CRAWLER)
    monkeypatch.setenv("MUCKRAKE_DATASET_PATHS", str(root))

    run_crawl(config)

    run = get_latest_crawl_run(name)
    assert run is not None and run.status == "partial" and run.stats_json
    stats = json.loads(run.stats_json)
    assert stats["units"]["warnings_by_reason"] == {REJECTED: 1}
    (warning,) = stats["completeness_warnings"]
    assert warning["prop"] == "birthDate" and warning["value"] == "31.02.2020"


@pytest.fixture
def with_lookups(tmp_path: Path) -> Dataset:
    config = {
        "name": "lookups",
        "title": "Lookups",
        "lookups": {
            "type.date": {
                "options": [
                    {"match": "31.02.2020", "value": "2020-02-29"},
                    {"match": "unknown", "value": None},
                ]
            },
            "type.country": {"options": [{"match": "Moldova and Romania", "values": ["md", "ro"]}]},
        },
    }
    config_path = tmp_path / "config.yml"
    config_path.write_text(yaml.safe_dump(config))
    return Dataset(config_path, ListWriter())


def test_type_lookup_fixes_a_value_before_cleaning(with_lookups: Dataset) -> None:
    person = with_lookups.make("Person")
    person.id = "p1"
    person.add("birthDate", "31.02.2020")
    [stmt] = person.get_statements("birthDate")
    assert stmt.value == "2020-02-29"
    assert stmt.origin == LOOKUP
    assert stmt.original_value == "31.02.2020"
    assert warnings(with_lookups) == []


def test_type_lookup_can_drop_a_value_or_give_several(with_lookups: Dataset) -> None:
    person = with_lookups.make("Person")
    person.id = "p1"
    # Mapped to nothing: dropped as the config decided, without a warning.
    person.add("birthDate", "unknown")
    person.add("country", "Moldova and Romania")
    assert person.get("birthDate") == []
    assert sorted(person.get("country")) == ["md", "ro"]
    # Values no lookup matches are cleaned and checked as before.
    person.add("birthDate", "not a date")
    assert [w["reason"] for w in warnings(with_lookups)] == [REJECTED]


def test_run_time_is_naive_utc(dataset: Dataset) -> None:
    # first_seen, last_seen and the observations store keep naive UTC times.
    run_time = datetime.fromisoformat(dataset.run_time)
    assert run_time.tzinfo is None
    assert abs(run_time - datetime.now(UTC).replace(tzinfo=None)) < timedelta(minutes=1)
