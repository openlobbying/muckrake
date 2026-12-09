from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, cast

from idschemes import is_canonical, weight
from nomenklatura.db import Session, get_engine, get_metadata, make_session, make_statement_table
from nomenklatura.resolver import Identifier, Linker, Resolver
from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    inspect,
    text,
)
from sqlalchemy.engine import Connection, Engine

from muckrake.settings import PUBLISHED_SQL_URI, SQL_URI

log = logging.getLogger(__name__)

# Monkey patch Nomenklatura's Identifier to rank IDs with idschemes, so that
# org-ids (GB-COH-..., MD-IDNO-...) win merges over NK- and Q- IDs. idschemes
# ranks, highest first: org-ids (5), hashed personal numbers (4), Wikidata QIDs
# (3), NK- IDs (2) and everything else (1). Weights 1 to 3 are nomenklatura's own.
_original_identifier_init = Identifier.__init__


def _patched_identifier_init(self, id: str) -> None:
    _original_identifier_init(self, id)
    self.weight = weight(id)
    self.canonical = is_canonical(id)


Identifier.__init__ = _patched_identifier_init  # type: ignore[method-assign]


def _resolved_metadata(metadata: MetaData | None = None) -> MetaData:
    if metadata is None:
        return cast(MetaData, get_metadata())
    return metadata


def get_ner_candidates_table(metadata: MetaData | None = None) -> Table:
    metadata = _resolved_metadata(metadata)
    return Table(
        "ner_candidates",
        metadata,
        Column("id", Integer(), primary_key=True, autoincrement=True),
        Column("dataset", String(), nullable=False),
        Column("entity_id", String(), nullable=False),
        Column("schema", String(), nullable=False),
        Column("property_name", String(), nullable=False),
        Column("source_text", Text(), nullable=False),
        Column("fingerprint", String(), nullable=False),
        Column("extractor", String(), nullable=False),
        Column("extractor_version", String(), nullable=False),
        Column("status", String(), nullable=False),
        Column("reviewer", String(), nullable=True),
        Column("reviewed_at", String(), nullable=True),
        # When the candidate was drawn into a review sample (ner-review --sample), and
        # its automatic status then, which says which pool it was drawn from.
        Column("sampled_at", String(), nullable=True),
        Column("sampled_status", String(), nullable=True),
        # When a reviewer last saved an edited extraction in the review UI, and the
        # extraction as it was before the first edit.
        Column("edited_at", String(), nullable=True),
        Column("original_extraction_json", Text(), nullable=True),
        Column("extraction_json", Text(), nullable=False),
        Column("created_at", String(), nullable=False),
        Column("updated_at", String(), nullable=False),
        extend_existing=True,
    )


def get_dataset_runs_table(metadata: MetaData | None = None) -> Table:
    metadata = _resolved_metadata(metadata)
    return Table(
        "dataset_runs",
        metadata,
        Column("id", Integer(), primary_key=True, autoincrement=True),
        Column("dataset_name", String(), nullable=False),
        Column("run_type", String(), nullable=False),
        Column("status", String(), nullable=False),
        Column("triggered_by", String(), nullable=True),
        Column("code_version", String(), nullable=True),
        Column("config_version", String(), nullable=True),
        Column("run_key", String(), nullable=True),
        Column("error_message", Text(), nullable=True),
        Column("stats_json", Text(), nullable=True),
        Column("started_at", String(), nullable=False),
        Column("finished_at", String(), nullable=True),
        # The machine and process running it, to tell a live run from a killed one.
        Column("host", String(), nullable=True),
        Column("pid", Integer(), nullable=True),
        # Run IDs name artifact keys, so SQLite must never hand out a deleted one again.
        sqlite_autoincrement=True,
        extend_existing=True,
    )


