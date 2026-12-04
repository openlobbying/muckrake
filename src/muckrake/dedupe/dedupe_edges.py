import logging
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, timedelta

from followthemoney import model
from nomenklatura.judgement import Judgement
from nomenklatura.resolver import Linker

from muckrake.dataset import find_datasets, load_config
from muckrake.db import open_resolver
from muckrake.dedupe.dedupe import load_statements
from muckrake.store import get_level_store
from muckrake.util import parse_date_token

log = logging.getLogger(__name__)


# The relationships deduplicated unless others are named (``--schema``).
DEFAULT_SCHEMATA = ("Representation",)

ROLE_NORMALIZATION = {
    "consultant lobbyist": "lobbyist",
    "lobbyist": "lobbyist",
}


@dataclass(frozen=True)
class EdgeRecord:
    entity_id: str
    source: str
    target: str
    schema: str
    role: str | None
    start: date | None
    end: date | None


def _normalize_role(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    return ROLE_NORMALIZATION.get(normalized, normalized)


def _edge_vertices(entity) -> tuple[str, str] | None:
    source_prop = entity.schema.source_prop
    target_prop = entity.schema.target_prop
    if source_prop is None or target_prop is None:
        return None

    sources = list(entity.get(source_prop))
    targets = list(entity.get(target_prop))
    if len(sources) != 1 or len(targets) != 1:
        return None

    source = str(sources[0])
    target = str(targets[0])
    if not entity.schema.edge_directed:
        source, target = sorted((source, target))
    return source, target


def edge_schemata(names: Iterable[str]) -> list[str]:
    """The schemata to deduplicate, checked: each must be a relationship (an edge
    schema; FtM gives every one a ``startDate`` and ``endDate``). Which ones a
    project's edges can be joined in is its decision: two adjacent memberships
    are one, two donations between the same people are not."""
    checked = []
    for name in names:
        schema = model.get(name)
        if schema is None:
            raise ValueError(f"Unknown schema: {name}")
        if not schema.edge:
            raise ValueError(f"{name} isn't a relationship (an edge schema)")
        checked.append(schema.name)
    return checked


def _extract_edge_record(
    entity, resolver, schemata: Iterable[str] = DEFAULT_SCHEMATA
) -> EdgeRecord | None:
    if entity.id is None or not entity.schema.edge:
        return None
    if not any(entity.schema.is_a(name) for name in schemata):
        return None

    vertices = _edge_vertices(entity)
    if vertices is None:
        return None

    source = resolver.get_canonical(vertices[0])
    target = resolver.get_canonical(vertices[1])

    # Not every relationship has a role (a Family's is its relationship).
    roles = sorted(str(value) for value in entity.get("role", quiet=True) if value)
    role = _normalize_role(roles[0] if roles else None)

    starts = sorted(str(value) for value in entity.get("startDate") if value)
    ends = sorted(str(value) for value in entity.get("endDate") if value)

    try:
        start = parse_date_token(starts[0], is_end=False) if starts else None
        end = parse_date_token(ends[0], is_end=True) if ends else None
    except ValueError:
        return None

    if start is not None and end is not None and end < start:
        return None

    return EdgeRecord(
        entity_id=entity.id,
        source=source,
        target=target,
        schema=entity.schema.name,
        role=role,
        start=start,
        end=end,
    )


def _is_mergeable(a: EdgeRecord, b: EdgeRecord, max_gap_days: int) -> bool:
    # An open-ended edge has no end to measure a gap from, so it merges only with
    # edges from the same start, open-ended or not.
    if a.start is not None and a.start == b.start and (a.end is None or b.end is None):
        return True

    if a.start is None or a.end is None or b.start is None or b.end is None:
        return False

    return b.start <= a.end + timedelta(days=max_gap_days)


def _build_clusters(records: list[EdgeRecord], max_gap_days: int) -> list[list[EdgeRecord]]:
    grouped: dict[tuple[str, str, str, str | None], list[EdgeRecord]] = defaultdict(list)
    for record in records:
        key = (record.source, record.target, record.schema, record.role)
        grouped[key].append(record)

    clusters: list[list[EdgeRecord]] = []
    for group in grouped.values():
        group.sort(
            key=lambda rec: (
                rec.start or date.min,
                rec.end or date.max,
                rec.entity_id,
            )
        )

        # A record is compared with the chain's last edge, but with the latest end
        # of the whole chain so far: an edge inside a longer one must not cut the
        # chain short. Once an open-ended edge joins, the chain's end is unknown
        # (None), and only edges from that edge's start can follow.
        chain: list[EdgeRecord] = []
        chain_end: date | None = None
        for record in group:
            previous = replace(chain[-1], end=chain_end) if chain else None
            if previous is not None and _is_mergeable(previous, record, max_gap_days):
                chain.append(record)
                if chain_end is not None and record.end is not None:
                    chain_end = max(chain_end, record.end)
                else:
                    chain_end = None
            else:
                if len(chain) > 1:
                    clusters.append(chain)
                chain = [record]
                chain_end = record.end

        if len(chain) > 1:
            clusters.append(chain)

    return clusters


def run_dedupe_edges(
    dataset_name: str | None = None,
    max_gap_days: int = 1,
    dry_run: bool = False,
    schemata: Iterable[str] = DEFAULT_SCHEMATA,
) -> None:
    """Merge relationship edges of ``schemata`` that are one relationship: the same
    ends and role, over periods that touch or overlap (zavod-style)."""
    if max_gap_days < 0:
        raise ValueError("--max-gap-days must be >= 0")
    schemata = edge_schemata(schemata)

    configs = find_datasets(dataset_name)
    if not configs:
        raise ValueError(f"No datasets found matching '{dataset_name}'")

    dataset_names = [load_config(config).name for config in configs]
    # Read every edge as crawled, not merged by earlier judgements: a merged edge
    # carries all its parts' dates, and its first end date would cut its period
    # short. The chains are rebuilt from the same edges on every run, and pairs
    # already in one cluster are skipped below.
    store = get_level_store(dataset_names, fresh=True, linker=Linker({}))
    load_statements(store, dataset_names)
    view = store.view(store.dataset)

    with open_resolver() as resolver:
        records: list[EdgeRecord] = []
        for entity in view.entities():
            record = _extract_edge_record(entity, resolver, schemata)
            if record is not None:
                records.append(record)

        clusters = _build_clusters(records, max_gap_days=max_gap_days)
        # Leave out the clusters earlier runs have merged already, so the counts
        # below are of new merges.
        clusters = [
            cluster
            for cluster in clusters
            if len({resolver.get_canonical(record.entity_id) for record in cluster}) > 1
        ]
        if dry_run:
            merged_entities = sum(len(cluster) for cluster in clusters)
            log.info(
                "Dry-run complete: %s clusters would be merged (%s edge entities)",
                len(clusters),
                merged_entities,
            )
            return

        merged_entities = 0
        for cluster in clusters:
            canonical = resolver.get_canonical(cluster[0].entity_id)
            for record in cluster[1:]:
                other = resolver.get_canonical(record.entity_id)
                if other == canonical:
                    continue
                canonical = resolver.decide(
                    canonical,
                    other,
                    judgement=Judgement.POSITIVE,
                    user="muckrake/edge-dedupe",
                ).id
                merged_entities += 1

        log.info(
            "Edge dedupe complete: merged %s clusters (%s edge entities)",
            len(clusters),
            merged_entities,
        )
