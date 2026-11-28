from __future__ import annotations

from pathlib import Path

from sqlalchemy import inspect

from muckrake.db import ensure_resolver_schema, get_engine, init_database


def _resolver_indexes(uri: str) -> set[str]:
    return {index["name"] for index in inspect(get_engine(uri)).get_indexes("resolver")}


def test_resolver_timestamps_are_indexed(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'r.db'}"
    ensure_resolver_schema(uri)
    assert {"ix_resolver_created_at", "ix_resolver_deleted_at"} <= _resolver_indexes(uri)
    # Idempotent, and init_database creates them too.
    ensure_resolver_schema(uri)
    other = f"sqlite:///{tmp_path / 'other.db'}"
    init_database(other)
    assert {"ix_resolver_created_at", "ix_resolver_deleted_at"} <= _resolver_indexes(other)