def get_dataset_run_artifacts_table(metadata: MetaData | None = None) -> Table:
    metadata = _resolved_metadata(metadata)
    return Table(
        "dataset_run_artifacts",
        metadata,
        Column("id", Integer(), primary_key=True, autoincrement=True),
        Column("dataset_run_id", Integer(), nullable=False),
        Column("artifact_type", String(), nullable=False),
        Column("storage_backend", String(), nullable=False),
        Column("storage_key", String(), nullable=False),
        Column("content_type", String(), nullable=True),
        Column("sha256", String(), nullable=False),
        Column("size_bytes", BigInteger(), nullable=False),
        Column("metadata_json", Text(), nullable=True),
        Column("created_at", String(), nullable=False),
        # Set when artifact-prune deleted the file; the row stays as history.
        Column("deleted_at", String(), nullable=True),
        extend_existing=True,
    )


def get_releases_table(metadata: MetaData | None = None) -> Table:
    metadata = _resolved_metadata(metadata)
    return Table(
        "releases",
        metadata,
        Column("id", Integer(), primary_key=True, autoincrement=True),
        Column("status", String(), nullable=False),
        Column("triggered_by", String(), nullable=True),
        Column("code_version", String(), nullable=True),
        Column("notes", Text(), nullable=True),
        Column("error_message", Text(), nullable=True),
        Column("created_at", String(), nullable=False),
        # When release-build finished; finished_at moves on with each later status.
        Column("built_at", String(), nullable=True),
        Column("finished_at", String(), nullable=True),
        Column("published_at", String(), nullable=True),
        # Phase timings of release-build and release-publish (see timing.py).
        Column("stats_json", Text(), nullable=True),
        # Release IDs name artifact keys, so SQLite must never hand out a deleted one again.
        sqlite_autoincrement=True,
        extend_existing=True,
    )


def get_resolver_lock_table(metadata: MetaData | None = None) -> Table:
    metadata = _resolved_metadata(metadata)
    return Table(
        "resolver_lock",
        metadata,
        Column("pair_key", String(), primary_key=True),
        Column("left_id", String(), nullable=False),
        Column("right_id", String(), nullable=False),
        Column("user_id", String(), nullable=False),
        Column("user_name", String(), nullable=True),
        Column("locked_at", String(), nullable=False),
        Column("expires_at", String(), nullable=False),
        Column("updated_at", String(), nullable=False),
        extend_existing=True,
    )


def get_resolver_cluster_skip_table(metadata: MetaData | None = None) -> Table:
    metadata = _resolved_metadata(metadata)
    return Table(
        "resolver_cluster_skip",
        metadata,
        Column("pair_key", String(), primary_key=True),
        Column("left_id", String(), nullable=False),
        Column("right_id", String(), nullable=False),
        Column("user_id", String(), primary_key=True),
        Column("created_at", String(), nullable=False),
        Column("expires_at", String(), nullable=False),
        extend_existing=True,
    )


def get_release_inputs_table(metadata: MetaData | None = None) -> Table:
    metadata = _resolved_metadata(metadata)
    return Table(
        "release_inputs",
        metadata,
        Column("id", Integer(), primary_key=True, autoincrement=True),
        Column("release_id", Integer(), nullable=False),
        Column("dataset_run_id", Integer(), nullable=False),
        Column("dataset_name", String(), nullable=False),
        extend_existing=True,
    )


def get_release_artifacts_table(metadata: MetaData | None = None) -> Table:
    metadata = _resolved_metadata(metadata)
    return Table(
        "release_artifacts",
        metadata,
        Column("id", Integer(), primary_key=True, autoincrement=True),
        Column("release_id", Integer(), nullable=False),
        Column("artifact_type", String(), nullable=False),
        Column("storage_backend", String(), nullable=False),
        Column("storage_key", String(), nullable=False),
        Column("content_type", String(), nullable=True),
        Column("sha256", String(), nullable=False),
        Column("size_bytes", BigInteger(), nullable=False),
        Column("metadata_json", Text(), nullable=True),
        Column("created_at", String(), nullable=False),
        # Set when artifact-prune deleted the file; the row stays as history.
        Column("deleted_at", String(), nullable=True),
        extend_existing=True,
    )


