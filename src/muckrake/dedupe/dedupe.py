from __future__ import annotations

import logging
import re
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from followthemoney import model
from nomenklatura import settings as nk_settings
from nomenklatura.db import make_session
from nomenklatura.judgement import Judgement
from nomenklatura.matching import DefaultAlgorithm, get_algorithm
from nomenklatura.resolver import Identifier, Resolver
from nomenklatura.xref import xref as nk_xref

from muckrake.dataset import find_datasets, get_dataset_path, load_config
from muckrake.db import ensure_resolver_schema, open_resolver
from muckrake.dedupe.backup import XREF_USER
from muckrake.extract.ner.materialize import iter_dataset_statements
from muckrake.settings import DATA_PATH, PROFILE_URL, SQL_URI
from muckrake.store import get_level_store

log = logging.getLogger(__name__)


def load_statements(store, dataset_names) -> set[str] | None:
    """Load statements from pack files into a store.

    Returns the entity IDs loaded, or None if any dataset has no pack, since the
    IDs are then incomplete.
    """
    log.info("Loading statements into store...")
    entity_ids: set[str] | None = set()
    with store.writer() as writer:
        for ds_name in dataset_names:
            pack_path = get_dataset_path(ds_name) / "statements.pack.csv"
            if not pack_path.exists():
                log.warning("No statements for %s: %s doesn't exist.", ds_name, pack_path)
                entity_ids = None
                continue
            for stmt in iter_dataset_statements(ds_name, pack_path):
                writer.add_statement(stmt)
                if entity_ids is not None:
                    entity_ids.add(stmt.entity_id)
    return entity_ids


def prune_stale_suggestions(resolver: Resolver, entity_ids: set[str] | None) -> int:
    """Soft-delete xref's suggestions whose source or target is no longer in the store.

    An ID is present if it's one of ``entity_ids`` or in a cluster with one,
    which covers every canonical ID a cluster has had. Only suggestions by
    ``muckrake/xref`` are pruned, so others' (an enricher's, against IDs from
    no pack) are kept, and judged edges are never touched. With ``entity_ids``
    None (a dataset had no pack) or empty (no packs found, as when xref runs in
    the wrong folder), nothing is pruned. Returns how many suggestions were removed.
    """
    if not entity_ids:
        log.warning("Not every dataset's entities were loaded, so no suggestions are pruned.")
        return 0
    present = {
        node.id
        for entity_id in entity_ids
        for node in resolver.connected(Identifier.get(entity_id))
    }
    stale = [
        edge
        for edge in resolver.all_edges(include_suggestions=True)
        if edge.judgement == Judgement.NO_JUDGEMENT
        and edge.user == XREF_USER
        and (edge.source.id not in present or edge.target.id not in present)
    ]
    for edge in stale:
        # nomenklatura has no public way to soft-delete one edge.
        resolver._remove_edge(edge)
    return len(stale)


# Who records the judgements ``IdentifierLogic`` makes.
LOGIC_USER = "muckrake/xref-logic"


@dataclass(frozen=True)
class UniqueIdentifier:
    """A property whose values identify one entity: a register number, say.

    ``pattern``, if given, limits it to the values of one register (``^1\\d{12}$``
    for Moldovan IDNOs), so a number from another register held in the same
    property doesn't look like a conflict.
    """

    prop: str
    pattern: re.Pattern[str] | None = None

    @classmethod
    def parse(cls, spec: str) -> UniqueIdentifier:
        """``prop`` or ``prop=pattern``."""
        prop, _, pattern = spec.partition("=")
        if not any(prop in schema.properties for schema in model.schemata.values()):
            raise ValueError(f"Unknown property: {prop}")
        return cls(prop, re.compile(pattern) if pattern else None)

    def values(self, entity: Any) -> set[str]:
        values = set(entity.get(self.prop, quiet=True))
        if self.pattern is not None:
            values = {value for value in values if self.pattern.search(value)}
        return values


@dataclass(frozen=True)
class IdentifierLogic:
    """Decide a pair on unique identifiers before it becomes a suggestion, as zavod's
    ``logic_decide`` does (nomenklatura's ``xref`` ``heuristic``).

    Two entities with values of an identifier on both sides and none in common
    can't be the same entity: the pair is skipped. With ``merge``, two sharing a
    value are judged one, by ``muckrake/xref-logic``; without, they are scored
    and suggested like any other pair, for a person to review.
    """

    identifiers: tuple[UniqueIdentifier, ...]
    merge: bool = False

    def __call__(self, resolver: Resolver, left: Any, right: Any, score: float) -> float | None:
        for identifier in self.identifiers:
            left_values, right_values = identifier.values(left), identifier.values(right)
            if not left_values or not right_values:
                continue
            if left_values.isdisjoint(right_values):
                return None
            if self.merge:
                resolver.decide(left.id, right.id, Judgement.POSITIVE, user=LOGIC_USER)
                return None
        return score


def _xref_dataset_names(names: Iterable[str] | None) -> list[str]:
    """The datasets xref loads: those named, or every configured dataset."""
    configured = [load_config(config).name for config in find_datasets()]
    if not names:
        return configured
    names = list(dict.fromkeys(names))
    unknown = [name for name in names if name not in configured]
    if unknown:
        raise ValueError(f"Unknown datasets: {', '.join(unknown)}")
    return names


