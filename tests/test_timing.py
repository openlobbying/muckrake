from __future__ import annotations

import time

import pytest

from muckrake.timing import PhaseTimer


def test_repeated_phases_add_up_and_total_covers_them():
    timer = PhaseTimer("test")
    for _ in range(2):
        with timer.phase("work"):
            time.sleep(0.01)

    stats = timer.stats()
    assert set(stats) == {"work", "total"}
    assert stats["work"]["seconds"] >= 0.02
    # Sleeping uses no CPU, which is how waiting on the database shows up.
    assert stats["work"]["cpu_seconds"] < stats["work"]["seconds"]
    assert stats["total"]["seconds"] >= stats["work"]["seconds"]


def test_a_failed_phase_is_still_recorded():
    timer = PhaseTimer("test")
    with pytest.raises(ValueError), timer.phase("broken"):
        raise ValueError("boom")
    assert "broken" in timer.stats()
