from __future__ import annotations

from muckrake.extract.ner.pipeline import text_fingerprint
from muckrake.extract.ner.storage import (
    AUTO_REVIEWER,
    Candidate,
    get_connection,
    list_candidates,
    review_candidate,
    upsert_candidate,
)
from muckrake.load import run_load
from muckrake.store import get_sql_store


def _seed_candidate(
    dataset_name: str, first: str, second: str, *, approve: bool, reviewer: str = "tester"
) -> str:
    """Insert an NER candidate splitting "<first> and <second>" into two people.

    Returns the composite source text.
    """
    source_text = f"{first} and {second}"
    conn = get_connection()
    try:
        upsert_candidate(
            conn,
            Candidate(
                dataset=dataset_name,
                entity_id="seed",
                schema="Person",
                property_name="name",
                source_text=source_text,
                fingerprint=text_fingerprint(source_text),
                extractor="test",
                extractor_version="1",
                extraction=[
                    {"schema": "Person", "properties": {"name": [first]}},
                    {"schema": "Person", "properties": {"name": [second]}},
                ],
            ),
        )
        if approve:
            candidate_id = list_candidates(conn, dataset_name=dataset_name)[0]["id"]
            review_candidate(conn, candidate_id, "approved", reviewer=reviewer)
    finally:
        conn.close()
    return source_text


def _names(dataset_name: str) -> set[str]:
    store = get_sql_store([dataset_name])
    names: set[str] = set()
    for entity in store.view(store.dataset).entities():
        names.update(entity.get("name"))
    return names


def test_approved_candidate_is_applied_at_load(make_dataset):
    first, second = "Alice Zephyr", "Bob Quill"
    composite = f"{first} and {second}"
    name, _ = make_dataset([{"schema": "Person", "properties": {"name": [composite]}}])
    _seed_candidate(name, first, second, approve=True)

    run_load(name)

    # The composite entity is replaced by the two split Person fragments.
    assert _names(name) == {first, second}


def test_pending_candidate_is_not_applied_at_load(make_dataset):
    first, second = "Carol Vane", "Dave Frost"
    composite = f"{first} and {second}"
    name, _ = make_dataset([{"schema": "Person", "properties": {"name": [composite]}}])
    _seed_candidate(name, first, second, approve=False)

    run_load(name)

    # Only approved candidates are applied; the original composite name survives.
    assert _names(name) == {composite}


def test_approved_candidate_applies_only_to_its_dataset(make_dataset):
    first, second = "Erin Lark", "Finn Moss"
    composite = f"{first} and {second}"
    approved, _ = make_dataset([{"schema": "Person", "properties": {"name": [composite]}}])
    other, _ = make_dataset([{"schema": "Person", "properties": {"name": [composite]}}])
    _seed_candidate(approved, first, second, approve=True)

    run_load(approved)
    run_load(other)

    # The same text in another dataset may name other people: it needs its own review.
    assert _names(approved) == {first, second}
    assert _names(other) == {composite}


def test_split_statements_say_how_the_split_was_decided(make_dataset):
    # #77: automatic, model-reviewed and human-reviewed splits are told apart.
    splits = {
        "ner:automatic": ("Gina Ash", "Hugo Bell", AUTO_REVIEWER),
        "ner:model": ("Ida Cole", "Jon Dunn", "model:claude"),
        "ner:human": ("Kim Eyre", "Lev Ford", "warren"),
    }
    name, _ = make_dataset(
        [
            {"id": f"p{n}", "schema": "Person", "properties": {"name": [f"{first} and {second}"]}}
            for n, (first, second, _) in enumerate(splits.values())
        ]
    )
    for first, second, reviewer in splits.values():
        _seed_candidate(name, first, second, approve=True, reviewer=reviewer)

    run_load(name)

    store = get_sql_store([name])
    origins: dict[str, set[str | None]] = {}
    for entity in store.view(store.dataset).entities():
        # Not the `id` statement the store adds, in its own dataset, to assemble an entity.
        for stmt in entity.statements:
            if stmt.dataset == name:
                origins.setdefault(entity.get("name")[0], set()).add(stmt.origin)
    for origin, (first, second, _) in splits.items():
        assert origins[first] == {origin}
        assert origins[second] == {origin}


