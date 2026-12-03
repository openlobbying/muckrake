from __future__ import annotations

import uuid
from itertools import count
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from sqlalchemy import Table, inspect, select

from muckrake.artifacts import LocalArtifactStore
from muckrake.cli import cli
from muckrake.crawl import run_crawl
from muckrake.db import (
    get_dataset_run_artifacts_table,
    get_dataset_runs_table,
    get_release_artifacts_table,
    get_release_inputs_table,
    get_releases_table,
    init_database,
)
from muckrake.prune import PrunePlan, apply_prune, plan_prune
from muckrake.runs import get_dataset_run_artifact, get_latest_successful_artifact


class World:
    """An isolated working database and artifact store with runs and releases in it."""

    def __init__(self, root: Path):
        self.uri = f"sqlite:///{(root / 'working.db').as_posix()}"
        self.engine = init_database(self.uri)
        self.store = LocalArtifactStore(root / "artifacts")
        self.clock = count()

    def _now(self) -> str:
        return f"2026-01-01T00:{next(self.clock):02d}:00+00:00"

    def _insert(self, table: Table, **values: Any) -> int:
        with self.engine.begin() as conn:
            result = conn.execute(table.insert().values(**values))
            assert result.inserted_primary_key is not None
            return int(result.inserted_primary_key[0])

    def run(self, dataset: str, status: str = "succeeded", artifacts: bool = True) -> int:
        """A crawl run; its pack, unit ledger and manifest unless ``artifacts`` is false
        (a crawl streamed to stdout records none)."""
        now = self._now()
        run_id = self._insert(
            get_dataset_runs_table(),
            dataset_name=dataset,
            run_type="crawl",
            status=status,
            started_at=now,
            finished_at=None if status == "running" else now,
        )
        if artifacts:
            for name, kind in [
                ("statements.pack.csv", "statements_pack"),
                ("units.jsonl", "units"),
                ("manifest.json", "manifest"),
            ]:
                stored = self.store.put_bytes(
                    f"{dataset} {run_id} {name}".encode(), f"dataset-runs/{dataset}/{run_id}/{name}"
                )
                self._insert(
                    get_dataset_run_artifacts_table(),
                    dataset_run_id=run_id,
                    artifact_type=kind,
                    storage_backend="local",
                    storage_key=stored.storage_key,
                    sha256=stored.sha256,
                    size_bytes=stored.size_bytes,
                    created_at=now,
                )
        return run_id

    def release(self, status: str, inputs: list[int]) -> int:
        now = self._now()
        release_id = self._insert(get_releases_table(), status=status, created_at=now)
        for run_id in inputs:
            self._insert(
                get_release_inputs_table(),
                release_id=release_id,
                dataset_run_id=run_id,
                dataset_name="x",
            )
        for name, kind in [
            ("statements.pack.csv", "statements_pack"),
            ("manifest.json", "manifest"),
        ]:
            stored = self.store.put_bytes(b"release", f"releases/{release_id}/{name}")
            self._insert(
                get_release_artifacts_table(),
                release_id=release_id,
                artifact_type=kind,
                storage_backend="local",
                storage_key=stored.storage_key,
                sha256=stored.sha256,
                size_bytes=stored.size_bytes,
                created_at=now,
            )
        return release_id

    def plan(self, keep_runs: int = 0, keep_releases: int = 0) -> PrunePlan:
        return plan_prune(keep_runs=keep_runs, keep_releases=keep_releases, uri=self.uri)

    def apply(self, plan: PrunePlan) -> int:
        return apply_prune(plan, store=self.store, uri=self.uri)

    def files(self) -> set[str]:
        root = self.store.root
        return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def pruned(plan: PrunePlan, owner: str) -> set[int]:
    return {a.owner_id for a in plan.artifacts if a.owner == owner}


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_keeps_the_latest_runs_of_each_dataset(world: World):
    a = [world.run("a") for _ in range(5)]
    b = [world.run("b") for _ in range(2)]

    plan = world.plan(keep_runs=2)

    assert pruned(plan, "run") == set(a[:3])
    assert set(a[3:]) | set(b) <= set(plan.kept_runs)
    # Each pruned run loses its pack, unit ledger and manifest.
    assert len(plan.artifacts) == 9
    assert plan.size_bytes == sum(a.size_bytes for a in plan.artifacts) > 0


