"""The README quickstart's example dataset crawls, loads and is searchable."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner
from followthemoney.statement.serialize import read_pack_statements

from muckrake.cli import cli
from muckrake.dataset import get_dataset_path
from muckrake.entity_query import clear_query_caches

EXAMPLES = Path(__file__).parent.parent / "examples"


def test_example_dataset_crawls_loads_and_searches(monkeypatch):
    monkeypatch.setenv("MUCKRAKE_DATASET_PATHS", str(EXAMPLES))
    clear_query_caches()
    runner = CliRunner()

    for args in (["crawl", "hello"], ["load", "hello"]):
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output

    result = runner.invoke(cli, ["search", "acme"])
    assert result.exit_code == 0, result.output
    names = {item["name"] for item in json.loads(result.output)["results"]}
    assert names == {"Acme Widgets Ltd", "Acme Holdings Ltd"}


def test_bench_dataset_is_the_same_on_every_run(monkeypatch):
    monkeypatch.setenv("MUCKRAKE_DATASET_PATHS", str(EXAMPLES))
    monkeypatch.setenv("BENCH_COMPANIES", "50")
    runner = CliRunner()

    def statement_ids() -> list[str]:
        result = runner.invoke(cli, ["crawl", "bench"])
        assert result.exit_code == 0, result.output
        pack = get_dataset_path("bench") / "statements.pack.csv"
        with pack.open("rb") as fh:
            return sorted(str(stmt.id) for stmt in read_pack_statements(fh))

    first = statement_ids()
    assert len(first) > 50 * 20
    assert statement_ids() == first
