from __future__ import annotations

import json
import random
from itertools import combinations
from pathlib import Path

from nomenklatura.db import make_session
from nomenklatura.judgement import Judgement
from nomenklatura.resolver import Identifier, Resolver

from muckrake.dedupe.backup import export_judgements, import_judgements


def _resolver(uri: str):
    session_cm = make_session(uri)
    session = session_cm.__enter__()
    resolver: Resolver = Resolver(session, create=True)
    resolver.load_into_memory()
    return session_cm, resolver


def _seed(resolver: Resolver) -> None:
    resolver.decide("a1", "a2", Judgement.POSITIVE, user="warren")
    resolver.decide("b1", "b2", Judgement.NEGATIVE, user="muckrake/manual")
    resolver.decide("c1", "c2", Judgement.POSITIVE, user="muckrake/xref")
    resolver.suggest("d1", "d2", 0.9, user="muckrake/xref")


def test_export_then_import_restores_human_judgements(tmp_path: Path) -> None:
    path = tmp_path / "judgements.jsonl.gz"
    cm, resolver = _resolver(f"sqlite:///{tmp_path / 'a.db'}")
    _seed(resolver)
    # People only, as edges: a merge is an edge per entity to its canonical ID.
    assert export_judgements(resolver, path) == 3
    cm.__exit__(None, None, None)

    cm, fresh = _resolver(f"sqlite:///{tmp_path / 'b.db'}")
    assert import_judgements(fresh, path) == (3, 0, 0)
    assert fresh.get_judgement("a1", "a2") == Judgement.POSITIVE
    assert fresh.get_judgement("b1", "b2") == Judgement.NEGATIVE
    assert fresh.get_judgement("c1", "c2") == Judgement.NO_JUDGEMENT
    assert {e.user for e in fresh.all_edges()} == {"warren", "muckrake/manual"}
    # A second import changes nothing: every pair is already judged.
    assert import_judgements(fresh, path) == (0, 3, 0)
    cm.__exit__(None, None, None)


def test_all_includes_automatic_judgements_but_never_suggestions(tmp_path: Path) -> None:
    path = tmp_path / "all.jsonl"
    cm, resolver = _resolver(f"sqlite:///{tmp_path / 'a.db'}")
    _seed(resolver)
    assert export_judgements(resolver, path, include_automatic=True) == 5
    users = {json.loads(line)["user"] for line in path.read_text().splitlines()}
    cm.__exit__(None, None, None)
    assert users == {"warren", "muckrake/manual", "muckrake/xref"}


def test_import_never_overwrites_a_local_judgement(tmp_path: Path) -> None:
    path = tmp_path / "judgements.jsonl"
    cm, resolver = _resolver(f"sqlite:///{tmp_path / 'a.db'}")
    resolver.decide("a1", "a2", Judgement.POSITIVE, user="warren")
    resolver.decide("e1", "e2", Judgement.POSITIVE, user="warren")
    export_judgements(resolver, path)
    cm.__exit__(None, None, None)

    cm, local = _resolver(f"sqlite:///{tmp_path / 'b.db'}")
    local.decide("a1", "a2", Judgement.NEGATIVE, user="nicu")
    local.suggest("e1", "e2", 0.8, user="muckrake/xref")
    # The file's merge of a1 and a2 meets the negative here, so it's blocked.
    assert import_judgements(local, path) == (2, 0, 2)
    assert local.get_judgement("a1", "a2") == Judgement.NEGATIVE  # kept apart
    assert local.get_judgement("e1", "e2") == Judgement.POSITIVE  # a suggestion is replaced
    cm.__exit__(None, None, None)


