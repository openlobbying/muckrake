"""What a crawl run produced, and what changed since the previous one.

At the end of a usable crawl, two things are computed over its pack with DuckDB,
as the release checks are (``checks.py``), so a pack of tens of millions of
statements never passes through Python:

- **Statistics**: entities in all, by schema and by country, and how many entities
  of each schema have each property. They go in the run's stats and manifest,
  so a project can show what a dataset holds and set assertion bounds from history.
- **An entity delta** against the previous usable run's pack: every entity added
  (``ADD``), changed (``MOD``) or gone (``DEL``), one JSON line each, with its ID
  and schema. It is stored as the run's ``delta`` artifact, and its counts go in
  the stats. Like zavod's ``HashDelta``, an entity is compared by a hash of its
  statements' IDs, which cover the property and value but not when they were seen.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nomenklatura import duck
from nomenklatura import settings as nk_settings

from muckrake.checks import PACK_COLUMNS, DatasetStats, dataset_stats, load_pack

OPERATIONS = ("ADD", "MOD", "DEL")
# DuckDB's memory limit for the statistics, in MB, when NOMENKLATURA_DUCKDB_MEMORY
# isn't set. It spills the rest to disk: 12M statements took 20 s at 2 GB.
DEFAULT_MEMORY_MB = 1024


@dataclass
class RunStatistics:
    statistics: dict[str, Any]
    # How many entities each operation has: {"ADD": n, "MOD": n, "DEL": n}.
    delta: dict[str, int]


def statistics_dict(stats: DatasetStats) -> dict[str, Any]:
    """The statistics as JSON: properties are counted per schema."""
    properties: dict[str, dict[str, int]] = {}
    for (schema, prop), count in sorted(stats.props.items()):
        properties.setdefault(schema, {})[prop] = count
    return {
        "entity_count": stats.entity_count,
        "schemata": dict(sorted(stats.schemata.items())),
        "properties": properties,
        "countries": dict(sorted(stats.countries.items())),
    }


def _entity_hashes(conn: Any, table: str, pack_path: Path | None) -> None:
    """``table``: each entity in the pack, its schema and a hash of its statements.

    The hash sums the statements' hashed IDs, so it doesn't depend on their order,
    and DuckDB can spill it to disk (an ordered ``string_agg`` per entity can't).
    The schema is the one on the entity's ``id`` statement.
    """
    if pack_path is None:
        conn.execute(
            f"CREATE TABLE {table} (entity_id VARCHAR, schema VARCHAR, hash HUGEINT, n BIGINT)"
        )
        return
    columns = ", ".join(f"'{name}': 'VARCHAR'" for name in PACK_COLUMNS)
    conn.execute(
        f"""
        CREATE TABLE {table} AS
        SELECT entity_id,
               any_value(split_part(prop, ':', 1))
                   FILTER (WHERE split_part(prop, ':', 2) = 'id') AS schema,
               sum(hash(id)) AS hash,
               count(*) AS n
        FROM read_csv($path, header = true, auto_detect = false, delim = ',',
                      quote = '"', escape = '"', columns = {{{columns}}})
        WHERE entity_id IS NOT NULL
        GROUP BY entity_id
        """,
        {"path": str(pack_path)},
    )


def run_statistics(
    dataset_name: str,
    pack_path: Path,
    previous_pack: Path | None,
    delta_path: Path,
    work_dir: Path,
) -> RunStatistics:
    """Compute a run's statistics, and write its delta against ``previous_pack``
    (None for a dataset's first usable run, whose entities are all added) to
    ``delta_path`` as JSON lines, ordered by entity ID."""
    conn = duck.connect(
        work_dir / "statistics.duckdb",
        # Without a limit DuckDB takes about 80% of RAM, on top of what the crawl
        # holds: cap it here unless NOMENKLATURA_DUCKDB_MEMORY says otherwise.
        memory_mb=nk_settings.DUCKDB_MEMORY or DEFAULT_MEMORY_MB,
        temp_directory=work_dir / "statistics.tmp",
    )
    try:
        load_pack(conn, [pack_path])
        stats = dataset_stats(conn).get(dataset_name, DatasetStats())
        conn.execute("DROP TABLE stmts")

        _entity_hashes(conn, "current", pack_path)
        _entity_hashes(conn, "previous", previous_pack)
        conn.execute(
            """
            CREATE TABLE delta AS
            SELECT CASE WHEN p.entity_id IS NULL THEN 'ADD'
                        WHEN c.entity_id IS NULL THEN 'DEL'
                        ELSE 'MOD' END AS op,
                   coalesce(c.entity_id, p.entity_id) AS entity_id,
                   coalesce(c.schema, p.schema) AS schema
            FROM current AS c
            FULL OUTER JOIN previous AS p ON p.entity_id = c.entity_id
            WHERE p.entity_id IS NULL OR c.entity_id IS NULL
               OR c.hash <> p.hash OR c.n <> p.n
            """
        )
        conn.execute(
            "COPY (SELECT op, entity_id, schema FROM delta ORDER BY entity_id) "
            "TO $path (FORMAT json)",
            {"path": str(delta_path)},
        )
        counts = dict(conn.execute("SELECT op, count(*) FROM delta GROUP BY op").fetchall())
    finally:
        conn.close()
    return RunStatistics(
        statistics=statistics_dict(stats),
        delta={op: counts.get(op, 0) for op in OPERATIONS},
    )
