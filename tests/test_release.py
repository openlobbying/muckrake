from __future__ import annotations

import json
from pathlib import Path

import pytest
from nomenklatura.db import get_engine
from sqlalchemy import inspect, text

from muckrake import settings
from muckrake.artifacts import get_artifact_store
from muckrake.db import get_dataset_run_artifacts_table, init_database
from muckrake.release import (
    get_release,
    get_release_artifact,
    list_releases,
    run_release_build,
    run_release_publish,
)
from muckrake.runs import (
    create_dataset_run,
    finish_dataset_run,
    record_dataset_run_artifact,
)
from muckrake.store import get_sql_store


def _register_successful_run(name: str, pack_path: Path) -> int:
    """Record a succeeded crawl run + statements artifact for a built pack."""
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


def _published_entities(name: str):
    store = get_sql_store([name], uri=settings.PUBLISHED_SQL_URI)
    return list(store.view(store.dataset).entities())


def test_release_build_then_publish_copies_statements(make_dataset):
    name, pack_path = make_dataset([{"schema": "Company", "properties": {"name": ["ACME Ltd"]}}])
    _register_successful_run(name, pack_path)

    release_id = run_release_build([name])
    assert get_release(release_id).status == "built"

    run_release_publish(release_id)
    assert get_release(release_id).status == "published"

    published = _published_entities(name)
    assert len(published) == 1
    assert published[0].schema.name == "Company"
    assert published[0].get("name") == ["ACME Ltd"]


def test_release_records_build_and_publish_timings(make_dataset):
    name, pack_path = make_dataset([{"schema": "Company", "properties": {"name": ["ACME Ltd"]}}])
    _register_successful_run(name, pack_path)
    release_id = run_release_build([name])

    built = get_release(release_id)
    assert built.built_at is not None and built.published_at is None
    timings = json.loads(built.stats_json)["timings"]
    assert set(timings) == {"build"}
    # No NER split applies, so the release stores no pack of its own.
    assert {"ner_plan", "write_pack", "checks", "total"} == set(timings["build"])

    run_release_publish(release_id)
    published = get_release(release_id)
    # Publishing moves finished_at on, but the build time stays.
    assert published.built_at == built.built_at
    assert published.finished_at != built.finished_at
    timings = json.loads(published.stats_json)["timings"]
    assert set(timings) == {"build", "publish"}
    assert {"copy_resolver", "write", "search_view", "total"} == set(timings["publish"])


def test_init_database_adds_release_columns(tmp_path):
    """A releases table made before built_at and stats_json gets them."""
    uri = f"sqlite:///{tmp_path / 'old.db'}"
    engine = get_engine(uri)
    with engine.begin() as conn:
        conn.execute(
            text(
                """CREATE TABLE releases (
                    id INTEGER PRIMARY KEY, status VARCHAR NOT NULL, triggered_by VARCHAR,
                    code_version VARCHAR, notes TEXT, error_message TEXT,
                    created_at VARCHAR NOT NULL, finished_at VARCHAR, published_at VARCHAR)"""
            )
        )
    init_database(uri)
    columns = {column["name"] for column in inspect(engine).get_columns("releases")}
    assert {"built_at", "stats_json"} <= columns


def test_publish_indexes_references_and_identifiers(make_dataset):
    name, pack_path = make_dataset([{"schema": "Company", "properties": {"name": ["ACME Ltd"]}}])
    _register_successful_run(name, pack_path)
    run_release_publish(run_release_build([name]))

    # Entity references are indexed by nomenklatura, identifiers by muckrake.
    # (Which index SQLite's planner picks for a tiny table varies by version, so
    # check that they exist rather than that a query uses them.)
    indexes = inspect(get_engine(settings.PUBLISHED_SQL_URI)).get_indexes("statement")
    names = {index["name"] for index in indexes}
    assert {"ix_statement_value_entity", "ix_statement_value_identifier"} <= names


def test_release_build_fails_with_nothing_to_build(make_dataset):
    # A single requested dataset with no successful run: raising is the correct
    # contract (there is nothing to build), and the precondition is checked
    # before the release row is created, so no partial release is left behind.
    # This is a legitimate contract, not a pin — kept as a plain assertion.
    name, _ = make_dataset(write_pack=False)

    before = len(list_releases(limit=1000))
    with pytest.raises(ValueError, match="No successful dataset run"):
        run_release_build([name])
    assert len(list_releases(limit=1000)) == before


@pytest.mark.xfail(
    reason=(
        "muckrake#30 (proposed): release-build should build from the datasets that "
        "succeeded and exclude/record run-less ones, rather than aborting the whole "
        "release. If #30 decides all-or-nothing is the intended contract, replace this "
        "with a plain assertion of that behaviour."
    ),
    strict=True,
)
def test_release_build_includes_successful_datasets(make_dataset):
    # Desired: one run-less dataset in the set must not block a release of the
    # datasets that did succeed. Today run_release_build aborts the whole build.
    ready, ready_pack = make_dataset([{"schema": "Company", "properties": {"name": ["Ready Ltd"]}}])
    _register_successful_run(ready, ready_pack)
    missing, _ = make_dataset(write_pack=False)

    before = len(list_releases(limit=1000))
    release_id = run_release_build([ready, missing])
    assert release_id is not None
    assert len(list_releases(limit=1000)) == before + 1


