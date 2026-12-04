"""release-build's checks: dataset assertions and the entity reference check."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from followthemoney.statement.serialize import PackStatementWriter
from nomenklatura.judgement import Judgement
from nomenklatura.resolver import Linker
from sqlalchemy import text

from muckrake.artifacts import get_artifact_store
from muckrake.checks import Assertion, load_assertions, parse_assertions, run_checks
from muckrake.dataset import Dataset
from muckrake.db import ensure_resolver_schema, get_engine, init_database, open_resolver
from muckrake.release import get_release_artifact, list_releases, run_release_build
from muckrake.runs import create_dataset_run, finish_dataset_run, record_dataset_run_artifact
from muckrake.settings import SQL_URI

MakeDataset = Callable[..., tuple[str, Path]]


def _register_successful_run(name: str, pack_path: Path) -> int:
    init_database()
    run = create_dataset_run(dataset_name=name)
    stored = get_artifact_store().put_file(
        pack_path, f"dataset-runs/{name}/{run.id}/statements.pack.csv"
    )
    record_dataset_run_artifact(
        run.id,
        artifact_type="statements_pack",
        storage_backend=stored.storage_backend,
        storage_key=stored.storage_key,
        content_type="text/csv",
        sha256=stored.sha256,
        size_bytes=stored.size_bytes,
    )
    finish_dataset_run(run.id, "succeeded")
    return run.id


def _manifest(release_id: int) -> dict[str, Any]:
    artifact = get_release_artifact(release_id, artifact_type="manifest")
    assert artifact is not None
    path = get_artifact_store().resolve_path(artifact["storage_key"])
    return json.loads(path.read_text())


def _entry(manifest: dict[str, Any], name: str) -> dict[str, Any]:
    return next(item for item in manifest["dataset_runs"] if item["dataset_name"] == name)


def _clear_resolver() -> None:
    ensure_resolver_schema(SQL_URI)
    with get_engine(SQL_URI).begin() as conn:
        conn.execute(text("DELETE FROM resolver"))


@pytest.fixture
def clean_resolver() -> Iterator[None]:
    _clear_resolver()
    yield
    _clear_resolver()


PEOPLE = [
    {"id": "jane", "schema": "Person", "properties": {"name": ["Jane Doe"]}},
    {"id": "john", "schema": "Person", "properties": {"name": ["John Doe"]}},
]


def test_parse_assertions_in_zavods_shape():
    assertions = parse_assertions(
        {
            "min": {
                "entity_count": 10,
                "schema_entities": {"Person": 5},
                "country_entities": {"MD": 3},
                "entities_with_prop": {"Company": {"registrationNumber": 2}},
                "property_fill_rate": {"Person": {"birthDate": 0.5}},
            },
            "max": {"countries": 4},
        }
    )
    assert assertions == [
        Assertion("min", "entity_count", 10),
        Assertion("min", "schema_entities", 5, schema="Person"),
        Assertion("min", "country_entities", 3, country="md"),
        Assertion("min", "entities_with_prop", 2, schema="Company", prop="registrationNumber"),
        Assertion("min", "property_fill_rate", 0.5, schema="Person", prop="birthDate"),
        Assertion("max", "countries", 4),
    ]


@pytest.mark.parametrize(
    ("config", "error"),
    [
        ({"atleast": {"entity_count": 1}}, "unknown bound"),
        ({"min": {"entities": 1}}, "unknown metric"),
        ({"min": {"schema_entities": {"Persn": 1}}}, "unknown schema"),
        ({"min": {"entities_with_prop": {"Person": {"nam": 1}}}}, "no property"),
        ({"min": {"country_entities": {"xx": 1}}}, "unknown country"),
        ({"min": {"property_fill_rate": {"Person": {"name": 80}}}}, "fill rate"),
        ({"min": {"entity_count": "ten"}}, "must be a number"),
    ],
)
def test_parse_assertions_rejects_what_it_cant_check(config, error):
    with pytest.raises(ValueError, match=error):
        parse_assertions(config)


def test_assertions_can_sit_in_the_dataset_block(tmp_path):
    path = tmp_path / "config.yml"
    path.write_text(
        yaml.safe_dump(
            {"dataset": {"name": "x", "assertions": {"min": {"entity_count": 1}}}},
        )
    )
    assert load_assertions(path) == [Assertion("min", "entity_count", 1)]


def test_run_checks_counts_metrics(tmp_path):
    pack = tmp_path / "statements.pack.csv"
    config = tmp_path / "config.yml"
    config.write_text(yaml.safe_dump({"name": "stats", "title": "stats"}))
    with pack.open("w") as fh:
        writer = PackStatementWriter(fh)
        dataset = Dataset(config, writer)
        for entity_id, schema, props in [
            ("acme", "Company", {"name": "ACME", "jurisdiction": "md", "country": "md"}),
            ("beta", "Company", {"name": "Beta", "registrationNumber": "1", "country": "ro"}),
            ("jane", "Person", {"name": "Jane", "nationality": "md"}),
        ]:
            entity = dataset.make(schema)
            entity.id = entity_id
            for prop, value in props.items():
                entity.add(prop, value)
            dataset.emit(entity)
        # The same entity again under a parent schema still counts once, as a Company.
        entity = dataset.make("LegalEntity")
        entity.id = "acme"
        entity.add("email", "info@acme.example")
        dataset.emit(entity)
        writer.close()

    stats = run_checks([pack], tmp_path, Linker({})).stats["stats"]
    assert stats.entity_count == 3
    assert stats.schemata == {"Company": 2, "Person": 1}
    assert stats.countries == {"md": 2, "ro": 1}
    assert stats.props[("Company", "registrationNumber")] == 1
    assert stats.props[("Company", "email")] == 1
    assert stats.value(Assertion("min", "property_fill_rate", 0, "Company", "name")) == 1.0
    assert stats.value(Assertion("min", "property_fill_rate", 0, "Vessel", "name")) is None
    assert stats.value(Assertion("min", "countries", 0)) == 2


def test_a_pack_below_a_min_fails_the_build(make_dataset: MakeDataset):
    config = {"assertions": {"min": {"schema_entities": {"Person": 3}}}}
    name, pack_path = make_dataset(PEOPLE, config=config)
    _register_successful_run(name, pack_path)

    with pytest.raises(ValueError, match=rf"{name}: schema_entities\[Person\] >= 3, but it is 2"):
        run_release_build([name])
    assert list_releases(limit=1)[0].status == "failed"


def test_a_failed_min_can_be_overridden_and_is_recorded(make_dataset: MakeDataset):
    config = {"assertions": {"min": {"entity_count": 3}}}
    name, pack_path = make_dataset(PEOPLE, config=config)
    _register_successful_run(name, pack_path)

    release_id = run_release_build([name], allow_failed_assertions=[name])

    manifest = _manifest(release_id)
    failed = {
        "bound": "min",
        "metric": "entity_count",
        "threshold": 3,
        "value": 2,
        "passed": False,
    }
    assert _entry(manifest, name)["assertions"] == [failed]
    assert manifest["overrides"] == [
        {
            "dataset_name": name,
            "override": "allow_failed_assertions",
            "failed_assertions": [failed],
        }
    ]


def test_an_override_for_a_dataset_outside_the_release_is_an_error(make_dataset: MakeDataset):
    name, pack_path = make_dataset(PEOPLE)
    _register_successful_run(name, pack_path)
    with pytest.raises(ValueError, match="not in this release: typo"):
        run_release_build([name], allow_failed_assertions=["typo"])


def test_a_pack_above_a_max_builds_with_a_warning(make_dataset: MakeDataset, caplog):
    config = {
        "assertions": {
            "min": {"schema_entities": {"Person": 1}},
            "max": {"schema_entities": {"Person": 1}},
        }
    }
    name, pack_path = make_dataset(PEOPLE, config=config)
    _register_successful_run(name, pack_path)

    with caplog.at_level(logging.WARNING, logger="muckrake.release"):
        release_id = run_release_build([name])

    assert f"{name}: schema_entities[Person] <= 1, but it is 2" in caplog.text
    entry = _entry(_manifest(release_id), name)
    assert entry["entity_count"] == 2
    # In the config file's order (safe_dump sorts `max` first).
    assert [(item["bound"], item["passed"]) for item in entry["assertions"]] == [
        ("max", False),
        ("min", True),
    ]
    assert _manifest(release_id)["overrides"] == []


def test_dangling_and_out_of_range_references_are_counted(
    make_dataset: MakeDataset, clean_resolver: None
):
    owners, owners_pack = make_dataset(PEOPLE)
    name, pack_path = make_dataset(
        [
            {"id": "acme", "schema": "Company", "properties": {"name": ["ACME"]}},
            {
                # Owner is in the other dataset, asset is nowhere.
                "id": "own-1",
                "schema": "Ownership",
                "properties": {"owner": ["jane"], "asset": ["missing"]},
            },
            {
                # Both resolve, but a Person is no Asset.
                "id": "own-2",
                "schema": "Ownership",
                "properties": {"owner": ["acme"], "asset": ["john"]},
            },
            {
                # `old-acme` isn't emitted, but the resolver merges it into `acme`.
                "id": "own-3",
                "schema": "Ownership",
                "properties": {"owner": ["jane"], "asset": ["old-acme"]},
            },
        ]
    )
    with open_resolver() as resolver:
        resolver.decide("acme", "old-acme", Judgement.POSITIVE, user="test")
    _register_successful_run(owners, owners_pack)
    _register_successful_run(name, pack_path)

    release_id = run_release_build([owners, name])

    references = _entry(_manifest(release_id), name)["references"]
    assert references == {
        "checked": 6,
        "dangling": [{"property": "Ownership:asset", "count": 1, "examples": ["own-1 -> missing"]}],
        "out_of_range": [
            {
                "property": "Ownership:asset",
                "range": "Asset",
                "target_schema": "Person",
                "count": 1,
                "examples": ["own-2 -> john"],
            }
        ],
    }
    assert _entry(_manifest(release_id), owners)["references"] == {
        "checked": 0,
        "dangling": [],
        "out_of_range": [],
    }


def test_run_checks_finds_the_common_schema_of_three_or_more(tmp_path):
    # Most entities have one or two schemata; more take another path in the SQL.
    pack = tmp_path / "statements.pack.csv"
    config = tmp_path / "config.yml"
    config.write_text(yaml.safe_dump({"name": "many", "title": "many"}))
    with pack.open("w") as fh:
        writer = PackStatementWriter(fh)
        dataset = Dataset(config, writer)
        for schema in ("LegalEntity", "Organization", "Company"):
            entity = dataset.make(schema)
            entity.id = "acme"
            entity.add("name", "ACME")
            dataset.emit(entity)
        for schema in ("LegalEntity", "Organization", "Company", "Person"):
            entity = dataset.make(schema)
            entity.id = "both"
            entity.add("name", "Both")
            dataset.emit(entity)
        for entity_id, asset in (("own-1", "acme"), ("own-2", "both")):
            entity = dataset.make("Ownership")
            entity.id = entity_id
            entity.add("asset", asset)
            dataset.emit(entity)
        writer.close()

    checks = run_checks([pack], tmp_path, Linker({}))
    stats = checks.stats["many"]
    assert stats.entity_count == 4
    # `both` is a Person and a Company, so it has no schema to count under.
    assert stats.schemata == {"Company": 1, "Ownership": 2}
    assert stats.props[("Company", "name")] == 1
    report = checks.references["many"]
    assert report.dangling == []
    assert [group.to_dict() for group in report.out_of_range] == [
        {
            "property": "Ownership:asset",
            "range": "Asset",
            "target_schema": "Company|LegalEntity|Organization|Person",
            "count": 1,
            "examples": ["own-2 -> both"],
        }
    ]


def test_an_assertion_names_a_large_threshold_in_full():
    assertion = Assertion("min", "entity_count", 1234567)
    assert assertion.describe() == "entity_count >= 1234567"
    assert Assertion("min", "property_fill_rate", 0.9, "Company", "name").describe() == (
        "property_fill_rate[Company.name] >= 0.9"
    )