def get_observations_table(metadata: MetaData | None = None) -> Table:
    """When each source record (``key``) of a dataset was seen with each content.

    A row is one stretch of time over which a record kept the same ``checksum`` (``""``
    for observations of the key alone), so content that changes A -> B -> A has two A
    rows. The row with ``key = ""`` marks the dataset's baseline, its first observation.
    See ``muckrake.observations``.
    """
    metadata = _resolved_metadata(metadata)
    return Table(
        "observations",
        metadata,
        Column("dataset", String(), primary_key=True),
        Column("key", String(), primary_key=True),
        Column("checksum", String(), primary_key=True),
        Column("first_seen", DateTime(), primary_key=True),
        Column("last_seen", DateTime(), nullable=False),
        extend_existing=True,
    )


def ensure_observations_schema(conn: Connection) -> None:
    """Create the observations table if it's missing, e.g. in a database made before it."""
    get_observations_table(MetaData()).create(bind=conn, checkfirst=True)


@contextmanager
def open_resolver(uri: str = SQL_URI) -> Generator[Resolver]:
    """Open the resolver backed by the working database, loaded into memory.

    The resolver runs on its own nomenklatura ``Session``: its writes commit when
    the block exits normally and roll back if it raises.
    """
    with make_session(uri) as session:
        resolver: Resolver = Resolver(session, create=True)
        resolver.load_into_memory()
        yield resolver


def get_linker(uri: str = SQL_URI) -> Linker[Any]:
    """Get the resolver's positive merges as a read-only ``Linker``."""
    with make_session(uri) as session:
        resolver: Resolver = Resolver(session, create=True)
        return resolver.get_linker()


def _add_missing_indexes(engine: Engine, table: Table) -> None:
    """Create any index nomenklatura declares for ``table`` that the database lacks.

    nomenklatura only creates a missing table, so a table made by an older version
    never gets the indexes added since (the resolver's ``created_at``, ``deleted_at``
    and ``judgement, score`` in 4.13, the statement table's ``value`` index later).
    Reading them from nomenklatura's own definitions keeps up with future versions.
    """
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            # nomenklatura's engines cap statements at NOMENKLATURA_DB_STMT_TIMEOUT
            # (10 s by default); indexing a full statement table takes longer.
            conn.execute(text("SET LOCAL statement_timeout = 0"))
        for index in table.indexes:
            index.create(bind=conn, checkfirst=True)


def _create_resolver_table(engine: Engine) -> Table:
    """Create the resolver table if it's missing, add any index it lacks; return it."""
    with Session(engine) as session:
        resolver: Resolver = Resolver(session, create=True)
    _add_missing_indexes(engine, resolver._table)
    return resolver._table


def ensure_resolver_schema(uri: str = SQL_URI) -> None:
    """Create the resolver table and its indexes if they're missing."""
    _create_resolver_table(get_engine(uri))


def get_database_dialect(uri: str = SQL_URI) -> str:
    return get_engine(uri).dialect.name


def is_postgres_uri(uri: str = SQL_URI) -> bool:
    return get_database_dialect(uri) in ("postgresql", "postgres")


def is_sqlite_uri(uri: str = SQL_URI) -> bool:
    return get_database_dialect(uri) == "sqlite"


