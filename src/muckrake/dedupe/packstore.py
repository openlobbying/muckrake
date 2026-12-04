"""A read-only store over the datasets' statement packs, for xref.

xref used to copy every pack into a fresh LevelDB, parsing each statement in
Python and writing it one at a time, with no memory limit. Here DuckDB reads the
packs in place, as zavod does: a view adapts them to nomenklatura's statement
contract (``nomenklatura.duck.STATEMENT_COLUMNS``), and nomenklatura's
``DuckDBBatchStore`` serves entities from it, materialising each view once,
sorted by canonical ID. DuckDB spills to disk past its memory limit
(``NOMENKLATURA_DUCKDB_MEMORY``, or ``xref --memory``), so the store fits in a
set amount of memory however large the corpus.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
from followthemoney import model
from followthemoney.statement.serialize import PackStatementWriter
from followthemoney.statement.util import BASE_ID
from nomenklatura import duck
from nomenklatura.store.duckdb_batch import DuckDBBatchStore

from muckrake.checks import PACK_COLUMNS
from muckrake.dataset import get_dataset_path
from muckrake.db import get_linker
from muckrake.extract.ner.materialize import (
    iter_transformed_statements,
    load_approved_candidates,
    plan_replacements,
)
from muckrake.store import CombinedDataset

log = logging.getLogger(__name__)

RELATION = "pack_statements"

# A pack's statements as nomenklatura's contract has them: the property
# (``Company:name``) split into schema and name, rows of properties the model
# doesn't know dropped (as reading a pack drops them), empty fields as NULL,
# timestamps from their first 19 characters (``rigour.time.iso_datetime``), and
# one row per statement ID: a pack can repeat a statement, and the last copy wins
# as it does when a store loads one (a GROUP BY and a join, which spill to disk).
# Packs of different datasets can't share a statement ID: it hashes the dataset.
# ``Statement`` itself drops a language a property's type doesn't take, and an
# original value equal to the value.
STATEMENTS_SQL = """
    SELECT s.id, s.entity_id, p.schema, p.prop, s.value, s.dataset,
           NULLIF(s.lang, '') AS lang,
           NULLIF(s.original_value, '') AS original_value,
           NULLIF(s.origin, '') AS origin,
           coalesce(s.external = 't', false) AS external,
           CAST(NULLIF(left(s.first_seen, 19), '') AS TIMESTAMP) AS first_seen,
           CAST(coalesce(NULLIF(left(s.last_seen, 19), ''), NULLIF(left(s.first_seen, 19), ''))
                AS TIMESTAMP) AS last_seen
    FROM pack_rows AS s
    JOIN (SELECT id, max(rowid) AS seq FROM pack_rows GROUP BY id) AS last
        ON last.id = s.id AND last.seq = s.rowid
    JOIN pack_props AS p ON p.qname = s.prop
    WHERE s.entity_id IS NOT NULL
"""

# The packs' rows, in file order (the packs in the order given): DuckDB keeps a
# scan's order when inserting with insertion order preserved, even on several
# threads, so a row's ``rowid`` in ``pack_rows`` is its place in the packs. A
# window function would number them too, but holds every row in memory.
ROWS_SQL = """
    INSERT INTO pack_rows
    SELECT * FROM read_csv({paths}, header = true, auto_detect = false, delim = ',',
                           quote = '"', escape = '"', columns = {columns})
"""


@dataclass
class PackStore:
    """The store, the DuckDB connection behind it, and the directory both live in."""

    store: DuckDBBatchStore[Any, Any]
    conn: duckdb.DuckDBPyConnection
    work_dir: Path
    # Every entity ID in the packs, or None if a dataset has no pack (then the
    # IDs are incomplete, and xref mustn't prune against them).
    entity_ids: set[str] | None

    def close(self) -> None:
        self.store.close()
        self.conn.close()
        shutil.rmtree(self.work_dir, ignore_errors=True)


def _pack_props() -> list[tuple[str, str, str]]:
    rows = []
    for schema in model.schemata.values():
        rows.append((f"{schema.name}:{BASE_ID}", schema.name, BASE_ID))
        for name in schema.properties:
            rows.append((f"{schema.name}:{name}", schema.name, name))
    return rows


def _dataset_packs(dataset_names: list[str], work_dir: Path) -> tuple[list[Path], bool]:
    """Each dataset's pack, with its approved NER splits applied where it has any
    (a copy written to ``work_dir``); and whether every dataset has a pack."""
    candidates = load_approved_candidates()
    paths: list[Path] = []
    complete = True
    for name in dataset_names:
        path = get_dataset_path(name) / "statements.pack.csv"
        if not path.exists():
            log.warning("No statements for %s: %s doesn't exist.", name, path)
            complete = False
            continue
        replacements = plan_replacements(name, path, candidates)
        if replacements:
            split = work_dir / f"{name}.pack.csv"
            with split.open("w") as fh:
                writer = PackStatementWriter(fh)
                for stmt in iter_transformed_statements(path, name, replacements):
                    writer.write(stmt)
                writer.close()
            path = split
        paths.append(path)
    return paths, complete


def open_pack_store(dataset_names: list[str], work_dir: Path) -> PackStore:
    """A store over ``dataset_names``' latest packs, built in ``work_dir`` (emptied
    first, and deleted on ``close``)."""
    shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True)
    paths, complete = _dataset_packs(dataset_names, work_dir)
    conn = duck.connect(work_dir / "store.duckdb", temp_directory=work_dir / "store.tmp")
    try:
        conn.execute("CREATE TABLE pack_props (qname VARCHAR, schema VARCHAR, prop VARCHAR)")
        conn.executemany("INSERT INTO pack_props VALUES (?, ?, ?)", _pack_props())
        columns = "{" + ", ".join(f"'{name}': 'VARCHAR'" for name in PACK_COLUMNS) + "}"
        quoted = "[" + ", ".join("'" + str(path).replace("'", "''") + "'" for path in paths) + "]"
        if paths:
            pack_columns = ", ".join(f"{name} VARCHAR" for name in PACK_COLUMNS)
            conn.execute(f"CREATE TABLE pack_rows ({pack_columns})")
            conn.execute("SET preserve_insertion_order = true")
            conn.execute(ROWS_SQL.format(paths=quoted, columns=columns))
            conn.execute("SET preserve_insertion_order = false")
            conn.execute(f"CREATE TABLE {RELATION} AS {STATEMENTS_SQL}")
            conn.execute("DROP TABLE pack_rows")
        else:
            # Nothing to read: an empty relation with the contract's columns.
            empty = ", ".join(
                f"NULL::{kind} AS {name}" for name, kind in duck.STATEMENT_COLUMNS.items()
            )
            conn.execute(f"CREATE TABLE {RELATION} AS SELECT {empty} WHERE false")
        entity_ids = None
        if complete and paths:
            entity_ids = {
                row[0]
                for row in conn.execute(f"SELECT DISTINCT entity_id FROM {RELATION}").fetchall()
            }
        dataset = CombinedDataset("all", dataset_names)
        store: DuckDBBatchStore[Any, Any] = DuckDBBatchStore(dataset, get_linker(), conn, RELATION)
    except BaseException:
        conn.close()
        shutil.rmtree(work_dir, ignore_errors=True)
        raise
    return PackStore(store, conn, work_dir, entity_ids)
