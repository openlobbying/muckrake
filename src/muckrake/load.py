import logging
import shutil
import tempfile
from pathlib import Path

from followthemoney.statement.serialize import PackStatementWriter
from nomenklatura.db import make_statement_table
from sqlalchemy import MetaData, Table, bindparam, delete, func, select, text
from sqlalchemy.engine import Connection

from muckrake.artifacts import get_artifact_store
from muckrake.dataset import find_datasets, get_dataset_path, load_config
from muckrake.extract.ner.materialize import (
    iter_dataset_statements,
    iter_transformed_statements,
    load_approved_candidates,
    plan_replacements,
)
from muckrake.packcopy import copy_packs, insert_statements
from muckrake.runs import get_dataset_run, get_dataset_run_artifact
from muckrake.search import refresh_search_index
from muckrake.settings import DATA_PATH
from muckrake.store import MergedSQLStore, get_sql_store

log = logging.getLogger(__name__)


def resolve_dataset_pack_path(dataset_name: str, run_id: int | None = None) -> Path:
    if run_id is not None:
        run = get_dataset_run(run_id)
        if run is None:
            raise ValueError(f"Dataset run {run_id} does not exist")
        if run.dataset_name != dataset_name:
            raise ValueError(
                f"Dataset run {run_id} belongs to {run.dataset_name}, not {dataset_name}"
            )
        artifact = get_dataset_run_artifact(run_id, artifact_type="statements_pack")
        if artifact is None:
            raise ValueError(f"Dataset run {run_id} has no statements artifact")
        return get_artifact_store().resolve_path(artifact.storage_key)

    return get_dataset_path(dataset_name) / "statements.pack.csv"


def load_dataset_statements(
    dataset_name: str, writer, run_id: int | None = None, required: bool = True
):
    """Replace a dataset's statements with its pack, inside the writer's transaction.

    A missing pack fails the load, since it usually means the crawl produced
    nothing. With ``required`` false (loading every dataset, some perhaps never
    crawled), it is skipped with a warning and what is loaded stays.
    """
    pack_path = resolve_dataset_pack_path(dataset_name, run_id=run_id)
    if not pack_path.exists():
        if required or run_id is not None:
            raise FileNotFoundError(f"No statements pack for {dataset_name}: {pack_path}")
        log.warning(f"No statements found for {dataset_name}; keeping what is loaded")
        return

    log.info(f"Loading {dataset_name} into database...")
    writer.replace(writer.store.table.c.dataset == dataset_name)
    for stmt in iter_dataset_statements(dataset_name, pack_path):
        # The SQLWriter will automatically apply canonical_id resolution
        writer.add_statement(stmt)


