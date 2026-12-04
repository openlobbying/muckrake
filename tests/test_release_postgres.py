"""Publishing into Postgres, which swaps in new tables built with COPY.

Runs only when MUCKRAKE_TEST_POSTGRES_URL points at a throwaway database (CI
provides one); the rest of the suite uses SQLite.
"""

from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path

import pytest
from followthemoney.statement import Statement
from followthemoney.statement.serialize import PackStatementWriter, read_pack_statements
from nomenklatura.db import get_engine, make_statement_table
from nomenklatura.judgement import Judgement
from sqlalchemy import MetaData, text
from test_release import _register_successful_run

import muckrake.release as release_module
from muckrake import settings
from muckrake.dataset import Dataset, get_dataset_path
from muckrake.db import open_resolver
from muckrake.packcopy import PACK_LOAD_COLUMNS
from muckrake.release import run_release_build, run_release_publish
from muckrake.search import postgres_search_ready as search_postgres_ready
from muckrake.search import search_entities
from muckrake.store import get_sql_store

POSTGRES_URL = settings._normalize_database_url(os.environ.get("MUCKRAKE_TEST_POSTGRES_URL"))
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="MUCKRAKE_TEST_POSTGRES_URL not set")


@pytest.fixture
def published_postgres(monkeypatch):
    assert POSTGRES_URL is not None
    with get_engine(POSTGRES_URL).begin() as conn:
        conn.execute(text("DROP MATERIALIZED VIEW IF EXISTS entity_search"))
        conn.execute(text("DROP TABLE IF EXISTS statement, statement_new, resolver CASCADE"))
    monkeypatch.setattr(settings, "PUBLISHED_SQL_URI", POSTGRES_URL)
    monkeypatch.setattr(release_module, "PUBLISHED_SQL_URI", POSTGRES_URL)
    return POSTGRES_URL


def _query(sql: str) -> list:
    assert POSTGRES_URL is not None
    with get_engine(POSTGRES_URL).connect() as conn:
        return list(conn.execute(text(sql)))


def _query_mappings(sql: str) -> list:
    assert POSTGRES_URL is not None
    with get_engine(POSTGRES_URL).connect() as conn:
        return list(conn.execute(text(sql)).mappings())


def _entities(name: str):
    store = get_sql_store([name], uri=POSTGRES_URL)
    return {e.id: e for e in store.view(store.dataset).entities()}


def _publish(name: str, pack_path: Path) -> None:
    _register_successful_run(name, pack_path)
    run_release_publish(run_release_build([name]))


def test_publish_swaps_in_statements_and_search_view(make_dataset, published_postgres):
    name, pack_path = make_dataset([{"schema": "Company", "properties": {"name": ["ACME Ltd"]}}])
    _publish(name, pack_path)
    # Publish again, so the swap runs over existing tables and index names.
    _publish(name, pack_path)

    assert [e.get("name") for e in _entities(name).values()] == [["ACME Ltd"]]
    assert _query("SELECT display_name FROM entity_search") == [("ACME Ltd",)]
    leftovers = _query(
        "SELECT indexname FROM pg_indexes WHERE indexname LIKE '%\\_new%' "
        "UNION SELECT relname FROM pg_class WHERE relname LIKE '%\\_new'"
    )
    assert leftovers == []
    assert ("statement_pkey",) in _query("SELECT indexname FROM pg_indexes")
    indexes = _query("SELECT indexname FROM pg_indexes")
    assert ("ix_statement_value_entity",) in indexes
    assert ("ix_statement_value_identifier",) in indexes


def test_repeated_statements_resolve_like_an_upsert(make_dataset, published_postgres):
    # The same entity emitted twice with a different schema gives two statements
    # with the same id. As with the row-by-row upsert, the last one wins.
    name, _ = make_dataset(write_pack=False)
    pack_path = get_dataset_path(name) / "statements.pack.csv"
    pack_path.parent.mkdir(parents=True, exist_ok=True)
    config_path = Path(os.environ["MUCKRAKE_DATASET_PATHS"]) / name / "config.yml"
    with pack_path.open("w") as fh:
        writer = PackStatementWriter(fh)
        dataset = Dataset(config_path, writer)
        for schema in ("LegalEntity", "Organization"):
            entity = dataset.make(schema)
            entity.id = "results-uk"
            entity.add("name", "Results UK")
            dataset.emit(entity)
        writer.close()

    _publish(name, pack_path)

    rows = _query("SELECT schema FROM statement WHERE prop = 'name'")
    assert rows == [("Organization",)]


