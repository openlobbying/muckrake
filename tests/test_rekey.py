"""Dataset.rekey: an entity's old ID joined to its new one (#107)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
import yaml
from nomenklatura.judgement import Judgement

from muckrake.crawl import run_crawl
from muckrake.dataset import REKEY_USER, Dataset
from muckrake.db import open_resolver

CRAWLER = """
def crawl(dataset):
    entity = dataset.make("Company")
    entity.id = dataset.make_id("acme", "v2")
    entity.add("name", "ACME")
    dataset.rekey("{old}", entity.id)
    dataset.rekey("{old}", entity.id)  # a second call changes nothing
    dataset.emit(entity)
"""


def _config(tmp_path: Path) -> Path:
    name = f"rekey_{uuid.uuid4().hex[:8]}"
    config = tmp_path / name / "config.yml"
    config.parent.mkdir()
    config.write_text(yaml.safe_dump({"name": name, "title": name, "prefix": "rk"}))
    return config


def test_a_crawl_that_rekeys_joins_the_old_and_new_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MUCKRAKE_DATASET_PATHS", str(tmp_path))
    config = _config(tmp_path)
    old = f"rk-old-{uuid.uuid4().hex}"
    (config.parent / "crawler.py").write_text(CRAWLER.format(old=old))

    run_crawl(config)

    new = Dataset(config, None).make_id("acme", "v2")
    with open_resolver() as resolver:
        assert resolver.get_canonical(old) == resolver.get_canonical(new)
        edges = [e for e in resolver.all_edges() if {e.source.id, e.target.id} & {old, new}]
        assert {e.user for e in edges} == {REKEY_USER}
        assert all(e.judgement == Judgement.POSITIVE for e in edges)


def test_rekey_refuses_ids_judged_apart(tmp_path: Path) -> None:
    config = _config(tmp_path)
    old, new = f"rk-a-{uuid.uuid4().hex}", f"rk-b-{uuid.uuid4().hex}"
    with open_resolver() as resolver:
        resolver.decide(old, new, Judgement.NEGATIVE, user="warren")
    dataset = Dataset(config, None)
    with pytest.raises(ValueError, match="a judgement keeps them apart"):
        dataset.rekey(old, new)
    dataset.close()
