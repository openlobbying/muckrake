"""run_xref end to end, on the DuckDB pack store. The comparison with the LevelDB
copy it replaced needs plyvel, so it runs in CI, not on macOS."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from nomenklatura.judgement import Judgement
from sqlalchemy import text

import muckrake.dedupe.dedupe as dedupe_module
from muckrake.db import ensure_resolver_schema, get_engine, open_resolver
from muckrake.dedupe.backup import export_judgements, import_judgements
from muckrake.dedupe.dedupe import load_statements, run_xref
from muckrake.dedupe.packstore import open_pack_store
from muckrake.settings import (
    DATA_PATH,
    SQL_URI,
)
from muckrake.store import CombinedDataset, get_level_store


def _clear_resolver() -> None:
    ensure_resolver_schema(SQL_URI)
    with get_engine(SQL_URI).begin() as conn:
        conn.execute(text("DELETE FROM resolver"))


@pytest.fixture
def two_datasets(make_dataset: Callable[..., Any]) -> tuple[str, str]:
    _clear_resolver()
    company = {"schema": "Company", "properties": {"name": ["Acme Widgets Ltd"]}}
    other = {"schema": "Company", "properties": {"name": ["Zebra Logistics Ltd"]}}
    first, _ = make_dataset([{**company, "id": "one-acme"}, {**other, "id": "one-zebra"}])
    second, _ = make_dataset([{**company, "id": "two-acme"}])
    yield first, second
    _clear_resolver()


def test_xref_auto_merges_above_the_threshold_and_prunes_its_own_stale_suggestions(
    two_datasets: tuple[str, str],
) -> None:
    with open_resolver() as resolver:
        resolver.suggest("gone-1", "gone-2", 0.9, user="muckrake/xref")
        resolver.suggest("one-acme", "GB-COH-00000001", 0.8, user="muckrake/enrich")

    run_xref(threshold=0.9)

    with open_resolver() as resolver:
        assert resolver.get_judgement("one-acme", "two-acme") == Judgement.POSITIVE
        merges = {e.user for e in resolver.all_edges() if e.judgement == Judgement.POSITIVE}
        assert merges == {"muckrake/xref"}
        open_pairs = {
            frozenset((e.source.id, e.target.id))
            for e in resolver.all_edges(include_suggestions=True)
            if e.judgement == Judgement.NO_JUDGEMENT
        }
        assert frozenset(("gone-1", "gone-2")) not in open_pairs
        assert frozenset(("GB-COH-00000001", "one-acme")) in open_pairs


def test_a_person_judgement_against_an_xref_cluster_survives_a_restore(
    two_datasets: tuple[str, str], tmp_path: Path
) -> None:
    run_xref(threshold=0.9)
    with open_resolver() as resolver:
        cluster = resolver.get_canonical("one-acme")
        resolver.decide("one-zebra", cluster, Judgement.NEGATIVE, user="warren")
        export_judgements(resolver, tmp_path / "judgements.jsonl")

    _clear_resolver()
    with open_resolver() as resolver:
        import_judgements(resolver, tmp_path / "judgements.jsonl")
    run_xref(threshold=0.9)

    with open_resolver() as resolver:
        assert resolver.get_judgement("one-acme", "two-acme") == Judgement.POSITIVE
        assert resolver.get_judgement("one-zebra", "two-acme") == Judgement.NEGATIVE


def test_nothing_is_pruned_when_a_dataset_has_no_pack(
    two_datasets: tuple[str, str], make_dataset: Callable[..., Any]
) -> None:
    make_dataset(write_pack=False)
    with open_resolver() as resolver:
        resolver.suggest("gone-1", "gone-2", 0.9, user="muckrake/xref")

    run_xref(threshold=0.9)

    with open_resolver() as resolver:
        open_pairs = {
            frozenset((e.source.id, e.target.id))
            for e in resolver.all_edges(include_suggestions=True)
            if e.judgement == Judgement.NO_JUDGEMENT
        }
        assert frozenset(("gone-1", "gone-2")) in open_pairs


def _suggestions() -> dict[frozenset[str], float | None]:
    with open_resolver() as resolver:
        return {
            frozenset((e.source.id, e.target.id)): e.score
            for e in resolver.all_edges(include_suggestions=True)
            if e.judgement == Judgement.NO_JUDGEMENT
        }


def _entities(store: Any, names: list[str]) -> dict[str, Any]:
    view = store.view(CombinedDataset("all", names))
    return {
        entity.id: (
            entity.schema.name,
            sorted((s.prop, s.value, s.lang or "") for s in entity.statements if s.prop != "id"),
        )
        for entity in view.entities()
    }


def test_the_pack_store_matches_the_leveldb_copy(
    make_dataset: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # #103: xref reads the packs through DuckDB instead of a LevelDB copy. The
    # entities, and so the suggestions, must be the same.
    pytest.importorskip("plyvel", exc_type=ImportError)
    _clear_resolver()
    names = [
        make_dataset(
            [
                {
                    "schema": "Company",
                    "id": "c1",
                    "properties": {
                        "name": ["Acme Widgets Ltd"],
                        "incorporationDate": ["2001-02-03"],
                    },
                },
                {
                    "schema": "Company",
                    "id": "c2",
                    "properties": {"name": ["Zebra Logistics SRL"], "country": ["md"]},
                },
                {
                    "schema": "Person",
                    "id": "p1",
                    "properties": {"name": ["Ion Rusu"], "birthDate": ["1970"]},
                },
            ]
        )[0],
        make_dataset(
            [
                {"schema": "Company", "id": "d1", "properties": {"name": ["ACME Widgets Limited"]}},
                {
                    "schema": "LegalEntity",
                    "id": "d2",
                    "properties": {"name": ["Zebra Logistics"], "country": ["md"]},
                },
                {"schema": "Person", "id": "d3", "properties": {"name": ["Rusu Ion"]}},
            ]
        )[0],
    ]

    packs = open_pack_store(names, DATA_PATH / "test-pack-store")
    level = get_level_store(names, fresh=True)
    try:
        load_statements(level, names)
        assert _entities(packs.store, names) == _entities(level, names)
    finally:
        packs.close()
        level.close()

    run_xref()
    from_packs = _suggestions()
    assert from_packs
    _clear_resolver()

    # The same run with the LevelDB copy xref used before.
    class LevelCopy:
        def __init__(self, dataset_names: list[str], work_dir: Path) -> None:
            self.store = get_level_store(dataset_names, fresh=True)
            self.entity_ids = load_statements(self.store, dataset_names)

        def close(self) -> None:
            self.store.close()

    monkeypatch.setattr(dedupe_module, "open_pack_store", LevelCopy)
    run_xref()
    assert _suggestions() == from_packs
    _clear_resolver()