def run_xref(
    dataset_names: Iterable[str] | None = None,
    limit: int = 50000,
    threshold: float | None = None,
    algorithm: str = DefaultAlgorithm.NAME,
    schema: str | None = None,
    focus_dataset: str | None = None,
    memory: int | None = None,
    unique_identifiers: Iterable[str] = (),
    merge_identical: bool = False,
    discount_internal: float = 0.7,
) -> None:
    """Generate deduplication candidates.

    With ``dataset_names``, only those datasets are loaded, and xref's suggestions
    about entities outside them are pruned. A project with a configured dataset it
    doesn't crawl can name the others, as for ``release-build``: otherwise the
    missing pack stops xref from pruning anything.

    ``memory`` caps the DuckDB blocking index, in MB; without it,
    ``NOMENKLATURA_DUCKDB_MEMORY`` does, and without that DuckDB takes about 80%
    of RAM before it spills to disk.

    ``unique_identifiers`` (``prop`` or ``prop=pattern``) decide pairs before they
    are scored (see ``IdentifierLogic``); ``merge_identical`` merges pairs that
    share one. ``discount_internal`` scales the score of pairs within one dataset.
    """
    identifiers = tuple(UniqueIdentifier.parse(spec) for spec in unique_identifiers)
    if merge_identical and not identifiers:
        raise ValueError("--merge-identical needs --unique-identifier")
    heuristic = IdentifierLogic(identifiers, merge=merge_identical) if identifiers else None
    dataset_names = _xref_dataset_names(dataset_names)

    algorithm_type = get_algorithm(algorithm)
    if algorithm_type is None:
        raise ValueError(f"Unknown algorithm: {algorithm}")

    limit_mb = memory or nk_settings.DUCKDB_MEMORY
    if limit_mb:
        log.info("The blocking index's DuckDB memory limit is %s MB.", limit_mb)
    else:
        log.warning(
            "No memory limit for the blocking index: DuckDB may take about 80%% of RAM. "
            "Set --memory or NOMENKLATURA_DUCKDB_MEMORY (in MB)."
        )

    store = get_level_store(dataset_names, fresh=True)
    # nomenklatura keeps an index folder's stopwords and filtered entries from the
    # run that created them, so a reused folder blocks on that run's entities (and
    # one from an older nomenklatura can lack tables a newer one needs). Start empty.
    index_dir = DATA_PATH / "xref-index"
    shutil.rmtree(index_dir, ignore_errors=True)
    try:
        entity_ids = load_statements(store, dataset_names)
        ensure_resolver_schema(SQL_URI)
        # xref commits its suggestions in batches as it goes (session checkpoints).
        with make_session(SQL_URI) as session:
            resolver: Resolver = Resolver(session, create=True)
            resolver.load_into_memory()
            # Suggestions for entities that are gone (replaced by NER splits, or no
            # longer crawled) would otherwise stay in the review queue, and an
            # auto-merge threshold would turn them into judgements about nothing.
            removed = prune_stale_suggestions(resolver, entity_ids)
            log.info("Removed %s suggestions for entities no longer in the store.", removed)
            nk_xref(
                resolver,
                session,
                store,
                index_dir,
                limit=limit,
                range=model.get(schema) if schema else None,
                auto_threshold=threshold,
                algorithm=algorithm_type,
                focus_datasets={focus_dataset} if focus_dataset else None,
                blocker_options={"memory": memory} if memory else None,
                heuristic=heuristic,
                discount_internal=discount_internal,
                user=XREF_USER,
            )
    finally:
        # LevelDB locks its folder until the store is closed.
        store.close()
    log.info("Xref complete.")


def run_dedupe() -> None:
    """Interactively judge candidates."""
    from nomenklatura.tui import dedupe_ui

    all_configs = find_datasets()
    dataset_names = [load_config(c).name for c in all_configs]

    store = get_level_store(dataset_names, fresh=False)
    if not any(store.view(store.dataset).entities()):
        load_statements(store, dataset_names)

    with make_session(SQL_URI) as session:
        resolver: Resolver = Resolver(session, create=True)
        resolver.load_into_memory()
        dedupe_ui(resolver, session, store, url_base=PROFILE_URL)


def run_merge(entity_ids: list[str], force: bool = False) -> None:
    """Merge multiple entities into a canonical identity."""
    if len(entity_ids) < 2:
        raise ValueError("Need multiple IDs to merge!")

    with open_resolver() as resolver:
        canonical_id = resolver.get_canonical(entity_ids[0])
        for other_id in entity_ids[1:]:
            if resolver.get_canonical(other_id) == canonical_id:
                continue

            resolver.decide(canonical_id, other_id, Judgement.POSITIVE, user="muckrake/manual")


def run_dedupe_explode(entity_id: str) -> None:
    """Undo deduplication by exploding a resolved entity cluster."""
    with open_resolver() as resolver:
        canonical_id = resolver.get_canonical(entity_id)
        restored = 0
        for part_id in resolver.explode(canonical_id):
            restored += 1
            log.info("Restored separate entity: %s", part_id)
    log.info("Exploded cluster %s (%s entities)", canonical_id, restored)


def run_prune() -> None:
    """Remove dedupe candidates from resolver file."""
    with open_resolver() as resolver:
        resolver.prune()
    log.info("Resolver pruned.")
