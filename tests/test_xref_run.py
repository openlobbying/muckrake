"""run_xref end to end: needs LevelDB (plyvel), so it runs in CI, not on macOS."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from nomenklatura.judgement import Judgement
from sqlalchemy import text

pytest.importorskip("plyvel", exc_type=ImportError)

from muckrake.db import ensure_resolver_schema, get_engine, open_resolver  # noqa: E402
from muckrake.dedupe.backup import export_judgements, import_judgements  # noqa: E402
from muckrake.dedupe.dedupe import run_xref  # noqa: E402
from muckrake.settings import SQL_URI  # noqa: E402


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


def test_xref_loads_only_the_named_datasets_and_prunes_against_them(
    two_datasets: tuple[str, str], make_dataset: Callable[..., Any]
) -> None:
    first, _ = two_datasets
    # A configured dataset that was never crawled doesn't stop the prune when it isn't named.
    make_dataset(write_pack=False)
    with open_resolver() as resolver:
        resolver.suggest("one-acme", "two-acme", 0.9, user="muckrake/xref")
        resolver.suggest("one-acme", "one-zebra", 0.5, user="muckrake/xref")

    run_xref([first], threshold=0.9)

    with open_resolver() as resolver:
        open_pairs = {
            frozenset((e.source.id, e.target.id))
            for e in resolver.all_edges(include_suggestions=True)
            if e.judgement == Judgement.NO_JUDGEMENT
        }
        assert frozenset(("one-acme", "two-acme")) not in open_pairs
        assert frozenset(("one-acme", "one-zebra")) in open_pairs
        assert resolver.get_judgement("one-acme", "two-acme") == Judgement.NO_JUDGEMENT


def test_xref_refuses_an_unknown_dataset(two_datasets: tuple[str, str]) -> None:
    with pytest.raises(ValueError, match="Unknown datasets: nowhere"):
        run_xref(["nowhere"])


def test_xref_caps_the_blocking_index_memory(
    two_datasets: tuple[str, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import muckrake.dedupe.dedupe as dedupe_module

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(dedupe_module, "nk_xref", lambda *args, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(dedupe_module.nk_settings, "DUCKDB_MEMORY", None)

    with caplog.at_level("INFO", logger="muckrake.dedupe.dedupe"):
        run_xref(memory=2000)
    assert calls[-1]["blocker_options"] == {"memory": 2000}
    assert "memory limit is 2000 MB" in caplog.text

    caplog.clear()
    run_xref()
    # nomenklatura then falls back to NOMENKLATURA_DUCKDB_MEMORY, unset here.
    assert calls[-1]["blocker_options"] is None
    assert "No memory limit for the blocking index" in caplog.text
