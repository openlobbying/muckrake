"""The merged FtM model directory that ``import muckrake`` makes for schema extensions."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

EXTENSION = """Extra:
  label: Extra
  extends:
    - Thing
  properties:
    {prop}:
      label: {prop}
"""


def _model_path(cwd: Path, tmp: Path) -> Path:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"FTM_MODEL_PATH", "MUCKRAKE_FTM_SCHEMA_PATHS"}
    }
    env["TMPDIR"] = str(tmp)
    code = "import os, muckrake; print(os.environ['FTM_MODEL_PATH'])"
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return Path(result.stdout.strip())


def test_the_same_extensions_reuse_one_directory(tmp_path: Path) -> None:
    project, tmp = tmp_path / "project", tmp_path / "tmp"
    (project / "ftm_schema_ext").mkdir(parents=True)
    tmp.mkdir()
    extension = project / "ftm_schema_ext" / "Extra.yaml"
    extension.write_text(EXTENSION.format(prop="first"))

    first = _model_path(project, tmp)
    assert _model_path(project, tmp) == first
    assert (first / "Extra.yaml").read_text() == extension.read_text()
    assert (first / "Thing.yaml").is_file()
    assert [p.name for p in tmp.iterdir()] == [first.name]

    # A changed extension is a different model, in a directory of its own.
    extension.write_text(EXTENSION.format(prop="second"))
    second = _model_path(project, tmp)
    assert second != first
    assert sorted(p.name for p in tmp.iterdir()) == sorted([first.name, second.name])
