from __future__ import annotations

from sqlalchemy import MetaData, inspect, select, text

from muckrake.db import (
    get_database_dialect,
    get_dataset_runs_table,
    get_releases_table,
    init_database,
)
from muckrake.extract.ner.storage import (
    Candidate,
    get_connection,
    list_candidates,
    upsert_candidate,
)
from muckrake.search import postgres_search_ready, refresh_search_index


def test_init_database_supports_sqlite(monkeypatch, tmp_path):
    database_path = tmp_path / "muckrake.db"
    monkeypatch.setenv("MUCKRAKE_DATABASE_URL", f"sqlite:///{database_path}")

    engine = init_database(f"sqlite:///{database_path}")

    assert engine.dialect.name == "sqlite"
    assert get_database_dialect(f"sqlite:///{database_path}") == "sqlite"


def test_ner_candidate_storage_works_with_sqlite(monkeypatch, tmp_path):
    database_path = tmp_path / "muckrake.db"
    uri = f"sqlite:///{database_path}"
    monkeypatch.setenv("MUCKRAKE_DATABASE_URL", uri)

    conn = get_connection(uri)
    try:
        created = upsert_candidate(
            conn,
            Candidate(
                dataset="test",
                entity_id="entity-1",
                schema="Person",
                property_name="name",
                source_text="Alice Example",
                fingerprint="alice-example",
                extractor="test-extractor",
                extractor_version="1",
                extraction=[{"schema": "Person", "properties": {"name": ["Alice Example"]}}],
            ),
        )
        rows = list_candidates(conn, dataset_name="test")
    finally:
        conn.close()

    assert created is True
    assert len(rows) == 1
    assert rows[0]["entity_id"] == "entity-1"


def test_search_refresh_is_noop_for_sqlite(monkeypatch, tmp_path):
    database_path = tmp_path / "muckrake.db"
    uri = f"sqlite:///{database_path}"
    monkeypatch.setenv("MUCKRAKE_DATABASE_URL", uri)
    monkeypatch.setenv("MUCKRAKE_PUBLISHED_DATABASE_URL", uri)

    init_database(uri)
    refresh_search_index(uri)

    assert postgres_search_ready(uri) is False


def _insert_run(conn, table) -> int:
    result = conn.execute(
        table.insert().values(
            dataset_name="example", run_type="crawl", status="running", started_at="now"
        )
    )
    return result.inserted_primary_key[0]


def test_sqlite_never_reuses_a_deleted_run_id(tmp_path):
    uri = f"sqlite:///{tmp_path / 'muckrake.db'}"
    engine = init_database(uri)
    table = get_dataset_runs_table(MetaData())
    with engine.begin() as conn:
        first = _insert_run(conn, table)
        conn.execute(table.delete().where(table.c.id == first))
        assert _insert_run(conn, table) == first + 1


def test_init_database_adds_autoincrement_to_old_sqlite_tables(tmp_path):
    uri = f"sqlite:///{tmp_path / 'muckrake.db'}"
    engine = init_database(uri)
    # A releases table as databases made before #128 have it: same columns, an
    # index, no AUTOINCREMENT.
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE releases"))
        conn.execute(
            text(
                "CREATE TABLE releases (id INTEGER PRIMARY KEY, status VARCHAR NOT NULL, "
                "triggered_by VARCHAR, code_version VARCHAR, notes TEXT, error_message TEXT, "
                "created_at VARCHAR NOT NULL, finished_at VARCHAR, published_at VARCHAR)"
            )
        )
        conn.execute(
            text("CREATE INDEX releases_status_created_at ON releases(status, created_at)")
        )
        conn.execute(text("INSERT INTO releases (id, status, created_at) VALUES (1, 'built', 'a')"))
        conn.execute(
            text("INSERT INTO releases (id, status, created_at) VALUES (2, 'failed', 'b')")
        )
        conn.execute(text("DELETE FROM releases WHERE id = 2"))

    init_database(uri)

    table = get_releases_table(MetaData())
    with engine.begin() as conn:
        sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = 'releases'")).scalar()
        assert "AUTOINCREMENT" in sql
        rows = conn.execute(select(table.c.id, table.c.status, table.c.built_at)).all()
        assert rows == [(1, "built", None)]
        indexes = {index["name"] for index in inspect(conn).get_indexes("releases")}
        assert "releases_status_created_at" in indexes
        # From now on, a deleted ID isn't handed out again.
        added = conn.execute(
            table.insert().values(status="building", created_at="c")
        ).inserted_primary_key[0]
        conn.execute(table.delete().where(table.c.id == added))
        again = conn.execute(
            table.insert().values(status="building", created_at="d")
        ).inserted_primary_key[0]
    assert again == added + 1
