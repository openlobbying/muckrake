from __future__ import annotations

import io
import json
import logging
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import psycopg
from followthemoney.statement.serialize import PackStatementWriter, read_pack_statements
from nomenklatura.db import Session, get_engine, make_statement_table
from nomenklatura.resolver import Linker, Resolver
from sqlalchemy import MetaData, delete, desc, select, text, update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.schema import CreateIndex, CreateTable

from muckrake.artifacts import get_artifact_store
from muckrake.checks import (
    Assertion,
    AssertionResult,
    DatasetStats,
    ReferenceReport,
    ReleaseChecks,
    check_assertions,
    load_assertions,
    load_unit_floor,
    run_checks,
    unit_success,
)
from muckrake.dataset import find_datasets, load_config
from muckrake.db import (
    create_identifier_index,
    create_search_view,
    get_linker,
    get_release_artifacts_table,
    get_release_inputs_table,
    get_releases_table,
    init_database,
    init_published_database,
    is_postgres_uri,
)
from muckrake.extract.ner.materialize import (
    iter_transformed_statements,
    load_approved_candidates,
    plan_replacements,
)
from muckrake.runs import (
    detect_code_version,
    get_dataset_run_artifact,
    get_latest_successful_run,
    utc_now_iso,
)
from muckrake.search import refresh_search_index
from muckrake.settings import PUBLISHED_SQL_URI, SQL_URI
from muckrake.store import get_sql_store
from muckrake.timing import PhaseTimer

log = logging.getLogger(__name__)


@dataclass
class Release:
    id: int
    status: str
    triggered_by: str | None
    code_version: str | None
    notes: str | None
    error_message: str | None
    created_at: str
    built_at: str | None
    finished_at: str | None
    published_at: str | None
    stats_json: str | None


def create_release(
    *,
    triggered_by: str = "muckrake/release-build",
    notes: str | None = None,
) -> Release:
    engine = init_database()
    table = get_releases_table()
    now = utc_now_iso()
    with engine.begin() as conn:
        result = conn.execute(
            table.insert().values(
                status="building",
                triggered_by=triggered_by,
                code_version=detect_code_version(),
                notes=notes,
                error_message=None,
                created_at=now,
                finished_at=None,
                published_at=None,
            )
        )
        assert result.inserted_primary_key is not None
        release_id = result.inserted_primary_key[0]
        row = conn.execute(select(table).where(table.c.id == release_id)).mappings().one()
    return Release(**row)


def update_release(
    release_id: int,
    *,
    status: str,
    error_message: str | None = None,
    published: bool = False,
    timings: dict[str, Any] | None = None,
) -> None:
    """Set a release's status. ``timings`` maps a step (``build``, ``publish``) to its
    phase timings, kept under ``timings`` in ``stats_json``; a step run again replaces
    its earlier timings."""
    engine = init_database()
    table = get_releases_table()
    now = utc_now_iso()
    values: dict[str, Any] = {
        "status": status,
        "error_message": error_message,
        "finished_at": now,
    }
    if status == "built":
        values["built_at"] = now
    if published:
        values["published_at"] = now
    with engine.begin() as conn:
        if timings:
            current = conn.execute(
                select(table.c.stats_json).where(table.c.id == release_id)
            ).scalar_one()
            stats = json.loads(current or "{}")
            stats.setdefault("timings", {}).update(timings)
            values["stats_json"] = json.dumps(stats, sort_keys=True)
        conn.execute(update(table).where(table.c.id == release_id).values(**values))
        if published:
            conn.execute(
                update(table)
                .where(table.c.id != release_id)
                .where(table.c.status == "published")
                .values(status="superseded")
            )


def get_release(release_id: int) -> Release | None:
    engine = init_database()
    table = get_releases_table()
    with engine.begin() as conn:
        row = conn.execute(select(table).where(table.c.id == release_id)).mappings().first()
    if row is None:
        return None
    return Release(**row)


def list_releases(limit: int = 20) -> list[Release]:
    engine = init_database()
    table = get_releases_table()
    with engine.begin() as conn:
        rows = conn.execute(select(table).order_by(desc(table.c.id)).limit(limit)).mappings().all()
    return [Release(**row) for row in rows]


