"""Checks ``release-build`` runs on a release's statements before storing it.

Two kinds, both computed over the release pack with DuckDB:

- **Assertions** from a dataset's ``assertions:`` config block, in the shape of
  zavod's data assertions: ``min`` and ``max`` bounds on entity counts, counts by
  schema and country, and property fill. A failed ``min`` fails the build, a
  failed ``max`` warns. See zavod's docs:
  https://github.com/opensanctions/opensanctions/blob/9d55eace7e21cc3d2b7052fa16e25f339cc5f8ad/zavod/docs/metadata.md#data-assertions
- A **reference check**: entity-typed values that point at no entity in the
  release, or at one whose schema is outside the property's range. These only
  warn.

DuckDB reads the pack itself and spills to disk past its memory limit
(``NOMENKLATURA_DUCKDB_MEMORY``), so a pack of tens of millions of statements is
checked without holding its entities in Python. Python only sees the small
aggregates: counts by dataset and schema, property or country.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from functools import cache, reduce
from pathlib import Path
from typing import Any

from followthemoney import model, registry
from followthemoney.exc import InvalidData
from followthemoney.schema import Schema
from nomenklatura import duck
from nomenklatura.resolver import Linker

from muckrake.dataset import get_dataset_config, load_raw_config

log = logging.getLogger(__name__)

BOUNDS = ("min", "max")
# Metrics that take a single number.
SCALAR_METRICS = ("entity_count", "countries")
# Metrics keyed by schema (or country), then property.
SCHEMA_METRICS = ("schema_entities",)
COUNTRY_METRICS = ("country_entities",)
PROPERTY_METRICS = ("entities_with_prop", "property_fill_rate")
METRICS = SCALAR_METRICS + SCHEMA_METRICS + COUNTRY_METRICS + PROPERTY_METRICS

# How many offending references to name per dataset, property and target schema.
# A crawler can get one wrong thousands of times; a few IDs find the code.
MAX_EXAMPLES = 5

# The pack's columns. Every one is read as text; only a few are used.
PACK_COLUMNS = (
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


@dataclass(frozen=True)
class Assertion:
    """One bound on one metric of a dataset, e.g. ``min schema_entities Person 160``."""

    bound: str
    metric: str
    threshold: float
    schema: str | None = None
    prop: str | None = None
    country: str | None = None

    @property
    def subject(self) -> str:
        if self.country is not None:
            return self.country
        if self.prop is not None:
            return f"{self.schema}.{self.prop}"
        return self.schema or ""

    def describe(self) -> str:
        subject = f"[{self.subject}]" if self.subject else ""
        op = ">=" if self.bound == "min" else "<="
        return f"{self.metric}{subject} {op} {self.threshold}"


def load_assertions(config_path: Path) -> list[Assertion]:
    """Read and validate the ``assertions:`` block of a dataset's config file.

    The block sits at the top level of the file, like ``lookups:``, or inside its
    ``dataset:`` block. Anything muckrake can't interpret (an unknown bound,
    metric, schema, property or country) raises, so a typo never turns a check
    off without anyone noticing.
    """
    raw = load_raw_config(config_path)
    config = raw.get("assertions")
    if config is None:
        config = get_dataset_config(raw).get("assertions")
    if config is None:
        return []
    try:
        return parse_assertions(config)
    except ValueError as exc:
        raise ValueError(f"Invalid assertions in {config_path}: {exc}") from exc


def load_unit_floor(config_path: Path) -> float | None:
    """The ``min_unit_success`` of a dataset's config: the share of a run's units
    that must succeed (or be carried over) for ``release-build`` to take a
    ``partial`` run. Like ``assertions:``, it sits at the top level of the file or
    inside its ``dataset:`` block."""
    raw = load_raw_config(config_path)
    value = raw.get("min_unit_success", get_dataset_config(raw).get("min_unit_success"))
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= 1:
        raise ValueError(f"Invalid min_unit_success in {config_path}: {value!r} (0 to 1)")
    return float(value)


def unit_success(units: dict[str, Any]) -> float:
    """The share of a run's units that succeeded or were carried over (1 with none)."""
    done = units.get("succeeded", 0) + units.get("carried", 0)
    total = done + units.get("failed", 0)
    return done / total if total else 1.0


