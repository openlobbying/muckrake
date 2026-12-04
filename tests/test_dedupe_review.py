"""The web review's pair and cluster queues: locks, skips and judgements.

The review runs against the test suite's SQLite working DB. Time is a fake clock
patched into both modules, and the entity view is a stand-in that knows every ID
(except those in ``missing``), so the tests need no published DB.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from followthemoney import model
from followthemoney.proxy import EntityProxy
from nomenklatura.judgement import Judgement
from sqlalchemy import text

from muckrake.db import open_resolver
from muckrake.dedupe import cluster, review
from muckrake.dedupe.cluster import (
    SKIP_TTL,
    get_next_dedupe_cluster,
    record_dedupe_cluster_judgement,
    skip_dedupe_cluster,
)
from muckrake.dedupe.review import (
    LOCK_TTL,
    DedupeLockError,
    _resolve_user_label,
    get_lock_engine,
    get_next_dedupe_candidate,
    record_dedupe_judgement,
)

SECOND = timedelta(seconds=1)


def test_judgement_user_label_has_no_built_in_prefix():
    assert _resolve_user_label("u1", None, None) == "u1"
    assert _resolve_user_label("u1", " Ada ", None) == "u1:Ada"


def test_judgement_user_label_uses_caller_prefix():
    assert _resolve_user_label("u1", "Ada", "myapp") == "myapp:u1:Ada"
    assert _resolve_user_label("u1", "", "myapp") == "myapp:u1"


@dataclass
class Clock:
    now: datetime

    def advance(self, delta: timedelta) -> None:
        self.now += delta


@dataclass
class FakeView:
    missing: set[str] = field(default_factory=set)

    def get_entity(self, entity_id: str) -> EntityProxy | None:
        if entity_id in self.missing:
            return None
        entity = model.make_entity("Company")
        entity.id = entity_id
        return entity


def _clear_review_tables() -> None:
    with get_lock_engine().begin() as conn:
        for table in ("resolver", "resolver_lock", "resolver_cluster_skip"):
            conn.execute(text(f"DELETE FROM {table}"))


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock(datetime(2026, 12, 1, 9, 0, tzinfo=UTC))
    # cluster.py imports _utc_now by name, so both modules need the fake.
    monkeypatch.setattr(review, "_utc_now", lambda: clock.now)
    monkeypatch.setattr(cluster, "_utc_now", lambda: clock.now)
    return clock


@pytest.fixture
def view(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeView]:
    view = FakeView()
    for module in (review, cluster):
        monkeypatch.setattr(module, "get_view", lambda: view)
        monkeypatch.setattr(module, "serialize_view_entity", lambda ent: {"id": ent.id})
    _clear_review_tables()
    yield view
    _clear_review_tables()


def _suggest(*pairs: tuple[str, str, float]) -> None:
    with open_resolver() as resolver:
        for left_id, right_id, score in pairs:
            resolver.suggest(left_id, right_id, score, user="test/xref")


def _judgement(left_id: str, right_id: str) -> Judgement:
    with open_resolver() as resolver:
        return resolver.get_judgement(left_id, right_id)


def _held_locks() -> dict[str, str]:
    """Every live pair lock, as ``{pair_key: user_id}``."""
    with get_lock_engine().connect() as conn:
        rows = conn.execute(text("SELECT pair_key, user_id FROM resolver_lock"))
        return {row.pair_key: row.user_id for row in rows}


def _pair(payload: dict[str, Any] | None) -> set[str]:
    assert payload is not None
    return {payload["left"]["id"], payload["right"]["id"]}


def _members(payload: dict[str, Any] | None) -> set[str]:
    assert payload is not None
    return {member["entity"]["id"] for member in payload["members"]}


def _locked_pairs(payload: dict[str, Any] | None) -> set[frozenset[str]]:
    assert payload is not None
    return {frozenset((p["left_id"], p["right_id"])) for p in payload["locked_pairs"]}


# Pair review (review.py)


def test_a_pair_stays_with_the_reviewer_who_took_it(clock: Clock, view: FakeView) -> None:
    _suggest(("a", "b", 0.9), ("c", "d", 0.8))

    first = get_next_dedupe_candidate("ada")
    assert _pair(first) == {"a", "b"}
    assert first is not None
    assert first["lock_expires_at"] == (clock.now + LOCK_TTL).isoformat()
    assert _pair(get_next_dedupe_candidate("bob")) == {"c", "d"}

    # Asking again returns the pair she holds, and doesn't extend her lock.
    clock.advance(timedelta(minutes=10))
    again = get_next_dedupe_candidate("ada")
    assert _pair(again) == {"a", "b"}
    assert again is not None
    assert again["lock_expires_at"] == first["lock_expires_at"]
    assert get_next_dedupe_candidate("carl") is None


def test_an_expired_pair_lock_passes_to_the_next_reviewer(clock: Clock, view: FakeView) -> None:
    _suggest(("a", "b", 0.9))
    assert _pair(get_next_dedupe_candidate("ada")) == {"a", "b"}

    clock.advance(LOCK_TTL - SECOND)
    assert get_next_dedupe_candidate("bob") is None

    clock.advance(SECOND)
    assert _pair(get_next_dedupe_candidate("bob")) == {"a", "b"}
    assert get_next_dedupe_candidate("ada") is None
    with pytest.raises(DedupeLockError):
        record_dedupe_judgement("a", "b", "positive", "ada")
    assert _judgement("a", "b") == Judgement.NO_JUDGEMENT


def test_a_pair_judgement_needs_the_lock_and_releases_it(clock: Clock, view: FakeView) -> None:
    _suggest(("a", "b", 0.9), ("c", "d", 0.8))
    get_next_dedupe_candidate("ada")

    with pytest.raises(DedupeLockError):
        record_dedupe_judgement("a", "b", "negative", "bob")
    with pytest.raises(ValueError, match="Invalid judgement"):
        record_dedupe_judgement("a", "b", "maybe", "ada")
    assert _judgement("a", "b") == Judgement.NO_JUDGEMENT

    record_dedupe_judgement("b", "a", "negative", "ada", user_name="Ada", user_prefix="app")

    assert _judgement("a", "b") == Judgement.NEGATIVE
    assert _held_locks() == {}
    assert _pair(get_next_dedupe_candidate("ada")) == {"c", "d"}


def test_a_locked_pair_judged_elsewhere_is_refused_and_dropped(
    clock: Clock, view: FakeView
) -> None:
    _suggest(("a", "b", 0.9), ("c", "d", 0.8))
    get_next_dedupe_candidate("ada")
    # Someone judges the pair outside the web review, e.g. in the TUI.
    with open_resolver() as resolver:
        resolver.decide("a", "b", Judgement.NEGATIVE, user="tui")

    with pytest.raises(ValueError, match="already been judged"):
        record_dedupe_judgement("a", "b", "positive", "ada")
    assert _judgement("a", "b") == Judgement.NEGATIVE
    assert _pair(get_next_dedupe_candidate("ada")) == {"c", "d"}


def test_a_pair_with_a_missing_entity_is_passed_over_unlocked(clock: Clock, view: FakeView) -> None:
    _suggest(("a", "b", 0.9), ("c", "d", 0.8))
    view.missing = {"a"}
    assert _pair(get_next_dedupe_candidate("ada")) == {"c", "d"}

    view.missing = set()
    assert _pair(get_next_dedupe_candidate("bob")) == {"a", "b"}


# Cluster review (cluster.py)


def test_two_reviewers_get_different_clusters(clock: Clock, view: FakeView) -> None:
    _suggest(("a", "b", 0.9), ("b", "c", 0.8), ("d", "e", 0.7))

    ada = get_next_dedupe_cluster("ada")
    assert _members(ada) == {"a", "b", "c"}
    assert _locked_pairs(ada) == {frozenset("ab"), frozenset("bc")}
    bob = get_next_dedupe_cluster("bob")
    assert _members(bob) == {"d", "e"}
    assert get_next_dedupe_cluster("carl") is None

    # Each gets the cluster they hold back when they ask again.
    assert _members(get_next_dedupe_cluster("ada")) == {"a", "b", "c"}
    assert _members(get_next_dedupe_cluster("bob")) == {"d", "e"}


def test_a_cluster_is_claimed_whole_or_not_at_all(clock: Clock, view: FakeView) -> None:
    _suggest(("a", "b", 0.9), ("b", "c", 0.95), ("d", "e", 0.7))
    # Ada holds b-c from the pair review; bob's claim on {a, b, c} takes a-b
    # first and must let it go when b-c turns out to be taken.
    assert _pair(get_next_dedupe_candidate("ada")) == {"b", "c"}

    assert _members(get_next_dedupe_cluster("bob")) == {"d", "e"}
    assert _held_locks() == {"b::c": "ada", "d::e": "bob"}
    assert _members(get_next_dedupe_cluster("bob")) == {"d", "e"}


def test_an_expired_cluster_lock_passes_to_another_reviewer(clock: Clock, view: FakeView) -> None:
    _suggest(("a", "b", 0.9), ("b", "c", 0.8))
    ada = get_next_dedupe_cluster("ada")
    assert ada is not None
    assert get_next_dedupe_cluster("bob") is None

    clock.advance(LOCK_TTL)
    assert _members(get_next_dedupe_cluster("bob")) == {"a", "b", "c"}

    # Ada's page still shows the cluster, but she no longer holds it.
    with pytest.raises(DedupeLockError):
        record_dedupe_cluster_judgement(
            ["a", "b", "c"], ["a", "b", "c"], ada["locked_pairs"], "positive", "ada"
        )
    with pytest.raises(DedupeLockError):
        skip_dedupe_cluster(ada["locked_pairs"], "ada")
    assert _judgement("a", "b") == Judgement.NO_JUDGEMENT
    assert set(_held_locks().values()) == {"bob"}


def test_a_cluster_judgement_records_the_selection_and_releases_every_lock(
    clock: Clock, view: FakeView
) -> None:
    _suggest(("a", "b", 0.9), ("b", "c", 0.8), ("d", "e", 0.7))
    ada = get_next_dedupe_cluster("ada")
    assert ada is not None
    members = ["a", "b", "c"]

    with pytest.raises(DedupeLockError):
        record_dedupe_cluster_judgement(members, members, ada["locked_pairs"], "positive", "bob")
    assert _judgement("a", "b") == Judgement.NO_JUDGEMENT

    # Judging a and b apart leaves b-c unjudged, and back in the queue.
    assert (
        record_dedupe_cluster_judgement(members, ["a", "b"], ada["locked_pairs"], "negative", "ada")
        is None
    )
    assert _judgement("a", "b") == Judgement.NEGATIVE
    assert _judgement("b", "c") == Judgement.NO_JUDGEMENT
    assert _held_locks() == {}

    again = get_next_dedupe_cluster("ada")
    assert _members(again) == {"b", "c"}
    assert again is not None
    canonical = record_dedupe_cluster_judgement(
        ["b", "c"], ["b", "c"], again["locked_pairs"], "positive", "ada"
    )
    assert canonical is not None
    with open_resolver() as resolver:
        assert resolver.get_canonical("b") == resolver.get_canonical("c") == canonical
    assert _held_locks() == {}
    assert _members(get_next_dedupe_cluster("ada")) == {"d", "e"}


@pytest.mark.parametrize(
    ("selected", "judgement", "message"),
    [
        (["a"], "negative", "at least two"),
        (["a", "c"], "negative", "do not share any locked suggestions"),
        (["a", "b", "x"], "negative", "Every selected record"),
        (["a", "b", "d", "e"], "positive", "single connected group"),
        (["a", "b"], "maybe", "Invalid judgement"),
    ],
)
def test_a_cluster_judgement_refuses_a_selection_it_cannot_record(
    selected: list[str], judgement: str, message: str
) -> None:
    locked_pairs = [
        {"left_id": "a", "right_id": "b", "score": 0.9},
        {"left_id": "d", "right_id": "e", "score": 0.7},
        {"left_id": "c", "right_id": "x", "score": 0.6},
    ]
    with pytest.raises(ValueError, match=message):
        record_dedupe_cluster_judgement(
            ["a", "b", "c", "d", "e", "x"],
            selected,
            locked_pairs,  # type: ignore[arg-type]
            judgement,
            "ada",
        )


def test_a_skipped_cluster_comes_back_to_its_reviewer_when_the_skip_expires(
    clock: Clock, view: FakeView
) -> None:
    _suggest(("a", "b", 0.9))
    ada = get_next_dedupe_cluster("ada")
    assert ada is not None

    with pytest.raises(DedupeLockError):
        skip_dedupe_cluster(ada["locked_pairs"], "bob")
    skip_dedupe_cluster(ada["locked_pairs"], "ada")

    # The skip hides the cluster from ada only, and frees it for others.
    assert get_next_dedupe_cluster("ada") is None
    assert _members(get_next_dedupe_cluster("bob")) == {"a", "b"}

    # Bob's lock lapses after 30 minutes; ada's skip lasts two hours.
    clock.advance(SKIP_TTL - SECOND)
    assert get_next_dedupe_cluster("ada") is None
    clock.advance(SECOND)
    assert _members(get_next_dedupe_cluster("ada")) == {"a", "b"}


def test_a_cluster_with_a_missing_entity_is_passed_over_unlocked(
    clock: Clock, view: FakeView
) -> None:
    _suggest(("a", "b", 0.9), ("d", "e", 0.7))
    view.missing = {"a"}
    assert _members(get_next_dedupe_cluster("ada")) == {"d", "e"}

    view.missing = set()
    assert _members(get_next_dedupe_cluster("bob")) == {"a", "b"}


def test_a_locked_cluster_judged_elsewhere_is_refused(clock: Clock, view: FakeView) -> None:
    _suggest(("a", "b", 0.9))
    ada = get_next_dedupe_cluster("ada")
    assert ada is not None
    # Someone judges the pair outside the web review, e.g. in the TUI.
    with open_resolver() as resolver:
        resolver.decide("a", "b", Judgement.NEGATIVE, user="tui")

    # As in the pair review, ada's stale judgement must not replace it.
    with pytest.raises(ValueError, match="already been judged"):
        record_dedupe_cluster_judgement(
            ["a", "b"], ["a", "b"], ada["locked_pairs"], "positive", "ada"
        )
    assert _judgement("a", "b") == Judgement.NEGATIVE


def test_a_held_pair_judged_elsewhere_leaves_the_reviewers_cluster(
    clock: Clock, view: FakeView
) -> None:
    _suggest(("a", "b", 0.9), ("c", "d", 0.8))
    ada = get_next_dedupe_cluster("ada")
    assert ada is not None
    held = {(p["left_id"], p["right_id"]) for p in ada["locked_pairs"]}
    with open_resolver() as resolver:
        for left, right in held:
            resolver.decide(left, right, Judgement.NEGATIVE, user="tui")

    # Not shown the judged pair again: the next cluster, its lock released.
    again = get_next_dedupe_cluster("ada")
    assert again is not None
    assert not held & {(p["left_id"], p["right_id"]) for p in again["locked_pairs"]}
    bob = get_next_dedupe_cluster("bob")
    assert bob is None