def init_database(uri: str = SQL_URI) -> Engine:
    engine = get_engine(uri)
    metadata = MetaData()
    statement_table = make_statement_table(metadata)
    resolver_table = _create_resolver_table(engine)
    ner_candidates = get_ner_candidates_table(metadata)
    dataset_runs = get_dataset_runs_table(metadata)
    dataset_run_artifacts = get_dataset_run_artifacts_table(metadata)
    releases = get_releases_table(metadata)
    resolver_lock = get_resolver_lock_table(metadata)
    resolver_cluster_skip = get_resolver_cluster_skip_table(metadata)
    release_inputs = get_release_inputs_table(metadata)
    release_artifacts = get_release_artifacts_table(metadata)

    inspector = inspect(engine)
    for table in [
        statement_table,
        ner_candidates,
        dataset_runs,
        dataset_run_artifacts,
        releases,
        resolver_lock,
        resolver_cluster_skip,
        release_inputs,
        release_artifacts,
    ]:
        if inspector.has_table(table.name):
            continue
        table.create(bind=engine, checkfirst=True)
    _add_missing_indexes(engine, statement_table)
    with engine.begin() as conn:
        ensure_observations_schema(conn)
    _ensure_artifact_sizes(engine, [dataset_run_artifacts, release_artifacts])
    _ensure_ner_candidates_review_columns(engine)
    _ensure_release_columns(engine)
    _ensure_dataset_run_columns(engine)
    # Before the constraints: a rebuilt table gets its indexes from them.
    _ensure_sqlite_autoincrement(engine, [dataset_runs, releases])
    _ensure_ner_candidates_constraints(engine)
    _ensure_dataset_run_constraints(engine)
    _ensure_release_constraints(engine)
    _ensure_resolver_lock_constraints(engine)
    _ensure_resolver_cluster_skip_constraints(engine)
    _ensure_artifact_deleted_at(engine, [dataset_run_artifacts, release_artifacts])
    _sync_postgres_sequences(
        engine,
        [
            resolver_table,
            ner_candidates,
            dataset_runs,
            dataset_run_artifacts,
            releases,
            release_inputs,
            release_artifacts,
        ],
    )
    return engine


def ensure_resolver_lock_schema(uri: str = SQL_URI) -> Engine:
    engine = get_engine(uri)
    metadata = MetaData()
    _create_resolver_table(engine)
    resolver_lock = get_resolver_lock_table(metadata)
    resolver_cluster_skip = get_resolver_cluster_skip_table(metadata)
    metadata.create_all(
        bind=engine,
        tables=[resolver_lock, resolver_cluster_skip],
        checkfirst=True,
    )
    _ensure_resolver_lock_constraints(engine)
    _ensure_resolver_cluster_skip_constraints(engine)
    return engine


def init_published_database(uri: str = PUBLISHED_SQL_URI) -> Engine:
    engine = get_engine(uri)
    metadata = MetaData()
    statement_table = make_statement_table(metadata)
    resolver_table = _create_resolver_table(engine)
    if not inspect(engine).has_table(statement_table.name):
        statement_table.create(bind=engine, checkfirst=True)
    with engine.begin() as conn:
        create_identifier_index(conn)
    _sync_postgres_sequences(engine, [resolver_table])
    return engine


def create_identifier_index(conn: Connection, table: str = "statement") -> None:
    """Index identifier values, for finding an entity by its registration, tax or
    other number (``prop_type = 'identifier' AND value = ...``).

    nomenklatura's statement table only indexes ``value`` for entity references
    (``ix_<table>_value_entity``), so without this an identifier lookup scans every
    statement. Partial, so it only covers identifiers; named to match.
    """
    conn.execute(
        text(
            f"CREATE INDEX IF NOT EXISTS ix_{table}_value_identifier "
            f"ON {table} (value) WHERE prop_type = 'identifier'"
        )
    )


def refresh_postgres_search(uri: str = SQL_URI) -> None:
    if not is_postgres_uri(uri):
        return

    engine = get_engine(uri)
    with engine.begin() as conn:
        # nomenklatura's engines cap every statement at NOMENKLATURA_DB_STMT_TIMEOUT
        # (10 s by default). Rebuilding the search view scans every statement, which
        # takes longer than that on a full corpus, so lift the cap for this
        # transaction only.
        conn.execute(text("SET LOCAL statement_timeout = 0"))
        conn.execute(text("DROP MATERIALIZED VIEW IF EXISTS entity_search"))
        create_search_view(conn)


