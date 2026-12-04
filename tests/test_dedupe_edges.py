"""dedupe-edges: the rules that decide which relationship edges are one relationship."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from followthemoney import model
from followthemoney.proxy import EntityProxy
from nomenklatura.db import make_session
from nomenklatura.judgement import Judgement
from nomenklatura.resolver import Resolver
from sqlalchemy import text

from muckrake.db import ensure_resolver_schema, get_engine, open_resolver
from muckrake.dedupe.dedupe_edges import (
    EdgeRecord,
    _build_clusters,
    _edge_vertices,
    _extract_edge_record,
    _is_mergeable,
    _normalize_role,
    edge_schemata,
    run_dedupe_edges,
)
from muckrake.settings import SQL_URI


def _edge(schema: str, id: str = "edge", **props: str | list[str]) -> EntityProxy:
    entity = model.make_entity(schema)
    entity.id = id
    for prop, values in props.items():
        entity.add(prop, values)
    return entity


def _record(
    entity_id: str,
    start: str | None = None,
    end: str | None = None,
    *,
    source: str = "agent",
    target: str = "client",
    role: str | None = "lobbyist",
) -> EdgeRecord:
    return EdgeRecord(
        entity_id=entity_id,
        source=source,
        target=target,
        schema="Representation",
        role=role,
        start=date.fromisoformat(start) if start else None,
        end=date.fromisoformat(end) if end else None,
    )


def _ids(clusters: list[list[EdgeRecord]]) -> list[list[str]]:
    return [[record.entity_id for record in cluster] for cluster in clusters]


@pytest.fixture
def resolver(tmp_path: Path) -> Iterator[Resolver]:
    with make_session(f"sqlite:///{tmp_path / 'resolver.db'}") as session:
        resolver: Resolver = Resolver(session, create=True)
        resolver.load_into_memory()
        yield resolver


# _normalize_role


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("Lobbyist", "lobbyist"),
        (" Consultant Lobbyist ", "lobbyist"),
        ("Legal Adviser", "legal adviser"),
    ],
)
def test_roles_are_compared_case_and_space_insensitively_with_synonyms(
    value: str | None, expected: str | None
) -> None:
    assert _normalize_role(value) == expected


# _edge_vertices


def test_a_directed_edge_keeps_its_direction() -> None:
    edge = _edge("Representation", agent="z-agent", client="a-client")
    assert _edge_vertices(edge) == ("z-agent", "a-client")


def test_an_undirected_edge_orders_its_ends() -> None:
    forward = _edge("Associate", person="p1", associate="p2")
    backward = _edge("Associate", person="p2", associate="p1")
    assert _edge_vertices(forward) == _edge_vertices(backward) == ("p1", "p2")


@pytest.mark.parametrize(
    "props",
    [
        {"agent": ["a1", "a2"], "client": "c"},  # two agents: which one?
        {"agent": "a"},  # no client
    ],
)
def test_an_edge_without_exactly_one_source_and_target_has_no_vertices(
    props: dict[str, Any],
) -> None:
    assert _edge_vertices(_edge("Representation", **props)) is None


def test_a_node_has_no_vertices() -> None:
    assert _edge_vertices(_edge("Company", name="Acme")) is None


# _extract_edge_record


def test_an_edge_record_uses_canonical_ends_the_normalised_role_and_whole_months(
    resolver: Resolver,
) -> None:
    canonical = resolver.decide("agent-1", "agent-2", Judgement.POSITIVE, user="test").id
    edge = _edge(
        "Representation",
        id="rep-1",
        agent="agent-2",
        client="client-1",
        role="Consultant Lobbyist",
        startDate="2020-03",
        endDate="2021-02",
    )

    assert _extract_edge_record(edge, resolver) == EdgeRecord(
        entity_id="rep-1",
        source=canonical,
        target="client-1",
        schema="Representation",
        role="lobbyist",
        start=date(2020, 3, 1),
        end=date(2021, 2, 28),
    )


def test_an_edge_with_several_start_dates_starts_at_the_earliest(resolver: Resolver) -> None:
    edge = _edge("Representation", agent="a", client="c", startDate=["2020-05-01", "2020-01-01"])
    record = _extract_edge_record(edge, resolver)
    assert record is not None
    assert record.start == date(2020, 1, 1)


def test_an_undated_edge_is_still_a_record(resolver: Resolver) -> None:
    record = _extract_edge_record(_edge("Representation", agent="a", client="c"), resolver)
    assert record is not None
    assert (record.role, record.start, record.end) == (None, None, None)


@pytest.mark.parametrize(
    "edge",
    [
        _edge("Ownership", owner="o", asset="c"),  # only Representation is deduplicated
        _edge("Company", name="Acme"),
        _edge("Representation", agent="a"),
        _edge(
            "Representation", agent="a", client="c", startDate="2021-01-01", endDate="2020-12-31"
        ),
    ],
    ids=["other-edge", "node", "no-client", "ends-before-it-starts"],
)
def test_edges_that_cannot_be_compared_are_skipped(edge: EntityProxy, resolver: Resolver) -> None:
    assert _extract_edge_record(edge, resolver) is None


# _is_mergeable


@pytest.mark.parametrize(
    ("max_gap_days", "second_start", "mergeable"),
    [
        (1, "2020-06-15", True),  # overlaps
        (1, "2020-06-30", True),  # starts on the day the first ends
        (1, "2020-07-01", True),  # the next day: a gap of max_gap_days
        (1, "2020-07-02", False),  # one day more
        (0, "2020-06-30", True),
        (0, "2020-07-01", False),
        (30, "2020-07-30", True),
        (30, "2020-07-31", False),
    ],
)
def test_dated_edges_merge_when_the_gap_between_them_is_within_max_gap_days(
    max_gap_days: int, second_start: str, mergeable: bool
) -> None:
    first = _record("e1", "2020-01-01", "2020-06-30")
    second = _record("e2", second_start, "2020-12-31")
    assert _is_mergeable(first, second, max_gap_days) is mergeable


def test_an_open_ended_edge_merges_with_a_closed_one_from_the_same_start() -> None:
    open_ended = _record("e1", "2020-01-01")
    closed = _record("e2", "2020-01-01", "2020-06-30")
    assert _is_mergeable(closed, open_ended, 1)
    assert _is_mergeable(open_ended, closed, 1)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("2020-01-01", None), ("2020-01-02", "2020-06-30")),  # open-ended, other start
        ((None, None), (None, None)),  # no dates: no evidence they're the same period
        ((None, "2020-06-30"), ("2020-01-01", "2020-06-30")),
    ],
)
def test_edges_without_enough_dates_do_not_merge(
    first: tuple[str | None, str | None], second: tuple[str | None, str | None]
) -> None:
    assert not _is_mergeable(_record("e1", *first), _record("e2", *second), 1)


def test_two_open_ended_edges_from_the_same_start_merge() -> None:
    assert _is_mergeable(_record("e1", "2020-01-01"), _record("e2", "2020-01-01"), 1)


# _build_clusters


def test_adjacent_edges_chain_into_one_cluster_whatever_their_order() -> None:
    records = [
        _record("e3", "2021-01-01", "2021-06-30"),
        _record("e1", "2020-01-01", "2020-06-30"),
        _record("e2", "2020-07-01", "2020-12-31"),
    ]
    assert _ids(_build_clusters(records, max_gap_days=1)) == [["e1", "e2", "e3"]]


def test_a_gap_splits_a_chain_and_a_lone_edge_is_no_cluster() -> None:
    records = [
        _record("e1", "2020-01-01", "2020-06-30"),
        _record("e2", "2020-07-01", "2020-12-31"),
        _record("e3", "2021-03-01", "2021-06-30"),  # two months later
        _record("e4", "2021-07-01", "2021-12-31"),
        _record("e5", "2023-01-01", "2023-12-31"),  # alone
    ]
    assert _ids(_build_clusters(records, max_gap_days=1)) == [["e1", "e2"], ["e3", "e4"]]


def test_only_edges_between_the_same_ends_with_the_same_role_cluster() -> None:
    period = ("2020-01-01", "2020-12-31")
    records = [
        _record("same", *period, role="lobbyist"),
        _record("same-too", *period, role="lobbyist"),
        _record("other-client", *period, target="client-2"),
        _record("other-agent", *period, source="agent-2"),
        _record("other-role", *period, role="adviser"),
        _record("no-role", *period, role=None),
    ]
    assert _ids(_build_clusters(records, max_gap_days=1)) == [["same", "same-too"]]


def test_identical_edges_cluster() -> None:
    records = [_record(f"e{i}", "2020-01-01", "2020-12-31") for i in range(3)]
    assert _ids(_build_clusters(records, max_gap_days=0)) == [["e0", "e1", "e2"]]


def test_an_edge_inside_a_longer_one_joins_its_cluster() -> None:
    # Each edge is compared with the latest end so far (31 Dec), not only with
    # the edge before it (29 Feb).
    records = [
        _record("year", "2020-01-01", "2020-12-31"),
        _record("february", "2020-02-01", "2020-02-29"),
        _record("june", "2020-06-01", "2020-06-30"),  # inside "year", long after "february"
    ]
    assert _ids(_build_clusters(records, max_gap_days=1)) == [["year", "february", "june"]]


def test_open_ended_edges_from_one_start_cluster_with_a_closed_one() -> None:
    records = [
        _record("open-1", "2020-01-01"),
        _record("closed", "2020-01-01", "2020-06-30"),
        _record("open-2", "2020-01-01"),
    ]
    assert _ids(_build_clusters(records, max_gap_days=1)) == [["closed", "open-1", "open-2"]]


def test_an_open_ended_edge_ends_its_chain_for_edges_that_start_later() -> None:
    # Its end is unknown, so there is no gap to measure: the edge that follows the
    # closed one is not merged once an open-ended one has joined.
    records = [
        _record("closed", "2020-01-01", "2020-06-30"),
        _record("open", "2020-01-01"),
        _record("next", "2020-07-01", "2020-12-31"),
    ]
    assert _ids(_build_clusters(records, max_gap_days=1)) == [["closed", "open"]]


# run_dedupe_edges, end to end: needs LevelDB (plyvel).


def _clear_resolver() -> None:
    ensure_resolver_schema(SQL_URI)
    with get_engine(SQL_URI).begin() as conn:
        conn.execute(text("DELETE FROM resolver"))


def _representation(
    id: str, agent: str, client: str, start: str, end: str, role: str = "Lobbyist"
) -> dict[str, Any]:
    return {
        "schema": "Representation",
        "id": id,
        "properties": {
            "agent": [agent],
            "client": [client],
            "role": [role],
            "startDate": [start],
            "endDate": [end],
        },
    }


@pytest.fixture
def edge_datasets(make_dataset: Callable[..., Any]) -> Iterator[tuple[str, str]]:
    pytest.importorskip("plyvel", exc_type=ImportError)
    _clear_resolver()
    nodes = [
        {"schema": "Person", "id": "one-agent", "properties": {"name": ["Jane Doe"]}},
        {"schema": "Company", "id": "one-client", "properties": {"name": ["Acme Ltd"]}},
    ]
    first, _ = make_dataset(
        [
            *nodes,
            _representation("one-rep-h1", "one-agent", "one-client", "2020-01-01", "2020-06-30"),
            _representation("one-rep-2023", "one-agent", "one-client", "2023-01-01", "2023-12-31"),
        ]
    )
    # The second dataset names the same agent under its own ID, and calls the role
    # by a synonym.
    second, _ = make_dataset(
        [
            {"schema": "Person", "id": "two-agent", "properties": {"name": ["Jane Doe"]}},
            _representation(
                "two-rep-h2",
                "two-agent",
                "one-client",
                "2020-07-01",
                "2020-12-31",
                role="Consultant lobbyist",
            ),
        ]
    )
    yield first, second
    _clear_resolver()


def _edge_dedupe_merged() -> set[str]:
    """The entity IDs dedupe-edges has merged (not the cluster IDs it made)."""
    with open_resolver() as resolver:
        return {
            node.id
            for edge in resolver.all_edges()
            if edge.judgement == Judgement.POSITIVE and edge.user == "muckrake/edge-dedupe"
            for node in (edge.source, edge.target)
            if not node.canonical
        }


def test_dedupe_edges_merges_adjacent_edges_between_resolved_ends(
    edge_datasets: tuple[str, str],
) -> None:
    with open_resolver() as resolver:
        resolver.decide("one-agent", "two-agent", Judgement.POSITIVE, user="test")

    run_dedupe_edges(dry_run=True)
    assert _edge_dedupe_merged() == set()

    run_dedupe_edges()

    assert _edge_dedupe_merged() == {"one-rep-h1", "two-rep-h2"}
    with open_resolver() as resolver:
        assert resolver.get_canonical("one-rep-h1") == resolver.get_canonical("two-rep-h2")
        assert resolver.get_canonical("one-rep-2023") == "one-rep-2023"


def test_dedupe_edges_leaves_edges_between_unresolved_ends_apart(
    edge_datasets: tuple[str, str],
) -> None:
    run_dedupe_edges()

    assert _edge_dedupe_merged() == set()


def test_dedupe_edges_only_reads_the_named_dataset(edge_datasets: tuple[str, str]) -> None:
    first, _ = edge_datasets
    with open_resolver() as resolver:
        resolver.decide("one-agent", "two-agent", Judgement.POSITIVE, user="test")

    run_dedupe_edges(first)

    assert _edge_dedupe_merged() == set()


def test_dedupe_edges_refuses_a_negative_gap_and_an_unknown_dataset(
    edge_datasets: tuple[str, str],
) -> None:
    with pytest.raises(ValueError, match="max-gap-days"):
        run_dedupe_edges(max_gap_days=-1)
    with pytest.raises(ValueError, match="No datasets found"):
        run_dedupe_edges("no-such-dataset")


def test_a_new_edge_joins_a_cluster_merged_by_an_earlier_run(
    make_dataset: Callable[..., Any],
) -> None:
    pytest.importorskip("plyvel", exc_type=ImportError)
    _clear_resolver()
    make_dataset(
        [
            _representation("rep-h1", "agent", "client", "2020-01-01", "2020-06-30"),
            _representation("rep-h2", "agent", "client", "2020-07-01", "2020-12-31"),
        ]
    )
    run_dedupe_edges()
    # The next crawl adds the following half-year. Read as one merged edge, the
    # first two would end on 30 June (their first end date), too far from it.
    make_dataset([_representation("rep-2021", "agent", "client", "2021-01-01", "2021-06-30")])
    try:
        run_dedupe_edges()
        assert _edge_dedupe_merged() == {"rep-h1", "rep-h2", "rep-2021"}
    finally:
        _clear_resolver()


def test_a_second_run_over_the_same_edges_judges_nothing_new(
    edge_datasets: tuple[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    with open_resolver() as resolver:
        resolver.decide("one-agent", "two-agent", Judgement.POSITIVE, user="test")
    run_dedupe_edges()
    with open_resolver() as resolver:
        before = {(e.source.id, e.target.id) for e in resolver.all_edges()}

    with caplog.at_level(logging.INFO, logger="muckrake.dedupe.dedupe_edges"):
        run_dedupe_edges(dry_run=True)
    assert "0 clusters would be merged" in caplog.text
    run_dedupe_edges()

    with open_resolver() as resolver:
        assert {(e.source.id, e.target.id) for e in resolver.all_edges()} == before


def test_other_relationships_are_deduplicated_when_named(resolver: Resolver) -> None:
    employment = _edge(
        "Employment", employee="p", employer="o", role="Director", startDate="2020-01"
    )
    assert _extract_edge_record(employment, resolver) is None
    record = _extract_edge_record(employment, resolver, ["Employment"])
    assert record is not None and (record.source, record.target, record.role) == (
        "p",
        "o",
        "director",
    )
    # A relationship without a role property still compares.
    family = _edge("Family", person="a", relative="b", startDate="2020")
    record = _extract_edge_record(family, resolver, ["Family"])
    assert record is not None and record.role is None


def test_only_relationship_schemata_can_be_named() -> None:
    assert edge_schemata(["Employment", "Representation"]) == ["Employment", "Representation"]
    with pytest.raises(ValueError, match="isn't a relationship"):
        edge_schemata(["Company"])
    with pytest.raises(ValueError, match="Unknown schema"):
        edge_schemata(["Employmnet"])