def parse_assertions(config: Any) -> list[Assertion]:
    if not isinstance(config, dict):
        raise ValueError("`assertions` must be a mapping of `min` and/or `max`")
    assertions: list[Assertion] = []
    for bound, metrics in config.items():
        if bound not in BOUNDS:
            raise ValueError(f"unknown bound {bound!r} (expected `min` or `max`)")
        if not isinstance(metrics, dict):
            raise ValueError(f"`{bound}` must be a mapping of metrics")
        for metric, value in metrics.items():
            assertions.extend(_parse_metric(bound, metric, value))
    return assertions


def _parse_metric(bound: str, metric: str, value: Any) -> list[Assertion]:
    where = f"{bound}.{metric}"
    if metric in SCALAR_METRICS:
        return [Assertion(bound, metric, _threshold(where, value))]
    if metric in SCHEMA_METRICS:
        assertions = []
        for schema_name, count in _mapping(where, value).items():
            _schema(where, schema_name)
            threshold = _threshold(f"{where}.{schema_name}", count)
            assertions.append(Assertion(bound, metric, threshold, schema=schema_name))
        return assertions
    if metric in COUNTRY_METRICS:
        assertions = []
        for code, count in _mapping(where, value).items():
            country = registry.country.clean(str(code))
            if country is None:
                raise ValueError(f"{where}: unknown country code {code!r}")
            threshold = _threshold(f"{where}.{code}", count)
            assertions.append(Assertion(bound, metric, threshold, country=country))
        return assertions
    if metric in PROPERTY_METRICS:
        assertions = []
        for schema_name, props in _mapping(where, value).items():
            schema = _schema(where, schema_name)
            for prop, threshold in _mapping(f"{where}.{schema_name}", props).items():
                if prop not in schema.properties:
                    raise ValueError(f"{where}: {schema_name} has no property {prop!r}")
                number = _threshold(f"{where}.{schema_name}.{prop}", threshold)
                if metric == "property_fill_rate" and not 0 <= number <= 1:
                    raise ValueError(f"{where}.{schema_name}.{prop}: a fill rate is 0 to 1")
                assertions.append(Assertion(bound, metric, number, schema=schema_name, prop=prop))
        return assertions
    raise ValueError(f"unknown metric {metric!r} (expected one of {', '.join(METRICS)})")


def _mapping(where: str, value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be a mapping")
    return value


def _schema(where: str, name: str) -> Schema:
    schema = model.get(name)
    if schema is None:
        raise ValueError(f"{where}: unknown schema {name!r}")
    return schema


def _threshold(where: str, value: Any) -> float:
    # bool is an int in Python, and `true` is never a meaningful bound.
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise ValueError(f"{where} must be a number of at least 0, not {value!r}")
    return value


@dataclass
class DatasetStats:
    """The counts a dataset's assertions are checked against."""

    entity_count: int = 0
    # Entities by schema, and by schema and property (entities with it set).
    schemata: Counter[str] = field(default_factory=Counter)
    props: Counter[tuple[str, str]] = field(default_factory=Counter)
    # Entities by country, from any country-typed property.
    countries: Counter[str] = field(default_factory=Counter)

    def value(self, assertion: Assertion) -> float | None:
        """The metric an assertion bounds, or None when it doesn't apply."""
        match assertion.metric:
            case "entity_count":
                return self.entity_count
            case "countries":
                return len(self.countries)
            case "schema_entities":
                return self.schemata[str(assertion.schema)]
            case "country_entities":
                return self.countries[str(assertion.country)]
            case "entities_with_prop":
                return self.props[(str(assertion.schema), str(assertion.prop))]
            case "property_fill_rate":
                total = self.schemata[str(assertion.schema)]
                # As in zavod: a schema the dataset doesn't emit at all is left to
                # `schema_entities`, rather than failing every fill rate as 0.
                if total == 0:
                    return None
                return self.props[(str(assertion.schema), str(assertion.prop))] / total
        raise ValueError(f"Unknown metric: {assertion.metric}")


@dataclass
class ReferenceGroup:
    """References of one property from one dataset, to one kind of target."""

    property: str
    count: int
    examples: list[str]
    # For references out of the property's range: its range and what they point at.
    range: str | None = None
    target_schema: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"property": self.property}
        if self.range is not None:
            data["range"] = self.range
            data["target_schema"] = self.target_schema
        data["count"] = self.count
        data["examples"] = self.examples
        return data


