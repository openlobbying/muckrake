"""Put statements packs into Postgres with COPY, and derive their columns in SQL.

``release-publish`` and ``load`` use it on Postgres: the pack's bytes go to
Postgres as they are, and Postgres parses the CSV and derives each row, where
reading a pack in Python and writing row by row took most of their time.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any, cast

import psycopg
from followthemoney import model
from followthemoney.statement.serialize import PackStatementWriter
from followthemoney.statement.util import BASE_ID, NON_LANG_TYPE_NAMES
from nomenklatura.resolver import Linker
from sqlalchemy import Table, text
from sqlalchemy.engine import Connection

# How much of a pack each write to COPY sends.
COPY_CHUNK = 16 * 1024 * 1024

# A pack's columns, in its order, as COPY reads them.
PACK_LOAD_COLUMNS = (
    "entity_id",
    "prop",
    "value",
    "dataset",
    "lang",
    "original_value",
    "origin",
    "external",
    "first_seen",
    "last_seen",
    "id",
)

# The published rows, derived from the pack's text as followthemoney's
# ``read_pack_statements`` and ``Statement.to_db_row`` would: the property
# (``Company:name``) split into schema and name, with its type from the model,
# and rows of unknown properties dropped; ``lang`` only for language types;
# ``original_value`` only when it differs from the value; ``last_seen`` falling
# back to ``first_seen``; timestamps from their first 19 characters, as
# ``rigour.time.iso_datetime`` reads them; and the canonical ID from the
# resolver. COPY reads an empty field as '' (see ``_copy_pack``), never NULL.
DERIVE_SQL = """
    SELECT l.seq, l.id, l.entity_id,
           COALESCE(c.canonical_id, l.entity_id) AS canonical_id,
           p.prop, p.prop_type, p.schema, l.value,
           CASE WHEN l.original_value <> l.value THEN NULLIF(l.original_value, '') END
               AS original_value,
           l.dataset,
           NULLIF(l.origin, '') AS origin,
           CASE WHEN p.has_lang THEN NULLIF(l.lang, '') END AS lang,
           l.external = 't' AS external,
           CAST(NULLIF(left(l.first_seen, 19), '') AS timestamp) AS first_seen,
           CAST(COALESCE(NULLIF(left(l.last_seen, 19), ''), NULLIF(left(l.first_seen, 19), ''))
                AS timestamp) AS last_seen
    FROM pack_load AS l
    JOIN pack_props AS p ON p.qname = l.prop
    LEFT JOIN pack_canonical AS c ON c.entity_id = l.entity_id
"""


def pack_props() -> list[tuple[str, str, str, str, bool]]:
    """Every ``Schema:prop`` a pack may name: schema, property, type, and whether
    its statements keep a language (followthemoney drops it for some types)."""
    rows = []
    for schema in model.schemata.values():
        rows.append((f"{schema.name}:{BASE_ID}", schema.name, BASE_ID, BASE_ID, True))
        for name, prop in schema.properties.items():
            has_lang = prop.type.name not in NON_LANG_TYPE_NAMES
            rows.append((f"{schema.name}:{name}", schema.name, name, prop.type.name, has_lang))
    return rows


def copy_packs(conn: Connection, pack_paths: list[Path], linker: Linker[Any]) -> None:
    """COPY the packs' bytes into ``pack_load``, one after the other, with tables of
    the properties and canonical IDs that ``DERIVE_SQL`` joins. They are dropped
    when the transaction commits.

    Postgres parses the CSV, so no statement passes through Python: before,
    reading a pack and writing each row took most of a publish's CPU time.
    ``seq`` numbers the rows in file order, which deduplication needs.
    """
    columns = ", ".join(PACK_LOAD_COLUMNS)
    conn.execute(
        text(
            "CREATE TEMP TABLE pack_load ("
            + ", ".join(f"{name} text" for name in PACK_LOAD_COLUMNS)
            + ", seq bigint GENERATED ALWAYS AS IDENTITY) ON COMMIT DROP"
        )
    )
    conn.execute(
        text(
            "CREATE TEMP TABLE pack_props (qname text PRIMARY KEY, schema text, prop text, "
            "prop_type text, has_lang boolean) ON COMMIT DROP"
        )
    )
    conn.execute(
        text(
            "CREATE TEMP TABLE pack_canonical (entity_id text PRIMARY KEY, canonical_id text) "
            "ON COMMIT DROP"
        )
    )
    driver = cast(psycopg.Connection[Any], conn.connection.driver_connection)
    with driver.cursor() as cursor:
        with cursor.copy("COPY pack_props FROM STDIN") as copy:
            for row in pack_props():
                copy.write_row(row)
        with cursor.copy("COPY pack_canonical FROM STDIN") as copy:
            for entity_id, canonical_id in linker.mappings():
                copy.write_row((str(entity_id), str(canonical_id)))
        # FORCE_NOT_NULL: an empty field is '', as Python's csv reads it, not NULL.
        options = f"FORMAT csv, FORCE_NOT_NULL ({columns})"
        for pack_path in pack_paths:
            with pack_path.open("rb") as fh:
                if fh.readline() != pack_header():
                    raise ValueError(
                        f"{pack_path} isn't a statements pack with the expected header"
                    )
                with cursor.copy(f"COPY pack_load ({columns}) FROM STDIN ({options})") as copy:
                    while chunk := fh.read(COPY_CHUNK):
                        copy.write(chunk)
    conn.execute(text("ANALYZE pack_load"))
    conn.execute(text("ANALYZE pack_canonical"))


def insert_statements(conn: Connection, table: Table) -> None:
    """Insert the copied packs' statements into ``table``, one row per statement.

    Repeated statements resolve as the row-by-row upsert does: the last copy wins,
    except for ``first_seen``, which comes from the first. Rows go in in
    ``canonical_id`` order, so an entity's statements share a few pages of the
    table, and that sort also brings repeated statements together (a statement's
    ID hashes its entity ID), so deduplicating needs no sort of its own.
    """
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
    conn.execute(
        text(
            f'INSERT INTO "{table.name}" ({column_sql}) '
            f"SELECT DISTINCT ON ({group}) {select_sql} FROM ({DERIVE_SQL}) AS derived "
            f"ORDER BY {group}, seq DESC"
        )
    )


def pack_header() -> bytes:
    buffer = io.StringIO()
    PackStatementWriter(buffer).close()
    return buffer.getvalue().encode("utf-8")