def add_release_input(release_id: int, dataset_run_id: int, dataset_name: str) -> None:
    engine = init_database()
    table = get_release_inputs_table()
    with engine.begin() as conn:
        conn.execute(
            table.insert().values(
                release_id=release_id,
                dataset_run_id=dataset_run_id,
                dataset_name=dataset_name,
            )
        )


def get_release_inputs(release_id: int) -> list[dict[str, Any]]:
    engine = init_database()
    table = get_release_inputs_table()
    with engine.begin() as conn:
        rows = (
            conn.execute(
                select(table)
                .where(table.c.release_id == release_id)
                .order_by(table.c.dataset_name.asc())
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]


def add_release_artifact(
    release_id: int,
    *,
    artifact_type: str,
    storage_backend: str,
    storage_key: str,
    content_type: str | None,
    sha256: str,
    size_bytes: int,
    metadata: dict[str, Any] | None = None,
) -> None:
    engine = init_database()
    table = get_release_artifacts_table()
    with engine.begin() as conn:
        conn.execute(
            table.insert().values(
                release_id=release_id,
                artifact_type=artifact_type,
                storage_backend=storage_backend,
                storage_key=storage_key,
                content_type=content_type,
                sha256=sha256,
                size_bytes=size_bytes,
                metadata_json=json.dumps(metadata, sort_keys=True) if metadata else None,
                created_at=utc_now_iso(),
            )
        )


def get_release_artifact(
    release_id: int,
    artifact_type: str = "statements_pack",
) -> dict[str, Any] | None:
    engine = init_database()
    table = get_release_artifacts_table()
    with engine.begin() as conn:
        row = (
            conn.execute(
                select(table)
                .where(table.c.release_id == release_id)
                .where(table.c.artifact_type == artifact_type)
                .where(table.c.deleted_at.is_(None))
                .order_by(desc(table.c.id))
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return dict(row)


def run_release_build(
    dataset_names: Iterable[str] | None = None,
    notes: str | None = None,
    allow_failed_assertions: Iterable[str] = (),
    allow_incomplete: Iterable[str] = (),
    exclude: Iterable[str] = (),
) -> int:
    """Build a release from each dataset's latest successful (or partial) run.

    A dataset with no such run fails the build, unless it is in ``exclude``: it
    is then left out of the release. A ``partial`` run whose share of successful
    units is below its config's ``min_unit_success`` fails the build too, unless
    its dataset is in ``allow_incomplete``. The release's statements are checked
    before they are stored (see ``muckrake.checks``): a failed ``min`` assertion
    fails the build, unless its dataset is named in ``allow_failed_assertions``.
    The manifest records every override and exclusion, the assertion results and
    the reference check.
    """
    configs = _resolve_datasets(dataset_names)
    excluded = sorted(set(exclude))
    for option, names in (
        ("--exclude", set(excluded)),
        ("--allow-incomplete", set(allow_incomplete)),
    ):
        if unknown := names - set(configs):
            raise ValueError(
                f"{option} names datasets not in this release: {', '.join(sorted(unknown))}"
            )
    selected = [name for name in configs if name not in excluded]
    if not selected:
        raise ValueError("Every dataset is excluded: nothing to build")
    # Parse every config's assertions and floor before building anything, so a
    # typo in one fails at once rather than after the pack is written.
    assertions = {name: load_assertions(configs[name]) for name in selected}
    floors = {name: load_unit_floor(configs[name]) for name in selected}
    allowed = set(allow_failed_assertions)
    if unknown := allowed - set(selected):
        raise ValueError(
            f"--allow-failed-assertions names datasets not in this release: "
            f"{', '.join(sorted(unknown))}"
        )
    allowed_incomplete = set(allow_incomplete)
    dataset_runs: list[tuple[str, int, Path]] = []
    # Runs that finished `partial`: what each is known to be missing.
    incomplete: dict[str, dict[str, Any]] = {}
    overrides: list[dict[str, Any]] = [
        {"dataset_name": name, "override": "exclude"} for name in excluded
    ]
    problems: list[str] = []
    for dataset_name in selected:
        run = get_latest_successful_run(dataset_name)
        if run is None:
            problems.append(f"no successful run of {dataset_name} (--exclude {dataset_name})")
            continue
        artifact = get_dataset_run_artifact(run.id, artifact_type="statements_pack")
        if artifact is None:
            raise ValueError(f"Dataset run {run.id} has no statements artifact")
        path = get_artifact_store().resolve_path(artifact.storage_key)
        dataset_runs.append((dataset_name, run.id, path))
        if run.status == "partial":
            units = json.loads(run.stats_json or "{}").get("units", {})
            success = unit_success(units)
            incomplete[dataset_name] = {
                "failed_units": units.get("failed", 0),
                "unit_success": round(success, 4),
                "failures_by_error": units.get("failures_by_error", {}),
                "warnings_by_reason": units.get("warnings_by_reason", {}),
            }
            log.warning(
                "Release input %s (run %s) is partial: %d failed units, %d completeness warnings",
                dataset_name,
                run.id,
                units.get("failed", 0),
                units.get("warnings", 0),
            )
            floor = floors[dataset_name]
            if floor is not None and success < floor:
                if dataset_name in allowed_incomplete:
                    overrides.append(
                        {
                            "dataset_name": dataset_name,
                            "override": "allow_incomplete",
                            "unit_success": round(success, 4),
                            "min_unit_success": floor,
                        }
                    )
                else:
                    problems.append(
                        f"run {run.id} of {dataset_name} has {success:.1%} of its units, "
                        f"below its min_unit_success of {floor:.1%} "
                        f"(--allow-incomplete {dataset_name})"
                    )
    if problems:
        raise ValueError(f"Can't build a release: {'; '.join(problems)}")

    release = create_release(notes=notes)
    timer = PhaseTimer(f"release-build {release.id}")
    store = get_artifact_store()
    temp_dir = store.temp_dir(prefix=f"release-{release.id}-")
    temp_pack = temp_dir / "statements.pack.csv"
    storage_prefix = f"releases/{release.id}"

    try:
        candidates = load_approved_candidates()
        plans = []
        for dataset_name, run_id, pack_path in dataset_runs:
            add_release_input(release.id, run_id, dataset_name)
            with timer.phase("ner_plan"):
                plans.append(plan_replacements(dataset_name, pack_path, candidates))
        with timer.phase("write_pack"):
            if any(plans):
                with open(temp_pack, "w") as fh:
                    writer = PackStatementWriter(fh)
                    for (dataset_name, _, pack_path), replacements in zip(
                        dataset_runs, plans, strict=True
                    ):
                        for stmt in iter_transformed_statements(
                            pack_path, dataset_name, replacements
                        ):
                            writer.write(stmt)
                    writer.close()
            else:
                # No statement changes, so the release pack is its inputs end to end.
                _concatenate_packs([path for _, _, path in dataset_runs], temp_pack)

        with timer.phase("checks"):
            checks = run_checks(temp_pack, temp_dir, get_linker())
        results = _check_release(checks, assertions, allowed)

        with timer.phase("store_pack"):
            stored_pack = store.put_file(
                temp_pack, f"{storage_prefix}/statements.pack.csv", move=True
            )
        add_release_artifact(
            release.id,
            artifact_type="statements_pack",
            storage_backend=stored_pack.storage_backend,
            storage_key=stored_pack.storage_key,
            content_type="text/csv",
            sha256=stored_pack.sha256,
            size_bytes=stored_pack.size_bytes,
            metadata={"dataset_names": [name for name, _, _ in dataset_runs]},
        )

        manifest = {
            "release_id": release.id,
            "status": "built",
            "dataset_runs": [
                {
                    "dataset_name": name,
                    "dataset_run_id": run_id,
                    **({"incomplete": incomplete[name]} if name in incomplete else {}),
                    "entity_count": checks.stats.get(name, DatasetStats()).entity_count,
                    "assertions": [result.to_dict() for result in results[name]],
                    "references": checks.references.get(name, ReferenceReport()).to_dict(),
                }
                for name, run_id, _ in dataset_runs
            ],
            # Every check skipped on request, so a release that shipped past one
            # says so. Each lists the `min` assertions it let through.
            "overrides": overrides
            + [
                {
                    "dataset_name": name,
                    "override": "allow_failed_assertions",
                    "failed_assertions": [
                        result.to_dict()
                        for result in results[name]
                        if not result.passed and result.assertion.bound == "min"
                    ],
                }
                for name in sorted(allowed)
            ],
            "artifacts": [
                {
                    "artifact_type": "statements_pack",
                    "storage_key": stored_pack.storage_key,
                    "sha256": stored_pack.sha256,
                    "size_bytes": stored_pack.size_bytes,
                }
            ],
        }
        stored_manifest = store.put_json(manifest, f"{storage_prefix}/manifest.json")
        add_release_artifact(
            release.id,
            artifact_type="manifest",
            storage_backend=stored_manifest.storage_backend,
            storage_key=stored_manifest.storage_key,
            content_type="application/json",
            sha256=stored_manifest.sha256,
            size_bytes=stored_manifest.size_bytes,
        )
        update_release(release.id, status="built", timings={"build": timer.stats()})
    except Exception as exc:
        update_release(
            release.id,
            status="failed",
            error_message=str(exc),
            timings={"build": timer.stats()},
        )
        raise
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    log.info("Release built: release_id=%s", release.id)
    return release.id


def _concatenate_packs(paths: list[Path], target: Path) -> None:
    """Write the packs at ``paths`` one after the other into ``target``, with one header.

    Copying bytes skips parsing and re-serialising every statement. It keeps what
    a rewrite would drop: repeats of a statement (``PackStatementWriter`` keeps
    the last within a batch) and statements of unknown properties, which reading
    the pack skips. Publishing deduplicates and reads the pack the same way, so
    the published data is the same.
    """
    buffer = io.StringIO()
    PackStatementWriter(buffer).close()
    header = buffer.getvalue().encode("utf-8")
    with target.open("wb") as out:
        out.write(header)
        for path in paths:
            with path.open("rb") as fh:
                if fh.readline() != header:
                    raise ValueError(f"{path} isn't a statements pack with the expected header")
                shutil.copyfileobj(fh, out, 16 * 1024 * 1024)
                fh.seek(0, 2)
                if fh.tell() > len(header):
                    fh.seek(-1, 2)
                    if fh.read(1) != b"\n":
                        raise ValueError(f"{path} doesn't end with a newline: is it truncated?")


def run_release_publish(release_id: int) -> None:
    _ensure_published_db_is_separate()
    release = get_release(release_id)
    if release is None:
        raise ValueError(f"Release {release_id} does not exist")
    if release.status not in {"built", "published", "superseded"}:
        raise ValueError(f"Release {release_id} is not ready to publish (status={release.status})")

    artifact = get_release_artifact(release_id, artifact_type="statements_pack")
    if artifact is None:
        raise ValueError(f"Release {release_id} has no statements artifact")

    release_inputs = get_release_inputs(release_id)
    if not release_inputs:
        raise ValueError(f"Release {release_id} has no dataset inputs")

    dataset_names = [str(item["dataset_name"]) for item in release_inputs]
    pack_path = get_artifact_store().resolve_path(str(artifact["storage_key"]))

    timer = PhaseTimer(f"release-publish {release_id}")
    try:
        with timer.phase("copy_resolver"):
            _copy_resolver_state()
        _load_release_into_published_db(dataset_names, pack_path, timer)
        update_release(
            release_id, status="published", published=True, timings={"publish": timer.stats()}
        )
    except Exception as exc:
        update_release(
            release_id,
            status="failed",
            error_message=str(exc),
            timings={"publish": timer.stats()},
        )
        raise

    log.info("Release published: release_id=%s", release_id)


def _load_release_into_published_db(
    dataset_names: list[str], pack_path: Path, timer: PhaseTimer
) -> None:
    engine = init_published_database(PUBLISHED_SQL_URI)
    store = get_sql_store(dataset_names, uri=PUBLISHED_SQL_URI)

    if is_postgres_uri(PUBLISHED_SQL_URI):
        _swap_in_release_postgres(engine, store.linker, pack_path, timer)
        return

    # Clear and rewrite in one transaction, so readers keep seeing the previous
    # release until this one commits, and a failure leaves it in place.
    with timer.phase("write"), store.writer() as writer:
        writer.replace()
        with pack_path.open("rb") as fh:
            for stmt in read_pack_statements(fh):
                writer.add_statement(stmt)

    with timer.phase("search_view"):
        refresh_search_index(PUBLISHED_SQL_URI)


def _swap_in_release_postgres(
    engine: Engine, linker: Linker[Any], pack_path: Path, timer: PhaseTimer
) -> None:
    """Build the release in new tables and swap them in, in one transaction.

    The pack is streamed with COPY into a temporary table and deduplicated into
    ``statement_new``, along with a new search view. Swapping is a few renames at
    the end, so readers see the previous release until the commit and are only
    blocked for the swap itself. Statements repeated in the pack resolve as the
    row-by-row upsert does: the last copy wins, except for ``first_seen``, which
    comes from the first.

    ``statement_new`` is filled before it has a primary key or any index, and
    they are built afterwards, one sort each. Filling an indexed table updates
    every index row by row, which at tens of millions of rows is several times
    slower and writes many times the table's size to the WAL.

    Rows are written in ``canonical_id`` order, so an entity's statements share
    a few pages of the table. In ``id`` order (a hash) they would be spread over
    all of it, and reading one entity from a large release would take a disk
    read per statement. A statement's ID is a hash of its entity ID (among
    other things), and the canonical ID follows from the entity ID, so one sort
    by ``canonical_id, entity_id, id`` also brings repeated statements together:
    deduplicating needs no sort of its own. Should two rows ever share an ID but
    not an entity, the primary key fails to build and the publish rolls back.

    The new tables are analysed before the swap, so the live table always has
    planner statistics. The transaction is committed explicitly, so ``timer``
    can time the commit (flushing and syncing what the build wrote) apart from
    the build itself.
    """
    table = make_statement_table(MetaData(), name="statement_new")
    columns = [column.name for column in table.columns]
    column_sql = ", ".join(f'"{name}"' for name in columns)
    group = "canonical_id, entity_id, id"
    select_sql = ", ".join(
        f"LAST_VALUE(first_seen) OVER (PARTITION BY {group} ORDER BY seq DESC "
        'ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS "first_seen"'
        if name == "first_seen"
        else f'"{name}"'
        for name in columns
    )
    # Leaving the block without the commit below rolls the transaction back.
    with engine.connect() as conn:
        conn.execute(text("SET LOCAL statement_timeout = 0"))
        conn.execute(
            text("CREATE TEMP TABLE statement_load (seq bigint, LIKE statement) ON COMMIT DROP")
        )
        driver = cast(psycopg.Connection[Any], conn.connection.driver_connection)
        # Parsing the pack in Python and COPYing it in run together: this phase's
        # CPU time is the Python side, the rest of its wall time is Postgres.
        with (
            timer.phase("copy"),
            driver.cursor() as cursor,
            cursor.copy(f"COPY statement_load (seq, {column_sql}) FROM STDIN") as copy,
            pack_path.open("rb") as fh,
        ):
            for seq, stmt in enumerate(read_pack_statements(fh)):
                if stmt.entity_id is None:
                    continue
                stmt.canonical_id = linker.get_canonical(stmt.entity_id)
                row = stmt.to_db_row()
                copy.write_row([seq, *(row[name] for name in columns)])

        with timer.phase("insert"):
            conn.execute(CreateTable(table))
            # The primary key is built with the indexes, after the rows are in.
            constraints = conn.execute(
                text(
                    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = 'statement_new'::regclass AND contype IN ('p', 'u')"
                )
            ).all()
            for name, _ in constraints:
                conn.execute(text(f'ALTER TABLE statement_new DROP CONSTRAINT "{name}"'))
            conn.execute(
                text(
                    f"INSERT INTO statement_new ({column_sql}) "
                    f"SELECT DISTINCT ON ({group}) {select_sql} FROM statement_load "
                    f"ORDER BY {group}, seq DESC"
                )
            )
        with timer.phase("indexes"):
            for name, definition in constraints:
                conn.execute(
                    text(f'ALTER TABLE statement_new ADD CONSTRAINT "{name}" {definition}')
                )
            for index in table.indexes:
                conn.execute(CreateIndex(index))
        with timer.phase("identifier_index"):
            create_identifier_index(conn, table="statement_new")
        with timer.phase("search_view"):
            create_search_view(conn, view="entity_search_new", table="statement_new")
        with timer.phase("analyze"):
            conn.execute(text("ANALYZE statement_new"))
            conn.execute(text("ANALYZE entity_search_new"))

        with timer.phase("swap"):
            conn.execute(text("DROP MATERIALIZED VIEW IF EXISTS entity_search"))
            conn.execute(text("DROP TABLE statement"))
            conn.execute(text("ALTER TABLE statement_new RENAME TO statement"))
            conn.execute(text("ALTER MATERIALIZED VIEW entity_search_new RENAME TO entity_search"))
            _rename_indexes(conn, "statement", "statement_new", "statement")
            _rename_indexes(conn, "entity_search", "entity_search_new", "entity_search")
        with timer.phase("commit"):
            conn.commit()


def _rename_indexes(conn: Connection, relation: str, old: str, new: str) -> None:
    names = conn.execute(
        text("SELECT indexname FROM pg_indexes WHERE tablename = :relation"),
        {"relation": relation},
    ).scalars()
    for name in list(names):
        if old in name:
            conn.execute(text(f'ALTER INDEX "{name}" RENAME TO "{name.replace(old, new)}"'))


def _copy_resolver_state() -> None:
    source_engine = get_engine(SQL_URI)
    target_engine = init_published_database(PUBLISHED_SQL_URI)
    # Both databases hold the same resolver table; only its definition is needed.
    with Session(source_engine) as session:
        table = Resolver(session)._table

    with source_engine.connect() as source_conn:
        query = select(table).where(table.c.deleted_at.is_(None))
        rows = source_conn.execute(query).mappings().all()

    with target_engine.begin() as target_conn:
        target_conn.execute(delete(table))
        if rows:
            target_conn.execute(table.insert(), [dict(row) for row in rows])


def _check_release(
    checks: ReleaseChecks,
    assertions: dict[str, list[Assertion]],
    allowed: set[str],
) -> dict[str, list[AssertionResult]]:
    """Log the checks' findings, and fail on a `min` assertion nobody overrode."""
    results: dict[str, list[AssertionResult]] = {}
    fatal: list[AssertionResult] = []
    for name, dataset_assertions in assertions.items():
        stats = checks.stats.get(name, DatasetStats())
        if stats.entity_count == 0:
            log.warning("Release input %s has no entities", name)
        results[name] = check_assertions(name, dataset_assertions, stats)
        for result in results[name]:
            if result.passed:
                continue
            if result.assertion.bound == "max":
                log.warning("Assertion failed: %s", result.describe())
            elif name in allowed:
                log.warning("Assertion failed (allowed): %s", result.describe())
            else:
                log.error("Assertion failed: %s", result.describe())
                fatal.append(result)

    for name, report in checks.references.items():
        for group in report.dangling:
            log.warning(
                "%s: %d references of %s point at no entity in the release, e.g. %s",
                name,
                group.count,
                group.property,
                group.examples[0],
            )
        for group in report.out_of_range:
            log.warning(
                "%s: %d references of %s point at %s, not %s, e.g. %s",
                name,
                group.count,
                group.property,
                group.target_schema,
                group.range,
                group.examples[0],
            )

    if fatal:
        failures = "; ".join(result.describe() for result in fatal)
        raise ValueError(
            f"Release assertions failed: {failures}. Fix the crawl, or pass "
            "--allow-failed-assertions <dataset> to build anyway."
        )
    return results


def _resolve_datasets(dataset_names: Iterable[str] | None) -> dict[str, Path]:
    """The datasets to build, by name, with their config files."""
    if dataset_names:
        configs = []
        for dataset_name in dataset_names:
            configs.extend(find_datasets(dataset_name))
    else:
        configs = find_datasets()
    if not configs:
        raise ValueError("No datasets found for release build")
    return {load_config(config).name: config for config in configs}


def _ensure_published_db_is_separate() -> None:
    if PUBLISHED_SQL_URI == SQL_URI:
        raise ValueError(
            "MUCKRAKE_PUBLISHED_DATABASE_URL must point to a separate published "
            "database before release-publish can run"
        )
