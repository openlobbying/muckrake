"""Wall and CPU time of a command's phases, for its log and its run or release stats."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

log = logging.getLogger(__name__)


class PhaseTimer:
    """Times the phases of one command (``crawl``, ``release-publish``, ...).

    Each phase records its wall time and this process's CPU time. When a phase
    waits on the database, the gap between the two is time spent outside Python,
    which is what tells a slow Postgres step from slow Python. A phase entered
    more than once (one per dataset, say) adds up.
    """

    def __init__(self, command: str) -> None:
        self.command = command
        self.phases: dict[str, dict[str, float]] = {}
        self._wall = time.perf_counter()
        self._cpu = time.process_time()

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        wall, cpu = time.perf_counter(), time.process_time()
        try:
            yield
        finally:
            wall = time.perf_counter() - wall
            cpu = time.process_time() - cpu
            totals = self.phases.setdefault(name, {"seconds": 0.0, "cpu_seconds": 0.0})
            totals["seconds"] += wall
            totals["cpu_seconds"] += cpu
            log.info("%s: %s took %.1f s (%.1f s CPU)", self.command, name, wall, cpu)

    def stats(self) -> dict[str, dict[str, float]]:
        """Every phase so far and the command's total, in seconds, for ``stats_json``."""
        total = {
            "seconds": time.perf_counter() - self._wall,
            "cpu_seconds": time.process_time() - self._cpu,
        }
        return {
            name: {key: round(value, 3) for key, value in values.items()}
            for name, values in {**self.phases, "total": total}.items()
        }