def test_repeated_statements_keep_the_first_first_seen(
    make_dataset, published_postgres, monkeypatch
):
    # PackStatementWriter drops repeats within a batch, so they reach publish
    # only from different batches. Write the pack's rows directly, and make the
    # build's writer flush after every statement.
    monkeypatch.setattr("followthemoney.statement.serialize.CSV_BATCH", 1)
    name, _ = make_dataset(write_pack=False)
    pack_path = get_dataset_path(name) / "statements.pack.csv"
    pack_path.parent.mkdir(parents=True, exist_ok=True)
    stmt = Statement(
        entity_id="acme", prop="name", schema="Company", value="ACME Ltd", dataset=name
    )
    header = (
        "entity_id,prop,value,dataset,lang,original_value,origin,external,first_seen,last_seen,id"
    )
    row = f"acme,Company:name,ACME Ltd,{name},,,,,{{seen}},{{seen}},{stmt.id}"
    pack_path.write_text(
        "\n".join(
            [header, row.format(seen="2020-01-01T00:00:00"), row.format(seen="2024-06-01T00:00:00")]
        )
        + "\n"
    )

    _publish(name, pack_path)

    rows = _query("SELECT first_seen::text, last_seen::text FROM statement")
    assert rows == [("2020-01-01 00:00:00", "2024-06-01 00:00:00")]


def test_publish_builds_every_index_and_analyses(make_dataset, published_postgres):
    name, pack_path = make_dataset([{"schema": "Company", "properties": {"name": ["ACME Ltd"]}}])
    _publish(name, pack_path)

    declared = {index.name for index in make_statement_table(MetaData()).indexes}
    indexes = {
        row[0] for row in _query("SELECT indexname FROM pg_indexes WHERE tablename = 'statement'")
    }
    assert indexes == declared | {"statement_pkey", "ix_statement_value_identifier"}
    # Analysed before the swap, so the planner has statistics from the start.
    analysed = _query(
        "SELECT relname, reltuples FROM pg_class WHERE relname IN ('statement', 'entity_search')"
    )
    assert [name for name, rows in sorted(analysed) if rows > 0] == ["entity_search", "statement"]


def test_statements_are_stored_by_entity(make_dataset, published_postgres):
    # An entity's statements should sit together in the table, not in the
    # hash order of their IDs, so reading one entity reads a few pages.
    name, pack_path = make_dataset(
        [
            {
                "schema": "Company",
                "id": f"company-{i}",
                "properties": {"name": [f"Company {i}"], "jurisdiction": ["md"]},
            }
            for i in range(20)
        ]
    )
    _publish(name, pack_path)

    stored = [row[0] for row in _query("SELECT canonical_id FROM statement ORDER BY ctid")]
    assert len(set(stored)) == 20
    assert stored == sorted(stored)


def test_failed_publish_keeps_previous_release(make_dataset, published_postgres, monkeypatch):
    name, pack_path = make_dataset(
        [
            {"schema": "Company", "properties": {"name": ["ACME Ltd"]}},
            {"schema": "Person", "properties": {"name": ["Jane Doe"]}},
        ]
    )
    _publish(name, pack_path)
    release_id = run_release_build([name])

    # Fail once statement_new is filled and indexed, before the swap.
    def broken(conn, table="statement"):
        raise RuntimeError("publish interrupted")

    monkeypatch.setattr(release_module, "create_identifier_index", broken)
    with pytest.raises(RuntimeError, match="publish interrupted"):
        run_release_publish(release_id)

    assert len(_entities(name)) == 2
    assert _query("SELECT to_regclass('statement_new')") == [(None,)]


def test_search_matches_through_the_trigram_operators(make_dataset, published_postgres):
    name, pack_path = make_dataset(
        [
            {"schema": "Company", "properties": {"name": ["Acme Widgets Ltd"]}},
            {"schema": "Company", "properties": {"name": ["Zenith Holdings"]}},
        ]
    )
    _publish(name, pack_path)
    search_postgres_ready.cache_clear()

    def names(query: str) -> list[str]:
        response = search_entities(query, ["Company"], 10, 0, uri=POSTGRES_URL)
        return [row["name"] for row in response.results]

    assert names("acme widgets") == ["Acme Widgets Ltd"]  # full text
    assert names("Acme Widgts Ltd") == ["Acme Widgets Ltd"]  # trigram similarity
    assert names("idgets") == ["Acme Widgets Ltd"]  # substring
    assert names("nothing like it") == []


