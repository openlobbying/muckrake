"""Delete the artifacts of dataset runs and releases that nothing needs any more.

Every crawl keeps a statements pack (and a release with NER splits another), so
the artifact directory grows with each run. ``plan_prune`` decides what to keep; everything
else's artifacts can go. Kept, whatever their age:

- releases: the published one, any still building, and the ``keep_releases``
  latest usable ones (built, published or superseded);
- runs: every input of a kept release; the latest successful (or ``partial``) run
  of each dataset, which ``release-build`` takes; the run whose pack the next
  crawl reads ``first_seen`` dates from (the latest usable run with a pack, which
  differs after a streamed crawl); the latest crawl, which ``--retry-failed``
  carries units over from; runs still marked ``running`` (``close_dead_runs`` in
  crawl.py marks those whose process is gone failed first); and the
  ``keep_runs`` latest runs of each dataset.

Only artifacts recorded in ``dataset_run_artifacts`` and ``release_artifacts``
are deleted, never files the database doesn't know about. The rows stay, with
``deleted_at`` set, so a run's history (status, stats, checksums) stays
queryable after its files are gone.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import desc, select, update

from muckrake.artifacts import LocalArtifactStore, get_artifact_store
from muckrake.db import (
    get_dataset_run_artifacts_table,
    get_dataset_runs_table,
    get_release_artifacts_table,
    get_release_inputs_table,
    get_releases_table,
    init_database,
)
from muckrake.runs import USABLE_RUN_STATUSES, utc_now_iso
from muckrake.settings import SQL_URI

log = logging.getLogger(__name__)

# Releases that hold a complete pack. A release that failed to build has none; one
# whose publish failed is marked failed too, but can be built again.
USABLE_RELEASE_STATUSES = ("built", "published", "superseded")


@dataclass
class PrunableArtifact:
    """An artifact ``apply_prune`` would delete, and what it belongs to."""

    owner: str  # "run" or "release"
    owner_id: int
    dataset_name: str | None  # for runs
    status: str
    started_at: str
    artifact_id: int
    storage_key: str
    size_bytes: int


@dataclass
class PrunePlan:
    artifacts: list[PrunableArtifact] = field(default_factory=list)
    # Why each kept run and release is kept.
    kept_runs: dict[int, list[str]] = field(default_factory=dict)
    kept_releases: dict[int, list[str]] = field(default_factory=dict)
    # Runs marked running and releases marked building: live, or killed before they
    # could record a status where muckrake can't check (another machine, an older
    # run, a release). Kept either way.
    unfinished: list[str] = field(default_factory=list)

    @property
    def size_bytes(self) -> int:
        return sum(artifact.size_bytes for artifact in self.artifacts)


def plan_prune(keep_runs: int, keep_releases: int, uri: str = SQL_URI) -> PrunePlan:
    """Decide which artifacts to delete. Reads the database; changes nothing."""
    if keep_runs < 0 or keep_releases < 0:
        raise ValueError("keep_runs and keep_releases can't be negative")
    engine = init_database(uri)
    runs = get_dataset_runs_table()
    run_artifacts = get_dataset_run_artifacts_table()
    releases = get_releases_table()
    release_artifacts = get_release_artifacts_table()
    live = run_artifacts.c.deleted_at.is_(None)
    with engine.begin() as conn:

        def rows(query: Any) -> list[dict[str, Any]]:
            return [dict(row) for row in conn.execute(query).mappings()]

        release_rows = rows(select(releases).order_by(desc(releases.c.id)))
        input_rows = rows(select(get_release_inputs_table()))
        # Newest first, in the order runs.py picks a dataset's latest successful run.
        run_rows = rows(select(runs).order_by(desc(runs.c.started_at), desc(runs.c.id)))
        # Each dataset's usable runs with a pack, in the order the next crawl picks the
        # one it reads first_seen dates from (get_latest_successful_artifact).
        pack_rows = rows(
            select(runs.c.id, runs.c.dataset_name)
            .join(run_artifacts, run_artifacts.c.dataset_run_id == runs.c.id)
            .where(runs.c.status.in_(USABLE_RUN_STATUSES))
            .where(run_artifacts.c.artifact_type == "statements_pack")
            .where(live)
            .order_by(desc(runs.c.started_at), desc(run_artifacts.c.id))
        )
        run_artifact_rows = rows(select(run_artifacts).where(live).order_by(run_artifacts.c.id))
        release_artifact_rows = rows(
            select(release_artifacts)
            .where(release_artifacts.c.deleted_at.is_(None))
            .order_by(release_artifacts.c.id)
        )

    plan = PrunePlan()

    def keep(kept: dict[int, list[str]], key: int, reason: str) -> None:
        kept.setdefault(key, []).append(reason)

    usable = 0
    for release in release_rows:
        if release["status"] == "published":
            keep(plan.kept_releases, release["id"], "published")
        if release["status"] == "building":
            keep(plan.kept_releases, release["id"], "marked building")
            plan.unfinished.append(
                f"release {release['id']}, building since {release['created_at']}"
            )
        if release["status"] in USABLE_RELEASE_STATUSES:
            usable += 1
            if usable <= keep_releases:
                keep(plan.kept_releases, release["id"], f"one of the {keep_releases} latest")

    for item in input_rows:
        if item["release_id"] in plan.kept_releases:
            keep(plan.kept_runs, item["dataset_run_id"], f"input of release {item['release_id']}")

    by_dataset: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for run in run_rows:
        by_dataset[run["dataset_name"]].append(run)
    dates_source: dict[str, int] = {}
    for pack in pack_rows:
        dates_source.setdefault(pack["dataset_name"], pack["id"])

    for dataset_name, dataset_runs in by_dataset.items():
        for run in dataset_runs[:keep_runs]:
            keep(plan.kept_runs, run["id"], f"one of the {keep_runs} latest")
        successful = [run for run in dataset_runs if run["status"] in USABLE_RUN_STATUSES]
        if successful:
            keep(plan.kept_runs, successful[0]["id"], "latest successful")
        if dataset_name in dates_source:
            keep(plan.kept_runs, dates_source[dataset_name], "first_seen dates")
        crawls = [run["id"] for run in dataset_runs if run["run_type"] == "crawl"]
        if crawls:
            # get_latest_crawl_run orders by ID alone.
            keep(plan.kept_runs, max(crawls), "latest crawl, for --retry-failed")
        for run in dataset_runs:
            if run["status"] == "running":
                keep(plan.kept_runs, run["id"], "marked running")
                plan.unfinished.append(
                    f"run {run['id']} of {dataset_name}, running since {run['started_at']}"
                )

    runs_by_id = {run["id"]: run for run in run_rows}
    for artifact in run_artifact_rows:
        run_id = artifact["dataset_run_id"]
        if run_id in plan.kept_runs:
            continue
        # An artifact whose run row is gone (deleted by hand) goes too: nothing can
        # reach it.
        run = runs_by_id.get(run_id, {})
        plan.artifacts.append(
            PrunableArtifact(
                owner="run",
                owner_id=run_id,
                dataset_name=run.get("dataset_name"),
                status=run.get("status", "missing"),
                started_at=run.get("started_at", ""),
                artifact_id=artifact["id"],
                storage_key=artifact["storage_key"],
                size_bytes=artifact["size_bytes"],
            )
        )

    releases_by_id = {release["id"]: release for release in release_rows}
    for artifact in release_artifact_rows:
        release_id = artifact["release_id"]
        if release_id in plan.kept_releases:
            continue
        release = releases_by_id.get(release_id, {})
        plan.artifacts.append(
            PrunableArtifact(
                owner="release",
                owner_id=release_id,
                dataset_name=None,
                status=release.get("status", "missing"),
                started_at=release.get("created_at", ""),
                artifact_id=artifact["id"],
                storage_key=artifact["storage_key"],
                size_bytes=artifact["size_bytes"],
            )
        )
    return plan


def apply_prune(
    plan: PrunePlan,
    store: LocalArtifactStore | None = None,
    uri: str = SQL_URI,
) -> int:
    """Delete the plan's artifacts and mark their rows deleted. Returns the bytes freed.

    Each file is deleted before its row is marked, so an interrupted prune leaves at
    most rows whose file is already gone, which the next prune marks.
    """
    store = store or get_artifact_store()
    engine = init_database(uri)
    tables = {"run": get_dataset_run_artifacts_table(), "release": get_release_artifacts_table()}
    freed = 0
    for artifact in plan.artifacts:
        if store.delete(artifact.storage_key):
            freed += artifact.size_bytes
        else:
            log.warning("Artifact %s was already gone", artifact.storage_key)
        table = tables[artifact.owner]
        with engine.begin() as conn:
            conn.execute(
                update(table)
                .where(table.c.id == artifact.artifact_id)
                .values(deleted_at=utc_now_iso())
            )
    return freed
