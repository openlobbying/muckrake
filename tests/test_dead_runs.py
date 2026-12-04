"""Crawls killed before they could record a status (#127)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import uuid

from sqlalchemy import update

from muckrake.artifacts import get_artifact_store
from muckrake.crawl import close_dead_runs
from muckrake.db import get_dataset_runs_table, init_database
from muckrake.runs import create_dataset_run, get_dataset_run, get_dataset_run_artifact


def _dead_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def _set(run_id: int, **values: object) -> None:
    table = get_dataset_runs_table()
    with init_database().begin() as conn:
        conn.execute(update(table).where(table.c.id == run_id).values(**values))


def _started(name: str, files: bool = True) -> int:
    run = create_dataset_run(dataset_name=name)
    if files:
        store = get_artifact_store()
        for file in ("statements.pack.csv", "units.jsonl"):
            store.new_path(f"dataset-runs/{name}/{run.id}/{file}").write_text("partial")
    return run.id


def test_a_run_records_its_host_and_process() -> None:
    run = create_dataset_run(dataset_name=f"live-{uuid.uuid4().hex[:8]}")
    assert run.host == socket.gethostname()
    assert run.pid == os.getpid()


def test_a_killed_crawl_is_marked_failed_with_its_files_recorded() -> None:
    name = f"killed-{uuid.uuid4().hex[:8]}"
    run_id = _started(name)
    pid = _dead_pid()
    _set(run_id, pid=pid)

    assert run_id in close_dead_runs()

    run = get_dataset_run(run_id)
    assert run is not None and run.status == "failed" and run.finished_at is not None
    assert f"Process {pid} on {socket.gethostname()}" in (run.error_message or "")
    for kind in ("statements_pack", "units", "manifest"):
        assert get_dataset_run_artifact(run_id, kind) is not None
    # Already closed: the next check leaves it alone.
    assert run_id not in close_dead_runs()


def test_a_killed_crawl_without_files_is_marked_failed() -> None:
    run_id = _started(f"streamed-{uuid.uuid4().hex[:8]}", files=False)
    _set(run_id, pid=_dead_pid())

    assert run_id in close_dead_runs()
    assert get_dataset_run_artifact(run_id) is None


def test_live_and_unknown_runs_are_left_alone() -> None:
    live = _started(f"live-{uuid.uuid4().hex[:8]}")
    elsewhere = _started(f"elsewhere-{uuid.uuid4().hex[:8]}")
    _set(elsewhere, host="another-machine", pid=_dead_pid())
    unrecorded = _started(f"old-{uuid.uuid4().hex[:8]}")
    _set(unrecorded, host=None, pid=None)

    closed = close_dead_runs()

    for run_id in (live, elsewhere, unrecorded):
        assert run_id not in closed
        run = get_dataset_run(run_id)
        assert run is not None and run.status == "running"