def test_dry_run_changes_nothing(world: World):
    world.run("a")
    world.run("a")
    before = world.files()

    plan = world.plan()

    assert plan.artifacts
    assert world.files() == before
    with world.engine.begin() as conn:
        table = get_dataset_run_artifacts_table()
        assert conn.execute(select(table.c.deleted_at)).scalars().all() == [None] * 6


def test_keeps_the_latest_successful_run_behind_failures(world: World):
    good = world.run("a", status="partial")
    failed = [world.run("a", status="failed") for _ in range(3)]

    plan = world.plan(keep_runs=1)

    # The latest successful run is what release-build takes; the latest crawl is
    # what --retry-failed carries units over from.
    assert "latest successful" in plan.kept_runs[good]
    assert "latest crawl, for --retry-failed" in plan.kept_runs[failed[-1]]
    assert pruned(plan, "run") == set(failed[:2])


def test_keeps_the_run_the_next_crawl_dates_statements_from(world: World):
    with_pack = world.run("a")
    streamed = world.run("a", artifacts=False)  # crawl -: succeeded, no pack

    plan = world.plan()

    assert "latest successful" in plan.kept_runs[streamed]
    assert plan.kept_runs[with_pack] == ["first_seen dates"]
    assert not plan.artifacts


def test_keeps_kept_releases_and_the_runs_they_were_built_from(world: World):
    old_run, mid_run, new_run = world.run("a"), world.run("a"), world.run("a")
    published = world.release("published", [old_run])
    superseded = world.release("superseded", [mid_run])
    built = world.release("built", [new_run])
    failed = world.release("failed", [new_run])

    plan = world.plan(keep_runs=0, keep_releases=1)

    assert set(plan.kept_releases) == {published, built}
    assert pruned(plan, "release") == {superseded, failed}
    # The published release's input stays though it's the dataset's oldest run.
    assert f"input of release {published}" in plan.kept_runs[old_run]
    assert pruned(plan, "run") == {mid_run}

    plan = world.plan(keep_runs=0, keep_releases=2)
    assert set(plan.kept_releases) == {published, superseded, built}
    assert not pruned(plan, "run")


def test_keeps_unfinished_runs_and_releases(world: World):
    stuck = world.run("a", status="running")
    world.run("a")
    building = world.release("building", [stuck])

    plan = world.plan()

    assert "marked running" in plan.kept_runs[stuck]
    assert "marked building" in plan.kept_releases[building]
    assert len(plan.unfinished) == 2
    assert not plan.artifacts


def test_apply_deletes_files_and_marks_rows(world: World):
    old = world.run("a")
    new = world.run("a")
    release = world.release("failed", [new])

    freed = world.apply(world.plan(keep_runs=1))

    assert world.files() == {
        f"dataset-runs/a/{new}/{name}"
        for name in ("statements.pack.csv", "units.jsonl", "manifest.json")
    }
    # Directories left empty go too, not the store's root.
    assert not (world.store.root / "dataset-runs" / "a" / str(old)).exists()
    assert not (world.store.root / "releases").exists()
    assert world.store.root.is_dir()
    assert freed > 0
    with world.engine.begin() as conn:
        runs = conn.execute(select(get_dataset_runs_table().c.id)).scalars().all()
        assert sorted(runs) == [old, new]  # the history stays
        table = get_release_artifacts_table()
        rows = conn.execute(select(table).where(table.c.release_id == release)).mappings()
        assert all(row["deleted_at"] for row in rows)
    assert not world.plan(keep_runs=1).artifacts


def test_apply_marks_artifacts_whose_file_is_already_gone(world: World):
    old = world.run("a")
    world.run("a")
    world.store.resolve_path(f"dataset-runs/a/{old}/units.jsonl").unlink()
    plan = world.plan(keep_runs=1)

    freed = world.apply(plan)

    assert freed == sum(a.size_bytes for a in plan.artifacts if not a.storage_key.endswith("jsonl"))
    assert not world.plan(keep_runs=1).artifacts


