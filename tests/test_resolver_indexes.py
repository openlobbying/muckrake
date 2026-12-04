from __future__ import annotations

import os
from pathlib import Path

import pytest
from sqlalchemy import inspect, text

from muckrake import settings
from muckrake.db import ensure_resolver_schema, get_engine, init_database


def _indexes(uri: str, table: str) -> set[str]:
    return {index["name"] for index in inspect(get_engine(uri)).get_indexes(table)}


def test_tables_from_an_older_nomenklatura_get_its_indexes(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'r.db'}"
    init_database(uri)
    resolver, statement = _indexes(uri, "resolver"), _indexes(uri, "statement")
    assert {
        "ix_resolver_created_at",
        "ix_resolver_deleted_at",
        "resolver_judgement_score",
    } <= resolver
    assert "ix_statement_value_entity" in statement
    # Tables created before nomenklatura added these indexes don't have them.
    with get_engine(uri).begin() as conn:
        for name in (
            "ix_resolver_created_at",
            "resolver_judgement_score",
            "ix_statement_value_entity",
        ):
            conn.execute(text(f"DROP INDEX {name}"))
    ensure_resolver_schema(uri)
    assert _indexes(uri, "resolver") == resolver
    init_database(uri)
    assert _indexes(uri, "statement") == statement


POSTGRES_URL = settings._normalize_database_url(os.environ.get("MUCKRAKE_TEST_POSTGRES_URL"))


def _pg_indexes(uri: str, table: str) -> dict[str, str]:
    """Each index's name and definition, its WHERE clause included."""
    with get_engine(uri).connect() as conn:
        rows = conn.execute(
            text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = :table"),
            {"table": table},
        )
        return dict(rows.all())


@pytest.mark.skipif(not POSTGRES_URL, reason="MUCKRAKE_TEST_POSTGRES_URL not set")
def test_postgres_tables_from_an_older_nomenklatura_get_its_indexes() -> None:
    assert POSTGRES_URL is not None
    with get_engine(POSTGRES_URL).begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS statement, resolver CASCADE"))
    init_database(POSTGRES_URL)
    resolver = _pg_indexes(POSTGRES_URL, "resolver")
    statement = _pg_indexes(POSTGRES_URL, "statement")
    assert "WHERE" in statement["ix_statement_value_entity"]  # partial: entity references only
    dropped = ["ix_resolver_created_at", "resolver_judgement_score", "ix_statement_value_entity"]
    with get_engine(POSTGRES_URL).begin() as conn:
        for name in dropped:
            conn.execute(text(f"DROP INDEX {name}"))
    assert not set(dropped) & (
        _pg_indexes(POSTGRES_URL, "resolver").keys() | _pg_indexes(POSTGRES_URL, "statement").keys()
    )

    ensure_resolver_schema(POSTGRES_URL)
    assert _pg_indexes(POSTGRES_URL, "resolver") == resolver
    init_database(POSTGRES_URL)
    assert _pg_indexes(POSTGRES_URL, "statement") == statement
