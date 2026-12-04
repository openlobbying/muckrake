from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
import yaml
from sqlalchemy import Table, delete, func, select, text

from muckrake.artifacts import (
    ArtifactExistsError,
    LocalArtifactStore,
    file_sha256,
    get_artifact_store,
)
from muckrake.crawl import run_crawl
from muckrake.db import (
    get_dataset_run_artifacts_table,
    get_dataset_runs_table,
    get_release_artifacts_table,
    get_release_inputs_table,
    get_releases_table,
    init_database,
)
from muckrake.release import get_release, run_release_build
from muckrake.runs import (
    create_dataset_run,
    finish_dataset_run,
    get_dataset_run,
    get_latest_successful_artifact,
    record_dataset_run_artifact,
)


def _unique(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def test_put_bytes_round_trips_with_checksum(tmp_path: Path):
    store = LocalArtifactStore(root=tmp_path)
    stored = store.put_bytes(b"hello world", "a/b/c.txt")

    assert stored.storage_backend == "local"
    assert stored.storage_key == "a/b/c.txt"
    assert stored.absolute_path == tmp_path / "a" / "b" / "c.txt"
    assert stored.absolute_path.read_bytes() == b"hello world"
    assert stored.size_bytes == len(b"hello world")
    assert stored.sha256 == file_sha256(stored.absolute_path)


def test_put_json_is_sorted_and_round_trips(tmp_path: Path):
    store = LocalArtifactStore(root=tmp_path)
    payload = {"b": 2, "a": 1}
    stored = store.put_json(payload, "manifest.json")

    text = stored.absolute_path.read_text()
    assert json.loads(text) == payload
    # Deterministic serialisation: keys sorted so identical payloads hash equal.
    assert text.index('"a"') < text.index('"b"')
    assert store.put_json(payload, "manifest2.json").sha256 == stored.sha256


def test_put_file_copies_source(tmp_path: Path):
    source = tmp_path / "source.csv"
    source.write_text("id,name\n1,acme\n")
    store = LocalArtifactStore(root=tmp_path / "store")

    stored = store.put_file(source, "runs/1/statements.pack.csv")

    assert stored.absolute_path.read_text() == source.read_text()
    assert stored.sha256 == file_sha256(source)


def test_resolve_path_and_exists(tmp_path: Path):
    store = LocalArtifactStore(root=tmp_path)
    key = "runs/1/x.txt"
    assert store.resolve_path(key) == tmp_path / key
    assert store.exists(key) is False
    store.put_bytes(b"x", key)
    assert store.exists(key) is True


def test_put_bytes_refuses_existing_key(tmp_path: Path):
    store = LocalArtifactStore(root=tmp_path)
    store.put_bytes(b"one", "k")
    # Not even identical content: a second write to a key is a bug (#28).
    for data in (b"two", b"one"):
        with pytest.raises(ArtifactExistsError, match="already exists"):
            store.put_bytes(data, "k")
    assert (tmp_path / "k").read_bytes() == b"one"


def test_put_file_and_put_json_refuse_existing_key(tmp_path: Path):
    source = tmp_path / "source.csv"
    source.write_text("new\n")
    store = LocalArtifactStore(root=tmp_path / "store")
    store.put_bytes(b"old", "runs/1/statements.pack.csv")
    store.put_bytes(b"{}", "runs/1/manifest.json")

    with pytest.raises(ArtifactExistsError):
        store.put_file(source, "runs/1/statements.pack.csv")
    with pytest.raises(ArtifactExistsError):
        store.put_json({"a": 1}, "runs/1/manifest.json")
    assert store.resolve_path("runs/1/statements.pack.csv").read_bytes() == b"old"
    assert store.resolve_path("runs/1/manifest.json").read_bytes() == b"{}"


def test_put_file_move_links_into_place_and_refuses_existing_key(tmp_path: Path):
    store = LocalArtifactStore(root=tmp_path / "store")
    source = store.temp_dir(prefix="t-") / "pack.csv"
    source.write_bytes(b"first")
    stored = store.put_file(source, "releases/1/pack.csv", move=True)
    assert stored.absolute_path.read_bytes() == b"first"
    assert not source.exists()

    again = store.temp_dir(prefix="t-") / "pack.csv"
    again.write_bytes(b"second")
    with pytest.raises(ArtifactExistsError):
        store.put_file(again, "releases/1/pack.csv", move=True)
    assert stored.absolute_path.read_bytes() == b"first"
    assert again.read_bytes() == b"second"


def test_new_path_refuses_existing_key_and_creates_parents(tmp_path: Path):
    store = LocalArtifactStore(root=tmp_path)
    path = store.new_path("runs/1/statements.pack.csv")
    assert path == tmp_path / "runs" / "1" / "statements.pack.csv"
    assert path.parent.is_dir() and not path.exists()
    path.write_text("pack")
    with pytest.raises(ArtifactExistsError) as excinfo:
        store.new_path("runs/1/statements.pack.csv")
    assert excinfo.value.storage_key == "runs/1/statements.pack.csv"
    assert isinstance(excinfo.value, FileExistsError)


def test_failed_put_leaves_no_partial_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source = tmp_path / "source.csv"
    source.write_text("id,name\n1,acme\n")
    store = LocalArtifactStore(root=tmp_path / "store")

    def copy_then_fail(src, out, length=0):
        out.write(src.read(3))
        raise OSError("No space left on device")

    monkeypatch.setattr("muckrake.artifacts.shutil.copyfileobj", copy_then_fail)
    with pytest.raises(OSError, match="No space left"):
        store.put_file(source, "runs/1/statements.pack.csv")
    # Half a pack would block the key and look like a real artifact.
    assert not store.exists("runs/1/statements.pack.csv")


def test_get_latest_successful_artifact_prefers_latest_succeeded():
    dataset_name = _unique("arts")
    init_database()

    def _record(run_id: int, key: str) -> None:
        record_dataset_run_artifact(
            run_id,
            artifact_type="statements_pack",
            storage_backend="local",
            storage_key=key,
            content_type="text/csv",
            sha256="deadbeef",
            size_bytes=1,
        )

    first = create_dataset_run(dataset_name=dataset_name)
    _record(first.id, f"dataset-runs/{dataset_name}/{first.id}/statements.pack.csv")
    finish_dataset_run(first.id, "succeeded")

    second = create_dataset_run(dataset_name=dataset_name)
    second_key = f"dataset-runs/{dataset_name}/{second.id}/statements.pack.csv"
    _record(second.id, second_key)
    finish_dataset_run(second.id, "succeeded")

    # A later failed run must not shadow the latest successful artifact.
    failed = create_dataset_run(dataset_name=dataset_name)
    _record(failed.id, f"dataset-runs/{dataset_name}/{failed.id}/statements.pack.csv")
    finish_dataset_run(failed.id, "failed")

    latest = get_latest_successful_artifact(dataset_name)
    assert latest is not None
    assert latest.storage_key == second_key


# Keys are made from run and release IDs. SQLite reuses the highest row ID once
# that row is gone, so deleting the latest row is how a working database that was
# reset (with the artifact directory kept) hands out an ID whose key is taken.
def _forget_latest(table: Table, children: dict[Table, str]) -> int:
    """Delete the latest row of ``table`` and the rows of ``children`` that point to it,
    and rewind the table's ID sequence, so the next row gets the deleted row's ID: as
    in a working database that was reset while the artifact store was kept."""
    engine = init_database()
    with engine.begin() as conn:
        latest = conn.execute(select(func.max(table.c.id))).scalar_one()
        for child, column in children.items():
            conn.execute(delete(child).where(child.c[column] == latest))
        conn.execute(delete(table).where(table.c.id == latest))
        conn.execute(
            text("UPDATE sqlite_sequence SET seq = :seq WHERE name = :name"),
            {"seq": latest - 1, "name": table.name},
        )
    return int(latest)


CRAWLER = """
def crawl(dataset):
    entity = dataset.make("Company")
    entity.id = dataset.make_id("acme")
    entity.add("name", dataset.name)
    dataset.emit(entity)
"""


def test_crawl_refuses_to_overwrite_a_runs_pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MUCKRAKE_DATASET_PATHS", str(tmp_path))
    name = _unique("immutable")
    config = tmp_path / name / "config.yml"
    config.parent.mkdir()
    config.write_text(yaml.safe_dump({"name": name, "title": name}))
    (config.parent / "crawler.py").write_text(CRAWLER)

    run_crawl(config)
    run_id = _forget_latest(
        get_dataset_runs_table(), {get_dataset_run_artifacts_table(): "dataset_run_id"}
    )
    pack = get_artifact_store().resolve_path(f"dataset-runs/{name}/{run_id}/statements.pack.csv")
    before = pack.read_bytes()

    with pytest.raises(ArtifactExistsError):
        run_crawl(config)
    assert pack.read_bytes() == before
    run = get_dataset_run(run_id)
    assert run is not None and run.status == "failed"
    assert "already exists" in (run.error_message or "")


def test_release_build_refuses_to_overwrite_a_releases_artifacts(make_dataset):
    name, pack_path = make_dataset([{"schema": "Company", "properties": {"name": ["ACME"]}}])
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

    release_id = run_release_build([name])
    children = {
        table: "release_id" for table in (get_release_inputs_table(), get_release_artifacts_table())
    }
    assert _forget_latest(get_releases_table(), children) == release_id
    # Without NER splits a release stores no pack, only its manifest.
    manifest = get_artifact_store().resolve_path(f"releases/{release_id}/manifest.json")
    before = manifest.read_bytes()

    with pytest.raises(ArtifactExistsError):
        run_release_build([name])
    assert manifest.read_bytes() == before
    release = get_release(release_id)
    assert release is not None and release.status == "failed"
