from __future__ import annotations

from pathlib import Path

from sqlalchemy import inspect, text

from muckrake.db import ensure_resolver_schema, get_engine, init_database

INDEXES = {"ix_resolver_created_at", "ix_resolver_deleted_at", "resolver_judgement_score"}


def _resolver_indexes(uri: str) -> set[str]:
    return {index["name"] for index in inspect(get_engine(uri)).get_indexes("resolver")}


def test_old_resolver_table_gets_the_indexes(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'r.db'}"
    # A resolver table created before nomenklatura 4.13 had none of these indexes.
    ensure_resolver_schema(uri)
    with get_engine(uri).begin() as conn:
        for name in INDEXES:
            conn.execute(text(f"DROP INDEX {name}"))
    ensure_resolver_schema(uri)
    assert INDEXES <= _resolver_indexes(uri)
    # Idempotent, and init_database adds them too.
    ensure_resolver_schema(uri)
    other = f"sqlite:///{tmp_path / 'other.db'}"
    init_database(other)
    assert INDEXES <= _resolver_indexes(other)
