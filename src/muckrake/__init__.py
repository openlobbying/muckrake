import hashlib
import importlib.util
import os
import shutil
import tempfile
from pathlib import Path

from muckrake.env import find_env_file, load_env_file


def _load_env() -> None:
    # Load .env first, before anything imports followthemoney or nomenklatura:
    # both read their settings from the environment once, when imported, so
    # NOMENKLATURA_* and FTM_* values loaded later are ignored. It also has to
    # precede _configure_ftm_model_path(), which reads MUCKRAKE_FTM_SCHEMA_PATHS.
    if os.getenv("ENVIRONMENT") == "production":
        return
    env_file = find_env_file()
    if env_file is not None:
        load_env_file(env_file)


def _iter_extension_dirs() -> list[Path]:
    dirs: list[Path] = []

    raw_paths = os.getenv("MUCKRAKE_FTM_SCHEMA_PATHS")
    if raw_paths:
        for raw_path in raw_paths.split(os.pathsep):
            raw_path = raw_path.strip()
            if not raw_path:
                continue
            path = Path(raw_path).expanduser().resolve()
            if path.is_dir() and path not in dirs:
                dirs.append(path)

    cwd_dir = (Path.cwd() / "ftm_schema_ext").resolve()
    if cwd_dir.is_dir() and cwd_dir not in dirs:
        dirs.append(cwd_dir)

    return dirs


def _find_followthemoney_schema_dir() -> Path | None:
    spec = importlib.util.find_spec("followthemoney")
    if spec is None or spec.origin is None:
        return None
    schema_dir = Path(spec.origin).resolve().parent / "schema"
    if not schema_dir.is_dir():
        return None
    return schema_dir


def _configure_ftm_model_path() -> None:
    if os.getenv("FTM_MODEL_PATH"):
        return

    schema_dir = _find_followthemoney_schema_dir()
    extension_dirs = _iter_extension_dirs()
    if schema_dir is None or not extension_dirs:
        return

    # The merged model's files by name: FtM's, then each extension's, a later file
    # replacing an earlier one of the same name.
    files = {path.name: path for path in schema_dir.iterdir() if path.is_file()}
    for extension_dir in extension_dirs:
        for pattern in ("*.yaml", "*.yml"):
            for extension in sorted(extension_dir.glob(pattern)):
                files[extension.name] = extension

    # Every process imports muckrake, so the directory is named after what it holds
    # and reused: the same model is merged once, not once per process.
    digest = hashlib.sha256()
    for name, path in sorted(files.items()):
        digest.update(name.encode() + b"\0" + path.read_bytes() + b"\0")
    merged_dir = Path(tempfile.gettempdir()) / f"muckrake-ftm-model-{digest.hexdigest()[:16]}"
    if not merged_dir.is_dir():
        # Built aside and renamed into place, so a process starting at the same
        # time never reads a half-copied model.
        building = Path(tempfile.mkdtemp(prefix=f"{merged_dir.name}-", dir=merged_dir.parent))
        for name, path in files.items():
            shutil.copy2(path, building / name)
        try:
            building.rename(merged_dir)
        except OSError:
            # Another process got there first.
            shutil.rmtree(building)
            if not merged_dir.is_dir():
                raise

    os.environ["FTM_MODEL_PATH"] = str(merged_dir)


_load_env()
_configure_ftm_model_path()


def hello() -> str:
    return "Hello from muckrake!"