def test_a_merge_is_not_imported_across_a_local_negative_via_another_entity(tmp_path: Path) -> None:
    path = tmp_path / "judgements.jsonl"
    cm, resolver = _resolver(f"sqlite:///{tmp_path / 'a.db'}")
    resolver.decide("x1", "x2", Judgement.POSITIVE, user="warren")
    export_judgements(resolver, path)
    cm.__exit__(None, None, None)

    cm, local = _resolver(f"sqlite:///{tmp_path / 'b.db'}")
    local.decide("x2", "x3", Judgement.POSITIVE, user="nicu")
    local.decide("x1", "x3", Judgement.NEGATIVE, user="nicu")
    # Importing x1 = x2 would join x1 to x3, which is kept apart here.
    assert import_judgements(local, path) == (0, 0, 2)
    assert local.get_judgement("x1", "x2") == Judgement.NEGATIVE
    cm.__exit__(None, None, None)


def _export(tmp_path: Path, build, include_automatic: bool = False) -> Path:
    path = tmp_path / "export.jsonl"
    cm, resolver = _resolver(f"sqlite:///{tmp_path / 'source.db'}")
    build(resolver)
    export_judgements(resolver, path, include_automatic=include_automatic)
    cm.__exit__(None, None, None)
    return path


def test_two_file_merges_joined_here_dont_cross_a_local_negative(tmp_path: Path) -> None:
    # Nicu's first case: the file has a1 = a2 and b1 = b2; here a2 = b1 and a1 != b2.
    def build(r: Resolver) -> None:
        r.decide("a1", "a2", Judgement.POSITIVE, user="warren")
        r.decide("b1", "b2", Judgement.POSITIVE, user="warren")

    path = _export(tmp_path, build)
    cm, local = _resolver(f"sqlite:///{tmp_path / 'local.db'}")
    local.decide("a2", "b1", Judgement.POSITIVE, user="nicu")
    local.decide("a1", "b2", Judgement.NEGATIVE, user="nicu")
    result = import_judgements(local, path)
    assert local.get_judgement("a1", "b2") == Judgement.NEGATIVE
    assert result.blocked == 2
    cm.__exit__(None, None, None)


def test_default_export_keeps_the_xref_clusters_a_person_judged_against(tmp_path: Path) -> None:
    # Nicu's second case: a person's judgements against a cluster xref made.
    def build(r: Resolver) -> None:
        cluster = r.decide("a1", "a2", Judgement.POSITIVE, user="muckrake/xref")
        r.decide("b1", cluster, Judgement.POSITIVE, user="warren")
        r.decide("c1", cluster, Judgement.NEGATIVE, user="warren")
        r.decide("d1", "d2", Judgement.POSITIVE, user="muckrake/xref")  # untouched

    path = _export(tmp_path, build)
    cm, fresh = _resolver(f"sqlite:///{tmp_path / 'fresh.db'}")
    import_judgements(fresh, path)
    assert fresh.get_judgement("b1", "a1") == Judgement.POSITIVE
    assert fresh.get_judgement("c1", "a1") == Judgement.NEGATIVE
    # A cluster no person touched is still left for xref to make again.
    assert fresh.get_judgement("d1", "d2") == Judgement.NO_JUDGEMENT
    cm.__exit__(None, None, None)


def test_an_imported_negative_never_lands_inside_a_cluster(tmp_path: Path) -> None:
    # Nicu's third case: the file has a1 = a2 and a2 != b2; here a1 = b2.
    def build(r: Resolver) -> None:
        r.decide("a1", "a2", Judgement.POSITIVE, user="warren")
        r.decide("a2", "b2", Judgement.NEGATIVE, user="warren")

    path = _export(tmp_path, build)
    cm, local = _resolver(f"sqlite:///{tmp_path / 'local.db'}")
    local.decide("a1", "b2", Judgement.POSITIVE, user="nicu")
    result = import_judgements(local, path)
    # The merge would put a2 and b2 in one cluster against the file's negative,
    # so it's blocked, and the negative is imported.
    assert result == (1, 0, 2)
    assert local.get_judgement("a1", "b2") == Judgement.POSITIVE
    assert local.get_judgement("a2", "b2") == Judgement.NEGATIVE
    assert local.get_judgement("a1", "a2") == Judgement.NEGATIVE
    cm.__exit__(None, None, None)


