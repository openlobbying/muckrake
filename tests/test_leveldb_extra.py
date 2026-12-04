"""plyvel is an optional extra (#54): only the LevelDB commands need it."""

from __future__ import annotations

import sys

import pytest
from click.testing import CliRunner

from muckrake.cli import cli
from muckrake.store import get_level_store


@pytest.fixture
def without_plyvel(monkeypatch: pytest.MonkeyPatch) -> None:
    # A None entry makes `import plyvel` raise ImportError, as when it isn't installed.
    monkeypatch.setitem(sys.modules, "plyvel", None)
    monkeypatch.delitem(sys.modules, "nomenklatura.store.level", raising=False)


def test_the_leveldb_store_names_the_extra(without_plyvel: None) -> None:
    with pytest.raises(ImportError, match=r"muckrake\[leveldb\]"):
        get_level_store(["example"])


def test_xref_fails_with_the_install_hint(without_plyvel: None, caplog) -> None:
    result = CliRunner().invoke(cli, ["xref"])
    assert result.exit_code != 0
    assert "muckrake[leveldb]" in caplog.text + result.output


def test_other_commands_run_without_it(without_plyvel: None) -> None:
    assert CliRunner().invoke(cli, ["list"]).exit_code == 0