def _load_postgres(
    store: MergedSQLStore, dataset_names: list[str], run_id: int | None, required: bool
) -> None:
    """Replace the datasets' statements with their packs, by COPY (``packcopy``).

    The packs' bytes go to Postgres, which parses and derives the rows, where the
    row-by-row upsert parsed each statement in Python and sent it in batches. A
    dataset with approved NER splits is copied from a pack with them applied.
    """
    candidates = load_approved_candidates()
    DATA_PATH.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="muckrake-load-", dir=DATA_PATH))
    try:
        packs: list[Path] = []
        loaded: list[str] = []
        for name in dataset_names:
            pack = resolve_dataset_pack_path(name, run_id=run_id)
            if not pack.exists():
                if required or run_id is not None:
                    raise FileNotFoundError(f"No statements pack for {name}: {pack}")
                log.warning(f"No statements found for {name}; keeping what is loaded")
                continue
            replacements = plan_replacements(name, pack, candidates)
            if replacements:
                split = work_dir / f"{name}.pack.csv"
                with split.open("w") as fh:
                    writer = PackStatementWriter(fh)
                    for stmt in iter_transformed_statements(pack, name, replacements):
                        writer.write(stmt)
                    writer.close()
                pack = split
            log.info(f"Loading {name} into database...")
            packs.append(pack)
            loaded.append(name)
        if not packs:
            return
        # Leaving the block without the commit below rolls the transaction back.
        with store.engine.connect() as conn:
            # nomenklatura's engines cap statements at NOMENKLATURA_DB_STMT_TIMEOUT.
            conn.execute(text("SET LOCAL statement_timeout = 0"))
            copy_packs(conn, packs, store.linker)
            table = store.table
            total = conn.execute(select(func.count()).select_from(table)).scalar_one()
            replaced = conn.execute(
                select(func.count()).select_from(table).where(table.c.dataset.in_(loaded))
            ).scalar_one()
            new = conn.execute(text("SELECT count(*) FROM pack_load")).scalar_one()
            if 2 * new >= total - replaced + new:
                # Most of the table is being written. Updating the live table's
                # indexes row by row then costs as much as the old upsert (40
                # minutes for a 12M-statement register), so build it aside.
                _rebuild_table(conn, table, loaded)
            else:
                conn.execute(delete(table).where(table.c.dataset.in_(loaded)))
                insert_statements(conn, table)
            conn.commit()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _rebuild_table(conn: Connection, table: Table, loaded: list[str]) -> None:
    """Replace ``table`` with a copy holding the other datasets' rows and the copied
    packs', indexed once at the end, as ``release-publish`` builds the published
    table: an index built in one sort is many times faster than one updated row
    by row. The copy gets the live table's own indexes and constraints, renamed to
    theirs once it is swapped in, so readers see the old rows until the commit.
    The search view depends on the table; ``run_load`` rebuilds it afterwards.
    """
    name, new = table.name, f"{table.name}_new"
    schema = conn.execute(text("SELECT current_schema()")).scalar_one()
    constraints = conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = CAST(:table AS regclass) AND contype IN ('p', 'u')"
        ),
        {"table": name},
    ).all()
    indexes = conn.execute(
        text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :s AND tablename = :t"),
        {"s": schema, "t": name},
    ).all()
    owned = {constraint for constraint, _ in constraints}
    conn.execute(text(f'CREATE TABLE "{new}" (LIKE "{name}" INCLUDING DEFAULTS)'))
    conn.execute(
        text(
            f'INSERT INTO "{new}" SELECT * FROM "{name}" '
            "WHERE dataset IS NULL OR dataset NOT IN :loaded"
        ).bindparams(bindparam("loaded", expanding=True)),
        {"loaded": loaded},
    )
    insert_statements(conn, make_statement_table(MetaData(), name=new))
    for constraint, definition in constraints:
        conn.execute(text(f'ALTER TABLE "{new}" ADD CONSTRAINT "{constraint}_new" {definition}'))
    for index, definition in indexes:
        if index in owned:
            continue
        definition = definition.replace(f"INDEX {index} ON", f"INDEX {index}_new ON", 1)
        definition = definition.replace(f" ON {schema}.{name} ", f" ON {schema}.{new} ", 1)
        conn.execute(text(definition))
    conn.execute(text(f'ANALYZE "{new}"'))
    conn.execute(text("DROP MATERIALIZED VIEW IF EXISTS entity_search"))
    conn.execute(text(f'DROP TABLE "{name}"'))
    conn.execute(text(f'ALTER TABLE "{new}" RENAME TO "{name}"'))
    for index, _ in indexes:
        # A constraint's index is renamed with it.
        conn.execute(text(f'ALTER INDEX "{index}_new" RENAME TO "{index}"'))


def run_load(dataset_name: str | None = None, run_id: int | None = None):
    """Load one dataset's statements into the working database, or every dataset's.

    A named dataset must exist and have a statements pack. Loading every dataset
    skips those without one (configured but never crawled), with a warning.
    """
    configs = find_datasets(dataset_name)
    if not configs:
        raise ValueError(f"No datasets found matching '{dataset_name}'")

    if run_id is not None and len(configs) != 1:
        raise ValueError("--run-id requires exactly one dataset")

    dataset_names = [load_config(c).name for c in configs]
    store = get_sql_store(dataset_names)

    # One transaction for every dataset: each is cleared and reloaded, and a
    # failure anywhere rolls back to what was loaded before.
    required = dataset_name is not None
    if store.engine.dialect.name == "postgresql":
        _load_postgres(store, dataset_names, run_id, required=required)
    else:
        with store.writer() as writer:
            for ds_name in dataset_names:
                load_dataset_statements(ds_name, writer, run_id=run_id, required=required)

    if store.engine.dialect.name == "postgresql":
        # Analyse so xref and dedupe plan their queries on the new rows. Not VACUUM:
        # with dead rows it scans every index of the whole table, about 45 s on 12M
        # statements even after loading a small dataset, and autovacuum reclaims
        # the rows a reload deleted anyway. ANALYZE samples rows, so it takes seconds.
        log.info("Analysing the statement table...")
        with store.engine.begin() as conn:
            conn.execute(text(f'ANALYZE "{store.table.name}"'))

    refresh_search_index()
