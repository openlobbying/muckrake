from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from followthemoney import model
from nomenklatura.db import get_engine
from sqlalchemy import text

from muckrake.db import is_postgres_uri, refresh_postgres_search
from muckrake.entity_query import get_view
from muckrake.settings import PUBLISHED_SQL_URI, SQL_URI

ACTOR_SCHEMATA = ("Company", "LegalEntity", "Organization", "Person", "PublicBody")
SEARCH_PROPS = (
    "name",
    "alias",
    "previousName",
    "weakAlias",
    "abbreviation",
    "title",
)


@dataclass
class SearchResponse:
    results: list[dict[str, Any]]
    total: int
    offset: int
    limit: int

    @property
    def has_next(self) -> bool:
        return (self.offset + len(self.results)) < self.total


# The match conditions use pg_trgm's operators (`%` similarity, `<%` word
# similarity) rather than comparing similarity() to a number, because only the
# operators can use the entity_search trigram indexes; the function form scans
# every row. Their thresholds are session settings, set per query by
# _set_trgm_thresholds. NULL names never match, as COALESCE(..., '') never did.
POSTGRES_SEARCH_SQL = text(
    """
    WITH q AS (
        SELECT
            :query AS raw,
            websearch_to_tsquery('simple', unaccent(:query)) AS tsq
    )
    SELECT
        es.id,
        COALESCE(es.display_name, es.id) AS name,
        es.schema AS type,
        similarity(COALESCE(es.display_name, ''), q.raw) AS sim_display,
        word_similarity(q.raw, COALESCE(es.names_text, '')) AS sim_word
    FROM entity_search AS es
    CROSS JOIN q
    WHERE
        (
            (q.tsq != ''::tsquery AND es.tsv @@ q.tsq)
            OR es.display_name % q.raw
            OR q.raw <% es.names_text
            OR es.names_text ILIKE ('%' || q.raw || '%')
        )
        AND es.schema = ANY(:schemas)
    ORDER BY
        (lower(COALESCE(es.display_name, '')) = lower(q.raw)) DESC,
        (COALESCE(es.display_name, '') ILIKE (q.raw || '%')) DESC,
        ts_rank_cd(es.tsv, q.tsq) DESC,
        GREATEST(
            similarity(COALESCE(es.display_name, ''), q.raw),
            word_similarity(q.raw, COALESCE(es.names_text, ''))
        ) DESC,
        length(COALESCE(es.display_name, es.id)) ASC,
        -- Many entities share a name. Without a unique last key, each query
        -- orders them differently, and pages repeat some and skip others.
        es.id ASC
    LIMIT :limit OFFSET :offset
    """
)

POSTGRES_SEARCH_COUNT_SQL = text(
    """
    WITH q AS (
        SELECT
            :query AS raw,
            websearch_to_tsquery('simple', unaccent(:query)) AS tsq
    )
    SELECT COUNT(*) AS total
    FROM entity_search AS es
    CROSS JOIN q
    WHERE
        (
            (q.tsq != ''::tsquery AND es.tsv @@ q.tsq)
            OR es.display_name % q.raw
            OR q.raw <% es.names_text
            OR es.names_text ILIKE ('%' || q.raw || '%')
        )
        AND es.schema = ANY(:schemas)
    """
)

ACTOR_SITEMAP_IDS_SQL = text(
    """
    SELECT id
    FROM entity_search
    WHERE schema = ANY(:schemas)
    ORDER BY id
    LIMIT :limit OFFSET :offset
    """
)

ACTOR_SITEMAP_COUNT_SQL = text(
    """
    SELECT COUNT(*) AS total
    FROM entity_search
    WHERE schema = ANY(:schemas)
    """
)

ACTOR_COUNTS_SQL = text(
    """
    SELECT schema, COUNT(*) AS count
    FROM entity_search
    WHERE schema = ANY(:schemas)
    GROUP BY schema
    """
)


SIMILARITY_THRESHOLD = 0.25
WORD_SIMILARITY_THRESHOLD = 0.55


def _set_trgm_thresholds(conn: Any) -> None:
    """Set the pg_trgm thresholds behind `%` and `<%` for this transaction."""
    conn.execute(
        text(
            "SELECT set_config('pg_trgm.similarity_threshold', :similarity, true), "
            "set_config('pg_trgm.word_similarity_threshold', :word_similarity, true)"
        ),
        {
            "similarity": str(SIMILARITY_THRESHOLD),
            "word_similarity": str(WORD_SIMILARITY_THRESHOLD),
        },
    )


def refresh_search_index(uri: str = SQL_URI) -> None:
    refresh_postgres_search(uri)


@lru_cache(maxsize=4)
def postgres_search_ready(uri: str = PUBLISHED_SQL_URI) -> bool:
    if not is_postgres_uri(uri):
        return False

    try:
        engine = get_engine(uri)
        with engine.connect() as conn:
            relation = conn.execute(text("SELECT to_regclass('public.entity_search')")).scalar()
            return relation is not None
    except Exception:
        return False


def _include_schema(schema_names: Sequence[str]) -> list[Any]:
    include_schema = []
    for schema_name in schema_names:
        schema_obj = model.get(schema_name)
        if schema_obj is not None:
            include_schema.append(schema_obj)
    return include_schema


