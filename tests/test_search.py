"""Search over SQLite; tests/test_release_postgres.py covers Postgres."""

from __future__ import annotations

from test_release import _register_successful_run

from muckrake import settings
from muckrake.release import run_release_build, run_release_publish
from muckrake.search import search_entities


def test_pages_do_not_repeat_tied_results(make_dataset):
    ids = [f"company-{i:02}" for i in range(50)]
    name, pack_path = make_dataset(
        [{"schema": "Company", "id": id, "properties": {"name": ["ACME Ltd"]}} for id in ids]
    )
    _register_successful_run(name, pack_path)
    run_release_publish(run_release_build([name]))

    found = []
    for offset in range(0, len(ids), 20):
        response = search_entities("acme", ["Company"], 20, offset, uri=settings.PUBLISHED_SQL_URI)
        found.extend(row["id"] for row in response.results)
    assert found == ids