def test_failed_publish_keeps_previous_release(make_dataset, monkeypatch):
    import muckrake.release as release_module
    from muckrake.store import MuckrakeSQLWriter

    name, pack_path = make_dataset(
        [
            {"schema": "Company", "properties": {"name": ["ACME Ltd"]}},
            {"schema": "Person", "properties": {"name": ["Jane Doe"]}},
        ]
    )
    _register_successful_run(name, pack_path)
    release_id = run_release_build([name])
    run_release_publish(release_id)
    assert len(_published_entities(name)) == 2

    monkeypatch.setattr(MuckrakeSQLWriter, "BATCH_STATEMENTS", 1)
    real = release_module.read_pack_statements

    def broken(fh):
        for stmt in real(fh):
            yield stmt
            raise RuntimeError("publish interrupted")

    monkeypatch.setattr(release_module, "read_pack_statements", broken)
    with pytest.raises(RuntimeError, match="publish interrupted"):
        run_release_publish(release_id)

    # The published DB still serves the previous release in full.
    assert len(_published_entities(name)) == 2


def test_artifacts_over_2_gib_are_recorded():
    """Release packs grow past 2 GiB, which overflowed a 32-bit size_bytes column."""
    init_database()
    run = create_dataset_run(dataset_name="big")
    record_dataset_run_artifact(
        run.id,
        artifact_type="statements_pack",
        storage_backend="local",
        storage_key="dataset-runs/big/1/statements.pack.csv",
        content_type="text/csv",
        sha256="0" * 64,
        size_bytes=3_082_170_143,
    )
    finish_dataset_run(run.id, "succeeded")


def _manifest(release_id: int) -> dict:
    path = get_artifact_store().resolve_path(f"releases/{release_id}/manifest.json")
    return json.loads(path.read_text())


def _release_pack(release_id: int) -> Path:
    artifact = get_release_artifact(release_id, artifact_type="statements_pack")
    assert artifact is not None
    return get_artifact_store().resolve_path(artifact["storage_key"])


def test_release_without_ner_splits_is_published_from_its_inputs(make_dataset):
    # #92: with nothing to change, a release stores no copy of its inputs' packs;
    # its checks and publish read them in place, one after the other.
    first, first_pack = make_dataset([{"schema": "Company", "properties": {"name": ["ACME Ltd"]}}])
    second, second_pack = make_dataset([{"schema": "Person", "properties": {"name": ["Jane Doe"]}}])
    _register_successful_run(first, first_pack)
    _register_successful_run(second, second_pack)

    release_id = run_release_build([first, second])

    assert get_release_artifact(release_id, artifact_type="statements_pack") is None
    store = get_artifact_store()
    assert not store.resolve_path(f"releases/{release_id}/statements.pack.csv").exists()
    manifest = _manifest(release_id)
    assert manifest["artifacts"] == []
    assert [run["entity_count"] for run in manifest["dataset_runs"]] == [1, 1]
    assert list((get_artifact_store().root / "tmp").iterdir()) == []
    run_release_publish(release_id)
    assert {e.caption for e in _published_entities(first) + _published_entities(second)} == {
        "ACME Ltd",
        "Jane Doe",
    }


def test_a_release_whose_input_pack_was_pruned_is_not_published(make_dataset):
    name, pack_path = make_dataset([{"schema": "Company", "properties": {"name": ["ACME Ltd"]}}])
    run_id = _register_successful_run(name, pack_path)
    release_id = run_release_build([name])
    table = get_dataset_run_artifacts_table()
    with init_database().begin() as conn:
        conn.execute(
            table.update().where(table.c.dataset_run_id == run_id).values(deleted_at="now")
        )

    with pytest.raises(ValueError, match=f"input run {run_id} .* was it pruned"):
        run_release_publish(release_id)


def test_release_build_rejects_a_pack_with_another_header(make_dataset, monkeypatch):
    import muckrake.release as release_module

    # Other tests' approved NER candidates stay in the working database, and
    # would have the build read the pack for a plan before copying it.
    monkeypatch.setattr(release_module, "load_approved_candidates", lambda: {})
    name, pack_path = make_dataset([{"schema": "Company", "properties": {"name": ["ACME Ltd"]}}])
    pack_path.write_text("entity_id,prop,value\nacme,Company:name,ACME Ltd\n")
    _register_successful_run(name, pack_path)

    with pytest.raises(ValueError, match="expected header"):
        run_release_build([name])
    assert list_releases(limit=1)[0].status == "failed"
    assert list((get_artifact_store().root / "tmp").iterdir()) == []


def test_replacement_plan_without_candidates_reads_nothing(tmp_path):
    from muckrake.extract.ner.materialize import build_replacement_plan

    assert build_replacement_plan(tmp_path / "missing.pack.csv", {}) == {}
