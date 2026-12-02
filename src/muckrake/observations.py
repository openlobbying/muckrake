"""Observations: date a dataset's records by when the source first listed them.

Statement ``first_seen`` dates are keyed on statement IDs, so they reset whenever an
entity's ID recipe or a value's cleaning changes, and a record that was in the source
before the first crawl gets that crawl's date as if it were new. Observations are
keyed on the source's own record ID (``key``) instead, and optionally on a checksum
of the record's content, for sources that publish no dates of their own: a list that
drops entries silently, a register that never says when an officer changed.

The ``observations`` table in the working database keeps one row per stretch of
time over which a record kept the same content (an "episode"): its ``first_seen``
and ``last_seen`` times. Key-only observations (``observe_item``) use the checksum
``""`` and have a single episode. The rules:

- The dataset's first observation sets its baseline (a row with ``key = ""``).
  A record first seen at the baseline was already in the source when we started
  looking, so its date is unknown: ``None``, never the baseline's date.
- A new content starts a new episode, so content that changes A -> B -> A starts
  again at the second A, and a "last changed" date never moves backwards.
- Observations take an explicit ``seen`` time, so archived snapshots (Wayback
  captures, old register files) can be replayed oldest first. The baseline is then
  the earliest ``seen``. Replaying history that is already recorded (a crawler that
  replays its archive on every run) changes nothing and returns the same dates as
  the first time. An observation that contradicts recorded history (older than
  the baseline, or a content at a time the record had another) raises: the
  history has to be rebuilt by deleting the dataset's rows and replaying it all.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from nomenklatura.db import Session
from sqlalchemy import MetaData, select

from muckrake.db import ensure_observations_schema, get_observations_table

# The key (and checksum) of the row that records a dataset's baseline. Observed
# keys must not be empty, so it can't clash with one.
BASELINE_KEY = ""


@dataclass
class Episode:
    """A stretch of time over which a record kept the same checksum."""

    checksum: str
    first_seen: datetime
    last_seen: datetime
    stored: bool = False  # whether the row is in the database yet
    dirty: bool = False  # whether it changed in the current unit and awaits writing


def utc_naive(seen: datetime) -> datetime:
    """Store times as naive UTC, like the run time (``Dataset.run_time``)."""
    if seen.tzinfo is None:
        return seen
    return seen.astimezone(UTC).replace(tzinfo=None)


def advance(
    episodes: list[Episode], key: str, checksum: str, seen: datetime
) -> tuple[datetime, Episode | None]:
    """Apply one observation to one track of a record's episodes (key-only or content).

    Returns when the record was first seen with ``checksum`` (as of ``seen``), and the
    episode to write: a new one, one whose ``last_seen`` moved on, or None.
    """
    if not episodes:
        return seen, Episode(checksum, seen, seen)
    # Episodes of a track never overlap, and a new one starts only after the latest
    # one's last observation, so the latest is unique.
    latest = max(episodes, key=lambda e: e.last_seen)
    if seen > latest.last_seen:
        if latest.checksum == checksum:
            latest.last_seen = seen
            return latest.first_seen, latest
        return seen, Episode(checksum, seen, seen)
    # At or before the latest observation: a replay of history already recorded.
    for episode in episodes:
        if episode.checksum == checksum and episode.first_seen <= seen <= episode.last_seen:
            return episode.first_seen, None
    raise ValueError(
        f"Observation of {key!r} at {seen.isoformat()} contradicts its recorded history "
        f"(last observed at {latest.last_seen.isoformat()}): replay observations oldest "
        "first, and observe each record once per time with one checksum. To add older "
        "history, delete the dataset's observations and replay all of it."
    )


class Observations:
    """One dataset's observations, read and written through the crawl's session.

    Inside a unit of work (``start_unit``), changes are held in memory and written
    only if the unit succeeds (``keep_unit``), so a failed unit records nothing, as it
    emits nothing. Outside a unit they're written straight away. Either way they are
    committed with the session, when the crawl closes the dataset.
    """

    def __init__(self, dataset: str, session: Callable[[], Session]):
        self.dataset = dataset
        self._get_session = session
        self._table = get_observations_table(MetaData())
        self._schema_ready = False
        self._baseline: datetime | None = None
        self._baseline_loaded = False
        # The current unit's records (all episodes of each key it touched) and, if
        # it's the dataset's first observation, the baseline it would set.
        self._unit: dict[str, list[Episode]] | None = None
        self._unit_baseline: datetime | None = None

    @property
    def _session(self) -> Session:
        session = self._get_session()
        if not self._schema_ready:
            # On the session's own connection: on SQLite, a second connection
            # couldn't write while this one holds the database's write lock.
            ensure_observations_schema(session.connection)
            self._schema_ready = True
        return session

    def observe(self, key: str, checksum: str, seen: datetime) -> datetime | None:
        """Record that ``key`` was seen with ``checksum`` at ``seen``; return when it was
        first seen with it, or None if that was at the dataset's baseline."""
        if not key:
            raise ValueError("Observation key must not be empty")
        seen = utc_naive(seen)
        baseline = self._check_baseline(seen)
        episodes = self._episodes(key)
        track = [e for e in episodes if (e.checksum == "") == (checksum == "")]
        first_seen, changed = advance(track, key, checksum, seen)
        if changed is not None:
            if not any(e is changed for e in episodes):
                episodes.append(changed)
            if self._unit is None:
                self._write(key, changed)
            else:
                changed.dirty = True
        return None if first_seen <= baseline else first_seen

    def _check_baseline(self, seen: datetime) -> datetime:
        """Return the dataset's baseline, setting it to ``seen`` if there is none."""
        if not self._baseline_loaded:
            table = self._table
            query = select(table.c.first_seen).where(
                table.c.dataset == self.dataset, table.c.key == BASELINE_KEY
            )
            self._baseline = self._session.execute(query).scalar()
            self._baseline_loaded = True
        baseline = self._baseline or self._unit_baseline
        if baseline is None:
            if self._unit is None:
                self._write_baseline(seen)
            else:
                self._unit_baseline = seen
            return seen
        if seen < baseline:
            raise ValueError(
                f"Observation at {seen.isoformat()} is older than the baseline of "
                f"{self.dataset} ({baseline.isoformat()}): replay observations oldest "
                "first. To add older history, delete the dataset's observations and "
                "replay all of it."
            )
        return baseline

    def _episodes(self, key: str) -> list[Episode]:
        """The key's episodes; inside a unit, as the unit has changed them so far."""
        if self._unit is None:
            return self._load(key)
        if key not in self._unit:
            self._unit[key] = self._load(key)
        return self._unit[key]

    def _load(self, key: str) -> list[Episode]:
        table = self._table
        query = select(table.c.checksum, table.c.first_seen, table.c.last_seen).where(
            table.c.dataset == self.dataset, table.c.key == key
        )
        rows = self._session.execute(query).all()
        return [Episode(r.checksum, r.first_seen, r.last_seen, stored=True) for r in rows]

    def _write_baseline(self, seen: datetime) -> None:
        values = {"dataset": self.dataset, "key": BASELINE_KEY, "checksum": ""}
        self._session.execute(
            self._table.insert().values(**values, first_seen=seen, last_seen=seen)
        )
        self._baseline = seen

    def _write(self, key: str, episode: Episode) -> None:
        table = self._table
        if episode.stored:
            stmt = (
                table.update()
                .where(
                    table.c.dataset == self.dataset,
                    table.c.key == key,
                    table.c.checksum == episode.checksum,
                    table.c.first_seen == episode.first_seen,
                )
                .values(last_seen=episode.last_seen)
            )
            self._session.execute(stmt)
        else:
            self._session.execute(
                table.insert().values(
                    dataset=self.dataset,
                    key=key,
                    checksum=episode.checksum,
                    first_seen=episode.first_seen,
                    last_seen=episode.last_seen,
                )
            )
            episode.stored = True
        episode.dirty = False

    def start_unit(self) -> None:
        self._unit = {}
        self._unit_baseline = None

    def keep_unit(self) -> None:
        """Write the changes the current unit made."""
        unit, baseline = self._unit, self._unit_baseline
        self.discard_unit()
        if baseline is not None:
            self._write_baseline(baseline)
        for key, episodes in (unit or {}).items():
            for episode in episodes:
                if episode.dirty:
                    self._write(key, episode)

    def discard_unit(self) -> None:
        """Drop the changes the current unit made."""
        self._unit = None
        self._unit_baseline = None