@dataclass
class ReferenceReport:
    """A dataset's entity references, and the ones that don't hold up."""

    checked: int = 0
    dangling: list[ReferenceGroup] = field(default_factory=list)
    out_of_range: list[ReferenceGroup] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "dangling": [group.to_dict() for group in self.dangling],
            "out_of_range": [group.to_dict() for group in self.out_of_range],
        }


@dataclass
class ReleaseChecks:
    stats: dict[str, DatasetStats]
    references: dict[str, ReferenceReport]


def run_checks(pack_paths: list[Path], work_dir: Path, linker: Linker[Any]) -> ReleaseChecks:
    """Count what assertions and the reference check need, in one read of the
    release's packs (its own, or its input runs' one after the other).

    ``linker`` is the resolver the release will be published with: a reference
    to an entity merged into one that is in the release doesn't dangle.
    ``work_dir`` holds DuckDB's database and what it spills to disk.
    """
    conn = duck.connect(work_dir / "checks.duckdb", temp_directory=work_dir / "checks.tmp")
    try:
        load_pack(conn, pack_paths)
        _load_canonical_ids(conn, linker)
        return ReleaseChecks(stats=dataset_stats(conn), references=_references(conn))
    finally:
        conn.close()


def load_pack(conn: Any, pack_paths: list[Path]) -> None:
    # Which (schema, property) pairs hold entity references and countries. The
    # pack names a property by the statement's schema (`Company:country`), not the
    # schema that defines it (`Thing:country`), so list them under every schema.
    typed = [
        (f"{schema.name}:{name}", prop.type.name)
        for schema in model.schemata.values()
        for name, prop in schema.properties.items()
        if prop.type in (registry.entity, registry.country)
    ]
    _create_pairs_table(conn, "typed_props", ("qname", "type"), typed)

    columns = ", ".join(f"'{name}': 'VARCHAR'" for name in PACK_COLUMNS)
    # DuckDB guesses a CSV without auto-detection at a few dozen rows, so it would
    # build the join's hash table from the pack, not from the thousand-odd
    # typed properties, and run out of memory on a large pack. Keep the pack on
    # the probe side.
    conn.execute("SET disabled_optimizers = 'build_side_probe_side'")
    # Values are kept only where a check reads them, to keep the table small.
    conn.execute(
        f"""
        CREATE TABLE stmts AS
        SELECT s.dataset, s.entity_id,
               split_part(s.prop, ':', 1) AS schema,
               split_part(s.prop, ':', 2) AS prop,
               t.type,
               CASE WHEN t.type IS NOT NULL THEN s.value END AS value
        FROM read_csv($path, header = true, auto_detect = false, delim = ',',
                      quote = '"', escape = '"',
                      columns = {{{columns}}}) AS s
        LEFT JOIN typed_props AS t ON t.qname = s.prop
        WHERE s.entity_id IS NOT NULL
        """,
        {"path": [str(path) for path in pack_paths]},
    )
    conn.execute("RESET disabled_optimizers")


def _load_canonical_ids(conn: Any, linker: Linker[Any]) -> None:
    pairs = [(entity_id, canonical) for entity_id, canonical in linker.mappings()]
    _create_pairs_table(conn, "canon", ("entity_id", "canonical_id"), pairs)


