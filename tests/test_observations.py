"""Observations: dating records by when the source first listed them (muckrake#108).

Each test plays a sequence of crawl runs of one dataset. A run is a ``Dataset``
whose ``run_time`` is pinned, closed at the end like ``crawl`` closes it.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from nomenklatura.db import get_engine, make_session
from sqlalchemy import select, text

from muckrake import settings
from muckrake.crawl import run_crawl
from muckrake.dataset import Dataset
from muckrake.db import get_observations_table, init_database
from muckrake.observations import Observations

T1 = datetime(2026, 1, 1)
T2 = datetime(2026, 2, 1)
T3 = datetime(2026, 3, 1)
T4 = datetime(2026, 4, 1)


class NullWriter:
    def write(self, stmt: Any) -> None:
        pass


Run = Callable[[datetime, Callable[[Dataset], Any]], Any]


@pytest.fixture
def run(make_dataset) -> Run:
    """Run ``crawl(dataset)`` as a crawl at ``when`` of one dataset; return its result."""
    name, _ = make_dataset(write_pack=False)
    config = Path(os.environ["MUCKRAKE_DATASET_PATHS"]) / name / "config.yml"

    def _run(when: datetime, crawl: Callable[[Dataset], Any]) -> Any:
        dataset = Dataset(config, NullWriter())
        dataset.run_time = when.isoformat()
        try:
            return crawl(dataset)
        finally:
            dataset.close()

    return _run


def items(*keys: str) -> Callable[[Dataset], list[datetime | None]]:
    return lambda ds: [ds.observe_item(key) for key in keys]


def contents(**checksums: str) -> Callable[[Dataset], list[datetime | None]]:
    return lambda ds: [ds.observe_content(key, value) for key, value in checksums.items()]


def test_records_at_the_baseline_have_no_date(run: Run):
    assert run(T1, items("a", "b")) == [None, None]
    assert run(T1, contents(a="A")) == [None]
    # Still unknown on later runs: they were there before the first observation.
    assert run(T2, items("a", "b")) == [None, None]
    assert run(T2, contents(a="A")) == [None]


def test_a_new_key_is_dated_by_the_run_that_first_saw_it(run: Run):
    run(T1, items("a"))
    assert run(T2, items("a", "b")) == [None, T2]
    assert run(T3, items("a", "b", "c")) == [None, T2, T3]
    # A record dropped from the source and listed again keeps its first sighting.
    run(T4, items("a"))
    assert run(T4 + timedelta(days=1), items("b")) == [T2]


def test_a_content_change_is_dated_by_the_run_that_saw_it(run: Run):
    assert run(T1, lambda ds: [ds.observe_item("a"), ds.observe_content("a", "A")]) == [None] * 2
    assert run(T2, contents(a="B")) == [T2]
    assert run(T3, contents(a="B")) == [T2]
    # Content and key are tracked apart: the key itself is still from the baseline.
    assert run(T3, items("a")) == [None]


def test_content_that_changes_back_restarts(run: Run):
    run(T1, contents(a="A"))
    run(T2, contents(a="B"))
    # A -> B -> A dates from the second A, so a "last changed" date never goes back.
    assert run(T3, contents(a="A")) == [T3]
    assert run(T4, contents(a="A")) == [T3]


def test_a_backfill_replays_snapshots_oldest_first(run: Run):
    snapshots = [
        (datetime(2019, 1, 1), {"a": "A", "b": "B"}),
        (datetime(2020, 1, 1), {"a": "A", "b": "B2", "c": "C"}),
        (datetime(2021, 1, 1), {"a": "A", "b": "B", "c": "C"}),
    ]

    def crawl(ds: Dataset) -> dict[str, list[datetime | None]]:
        dates: dict[str, list[datetime | None]] = {}
        for seen, records in snapshots:
            for key, checksum in records.items():
                dates.setdefault(key, []).append(ds.observe_content(key, checksum, seen=seen))
        # Then the source as it is now, at the run's own time.
        for key, checksum in {"a": "A2", "b": "B", "c": "C"}.items():
            dates[key].append(ds.observe_content(key, checksum))
        return dates

    expected = {
        # The baseline is the earliest snapshot: what it held is undated.
        "a": [None, None, None, T1],
        "b": [None, datetime(2020, 1, 1), datetime(2021, 1, 1), datetime(2021, 1, 1)],
        "c": [datetime(2020, 1, 1)] * 3,
    }
    assert run(T1, crawl) == expected
    # A crawler that replays its archive on every run gets the same dates again.
    assert run(T2, crawl) == expected


def test_observations_out_of_order_raise(run: Run):
    run(T2, contents(a="A"))
    run(T3, contents(a="B"))
    with pytest.raises(ValueError, match="older than the baseline"):
        run(T1, items("a"))
    # At T2 the record had A, so B then contradicts what's recorded.
    with pytest.raises(ValueError, match="contradicts its recorded history"):
        run(T2, contents(a="B"))
    # Two contents for one record at one time are ambiguous.
    with pytest.raises(ValueError, match="contradicts its recorded history"):
        run(T4, lambda ds: [ds.observe_content("b", "B1"), ds.observe_content("b", "B2")])


def test_a_failed_unit_records_nothing(run: Run):
    def fail(ds: Dataset, key: str) -> None:
        ds.observe_item(key)
        raise ValueError("bad record")

    def crawl(ds: Dataset) -> None:
        ds.run_unit("x", fail, ds, "x")

    # The only unit fails, so the first run sets no baseline...
    run(T1, crawl)
    # ...and the next run's records are the baseline.
    assert run(T2, items("x")) == [None]

    def mixed(ds: Dataset) -> list[datetime | None]:
        ds.run_unit("y", fail, ds, "y")
        ds.run_unit("z", ds.observe_item, "z")
        return [ds.observe_item("z")]

    # A succeeded unit's observations count within the run and after it; a failed
    # one's are dropped.
    assert run(T3, mixed) == [T3]
    assert observed_keys(run) == {"", "x", "z"}


def test_a_unit_sees_its_own_observations(run: Run):
    def unit(ds: Dataset) -> None:
        assert ds.observe_item("a") is None
        assert ds.observe_content("a", "A") is None
        assert ds.observe_content("a", "A") is None

    def crawl(ds: Dataset) -> list[datetime | None]:
        ds.run_unit("u", unit, ds)
        return [ds.observe_content("a", "A")]

    assert run(T1, crawl) == [None]
    assert run(T2, contents(a="B")) == [T2]


def test_observations_share_the_cache_session(run: Run):
    # On SQLite a second connection couldn't write while the cache holds the lock.
    def crawl(ds: Dataset) -> list[datetime | None]:
        ds.cache.set("https://example.org/list", "<html></html>")
        return [ds.observe_item("a")]

    assert run(T1, crawl) == [None]
    assert run(T2, items("a", "b")) == [None, T2]


def test_times_are_stored_as_naive_utc(run: Run):
    plus_two = timezone(timedelta(hours=2))
    run(T1, items("a"))
    seen = datetime(2026, 2, 1, 2, 0, tzinfo=plus_two)
    assert run(T2, lambda ds: ds.observe_item("b", seen=seen)) == T2
    assert run(T3, lambda ds: ds.observe_item("b", seen=datetime(2026, 2, 1, tzinfo=UTC))) == T2


def test_empty_key_or_checksum_raises(run: Run):
    with pytest.raises(ValueError, match="key must not be empty"):
        run(T1, items(""))
    with pytest.raises(ValueError, match="checksum must not be empty"):
        run(T1, contents(a=""))


def observed_keys(run: Run) -> set[str]:
    def keys(ds: Dataset) -> set[str]:
        table = get_observations_table()
        query = select(table.c.key).where(table.c.dataset == ds.name)
        return {row.key for row in ds._working_session().execute(query)}

    return run(T4 + timedelta(days=1), keys)


POSTGRES_URL = settings._normalize_database_url(os.environ.get("MUCKRAKE_TEST_POSTGRES_URL"))


@pytest.mark.skipif(not POSTGRES_URL, reason="MUCKRAKE_TEST_POSTGRES_URL not set")
def test_observations_on_postgres():
    assert POSTGRES_URL is not None
    with get_engine(POSTGRES_URL).begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS observations"))

    def observe(when: datetime, key: str, checksum: str) -> datetime | None:
        session = make_session(POSTGRES_URL)
        observations = Observations("pg", lambda: session)
        observations.start_unit()
        result = observations.observe(key, checksum, when)
        observations.keep_unit()
        session.commit()
        return result

    assert observe(T1, "a", "A") is None
    assert observe(T2, "a", "B") == T2
    assert observe(T3, "a", "A") == T3
    assert observe(T3, "b", "") == T3
    assert observe(T4, "b", "") == T3


CRAWLER = """
import json
from pathlib import Path

