"""Benchmark crawl, release-build and release-publish, and print a Markdown report.

Each step runs as its own ``muckrake`` process. Beside the phase timings the
steps record themselves (``stats_json``), this measures each process's CPU time
and peak memory, and, on Postgres, what the step cost the server: WAL written,
temporary files, checkpoints, and the slowest statements (from
``pg_stat_statements``, when the published database has it).

Use throwaway databases: the published database is replaced. For example, with
the generated ``bench`` dataset (about 34 statements a company):

    MUCKRAKE_DATABASE_URL=postgresql://... MUCKRAKE_PUBLISHED_DATABASE_URL=postgresql://... \\
        uv run python scripts/bench.py --companies 300000 --label baseline

Or with a project's packs, which are registered as crawl runs instead of crawling:

    uv run python scripts/bench.py --pack md_enterprises=data/datasets/md_enterprises/...

``--json`` appends the raw numbers to a file, one JSON object a run, to compare
runs later.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parent.parent


def database_url(name: str) -> str:
    url = os.environ.get(name)
    if not url:
        sys.exit(f"Set {name} to a throwaway database")
    return url.replace("postgres://", "postgresql://", 1).replace(
        "postgresql://", "postgresql+psycopg://", 1
    )


def server_counters(url: str) -> dict[str, float]:
    """Cluster-wide WAL and checkpoint counters, and the database's temp files."""
    if not url.startswith("postgresql"):
        return {}
    with create_engine(url).connect() as conn:
        wal = conn.execute(text("SELECT wal_bytes FROM pg_stat_wal")).scalar_one()
        checkpoints = conn.execute(
            text("SELECT num_timed, num_requested, buffers_written FROM pg_stat_checkpointer")
        ).one()
        temp = conn.execute(
            text(
                "SELECT temp_files, temp_bytes FROM pg_stat_database "
                "WHERE datname = current_database()"
            )
        ).one()
    return {
        "wal_bytes": float(wal),
        "checkpoints_timed": checkpoints[0],
        "checkpoints_requested": checkpoints[1],
        "checkpoint_buffers": checkpoints[2],
        "temp_files": temp[0],
        "temp_bytes": float(temp[1]),
    }


def run_step(name: str, args: list[str], env: dict[str, str], urls: list[str]) -> dict[str, Any]:
    """Run one muckrake command; return its resource use and the server's."""
    before = [server_counters(url) for url in urls]
    started = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, "-m", "muckrake.cli", "-v", *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert proc.stdout is not None
    output = proc.stdout.read()
    _, status, usage = os.wait4(proc.pid, 0)
    wall = time.perf_counter() - started
    if os.waitstatus_to_exitcode(status) != 0:
        sys.exit(f"{name} failed:\n{output[-4000:]}")
    after = [server_counters(url) for url in urls]
    # WAL and checkpoints are cluster-wide: count them once, from the first URL.
    server = {key: after[0][key] - before[0][key] for key in after[0]} if after[0] else {}
    if len(urls) > 1 and after[1]:
        server["temp_bytes"] += after[1]["temp_bytes"] - before[1]["temp_bytes"]
        server["temp_files"] += after[1]["temp_files"] - before[1]["temp_files"]
    return {
        "step": name,
        "seconds": round(wall, 1),
        "cpu_seconds": round(usage.ru_utime + usage.ru_stime, 1),
        # ru_maxrss is in KB on Linux (bytes on macOS).
        "peak_rss_mb": round(usage.ru_maxrss / (1024 if sys.platform != "darwin" else 1024**2)),
        "written_mb": round(usage.ru_oublock * 512 / 1024**2),
        **server,
        "output": output,
    }