def create_search_view(
    conn: Connection, view: str = "entity_search", table: str = "statement"
) -> None:
    """Create the entity search materialized view (and its indexes) over ``table``."""
    conn.execute(text("CREATE EXTENSION IF NOT EXISTS unaccent"))
    conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    conn.execute(
        text(
            f"""
            CREATE MATERIALIZED VIEW {view} AS
            SELECT
              s.canonical_id AS id,
              MIN(CASE WHEN s.prop = 'name' THEN s.value END) AS display_name,
              MIN(s.schema) AS schema,
              string_agg(DISTINCT s.value, ' ')
                FILTER (WHERE s.prop IN
                    ('name', 'alias', 'previousName', 'weakAlias', 'abbreviation'))
                AS names_text,
              to_tsvector(
                'simple',
                unaccent(
                  COALESCE(
                    string_agg(DISTINCT s.value, ' ')
                      FILTER (WHERE s.prop IN
                    ('name', 'alias', 'previousName', 'weakAlias', 'abbreviation')),
                    ''
                  )
                )
              ) AS tsv
            FROM {table} AS s
            WHERE s.schema IN ('Company', 'LegalEntity', 'Organization', 'Person', 'PublicBody')
              AND s.canonical_id IS NOT NULL
            GROUP BY s.canonical_id
            """
        )
    )
    conn.execute(text(f"CREATE UNIQUE INDEX {view}_id_idx ON {view} (id)"))
    conn.execute(text(f"CREATE INDEX {view}_tsv_idx ON {view} USING GIN (tsv)"))
    conn.execute(
        text(
            f"CREATE INDEX {view}_display_name_trgm_idx "
            f"ON {view} USING GIN (display_name gin_trgm_ops)"
        )
    )
    conn.execute(
        text(
            f"CREATE INDEX {view}_names_text_trgm_idx ON {view} USING GIN (names_text gin_trgm_ops)"
        )
    )


def _ensure_ner_candidates_review_columns(engine: Engine) -> None:
    """Add the sample and edit columns to ``ner_candidates`` tables made before them."""
    columns = {c["name"] for c in inspect(engine).get_columns("ner_candidates")}
    added = {
        "sampled_at": "VARCHAR",
        "sampled_status": "VARCHAR",
        "edited_at": "VARCHAR",
        "original_extraction_json": "TEXT",
    }
    for name, sql_type in added.items():
        if name not in columns:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE ner_candidates ADD COLUMN {name} {sql_type}"))


def _ensure_release_columns(engine: Engine) -> None:
    """Add the build time and stats columns to ``releases`` tables made before them."""
    columns = {c["name"] for c in inspect(engine).get_columns("releases")}
    for name, sql_type in {"built_at": "VARCHAR", "stats_json": "TEXT"}.items():
        if name not in columns:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE releases ADD COLUMN {name} {sql_type}"))


def _ensure_sqlite_autoincrement(engine: Engine, tables: list[Table]) -> None:
    """Rebuild SQLite tables made without ``AUTOINCREMENT``.

    Without it, SQLite gives a new row ``max(id) + 1``, so deleting the latest run
    or release reuses its ID, and with it the artifact keys of the deleted row.
    SQLite can't add ``AUTOINCREMENT`` to a table, so the table is copied into a
    new one; the copy sets ``sqlite_sequence`` to the highest ID kept. The old
    table's indexes go with it, and the ``_ensure_*_constraints`` calls that follow
    recreate them. Postgres sequences never reuse IDs.
    """
    if engine.dialect.name != "sqlite":
        return
    with engine.begin() as conn:
        for table in tables:
            sql = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :name"),
                {"name": table.name},
            ).scalar_one()
            if "AUTOINCREMENT" in sql.upper():
                continue
            old = f"{table.name}_without_autoincrement"
            columns = ", ".join(f'"{column.name}"' for column in table.columns)
            conn.execute(text(f'ALTER TABLE "{table.name}" RENAME TO "{old}"'))
            table.create(bind=conn)
            conn.execute(
                text(f'INSERT INTO "{table.name}" ({columns}) SELECT {columns} FROM "{old}"')
            )
            conn.execute(text(f'DROP TABLE "{old}"'))


