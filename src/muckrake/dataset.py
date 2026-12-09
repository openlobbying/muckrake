import logging
import os
import shutil
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from datapatch import Lookup, get_lookups
from followthemoney import Dataset as FTMDataset
from followthemoney.statement import Statement
from followthemoney.statement.entity import StatementEntity
from lxml.html import HtmlElement
from nomenklatura.cache import Cache
from nomenklatura.db import Session, make_session
from nomenklatura.judgement import Judgement
from nomenklatura.resolver import Resolver
from org_id import make_hashed_id, make_org_id

import muckrake.db  # noqa: F401  (gives org-ids precedence as canonical IDs)
from muckrake.entity import CrawlEntity
from muckrake.extract.fetch import fetch_file, fetch_html, fetch_json, fetch_text
from muckrake.observations import Observations
from muckrake.settings import DATA_PATH, SQL_URI
from muckrake.strict import HashSource, SourceChanged, content_hash, unmapped_fields
from muckrake.timestamps import FirstSeen
from muckrake.units import UnitLedger, UnitRecord

# How much of a value a warning quotes: enough to recognise it in the source.
QUOTE_LENGTH = 200


def load_raw_config(path: Path) -> dict[str, Any]:
    import yaml

    with path.open("r") as fh:
        return yaml.safe_load(fh) or {}


def get_dataset_config(data: dict[str, Any]) -> dict[str, Any]:
    return data.get("dataset", data)


def get_dataset_path(name: str) -> Path:
    return DATA_PATH / "datasets" / name


def list_dataset_roots() -> list[Path]:
    roots: list[Path] = []

    def add_root(path: Path) -> None:
        resolved = path.expanduser().resolve()
        if resolved in roots or not resolved.is_dir():
            return
        roots.append(resolved)

    raw_paths = os.getenv("MUCKRAKE_DATASET_PATHS")
    if raw_paths:
        for raw_path in raw_paths.split(os.pathsep):
            raw_path = raw_path.strip()
            if raw_path:
                add_root(Path(raw_path))

    add_root(Path.cwd() / "datasets")
    return roots


def resolve_dataset_root(config_path: Path) -> Path | None:
    resolved_config = config_path.resolve()

    for root in list_dataset_roots():
        try:
            resolved_config.relative_to(root)
            return root
        except ValueError:
            continue

    for parent in resolved_config.parents:
        if parent.name == "datasets":
            return parent
    return None


def clear_dataset(name: str):
    """Delete all data associated with a dataset."""
    path = get_dataset_path(name)
    if path.exists():
        logging.getLogger(__name__).info(f"Clearing dataset data: {name}")
        shutil.rmtree(path)


def load_config(path: Path) -> FTMDataset:
    """Load a dataset configuration from a file path."""
    return FTMDataset.make(get_dataset_config(load_raw_config(path)))


# Who records the judgements of ``Dataset.rekey``.
REKEY_USER = "muckrake/rekey"