def _seed_split(dataset_name: str, source_text: str, extraction: list[dict]) -> None:
    """Insert an approved NER candidate that splits source_text into extraction."""
    conn = get_connection()
    try:
        upsert_candidate(
            conn,
            Candidate(
                dataset=dataset_name,
                entity_id="seed",
                schema="LegalEntity",
                property_name="name",
                source_text=source_text,
                fingerprint=text_fingerprint(source_text),
                extractor="test",
                extractor_version="1",
                extraction=extraction,
            ),
        )
        row = next(r for r in list_candidates(conn) if r["source_text"] == source_text)
        review_candidate(conn, row["id"], "approved", reviewer="tester")
    finally:
        conn.close()


def _employment_split(person: str, employer: str, role: str) -> list[dict]:
    # Every split uses the same local keys, as the LLM extractor does.
    return [
        {"key": "p1", "schema": "Person", "properties": {"name": [person]}},
        {"key": "o1", "schema": "Organization", "properties": {"name": [employer]}},
        {
            "schema": "Employment",
            "properties": {"employee": ["$ref:p1"], "employer": ["$ref:o1"], "role": [role]},
        },
    ]


def _employments(dataset_name: str) -> list:
    store = get_sql_store([dataset_name])
    return [e for e in store.view(store.dataset).entities() if e.schema.name == "Employment"]


def test_splits_with_the_same_keys_give_separate_relationships(make_dataset):
    first = "Erin Kestrel, Senior Lecturer in History, Northgate University"
    second = "Femi Larch, Senior Lecturer in History, Northgate University"
    name, _ = make_dataset(
        [
            {"id": "src-first", "schema": "LegalEntity", "properties": {"name": [first]}},
            {"id": "src-second", "schema": "LegalEntity", "properties": {"name": [second]}},
        ]
    )
    for text, person in ((first, "Erin Kestrel"), (second, "Femi Larch")):
        _seed_split(
            name,
            text,
            _employment_split(person, "Northgate University", "Senior Lecturer in History"),
        )

    run_load(name)

    employments = _employments(name)
    assert len(employments) == 2
    assert all(len(e.get("employee")) == 1 for e in employments)


def test_the_same_relationship_from_two_entities_stays_one(make_dataset):
    text = "Gina Moss, Director, Harbour Trust"
    name, _ = make_dataset(
        [
            {"id": "src-a", "schema": "LegalEntity", "properties": {"name": [text]}},
            {"id": "src-b", "schema": "LegalEntity", "properties": {"name": [text]}},
        ]
    )
    _seed_split(name, text, _employment_split("Gina Moss", "Harbour Trust", "Director"))

    run_load(name)

    employments = _employments(name)
    assert len(employments) == 1
    assert len(employments[0].get("employee")) == 1


def test_approved_candidate_is_applied_in_a_release(make_dataset):
    # With a replacement to apply, release-build rewrites the packs instead of
    # copying them, the datasets without one included.
    from test_release import _published_entities, _register_successful_run

    from muckrake.release import run_release_build, run_release_publish

    first, second = "Erin Marsh", "Frank Lowe"
    composite = f"{first} and {second}"
    split, split_pack = make_dataset([{"schema": "Person", "properties": {"name": [composite]}}])
    other, other_pack = make_dataset([{"schema": "Company", "properties": {"name": ["Gale SRL"]}}])
    _seed_candidate(split, first, second, approve=True)
    _register_successful_run(split, split_pack)
    _register_successful_run(other, other_pack)

    run_release_publish(run_release_build([split, other]))

    assert {e.caption for e in _published_entities(split)} == {first, second}
    assert {e.caption for e in _published_entities(other)} == {"Gale SRL"}