HERE = Path(__file__).parent


def unit(dataset, key, fail):
    dataset.observe_item(key)
    if fail:
        raise ValueError(key)


def crawl(dataset):
    plan = json.loads((HERE / "plan.json").read_text())
    for key in plan["units"]:
        dataset.run_unit(key, unit, dataset, key, key in plan["fail"])
    if plan["crash"]:
        raise RuntimeError("crashed")
"""


def test_a_crashed_crawl_keeps_its_completed_units_observations(make_dataset):
    name, _ = make_dataset(write_pack=False)
    directory = Path(os.environ["MUCKRAKE_DATASET_PATHS"]) / name
    (directory / "crawler.py").write_text(CRAWLER)
    plan = {"units": ["a", "b", "c"], "fail": ["b"], "crash": True}
    (directory / "plan.json").write_text(json.dumps(plan))
    with pytest.raises(RuntimeError, match="crashed"):
        run_crawl(directory / "config.yml")

    # Like the pack, which --retry-failed carries the completed units over from.
    table = get_observations_table()
    with get_engine(settings.SQL_URI).connect() as conn:
        rows = conn.execute(select(table.c.key).where(table.c.dataset == name))
        assert {row.key for row in rows} == {"", "a", "c"}


def test_init_database_adds_the_table_to_an_older_database(tmp_path: Path):
    uri = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    engine = init_database(uri)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE observations"))
    init_database(uri)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM observations")).scalar() == 0