def _view_search(
    query: str, schema_filter: Sequence[str], limit: int, offset: int, *, uri: str
) -> SearchResponse:
    engine = get_engine(uri)
    params: dict[str, Any] = {"limit": limit, "offset": offset}

    prop_sql = ", ".join(f"'{prop}'" for prop in SEARCH_PROPS)
    schema_clause = ""
    if schema_filter:
        schema_params = []
        for index, schema_name in enumerate(schema_filter):
            key = f"schema_{index}"
            params[key] = schema_name
            schema_params.append(f":{key}")
        schema_clause = f" AND schema IN ({', '.join(schema_params)})"

    search_sql = f"""
        SELECT canonical_id AS entity_id,
               MIN(schema) AS schema,
               MAX(CASE WHEN prop = 'name' THEN value END) AS name,
               MAX(CASE WHEN prop = 'title' THEN value END) AS title,
               0 AS exact_score
        FROM statement
        WHERE canonical_id IS NOT NULL
          AND prop IN ({prop_sql})
          {schema_clause}
    """
    count_sql = f"""
        SELECT COUNT(*) AS total
        FROM (
            SELECT canonical_id
            FROM statement
            WHERE canonical_id IS NOT NULL
              AND prop IN ({prop_sql})
              {schema_clause}
    """

    if query:
        params["query"] = query
        search_sql = search_sql.replace(
            "0 AS exact_score",
            "MAX(CASE WHEN lower(value) = lower(:query) THEN 3 ELSE 0 END) AS exact_score",
        )
        search_sql += " AND instr(lower(value), lower(:query)) > 0"
        count_sql += " AND instr(lower(value), lower(:query)) > 0"

    search_sql += (
        " GROUP BY canonical_id ORDER BY exact_score DESC,"
        " COALESCE(name, title, canonical_id) ASC, canonical_id ASC LIMIT :limit OFFSET :offset"
    )
    count_sql += " GROUP BY canonical_id ) AS matches"

    with engine.connect() as conn:
        total = int(conn.execute(text(count_sql), params).scalar() or 0)
        rows = conn.execute(text(search_sql), params)
        results = []
        for row in rows:
            name = row._mapping["name"] or row._mapping["title"] or row._mapping["entity_id"]
            results.append(
                {
                    "id": str(row._mapping["entity_id"]),
                    "name": str(name),
                    "type": str(row._mapping["schema"]),
                }
            )

    return SearchResponse(results=results, total=total, offset=offset, limit=limit)


def search_entities(
    query: str,
    schema_filter: Sequence[str],
    limit: int,
    offset: int,
    *,
    uri: str = PUBLISHED_SQL_URI,
) -> SearchResponse:
    if postgres_search_ready(uri):
        engine = get_engine(uri)
        # A transaction, so the thresholds set for `%` and `<%` apply to these
        # two queries only.
        with engine.begin() as conn:
            _set_trgm_thresholds(conn)
            total = conn.execute(
                POSTGRES_SEARCH_COUNT_SQL,
                {"query": query, "schemas": list(schema_filter)},
            ).scalar()
            rows = conn.execute(
                POSTGRES_SEARCH_SQL,
                {
                    "query": query,
                    "limit": limit,
                    "offset": offset,
                    "schemas": list(schema_filter),
                },
            )
            results = []
            for row in rows:
                item = dict(row._mapping)
                item.pop("sim_display", None)
                item.pop("sim_word", None)
                results.append(item)
        return SearchResponse(
            results=results,
            total=int(total or 0),
            offset=offset,
            limit=limit,
        )

    return _view_search(query, schema_filter, limit, offset, uri=uri)


def list_actor_sitemap_entries(
    schema_filter: Sequence[str],
    limit: int,
    offset: int,
    *,
    uri: str = PUBLISHED_SQL_URI,
) -> SearchResponse:
    if postgres_search_ready(uri):
        engine = get_engine(uri)
        with engine.connect() as conn:
            total = conn.execute(
                ACTOR_SITEMAP_COUNT_SQL,
                {"schemas": list(schema_filter)},
            ).scalar()
            rows = conn.execute(
                ACTOR_SITEMAP_IDS_SQL,
                {
                    "schemas": list(schema_filter),
                    "limit": limit,
                    "offset": offset,
                },
            )
            results = [
                {"id": str(row._mapping["id"]), "path": f"/profile/{row._mapping['id']}"}
                for row in rows
            ]
        return SearchResponse(
            results=results,
            total=int(total or 0),
            offset=offset,
            limit=limit,
        )

    view = get_view(uri)
    results = []
    seen_ids = set()
    total = 0
    for ent in view.entities(include_schemata=_include_schema(schema_filter)):
        if ent.id in seen_ids:
            continue
        seen_ids.add(ent.id)
        total += 1
        if total <= offset:
            continue
        if len(results) >= limit:
            continue
        results.append({"id": ent.id, "path": f"/profile/{ent.id}"})

    return SearchResponse(results=results, total=total, offset=offset, limit=limit)


def get_actor_schema_counts(
    schema_filter: Iterable[str] = ACTOR_SCHEMATA,
    *,
    uri: str = PUBLISHED_SQL_URI,
) -> dict[str, int]:
    schema_names = list(schema_filter)
    counts = {schema: 0 for schema in schema_names}

    if postgres_search_ready(uri):
        engine = get_engine(uri)
        with engine.connect() as conn:
            rows = conn.execute(ACTOR_COUNTS_SQL, {"schemas": schema_names})
            for row in rows:
                schema_name = str(row._mapping["schema"])
                counts[schema_name] = int(row._mapping["count"])
        return counts

    view = get_view(uri)
    for ent in view.entities(include_schemata=_include_schema(schema_names)):
        if ent.schema.name in counts:
            counts[ent.schema.name] += 1
    return counts