def test_search_pages_do_not_repeat_tied_results(make_dataset, published_postgres):
    # Same name, so every sort key but the ID is the same.
    ids = [f"company-{i:03}" for i in range(200)]
    name, pack_path = make_dataset(
        [{"schema": "Company", "id": id, "properties": {"name": ["ACME Ltd"]}} for id in ids]
    )
    _publish(name, pack_path)
    search_postgres_ready.cache_clear()

    found = []
    for offset in range(0, len(ids), 20):
        response = search_entities("acme", ["Company"], 20, offset, uri=POSTGRES_URL)
        found.extend(row["id"] for row in response.results)
    assert found == ids


def test_publish_times_each_postgres_phase(make_dataset, published_postgres):
    name, pack_path = make_dataset([{"schema": "Company", "properties": {"name": ["ACME Ltd"]}}])
    _register_successful_run(name, pack_path)
    release_id = run_release_build([name])
    run_release_publish(release_id)

    release = release_module.get_release(release_id)
    assert release is not None and release.stats_json is not None
    phases = set(json.loads(release.stats_json)["timings"]["publish"])
    assert phases == {
        "copy_resolver",
        "copy",
        "insert",
        "indexes",
        "identifier_index",
        "search_view",
        "analyze",
        "swap",
        "commit",
        "total",
    }


def test_init_database_widens_artifact_sizes(monkeypatch):
    """Tables made when size_bytes was INTEGER are altered to BIGINT."""
    assert POSTGRES_URL is not None
    with get_engine(POSTGRES_URL).begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS release_artifacts, dataset_run_artifacts"))
        conn.execute(
            text(
                """CREATE TABLE release_artifacts (
                    id SERIAL PRIMARY KEY, release_id INTEGER NOT NULL,
                    artifact_type VARCHAR NOT NULL, storage_backend VARCHAR NOT NULL,
                    storage_key VARCHAR NOT NULL, content_type VARCHAR, sha256 VARCHAR NOT NULL,
                    size_bytes INTEGER NOT NULL, metadata_json TEXT, created_at VARCHAR NOT NULL)"""
            )
        )
    from muckrake.db import init_database

    init_database(POSTGRES_URL)
    types = dict(
        _query(
            """SELECT table_name, data_type FROM information_schema.columns
               WHERE column_name = 'size_bytes'
               AND table_name IN ('release_artifacts', 'dataset_run_artifacts')"""
        )
    )
    assert types == {"release_artifacts": "bigint", "dataset_run_artifacts": "bigint"}


def test_load_analyses_on_postgres(make_dataset, published_postgres, monkeypatch):
    import muckrake.load as load_module
    from muckrake.store import get_sql_store as real_get_sql_store

    # Load into the throwaway Postgres database instead of the SQLite one.
    monkeypatch.setattr(
        load_module,
        "get_sql_store",
        lambda names: real_get_sql_store(names, uri=published_postgres),
    )
    name, _ = make_dataset([{"schema": "Company", "properties": {"name": ["ACME Ltd"]}}])
    load_module.run_load(name)
    load_module.run_load(name)

    # Analysed, not vacuumed: autovacuum reclaims the rows the reload replaced.
    [(live, analysed, vacuumed)] = _query(
        "SELECT n_live_tup, last_analyze IS NOT NULL, last_vacuum IS NOT NULL "
        "FROM pg_stat_user_tables WHERE relname = 'statement'"
    )
    assert (live, analysed, vacuumed) == (2, True, False)