def _ensure_dataset_run_columns(engine: Engine) -> None:
    """Add the host and pid columns to ``dataset_runs`` tables made before them."""
    columns = {c["name"] for c in inspect(engine).get_columns("dataset_runs")}
    for name, sql_type in {"host": "VARCHAR", "pid": "INTEGER"}.items():
        if name not in columns:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE dataset_runs ADD COLUMN {name} {sql_type}"))


def _ensure_ner_candidates_constraints(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ner_candidates_unique_key
                ON ner_candidates(
                    dataset, entity_id, property_name, fingerprint, extractor, extractor_version
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS ner_candidates_lookup
                ON ner_candidates(dataset, status, updated_at)
                """
            )
        )


def _ensure_dataset_run_constraints(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS dataset_runs_lookup
                ON dataset_runs(dataset_name, status, started_at)
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS dataset_run_artifacts_unique_key
                ON dataset_run_artifacts(dataset_run_id, artifact_type, storage_key)
                """
            )
        )


def _ensure_artifact_sizes(engine: Engine, tables: list[Table]) -> None:
    """Widen ``size_bytes`` to BIGINT in tables made when it was INTEGER.

    A 32-bit integer stops at 2 GiB, and release packs grow past it. SQLite's
    integers are already 64-bit, so only Postgres needs the change.
    """
    if engine.dialect.name != "postgresql":
        return
    inspector = inspect(engine)
    for table in tables:
        columns = {c["name"]: c for c in inspector.get_columns(table.name)}
        column = columns.get("size_bytes")
        if column is not None and not isinstance(column["type"], BigInteger):
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table.name} ALTER COLUMN size_bytes TYPE BIGINT"))


def _ensure_artifact_deleted_at(engine: Engine, tables: list[Table]) -> None:
    """Add ``deleted_at`` to artifact tables made before artifact-prune."""
    inspector = inspect(engine)
    for table in tables:
        if "deleted_at" not in {c["name"] for c in inspector.get_columns(table.name)}:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN deleted_at VARCHAR"))


def _ensure_release_constraints(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS releases_status_created_at
                ON releases(status, created_at)
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS release_inputs_unique_run
                ON release_inputs(release_id, dataset_run_id)
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS release_artifacts_unique_key
                ON release_artifacts(release_id, artifact_type, storage_key)
                """
            )
        )


def _ensure_resolver_lock_constraints(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS resolver_lock_user_expires_at
                ON resolver_lock(user_id, expires_at)
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS resolver_lock_expires_at
                ON resolver_lock(expires_at)
                """
            )
        )


def _ensure_resolver_cluster_skip_constraints(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS resolver_cluster_skip_user_expires_at
                ON resolver_cluster_skip(user_id, expires_at)
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS resolver_cluster_skip_expires_at
                ON resolver_cluster_skip(expires_at)
                """
            )
        )


def _sync_postgres_sequences(engine: Engine, tables: list[Table]) -> None:
    if engine.dialect.name not in ("postgresql", "postgres"):
        return

    with engine.begin() as conn:
        for table in tables:
            if "id" not in table.c:
                continue
            table_name = table.name
            conn.execute(
                text(
                    """
                    SELECT setval(
                        pg_get_serial_sequence(:table_name, 'id'),
                        COALESCE((SELECT MAX(id) FROM """
                    + table_name
                    + """), 1),
                        (SELECT COUNT(*) > 0 FROM """
                    + table_name
                    + """)
                    )
                    """
                ),
                {"table_name": table_name},
            )
