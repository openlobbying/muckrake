from __future__ import annotations

import json
import os
import socket
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import desc, select, update

from muckrake.db import (
    get_dataset_run_artifacts_table,
    get_dataset_runs_table,
    init_database,
)

# A partial run completed but skipped some failed units; its output is usable and
# its failures are recorded in the run stats.
USABLE_RUN_STATUSES = ("succeeded", "partial")


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def detect_code_version() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
    except Exception:
        return None
    return result.stdout.strip() or None


def config_version(config_path: Path) -> str:
    return f"sha256:{_sha256_bytes(config_path.read_bytes())}"


def make_storage_prefix(dataset_name: str, run_id: int) -> str:
    return f"dataset-runs/{dataset_name}/{run_id}"


@dataclass
class DatasetRun:
    id: int
    dataset_name: str
    run_type: str
    status: str
    triggered_by: str | None
    code_version: str | None
    config_version: str | None
    run_key: str | None
    error_message: str | None
    stats_json: str | None
    started_at: str
    finished_at: str | None
    host: str | None = None
    pid: int | None = None


@dataclass
class DatasetRunArtifact:
    id: int
    dataset_run_id: int
    artifact_type: str
    storage_backend: str
    storage_key: str
    content_type: str | None
    sha256: str
    size_bytes: int
    metadata_json: str | None
    created_at: str
    deleted_at: str | None = None


def create_dataset_run(
    dataset_name: str,
    run_type: str = "crawl",
    triggered_by: str | None = "muckrake/crawl",
    code_version: str | None = None,
    config_version_value: str | None = None,
    run_key: str | None = None,
) -> DatasetRun:
    engine = init_database()
    table = get_dataset_runs_table()
    now = utc_now_iso()
    with engine.begin() as conn:
        result = conn.execute(
            table.insert().values(
                dataset_name=dataset_name,
                run_type=run_type,
                status="running",
                triggered_by=triggered_by,
                code_version=code_version,
                config_version=config_version_value,
                run_key=run_key,
                error_message=None,
                stats_json=None,
                started_at=now,
                finished_at=None,
                host=socket.gethostname(),
                pid=os.getpid(),
            )
        )
        assert result.inserted_primary_key is not None
        run_id = result.inserted_primary_key[0]
        row = conn.execute(select(table).where(table.c.id == run_id)).mappings().one()
    return DatasetRun(**row)


def finish_dataset_run(
    run_id: int,
    status: str,
    *,
    error_message: str | None = None,
    stats: dict[str, Any] | None = None,
) -> None:
    engine = init_database()
    table = get_dataset_runs_table()
    with engine.begin() as conn:
        conn.execute(
            update(table)
            .where(table.c.id == run_id)
            .values(
                status=status,
                error_message=error_message,
                stats_json=json.dumps(stats, sort_keys=True) if stats else None,
                finished_at=utc_now_iso(),
            )
        )


def process_is_alive(pid: int) -> bool:
    """Whether a process with this ID runs on this machine. A reused ID reads as alive,
    which errs on the side of leaving a run alone."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # someone else's process
    return True


def get_dead_runs() -> list[DatasetRun]:
    """Runs still marked running that this machine started, whose process is gone:
    killed (by the OOM killer, ``kill -9``, a container's stop timeout) before they
    could record a status. Runs started elsewhere, or before muckrake recorded the
    process, can't be checked and aren't returned."""
    engine = init_database()
    table = get_dataset_runs_table()
    with engine.begin() as conn:
        rows = conn.execute(
            select(table)
            .where(table.c.status == "running")
            .where(table.c.host == socket.gethostname())
            .where(table.c.pid.is_not(None))
            .order_by(table.c.id)
        ).mappings()
        runs = [DatasetRun(**row) for row in rows]
    return [run for run in runs if run.pid is not None and not process_is_alive(run.pid)]


def record_dataset_run_artifact(
    run_id: int,
    *,
    artifact_type: str,
    storage_backend: str,
    storage_key: str,
    content_type: str | None,
    sha256: str,
    size_bytes: int,
    metadata: dict[str, Any] | None = None,
) -> DatasetRunArtifact:
    engine = init_database()
    table = get_dataset_run_artifacts_table()
    now = utc_now_iso()
    with engine.begin() as conn:
        result = conn.execute(
            table.insert().values(
                dataset_run_id=run_id,
                artifact_type=artifact_type,
                storage_backend=storage_backend,
                storage_key=storage_key,
                content_type=content_type,
                sha256=sha256,
                size_bytes=size_bytes,
                metadata_json=json.dumps(metadata, sort_keys=True) if metadata else None,
                created_at=now,
            )
        )
        assert result.inserted_primary_key is not None
        artifact_id = result.inserted_primary_key[0]
        row = conn.execute(select(table).where(table.c.id == artifact_id)).mappings().one()
    return DatasetRunArtifact(**row)


def get_dataset_run(run_id: int) -> DatasetRun | None:
    engine = init_database()
    table = get_dataset_runs_table()
    with engine.begin() as conn:
        row = conn.execute(select(table).where(table.c.id == run_id)).mappings().first()
    if row is None:
        return None
    return DatasetRun(**row)


def get_dataset_run_artifact(
    run_id: int,
    artifact_type: str = "statements_pack",
) -> DatasetRunArtifact | None:
    engine = init_database()
    table = get_dataset_run_artifacts_table()
    with engine.begin() as conn:
        row = (
            conn.execute(
                select(table)
                .where(table.c.dataset_run_id == run_id)
                .where(table.c.artifact_type == artifact_type)
                .where(table.c.deleted_at.is_(None))
                .order_by(desc(table.c.id))
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return DatasetRunArtifact(**row)


def get_latest_successful_artifact(
    dataset_name: str,
    artifact_type: str = "statements_pack",
) -> DatasetRunArtifact | None:
    engine = init_database()
    runs = get_dataset_runs_table()
    artifacts = get_dataset_run_artifacts_table()
    with engine.begin() as conn:
        row = (
            conn.execute(
                select(artifacts)
                .join(runs, artifacts.c.dataset_run_id == runs.c.id)
                .where(runs.c.dataset_name == dataset_name)
                .where(runs.c.status.in_(USABLE_RUN_STATUSES))
                .where(artifacts.c.artifact_type == artifact_type)
                .where(artifacts.c.deleted_at.is_(None))
                .order_by(desc(runs.c.started_at), desc(artifacts.c.id))
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return DatasetRunArtifact(**row)


def get_latest_successful_run(dataset_name: str) -> DatasetRun | None:
    engine = init_database()
    table = get_dataset_runs_table()
    with engine.begin() as conn:
        row = (
            conn.execute(
                select(table)
                .where(table.c.dataset_name == dataset_name)
                .where(table.c.status.in_(USABLE_RUN_STATUSES))
                .order_by(desc(table.c.started_at), desc(table.c.id))
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return DatasetRun(**row)


def get_latest_crawl_run(dataset_name: str) -> DatasetRun | None:
    """The most recent crawl run of a dataset, whatever its status."""
    engine = init_database()
    table = get_dataset_runs_table()
    with engine.begin() as conn:
        row = (
            conn.execute(
                select(table)
                .where(table.c.dataset_name == dataset_name)
                .where(table.c.run_type == "crawl")
                .order_by(desc(table.c.id))
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return DatasetRun(**row)


def _sha256_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()