def _create_pairs_table(
    conn: Any, table: str, columns: tuple[str, str], rows: list[tuple[str, str]]
) -> None:
    # Passed as two lists in one query: inserting row by row is slow in DuckDB.
    first, second = columns
    conn.execute(
        f"CREATE TABLE {table} AS SELECT unnest($first::VARCHAR[]) AS {first}, "
        f"unnest($second::VARCHAR[]) AS {second}",
        {"first": [row[0] for row in rows], "second": [row[1] for row in rows]},
    )


def _create_schemata_table(conn: Any, table: str, keys: tuple[str, ...], source: str) -> None:
    """Create ``table`` with ``keys`` and ``schemata``: the distinct schemata of each
    key in ``source`` (rows of ``keys`` and ``schema``), sorted and ``|``-joined.

    An ordered ``string_agg`` over every entity runs out of memory on a large
    pack: DuckDB keeps its per-group state in memory rather than spilling it. Nearly
    every entity has one or two schemata, which ``min`` and ``max`` give (and they
    spill), so only the few with more are aggregated as strings.
    """
    cols = ", ".join(keys)
    conn.execute(
        f"""
        CREATE TABLE {table} AS
        SELECT {cols},
               CASE WHEN n = 1 THEN lo WHEN n = 2 THEN lo || '|' || hi END AS schemata
        FROM (SELECT {cols}, min(schema) AS lo, max(schema) AS hi, count(*) AS n
              FROM ({source}) GROUP BY {cols})
        """
    )
    match = " AND ".join(f"t.{key} = m.{key}" for key in keys)
    conn.execute(
        f"""
        UPDATE {table} AS t SET schemata = m.schemata
        FROM (
            SELECT {cols}, string_agg(schema, '|' ORDER BY schema) AS schemata
            FROM ({source})
            WHERE ({cols}) IN (SELECT ({cols}) FROM {table} WHERE schemata IS NULL)
            GROUP BY {cols}
        ) AS m
        WHERE {match}
        """
    )


def dataset_stats(conn: Any) -> dict[str, DatasetStats]:
    # An entity's schemata, as one key: statements of one entity may name a
    # parent schema (LegalEntity) as well as the entity's own (Company).
    _create_schemata_table(
        conn,
        "ents",
        ("dataset", "entity_id"),
        "SELECT DISTINCT dataset, entity_id, schema FROM stmts",
    )
    stats: dict[str, DatasetStats] = {}
    conflicts: Counter[str] = Counter()
    for dataset, schemata, count in conn.execute(
        "SELECT dataset, schemata, count(*) FROM ents GROUP BY ALL"
    ).fetchall():
        entry = stats.setdefault(dataset, DatasetStats())
        entry.entity_count += count
        schema = _common_schema(schemata)
        if schema is None:
            conflicts[dataset] += count
        else:
            entry.schemata[schema.name] += count
    for dataset, count in conflicts.items():
        log.warning("%s: %d entities have schemata with no common schema", dataset, count)

    for dataset, schemata, prop, count in conn.execute(
        """
        SELECT e.dataset, e.schemata, p.prop, count(*)
        FROM (SELECT DISTINCT dataset, entity_id, prop FROM stmts WHERE prop <> 'id') AS p
        JOIN ents AS e USING (dataset, entity_id)
        GROUP BY ALL
        """
    ).fetchall():
        schema = _common_schema(schemata)
        if schema is not None:
            stats[dataset].props[(schema.name, prop)] += count

    for dataset, country, count in conn.execute(
        """
        SELECT dataset, value, count(*)
        FROM (SELECT DISTINCT dataset, entity_id, value FROM stmts
              WHERE type = 'country' AND value IS NOT NULL)
        GROUP BY ALL
        """
    ).fetchall():
        stats[dataset].countries[country] += count
    return stats


