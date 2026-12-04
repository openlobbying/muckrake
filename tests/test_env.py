from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_env_file_reaches_nomenklatura_settings(tmp_path: Path) -> None:
    # nomenklatura reads its settings once, when imported, and the CLI imports it
    # before muckrake.settings. .env must be loaded by then (#119).
    (tmp_path / ".env").write_text("NOMENKLATURA_DUCKDB_MEMORY=123\n")
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"MUCKRAKE_ENV_FILE", "NOMENKLATURA_DUCKDB_MEMORY", "ENVIRONMENT"}
    }
    code = "import muckrake.cli; from nomenklatura import settings; print(settings.DUCKDB_MEMORY)"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "123"
