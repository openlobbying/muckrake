from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from muckrake.settings import ARTIFACT_PATH

COPY_CHUNK = 16 * 1024 * 1024


@dataclass
class StoredArtifact:
    storage_backend: str
    storage_key: str
    absolute_path: Path
    sha256: str
    size_bytes: int


class ArtifactExistsError(FileExistsError):
    """A write to a storage key that already holds an artifact."""

    def __init__(self, storage_key: str, path: Path):
        super().__init__(
            f"Artifact {storage_key!r} already exists at {path}. Artifacts are never "
            "overwritten. Keys are made from run and release IDs, so this usually means "
            "the working database was reset while the artifact directory "
            "(MUCKRAKE_ARTIFACT_PATH) was kept: move the old artifacts aside, or point "
            "MUCKRAKE_ARTIFACT_PATH at a new directory."
        )
        self.storage_key = storage_key
        self.path = path


class LocalArtifactStore:
    """Artifacts as files under ``root``, one per storage key.

    Artifacts are immutable: once a key is written, the store refuses to write it
    again, even with the same content. Runs and releases record an artifact's
    checksum and, once releases reference their input runs (#92), a kept release
    reads a run's pack in place, so an overwritten key would silently change data
    that's meant to be fixed. No caller writes a key twice on purpose (keys are
    made from fresh run and release IDs), so a second write is a bug, such as IDs
    reused after the working database was reset, and fails loudly.
    """

    storage_backend = "local"

    def __init__(self, root: Path = ARTIFACT_PATH):
        self.root = root

    def resolve_path(self, storage_key: str) -> Path:
        return self.root / storage_key

    def delete(self, storage_key: str) -> bool:
        """Delete an artifact, and the directories it leaves empty, up to the root.

        Only ``artifact-prune`` deletes artifacts, and only ones nothing needs (see
        ``muckrake.prune``). Returns False if the file was already gone.
        """
        path = self.resolve_path(storage_key)
        existed = path.exists()
        path.unlink(missing_ok=True)
        for parent in path.parents:
            if parent == self.root or not parent.is_relative_to(self.root):
                break
            try:
                parent.rmdir()
            except OSError:  # not empty: other artifacts of the run, or files we don't know
                break
        return existed

    def exists(self, storage_key: str) -> bool:
        return self.resolve_path(storage_key).exists()

    def new_path(self, storage_key: str) -> Path:
        """The path to write a new artifact to, for callers that write in place.

        Raises ``ArtifactExistsError`` if the key is taken. Open the path with an
        exclusive mode (``"x"`` or ``"xb"``), so that a file created in between
        fails too instead of being overwritten.
        """
        path = self.resolve_path(storage_key)
        if path.exists():
            raise ArtifactExistsError(storage_key, path)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def describe(self, storage_key: str) -> StoredArtifact:
        """Describe an artifact already written in place under ``storage_key``."""
        path = self.resolve_path(storage_key)
        return StoredArtifact(
            storage_backend=self.storage_backend,
            storage_key=storage_key,
            absolute_path=path,
            sha256=file_sha256(path),
            size_bytes=path.stat().st_size,
        )

    def put_file(self, source_path: Path, storage_key: str, move: bool = False) -> StoredArtifact:
        """Copy a file in, or with ``move`` link it into place and remove the source.

        A file from ``temp_dir()`` is on the store's filesystem, so a move writes
        nothing again. Either way a taken key is refused: the link fails if the
        target exists, where a rename would replace it.
        """
        if move:
            target = self.new_path(storage_key)
            try:
                os.link(source_path, target)
            except FileExistsError:
                raise ArtifactExistsError(storage_key, target) from None
            source_path.unlink()
        else:
            with source_path.open("rb") as source:
                self._write_new(
                    storage_key, lambda out: shutil.copyfileobj(source, out, COPY_CHUNK)
                )
        return self.describe(storage_key)

    def temp_dir(self, prefix: str) -> Path:
        """A new temporary directory inside the store, for files that will be moved
        in. The system's temporary directory may be a small RAM disk."""
        parent = self.root / "tmp"
        parent.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=prefix, dir=parent))

    def put_bytes(self, data: bytes, storage_key: str) -> StoredArtifact:
        self._write_new(storage_key, lambda out: out.write(data))
        return self.describe(storage_key)

    def put_json(self, payload: dict[str, Any], storage_key: str) -> StoredArtifact:
        data = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        return self.put_bytes(data, storage_key)

    def _write_new(self, storage_key: str, write: Callable[[BinaryIO], object]) -> None:
        path = self.new_path(storage_key)
        try:
            out: BinaryIO = path.open("xb")
        except FileExistsError:
            raise ArtifactExistsError(storage_key, path) from None
        try:
            with out:
                write(out)
        except BaseException:
            # The file is ours (exclusive create): don't leave half an artifact behind.
            path.unlink(missing_ok=True)
            raise


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def get_artifact_store() -> LocalArtifactStore:
    return LocalArtifactStore()