class Dataset:
    """A runner context for a specific data source."""

    def __init__(
        self,
        config_path: Path,
        writer: Any,
        timestamps: FirstSeen | Mapping[str, str] | None = None,
        units: UnitLedger | None = None,
    ):
        self._data = load_raw_config(config_path)
        config = get_dataset_config(self._data)
        self.ftm = FTMDataset.make(config)
        self.name = self.ftm.name
        self.prefix = config.get("prefix", self.name)

        self.writer = writer
        self.units = units or UnitLedger(None)
        self._unit_statements: list[Statement] | None = None
        self._unit_warnings: list[dict[str, Any]] | None = None
        if isinstance(timestamps, FirstSeen):
            self.timestamps = timestamps
        else:
            self.timestamps = FirstSeen.from_items((timestamps or {}).items())
        # Naive UTC, as first_seen, last_seen and the observations store keep times.
        self.run_time = datetime.now(UTC).replace(tzinfo=None).isoformat()

        # Standardize where resources are kept
        self.data_path = get_dataset_path(self.name)
        self.resources_path = self.data_path / "resources"
        self.log = logging.getLogger(self.name)
        self._session: Session | None = None
        self._cache: Cache | None = None
        self._resolver: Resolver[Any] | None = None
        self._observations = Observations(self.name, self._working_session)

    def _working_session(self) -> Session:
        # One working-database session for the whole run, shared by the HTTP cache
        # and observations (on SQLite, a second connection couldn't write while one
        # holds the write lock), and committed by close().
        if self._session is None:
            self._session = make_session(SQL_URI)
        return self._session

    @property
    def cache(self) -> Cache:
        if self._cache is None:
            self._cache = Cache(self._working_session(), self.ftm, create=True)
        return self._cache

    @property
    def lookups(self) -> dict[str, Lookup]:
        """Load datapatch lookups from config (cached after first access)."""
        if not hasattr(self, "_lookups_cache"):
            config = self._data.get("lookups", {})
            self._lookups_cache: dict[str, Lookup] = get_lookups(config)
        return self._lookups_cache

    def lookup(self, lookup_name: str, value: Any):
        """Convenience method to apply a lookup, returning the result object or None."""
        if lookup_name not in self.lookups:
            return None
        return self.lookups[lookup_name].match(value)

    def make(self, schema: str) -> CrawlEntity:
        """Create an entity tied to this dataset.

        Values the entity can't keep (rejected by their property type, or longer
        than its ``max_length``) are recorded with ``warn_incomplete``; see
        ``CrawlEntity``.
        """
        return CrawlEntity(self.ftm, {"schema": schema}, runner=self)

    def make_id(self, *parts: Any, reg_nr: Any | None = None, register: str | None = None) -> str:
        """Create a stable ID, preferring a structured org-id if reg_nr is provided."""
        if reg_nr:
            if not register:
                raise ValueError("Mapping an org-id requires a 'register' (e.g. 'GB-COH')")
            org_id = make_org_id(reg_nr, register=register)
            if org_id:
                return org_id

        return make_hashed_id(self.prefix, *parts)

    def emit(self, entity: StatementEntity):
        """Write entity statements to the output stream with timestamps."""
        for stmt in entity.statements:
            stmt_id = stmt.id
            if stmt_id:
                stmt.first_seen = self.timestamps.get(stmt_id, self.run_time)
            else:
                stmt.first_seen = self.run_time
            stmt.last_seen = self.run_time
            if self._unit_statements is not None:
                self._unit_statements.append(stmt)
            else:
                self.writer.write(stmt)

    def run_unit(self, key: str, func: Callable[..., object], *args: Any, **kwargs: Any) -> bool:
        """Run one independently retryable unit of work, e.g. one source file.

        Statements emitted inside ``func`` are written only if it returns. If it
        raises, the unit is recorded as failed, nothing from it is written, and
        the crawl carries on; the run then finishes as ``partial``. Units carried
        over by ``crawl --retry-failed`` are skipped. Returns whether the unit's
        statements are in the pack.
        """
        if key in self.units.carried:
            return True
        if self._unit_statements is not None:
            raise RuntimeError(f"Unit {key!r} started inside another unit")
        self._unit_statements = []
        self._unit_warnings = []
        self._observations.start_unit()
        try:
            func(*args, **kwargs)
        except Exception as exc:
            self._observations.discard_unit()
            error = f"{type(exc).__name__}: {exc}"
            self.log.warning("Unit failed: %s: %s", key, error)
            self.units.add(UnitRecord(key, "failed", error=error, warnings=self._unit_warnings))
            return False
        finally:
            statements, self._unit_statements = self._unit_statements, None
            warnings, self._unit_warnings = self._unit_warnings, None
        start = self.units.position()
        for stmt in statements:
            self.writer.write(stmt)
        self._observations.keep_unit()
        record = UnitRecord(key, "succeeded", start, self.units.position(), warnings=warnings)
        self.units.add(record)
        return True

    def warn_incomplete(self, reason: str, **context: Any) -> None:
        """Record a known gap in this crawl's output, e.g. a pagination cap was hit.

        The run finishes as ``partial`` and the warning is counted by ``reason`` in
        its stats and summary, so the gap is never silent. Keep ``reason`` a fixed
        phrase and put specifics (URLs, counts) in JSON-serialisable ``context``.
        """
        warning = {"reason": reason, **context}
        self.log.warning("Incomplete: %s %s", reason, context)
        if self._unit_warnings is not None:
            self._unit_warnings.append(warning)
        else:
            self.units.warnings.append(warning)

    def observe_item(self, key: str, seen: datetime | None = None) -> datetime | None:
        """Return when the source's record ``key`` was first seen in this dataset.

        Use it to date a record (a listing, a registration) where the source doesn't.
        ``key`` is the source's own ID for the record, never the FtM entity ID, so
        the date survives changes to how entity IDs are made. A record dropped from
        the source keeps its first sighting.

        Returns None for a record that was already in the source at the dataset's
        first observation (its baseline): it was there before we looked, so when it
        appeared is unknown. Otherwise returns the time of the run that first saw
        it (``seen`` for a backfill; see ``muckrake.observations``). Observations
        made in a unit that fails are dropped, like its statements.
        """
        return self._observe(key, "", seen)

    def observe_content(
        self, key: str, checksum: str, seen: datetime | None = None
    ) -> datetime | None:
        """Return when the source's record ``key`` was first seen with its current content.

        Use it to date a record's last change where the source doesn't. Compute
        ``checksum`` from the record's source content the same way on every run:
        changing what it covers makes every record look changed. Content that goes
        A -> B -> A dates from the second A. Returns None for content that was
        already in the source at the dataset's baseline (see ``observe_item``).
        """
        if not checksum:
            raise ValueError("Observation checksum must not be empty")
        return self._observe(key, checksum, seen)

    def _observe(self, key: str, checksum: str, seen: datetime | None) -> datetime | None:
        when = datetime.fromisoformat(self.run_time) if seen is None else seen
        return self._observations.observe(key, checksum, when)

    def audit_data(
        self, record: Mapping[Any, Any], /, ignore: Collection[str] = (), **context: Any
    ) -> None:
        """Warn about every field a crawler left unmapped in a source record.

        Pop each field from the record as you map it, then audit the remainder:
        each non-empty field still in it is recorded as an "unmapped source
        field" completeness warning, so a field the source adds later is
        noticed instead of dropped. ``ignore`` lists the fields deliberately
        left out of scope (dotted paths reach into nested records), and doubles
        as the record of that decision. Pass ``context`` (a record ID, a URL)
        to find the record again.
        """
        for field, value in unmapped_fields(record, ignore):
            text = value if isinstance(value, str) else repr(value)
            self.warn_incomplete(
                "unmapped source field", field=field, value=text[:QUOTE_LENGTH], **context
            )

    def assert_hash(
        self,
        source: HashSource,
        expected: str,
        /,
        text_only: bool = False,
        raise_exc: bool = False,
        **context: Any,
    ) -> bool:
        """Check that a source a crawler was fitted to by hand hasn't changed.

        Hashes ``source`` (text, bytes, a file ``Path`` or an lxml element; see
        ``content_hash``, and ``text_only`` for elements) and compares it with
        ``expected``, the SHA-256 of the version a maintainer reviewed. On a
        mismatch it records a "source changed" completeness warning and returns
        False, or raises ``SourceChanged`` with ``raise_exc`` when carrying on
        would emit wrong data. Watch the smallest part of the source whose
        change needs action, so the warning isn't noise.
        """
        actual = content_hash(source, text_only=text_only)
        if actual == expected:
            return True
        if isinstance(source, Path):
            context = {"path": str(source), **context}
        if raise_exc:
            details = "".join(f", {key}={value}" for key, value in context.items())
            raise SourceChanged(f"source changed: expected {expected}, got {actual}{details}")
        self.warn_incomplete("source changed", expected=expected, actual=actual, **context)
        return False

    def fetch_resource(self, name: str, url: str, cache_days: int | None = None, **kwargs: Any):
        """Download a file into the dataset's ``resources/`` folder, or reuse it.

        Without ``cache_days`` a downloaded file is kept for ever, so pass it for
        a URL whose content changes; see ``fetch_file``.
        """

        try:
            return fetch_file(
                url, name, data_path=self.resources_path, cache_days=cache_days, **kwargs
            )
        except Exception as e:
            self.log.error(f"Failed to fetch resource {url}: {e}")
            raise

    def fetch_text(self, url: str, cache_days: int | None = None, **kwargs: Any) -> str | None:
        """Fetch text from a URL, optionally cached."""
        return fetch_text(url, cache=self.cache, cache_days=cache_days, **kwargs)

    def fetch_json(self, url: str, cache_days: int | None = None, **kwargs: Any) -> Any:
        """Fetch JSON from a URL, optionally cached."""
        return fetch_json(url, cache=self.cache, cache_days=cache_days, **kwargs)

    def fetch_html(self, url: str, cache_days: int | None = None, **kwargs: Any) -> HtmlElement:
        """Fetch HTML from a URL, optionally cached."""
        return fetch_html(url, cache=self.cache, cache_days=cache_days, **kwargs)

    def rekey(self, old_id: str, new_id: str) -> None:
        """Record that ``old_id`` and ``new_id`` are one entity, after a change to
        how the crawler makes its IDs.

        A positive judgement by ``muckrake/rekey`` in the working database's
        resolver joins them, so links to the old ID, and judgements made against
        it, reach the new one. Call it once for each changed ID in the crawl that
        ships the new recipe, then remove the call: the judgement stays (see
        org-id's docs/entity-ids.md). It does nothing if the two are already one cluster,
        and fails if a judgement keeps them apart. Committed with the crawl, by
        ``close()``.
        """
        if self._resolver is None:
            self._resolver = Resolver(self._working_session(), create=True)
            self._resolver.load_into_memory()
        resolver = self._resolver
        if resolver.get_canonical(old_id) == resolver.get_canonical(new_id):
            return
        if not resolver.check_candidate(old_id, new_id):
            raise ValueError(f"Can't rekey {old_id} as {new_id}: a judgement keeps them apart")
        resolver.decide(old_id, new_id, Judgement.POSITIVE, user=REKEY_USER)

    def close(self) -> None:
        """Close the dataset and commit its cached responses, observations and rekeys."""
        if self._session is not None:
            self._session.commit()
            self._session = None
            self._cache = None
            self._resolver = None


def find_datasets(name: str | None = None) -> list[Path]:
    """Find dataset config files across configured dataset roots.

    Args:
        name: Dataset name as defined in config (e.g., 'gb_political_finance').
              If None, finds all datasets recursively.
    """
    configs: list[Path] = []
    for datasets_root in list_dataset_roots():
        for ext in ["yml", "yaml"]:
            configs.extend(datasets_root.glob(f"**/config.{ext}"))

    if name:
        # Search through all configs to find the one with matching name
        for config in configs:
            try:
                ds = load_config(config)
                if ds.name == name:
                    return [config]
            except Exception as e:
                logging.getLogger(__name__).warning(f"Failed to load config {config}: {e}")
                continue
        return []

    unique_configs = sorted({config.resolve() for config in configs})
    return unique_configs


def list_datasets() -> list[FTMDataset]:
    """Load all dataset configurations."""
    return [load_config(p) for p in find_datasets()]


def list_dataset_names() -> list[str]:
    """Get names of all datasets."""
    return [ds.name for ds in list_datasets()]