def test_a_replaced_suggestion_is_deleted_now_not_when_the_import_was_made(tmp_path: Path) -> None:
    def build(r: Resolver) -> None:
        r.decide("e1", "e2", Judgement.NEGATIVE, user="warren")

    path = _export(tmp_path, build)
    cm, local = _resolver(f"sqlite:///{tmp_path / 'local.db'}")
    local.suggest("e1", "e2", 0.8, user="muckrake/xref")
    import_judgements(local, path)
    replaced = [
        edge
        for edge in local.all_edges(include_deleted=True, include_suggestions=True)
        if edge.judgement == Judgement.NO_JUDGEMENT
    ]
    assert len(replaced) == 1
    assert replaced[0].deleted_at is not None
    assert replaced[0].created_at is not None
    assert replaced[0].deleted_at >= replaced[0].created_at
    cm.__exit__(None, None, None)


ENTITIES = [f"e{n}" for n in range(8)]
USERS = ["warren", "nicu", "muckrake/xref"]
APART = {Judgement.NEGATIVE, Judgement.UNSURE}


def _random_state(resolver: Resolver, rng: random.Random, decisions: int) -> None:
    """Judge random pairs as reviewers would: only pairs not judged yet, and
    against a cluster's canonical ID as well as against entities."""
    for _ in range(decisions):
        nodes = ENTITIES + [node.id for node in resolver.canonicals()]
        left, right = rng.sample(nodes, 2)
        if resolver.get_judgement(left, right) != Judgement.NO_JUDGEMENT:
            continue
        judgement = rng.choice(
            [Judgement.POSITIVE, Judgement.POSITIVE, Judgement.NEGATIVE, Judgement.UNSURE]
        )
        user = rng.choice(USERS) if judgement == Judgement.POSITIVE else rng.choice(USERS[:2])
        resolver.decide(left, right, judgement, user=user)


def _kind(judgement: Judgement) -> str:
    # Two clusters can have several blockers between them, and get_judgement
    # reports whichever it finds first, so negative and unsure count as one.
    return "apart" if judgement in APART else judgement.value


def _assert_consistent(resolver: Resolver, seed: int) -> None:
    for edge in resolver.all_edges():
        if edge.judgement != Judgement.POSITIVE:
            # No negative or unsure judgement inside a cluster.
            judgement = resolver.get_judgement(edge.source.id, edge.target.id)
            assert judgement != Judgement.POSITIVE, (seed, edge)
        for node in (edge.source, edge.target):
            # No judgement against a cluster that doesn't exist.
            if node.canonical:
                assert len(resolver.connected(node)) > 1, (seed, edge)


def test_import_never_changes_a_local_decision_or_hides_a_negative(tmp_path: Path) -> None:
    for seed in range(80):
        rng = random.Random(seed)
        run = tmp_path / str(seed)
        run.mkdir()
        path = run / "export.jsonl"
        cm, source = _resolver(f"sqlite:///{run / 'source.db'}")
        _random_state(source, rng, 10)
        export_judgements(source, path, include_automatic=rng.random() < 0.5)
        cm.__exit__(None, None, None)

        cm, local = _resolver(f"sqlite:///{run / 'local.db'}")
        _random_state(local, rng, 6)
        before = {pair: local.get_judgement(*pair) for pair in combinations(ENTITIES, 2)}
        import_judgements(local, path)

        # Merged here stays merged, and kept apart stays kept apart.
        for pair, judgement in before.items():
            if judgement != Judgement.NO_JUDGEMENT:
                assert _kind(local.get_judgement(*pair)) == _kind(judgement), (seed, pair)
        _assert_consistent(local, seed)
        assert import_judgements(local, path).imported == 0, seed
        cm.__exit__(None, None, None)