def test_store_delete_leaves_other_files(tmp_path: Path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    store.put_bytes(b"x", "runs/1/a.csv")
    store.put_bytes(b"y", "runs/1/b.csv")

    assert store.delete("runs/1/a.csv") is True
    assert store.exists("runs/1/b.csv")
    assert store.delete("runs/1/a.csv") is False
    assert store.delete("runs/1/b.csv") is True
    assert not (tmp_path / "artifacts" / "runs").exists()
    assert (tmp_path / "artifacts").is_dir()


def test_readers_skip_pruned_artifacts():
    # The suite's shared working database, which runs.py's readers use.
    init_database()
    name = f"pruned_{uuid.uuid4().hex[:8]}"
    runs_table = get_dataset_runs_table()
    artifacts = get_dataset_run_artifacts_table()
    engine = init_database()
    with engine.begin() as conn:
        ids = []
        for minute in (1, 2):
            run = conn.execute(
                runs_table.insert().values(
                    dataset_name=name,
                    run_type="crawl",
                    status="succeeded",
                    started_at=f"2026-01-01T00:0{minute}:00",
                )
            )
            assert run.inserted_primary_key is not None
            run_id = run.inserted_primary_key[0]
            ids.append(run_id)
            conn.execute(
                artifacts.insert().values(
                    dataset_run_id=run_id,
                    artifact_type="statements_pack",
                    storage_backend="local",
                    storage_key=f"dataset-runs/{name}/{run_id}/statements.pack.csv",
                    sha256="0",
                    size_bytes=1,
                    created_at="2026-01-01",
                    deleted_at="2026-01-02" if minute == 2 else None,
                )
            )
    assert get_dataset_run_artifact(ids[1]) is None
    latest = get_latest_successful_artifact(name)
    assert latest is not None and latest.dataset_run_id == ids[0]


def test_artifact_tables_made_before_prune_get_deleted_at(tmp_path: Path):
    uri = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    engine = init_database(uri)
    tables = ("dataset_run_artifacts", "release_artifacts")
    with engine.begin() as conn:
        for name in tables:
            conn.exec_driver_sql(f"ALTER TABLE {name} DROP COLUMN deleted_at")

    init_database(uri)

    for name in tables:
        assert "deleted_at" in {c["name"] for c in inspect(engine).get_columns(name)}


def test_cli_lists_by_default_and_deletes_with_yes(world: World, monkeypatch: pytest.MonkeyPatch):
    old = world.run("a")
    world.run("a")
    monkeypatch.setattr(
        "muckrake.cli.plan_prune", lambda **kwargs: plan_prune(uri=world.uri, **kwargs)
    )
    monkeypatch.setattr("muckrake.cli.apply_prune", world.apply)
    before = world.files()
    runner = CliRunner()

    result = runner.invoke(cli, ["artifact-prune", "--keep-runs", "1"])
    assert result.exit_code == 0, result.output
    assert "Would delete 3 artifacts" in result.output
    assert f"run {old}\ta succeeded" in result.output
    assert "Run again with --yes" in result.output
    assert world.files() == before

    result = runner.invoke(cli, ["artifact-prune", "--keep-runs", "1", "--yes"])
    assert result.exit_code == 0, result.output
    assert "Deleted 3 artifacts" in result.output
    assert len(world.files()) == 3

    result = runner.invoke(cli, ["artifact-prune", "--keep-runs", "1"])
    assert "Nothing to delete." in result.output


CRAWLER = """
def crawl(dataset):
    entity = dataset.make("Company")
    entity.id = dataset.make_id("acme")
    entity.add("name", "ACME")
    dataset.emit(entity)
"""


def test_crawl_after_prune_keeps_first_seen_and_retry(tmp_path: Path, monkeypatch):
    """Prune real crawl runs in the shared database, then crawl again."""
    monkeypatch.setenv("MUCKRAKE_DATASET_PATHS", str(tmp_path))
    name = f"prune_{uuid.uuid4().hex[:8]}"
    config = tmp_path / name / "config.yml"
    config.parent.mkdir()
    config.write_text(yaml.safe_dump({"name": name, "title": name}))
    (config.parent / "crawler.py").write_text(CRAWLER)
    for _ in range(3):
        run_crawl(config)

    plan = plan_prune(keep_runs=1, keep_releases=1000)
    # Other tests' runs are in this database too: prune only this dataset's.
    plan.artifacts = [a for a in plan.artifacts if a.dataset_name == name]
    assert len({a.owner_id for a in plan.artifacts}) == 2
    apply_prune(plan)

    latest = get_latest_successful_artifact(name)
    assert latest is not None
    run_crawl(config)
    run_crawl(config, retry_failed=True)
    newest = get_latest_successful_artifact(name)
    assert newest is not None and newest.dataset_run_id > latest.dataset_run_id
