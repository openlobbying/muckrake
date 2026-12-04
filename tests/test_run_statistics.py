"""Per-run statistics and entity deltas (#110)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
import yaml

from muckrake.artifacts import get_artifact_store
from muckrake.crawl import run_crawl
from muckrake.dataset import Dataset
from muckrake.runs import get_dataset_run_artifact, get_latest_crawl_run

CRAWLER = """
def crawl(dataset):
    for key, name, country in {companies}:
        entity = dataset.make("Company")
        entity.id = dataset.make_id(key)
        entity.add("name", name)
        entity.add("country", country)
        dataset.emit(entity)
"""


def _crawl(config: Path, companies: list[tuple[str, str, str]]) -> tuple[dict, list[dict]]:
    (config.parent / "crawler.py").write_text(CRAWLER.format(companies=companies))
    run_crawl(config)
    run = get_latest_crawl_run(config.parent.name)
    assert run is not None and run.stats_json is not None
    stats = json.loads(run.stats_json)
    artifact = get_dataset_run_artifact(run.id, artifact_type="delta")
    assert artifact is not None
    lines = get_artifact_store().resolve_path(artifact.storage_key).read_text().splitlines()
    return stats, [json.loads(line) for line in lines]


def test_runs_record_statistics_and_an_entity_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MUCKRAKE_DATASET_PATHS", str(tmp_path))
    name = f"stats_{uuid.uuid4().hex[:8]}"
    config = tmp_path / name / "config.yml"
    config.parent.mkdir()
    config.write_text(yaml.safe_dump({"name": name, "title": name, "prefix": "st"}))

    stats, delta = _crawl(config, [("a", "Acme", "md"), ("b", "Beta", "md"), ("c", "Gamma", "ro")])
    assert stats["statistics"]["entity_count"] == 3
    assert stats["statistics"]["schemata"] == {"Company": 3}
    assert stats["statistics"]["countries"] == {"md": 2, "ro": 1}
    assert stats["statistics"]["properties"]["Company"] == {"country": 3, "name": 3}
    # A first run: everything is new.
    assert stats["delta"] == {"ADD": 3, "MOD": 0, "DEL": 0}
    assert {line["op"] for line in delta} == {"ADD"}

    # Beta is renamed, Gamma goes, Delta comes; Acme is untouched.
    stats, delta = _crawl(
        config, [("a", "Acme", "md"), ("b", "Beta SRL", "md"), ("d", "Delta", "ro")]
    )
    assert stats["delta"] == {"ADD": 1, "MOD": 1, "DEL": 1}
    dataset = Dataset(config, None)
    ids = {key: dataset.make_id(key) for key in "abcd"}
    assert sorted((line["op"], line["entity_id"], line["schema"]) for line in delta) == sorted(
        [("MOD", ids["b"], "Company"), ("DEL", ids["c"], "Company"), ("ADD", ids["d"], "Company")]
    )