def _references(conn: Any) -> dict[str, ReferenceReport]:
    # Every entity in the release, under the ID it will be published as. A
    # reference resolves against the whole release, not only its own dataset.
    _create_schemata_table(
        conn,
        "targets",
        ("id",),
        """
        SELECT DISTINCT coalesce(c.canonical_id, s.entity_id) AS id, s.schema
        FROM (SELECT DISTINCT entity_id, schema FROM stmts) AS s
        LEFT JOIN canon AS c USING (entity_id)
        """,
    )
    # Each distinct reference counts once, however many times it was emitted.
    rows = conn.execute(
        f"""
        SELECT r.dataset, r.schema, r.prop, t.schemata, count(*),
               min(r.entity_id || ' -> ' || r.value, {MAX_EXAMPLES})
        FROM (SELECT DISTINCT dataset, entity_id, schema, prop, value FROM stmts
              WHERE type = 'entity' AND value IS NOT NULL) AS r
        LEFT JOIN canon AS c ON c.entity_id = r.value
        LEFT JOIN targets AS t ON t.id = coalesce(c.canonical_id, r.value)
        GROUP BY ALL
        """
    ).fetchall()

    reports: dict[str, ReferenceReport] = {}
    for dataset, schema_name, prop_name, target_schemata, count, examples in rows:
        report = reports.setdefault(dataset, ReferenceReport())
        report.checked += count
        schema = model.get(schema_name)
        prop = schema.get(prop_name) if schema is not None else None
        if prop is None:
            continue
        # Named as in the pack (`Company:addressEntity`, not `Thing:addressEntity`),
        # which says which kind of entity holds the reference.
        qname = f"{schema_name}:{prop_name}"
        if target_schemata is None:
            report.dangling.append(ReferenceGroup(qname, count, examples))
            continue
        if prop.range is None:
            continue
        target = _common_schema(target_schemata)
        if target is not None and target.is_a(prop.range):
            continue
        # Merged schemata with nothing in common can't be in any range.
        target_name = target.name if target is not None else target_schemata
        group = ReferenceGroup(qname, count, examples, prop.range.name, target_name)
        report.out_of_range.append(group)

    # One target can be listed under several schemata keys (`Company` and
    # `Company|LegalEntity`), so merge groups that now share a key.
    for report in reports.values():
        report.dangling = _merge_groups(report.dangling)
        report.out_of_range = _merge_groups(report.out_of_range)
    return reports


def _merge_groups(groups: list[ReferenceGroup]) -> list[ReferenceGroup]:
    merged: dict[tuple[str, str | None], ReferenceGroup] = {}
    for group in groups:
        key = (group.property, group.target_schema)
        if key not in merged:
            merged[key] = group
            continue
        existing = merged[key]
        existing.count += group.count
        existing.examples = sorted(existing.examples + group.examples)[:MAX_EXAMPLES]
    return sorted(merged.values(), key=lambda group: (-group.count, group.property))


@cache
def _common_schema(schemata: str) -> Schema | None:
    """The most specific of ``|``-joined schemata, or None if one is unknown or they
    don't share one (a Person merged with a Company)."""
    schemas = [model.get(name) for name in schemata.split("|")]
    if any(schema is None for schema in schemas):
        return None
    try:
        return reduce(model.common_schema, schemas)
    except InvalidData:
        return None


@dataclass
class AssertionResult:
    dataset: str
    assertion: Assertion
    value: float | None

    @property
    def passed(self) -> bool:
        if self.value is None:
            return True
        if self.assertion.bound == "min":
            return self.value >= self.assertion.threshold
        return self.value <= self.assertion.threshold

    def describe(self) -> str:
        value = f"{self.value:.3g}" if isinstance(self.value, float) else self.value
        return f"{self.dataset}: {self.assertion.describe()}, but it is {value}"

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"bound": self.assertion.bound, "metric": self.assertion.metric}
        if self.assertion.schema is not None:
            data["schema"] = self.assertion.schema
        if self.assertion.prop is not None:
            data["property"] = self.assertion.prop
        if self.assertion.country is not None:
            data["country"] = self.assertion.country
        data["threshold"] = self.assertion.threshold
        data["value"] = self.value
        data["passed"] = self.passed
        return data


def check_assertions(
    dataset: str, assertions: list[Assertion], stats: DatasetStats
) -> list[AssertionResult]:
    return [AssertionResult(dataset, a, stats.value(a)) for a in assertions]