def test_published_rows_match_reading_the_pack_in_python(make_dataset, published_postgres):
    # The publish derives each row in SQL from the pack's text (#91). It must
    # give the rows followthemoney's reader and `Statement.to_db_row` give.
    name, _ = make_dataset(write_pack=False)
    pack_path = get_dataset_path(name) / "statements.pack.csv"
    pack_path.parent.mkdir(parents=True, exist_ok=True)
    seen = "2026-01-02T03:04:05.678901"
    later = "2026-02-03T04:05:06"
    rows = [
        # entity_id, prop, value, dataset, lang, original_value, origin, external,
        # first_seen, last_seen, id
        [
            "a1",
            "Company:name",
            'ACME, "the" Ltd\nsecond line',
            name,
            "eng",
            "",
            "",
            "",
            seen,
            later,
            "s1",
        ],
        # A date keeps no language; an original value equal to the value is none.
        [
            "a1",
            "Company:incorporationDate",
            "2001-02",
            name,
            "ron",
            "2001-02",
            "",
            "",
            seen,
            "",
            "s2",
        ],
        ["a1", "Company:country", "md", name, "", "Moldova", "lookup", "t", seen, later, "s3"],
        ["a1", "Company:id", "a1", name, "", "", "", "", seen, later, "s4"],
        # Merged into a1 here, so its canonical ID is a1's.
        ["a2", "LegalEntity:name", "ACME", name, "", "", "", "", seen, later, "s5"],
        # An unknown property is dropped, as reading the pack drops it.
        ["a2", "Company:notAProperty", "x", name, "", "", "", "", seen, later, "s6"],
        # Repeated: the last row wins, but first_seen comes from the first.
        ["a3", "Person:name", "Ion", name, "", "", "", "", "2025-01-01T00:00:00", later, "s7"],
        [
            "a3",
            "Person:name",
            "Ion",
            name,
            "",
            "",
            "origin2",
            "",
            "2026-01-01T00:00:00",
            later,
            "s7",
        ],
    ]
    with pack_path.open("w", newline="") as fh:
        PackStatementWriter(io.StringIO()).close()  # the header, as the writer makes it
        writer = csv.writer(fh, dialect=csv.unix_dialect, quoting=csv.QUOTE_MINIMAL)
        writer.writerow(PACK_LOAD_COLUMNS)
        writer.writerows(rows)
    with open_resolver() as resolver:
        resolver.decide("a1", "a2", Judgement.POSITIVE, user="test")
        canonical = str(resolver.get_canonical("a1"))

    _publish(name, pack_path)

    expected: dict[str, dict] = {}
    with pack_path.open("rb") as fh:
        for stmt in read_pack_statements(fh):
            stmt.canonical_id = canonical if stmt.entity_id in ("a1", "a2") else stmt.entity_id
            row = stmt.to_db_row()
            if stmt.id in expected:
                row["first_seen"] = expected[stmt.id]["first_seen"]
            expected[stmt.id] = row
    columns = list(next(iter(expected.values())))
    published = {
        row["id"]: dict(row)
        for row in _query_mappings(f"SELECT {', '.join(columns)} FROM statement")
    }
    for row in expected.values():
        for key in ("first_seen", "last_seen"):
            row[key] = row[key].replace(tzinfo=None) if row[key] else None
    assert published == expected
    assert "s6" not in published


def test_a_copy_load_gives_the_rows_the_upsert_gave(make_dataset, published_postgres, monkeypatch):
    # muckrake#94: on Postgres, load COPYs the packs, in place for a small part of
    # the table and into a rebuilt table for most of it. Either way its rows are
    # the row-by-row writer's, and other datasets' rows and the indexes stay.
    import muckrake.load as load_module
    from muckrake.store import get_sql_store as real_get_sql_store

    monkeypatch.setattr(
        load_module,
        "get_sql_store",
        lambda names: real_get_sql_store(names, uri=published_postgres),
    )
    people = [
        {"schema": "Person", "properties": {"name": [f"Person {n}"]}, "id": f"p{n}"}
        for n in range(6)
    ]
    other, _ = make_dataset(people)
    name, _ = make_dataset(
        [{"schema": "Company", "properties": {"name": ["ACME Ltd"], "country": ["md"]}}]
    )
    columns = (
        "id, entity_id, canonical_id, prop, prop_type, schema, value, original_value, "
        "dataset, origin, lang, external, first_seen, last_seen"
    )

    def rows(dataset: str) -> list:
        return _query(f"SELECT {columns} FROM statement WHERE dataset = '{dataset}' ORDER BY id")

    def indexes() -> list:
        return _query(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'statement' "
            "ORDER BY indexname"
        )

    load_module.run_load(other)  # into an empty table: rebuilt
    others, before = rows(other), indexes()
    load_module.run_load(name)  # a small part of the table: in place
    copied = rows(name)
    load_module.run_load(other)  # most of the table: rebuilt
    assert rows(other) == others and rows(name) == copied
    assert indexes() == before

    store = real_get_sql_store([name], uri=published_postgres)
    with store.writer() as writer:
        load_module.load_dataset_statements(name, writer)
    assert copied and copied == rows(name)
