from __future__ import annotations

from pathlib import Path

from sqlalchemy import inspect, text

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