def register_pack(name: str, path: Path) -> None:
    """Record an existing pack as a succeeded crawl run of ``name``."""
    from muckrake.artifacts import get_artifact_store
    from muckrake.db import init_database
    from muckrake.runs import create_dataset_run, finish_dataset_run, record_dataset_run_artifact

    init_database()
    run = create_dataset_run(dataset_name=name, triggered_by="scripts/bench.py")
    stored = get_artifact_store().put_file(
        path, f"dataset-runs/{name}/{run.id}/statements.pack.csv"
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


def published_facts(url: str) -> dict[str, Any]:
    with create_engine(url).connect() as conn:
        facts: dict[str, Any] = {
            "statements": conn.execute(text("SELECT count(*) FROM statement")).scalar_one(),
        }
        if url.startswith("postgresql"):
            facts["table_mb"] = round(
                conn.execute(text("SELECT pg_relation_size('statement')")).scalar_one() / 1024**2
            )
            facts["indexes_mb"] = round(
                conn.execute(text("SELECT pg_indexes_size('statement')")).scalar_one() / 1024**2
            )
            names = [
                "shared_buffers",
                "work_mem",
                "maintenance_work_mem",
                "max_wal_size",
                "wal_level",
                "max_parallel_maintenance_workers",
                "synchronous_commit",
            ]
            facts["settings"] = {
                name: conn.execute(text("SELECT current_setting(:name)"), {"name": name}).scalar()
                for name in names
            }
    return facts


def top_statements(url: str, limit: int = 8) -> list[dict[str, Any]]:
    """The slowest statements since the last reset, from pg_stat_statements."""
    with create_engine(url).connect() as conn:
        present = conn.execute(
            text("SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'")
        ).first()
        if present is None:
            return []
        rows = conn.execute(
            text(
                "SELECT left(regexp_replace(query, '\\s+', ' ', 'g'), 90) AS query, "
                "total_exec_time / 1000 AS seconds, temp_blks_written * 8192 AS temp_bytes, "
                "shared_blks_written * 8192 AS written_bytes, wal_bytes "
                "FROM pg_stat_statements WHERE dbid = "
                "(SELECT oid FROM pg_database WHERE datname = current_database()) "
                "ORDER BY total_exec_time DESC LIMIT :limit"
            ),
            {"limit": limit},
        ).mappings()
        return [dict(row) for row in rows]


def reset_statements(url: str) -> None:
    with create_engine(url).begin() as conn:
        present = conn.execute(
            text("SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'")
        ).first()
        if present is not None:
            conn.execute(text("SELECT pg_stat_statements_reset()"))


def stored_timings(work_url: str, release_id: int) -> dict[str, Any]:
    with create_engine(work_url).connect() as conn:
        release = conn.execute(
            text("SELECT stats_json FROM releases WHERE id = :id"), {"id": release_id}
        ).scalar_one()
        crawls = conn.execute(
            text(
                "SELECT dataset_name, stats_json FROM dataset_runs "
                "WHERE triggered_by = 'muckrake/crawl' ORDER BY id DESC"
            )
        ).all()
    timings = json.loads(release or "{}").get("timings", {})
    for dataset_name, stats in crawls:
        key = f"crawl {dataset_name}"
        if key not in timings and stats:
            timings[key] = json.loads(stats).get("timings", {})
    return timings


def mb(value: float) -> str:
    return f"{value / 1024**2:,.0f}"


def report(
    label: str, steps: list[dict[str, Any]], timings: dict[str, Any], facts: dict, top
) -> str:
    lines = [f"### {label}", ""]
    lines.append(
        f"{facts['statements']:,} statements published"
        + (
            f"; table {facts['table_mb']:,} MB, indexes {facts['indexes_mb']:,} MB"
            if "table_mb" in facts
            else ""
        )
    )
    if "settings" in facts:
        lines += ["", "Settings: " + ", ".join(f"`{k}={v}`" for k, v in facts["settings"].items())]
    lines += [
        "",
        "| Step | Wall s | CPU s | Peak RSS MB | WAL MB | Temp MB | Checkpoints (requested) |",
        "|---|---|---|---|---|---|---|",
    ]
    for step in steps:
        lines.append(
            f"| {step['step']} | {step['seconds']:,} | {step['cpu_seconds']:,} "
            f"| {step['peak_rss_mb']:,} | {mb(step.get('wal_bytes', 0))} "
            f"| {mb(step.get('temp_bytes', 0))} "
            f"| {step.get('checkpoints_timed', 0) + step.get('checkpoints_requested', 0):.0f} "
            f"({step.get('checkpoints_requested', 0):.0f}) |"
        )
    lines += ["", "| Step | Phase | Wall s | CPU s |", "|---|---|---|---|"]
    for step, phases in timings.items():
        # Slowest first.
        for phase, values in sorted(phases.items(), key=lambda kv: -kv[1]["seconds"]):
            if phase != "total":
                lines.append(
                    f"| {step} | {phase} | {values['seconds']:,.1f} "
                    f"| {values['cpu_seconds']:,.1f} |"
                )
    if top:
        lines += [
            "",
            "Slowest publish statements (`pg_stat_statements`):",
            "",
            "| Statement | s | Temp MB | Written MB | WAL MB |",
            "|---|---|---|---|---|",
        ]
        for row in top:
            query = row["query"].replace("|", "\\|")
            lines.append(
                f"| `{query}` | {row['seconds']:,.1f} | {mb(row['temp_bytes'])} "
                f"| {mb(row['written_bytes'])} | {mb(float(row['wal_bytes']))} |"
            )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--companies", type=int, help="crawl the bench dataset at this size")
    source.add_argument(
        "--pack", action="append", metavar="NAME=PATH", help="register a pack as a run of NAME"
    )
    parser.add_argument("--label", default="run", help="heading for the report")
    parser.add_argument("--json", type=Path, help="append the raw results to this file")
    args = parser.parse_args()

    work_url = database_url("MUCKRAKE_DATABASE_URL")
    pub_url = database_url("MUCKRAKE_PUBLISHED_DATABASE_URL")
    env = dict(os.environ)
    steps: list[dict[str, Any]] = []

    if args.companies:
        env["BENCH_COMPANIES"] = str(args.companies)
        env["MUCKRAKE_DATASET_PATHS"] = str(ROOT / "examples")
        datasets = ["bench"]
        steps.append(run_step("crawl", ["crawl", "bench"], env, [pub_url, work_url]))
    else:
        datasets = []
        for item in args.pack:
            name, _, path = item.partition("=")
            register_pack(name, Path(path))
            datasets.append(name)
        # release-build looks datasets up by name, so they need a config to be found.
        roots = Path(env.get("MUCKRAKE_DATA_PATH", "data")) / "bench-configs"
        for name in datasets:
            (roots / name).mkdir(parents=True, exist_ok=True)
            (roots / name / "config.yml").write_text(f"name: {name}\ntitle: {name}\n")
        env["MUCKRAKE_DATASET_PATHS"] = str(roots.resolve())

    build = run_step("release-build", ["release-build", *datasets], env, [pub_url, work_url])
    steps.append(build)
    release_id = int(build["output"].rsplit("Built release ", 1)[1].split()[0])
    reset_statements(pub_url)
    steps.append(run_step("release-publish", ["release-publish", str(release_id)], env, [pub_url]))

    timings = stored_timings(work_url, release_id)
    facts = published_facts(pub_url)
    top = top_statements(pub_url)
    print(report(args.label, steps, timings, facts, top))
    if args.json:
        with args.json.open("a") as fh:
            record = {
                "label": args.label,
                "steps": [{k: v for k, v in s.items() if k != "output"} for s in steps],
                "timings": timings,
                "facts": facts,
                "top": [{k: float(v) if k != "query" else v for k, v in r.items()} for r in top],
            }
            fh.write(json.dumps(record) + "\n")


if __name__ == "__main__":
    main()
