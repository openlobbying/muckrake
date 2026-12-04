import logging
import shutil
import tempfile
from pathlib import Path

from followthemoney.statement.serialize import PackStatementWriter
from sqlalchemy import delete, text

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


def load_dataset_statements(dataset_name: str, writer, run_id: int | None = None):
    """Replace a dataset's statements with its pack, inside the writer's transaction."""
    pack_path = resolve_dataset_pack_path(dataset_name, run_id=run_id)
    if not pack_path.exists():
        log.warning(f"No statements found for {dataset_name}; keeping what is loaded")
        return

    log.info(f"Loading {dataset_name} into database...")
    writer.replace(writer.store.table.c.dataset == dataset_name)
    for stmt in iter_dataset_statements(dataset_name, pack_path):
        # The SQLWriter will automatically apply canonical_id resolution
        writer.add_statement(stmt)


def _load_postgres(store: MergedSQLStore, dataset_names: list[str], run_id: int | None) -> None:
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
            conn.execute(delete(store.table).where(store.table.c.dataset.in_(loaded)))
            copy_packs(conn, packs, store.linker)
            insert_statements(conn, store.table)
            conn.commit()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def run_load(dataset_name: str | None = None, run_id: int | None = None):
    configs = find_datasets(dataset_name)
    if not configs:
        log.error(f"No datasets found matching '{dataset_name}'")
        return

    if run_id is not None and len(configs) != 1:
        raise ValueError("--run-id requires exactly one dataset")

    dataset_names = [load_config(c).name for c in configs]
    store = get_sql_store(dataset_names)

    # One transaction for every dataset: each is cleared and reloaded, and a
    # failure anywhere rolls back to what was loaded before.
    if store.engine.dialect.name == "postgresql":
        _load_postgres(store, dataset_names, run_id)
    else:
        with store.writer() as writer:
            for ds_name in dataset_names:
                load_dataset_statements(ds_name, writer, run_id=run_id)

    if store.engine.dialect.name == "postgresql":
        # Analyse so xref and dedupe plan their queries on the new rows. Not VACUUM:
        # with dead rows it scans every index of the whole table, about 45 s on 12M
        # statements even after loading a small dataset, and autovacuum reclaims
        # the rows a reload deleted anyway. ANALYZE samples rows, so it takes seconds.
        log.info("Analysing the statement table...")
        with store.engine.begin() as conn:
            conn.execute(text(f'ANALYZE "{store.table.name}"'))

    refresh_search_index()