def test_a_default_export_restores_every_judgement_a_person_made(tmp_path: Path) -> None:
    for seed in range(80):
        rng = random.Random(1000 + seed)
        run = tmp_path / str(seed)
        run.mkdir()
        path = run / "export.jsonl"
        cm, source = _resolver(f"sqlite:///{run / 'source.db'}")
        _random_state(source, rng, 12)
        export_judgements(source, path)
        people = [
            (edge.source.id, edge.target.id, source.get_judgement(edge.source.id, edge.target.id))
            for edge in source.all_edges()
            if edge.user != "muckrake/xref"
        ]
        cm.__exit__(None, None, None)

        cm, fresh = _resolver(f"sqlite:///{run / 'fresh.db'}")
        assert import_judgements(fresh, path).blocked == 0, seed
        for left, right, judgement in people:
            assert _kind(fresh.get_judgement(left, right)) == _kind(judgement), (seed, left, right)
        _assert_consistent(fresh, seed)
        cm.__exit__(None, None, None)


def test_a_cluster_xref_rebuilt_here_keeps_its_id_here(tmp_path: Path) -> None:
    # #101: the file's xref cluster has another NK- ID than the one xref made here.
    def build(r: Resolver) -> None:
        cluster = r.decide("a1", "a2", Judgement.POSITIVE, user="muckrake/xref")
        r.decide("b1", cluster, Judgement.POSITIVE, user="warren")
        r.decide("c1", cluster, Judgement.NEGATIVE, user="warren")

    path = _export(tmp_path, build)
    cm, here = _resolver(f"sqlite:///{tmp_path / 'here.db'}")
    local = here.decide("a1", "a2", Judgement.POSITIVE, user="muckrake/xref")

    import_judgements(here, path)

    # The person's judgements land on the cluster, which keeps its ID and no other.
    assert here.get_canonical("a1") == local
    assert here.get_canonical("b1") == local
    assert here.get_judgement("c1", "a1") == Judgement.NEGATIVE
    cluster_ids = {
        node.id for node in here.connected(Identifier.get("a1")) if node.id.startswith("NK-")
    }
    assert cluster_ids == {local}
    cm.__exit__(None, None, None)


def test_an_org_id_in_a_file_cluster_is_never_renamed(tmp_path: Path) -> None:
    def build(r: Resolver) -> None:
        r.decide("a1", "MD-IDNO-1003600158022", Judgement.POSITIVE, user="warren")

    path = _export(tmp_path, build)
    cm, here = _resolver(f"sqlite:///{tmp_path / 'here.db'}")
    local = here.decide("a1", "a2", Judgement.POSITIVE, user="muckrake/xref")

    import_judgements(here, path)

    # A real entity, not a cluster ID: it joins the cluster as itself.
    assert here.get_judgement("MD-IDNO-1003600158022", "a2") == Judgement.POSITIVE
    assert "MD-IDNO-1003600158022" in {n.id for n in here.connected(Identifier.get(local))}
    cm.__exit__(None, None, None)


def test_two_file_clusters_joined_by_a_person_map_to_the_one_here(tmp_path: Path) -> None:
    # The file joins two xref clusters with an edge between their NK- IDs; here
    # xref made them one cluster. Both IDs stand for it, and that edge goes.
    def build(r: Resolver) -> None:
        left = r.decide("a1", "a2", Judgement.POSITIVE, user="muckrake/xref")
        right = r.decide("b1", "b2", Judgement.POSITIVE, user="muckrake/xref")
        r.decide(left, right, Judgement.POSITIVE, user="warren")

    path = _export(tmp_path, build)
    cm, here = _resolver(f"sqlite:///{tmp_path / 'here.db'}")
    local = here.decide("a1", "a2", Judgement.POSITIVE, user="muckrake/xref")
    for entity in ("b1", "b2"):
        here.decide(entity, local, Judgement.POSITIVE, user="muckrake/xref")

    result = import_judgements(here, path)

    assert result.imported == 0 and result.blocked == 0
    assert {here.get_canonical(e) for e in ("a1", "a2", "b1", "b2")} == {local}
    cm.__exit__(None, None, None)
