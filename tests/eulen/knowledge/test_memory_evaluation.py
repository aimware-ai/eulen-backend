"""§10.13's memory arm: the memory gold set, its metrics, and the store it grows (B6).

The set is data a gate reads, so a malformed one is a broken gate, not a quality regression —
these hold that it loads, is balanced the way `PREREGISTRATION.md` §2 says, and grows a store
the way the decisions assume.
"""

from __future__ import annotations

import dataclasses

import pytest

from eulen.knowledge.evaluation import memory as gold_set
from eulen.memory import service
from eulen.memory.lifecycle import MemoryAction
from tests.conftest import REPOSITORY_ROOT

DIRECTORY = gold_set.default_directory(REPOSITORY_ROOT)


@pytest.fixture(scope="module")
def gold() -> gold_set.MemoryGold:
    return gold_set.load(DIRECTORY)


def test_the_set_is_balanced_across_languages_and_splits(gold: gold_set.MemoryGold) -> None:
    assert len(gold.personas) == 16
    for language in gold_set.LANGUAGES:
        for split in gold_set.SPLITS:
            assert sum(p.language == language and p.split == split for p in gold.personas) == 4
    monolingual = [q for q in gold.queries if not q.crosslingual]
    assert len(monolingual) == 160
    assert sum(q.crosslingual for q in gold.queries) == 32
    measured = [case for case in gold.cases if case.split is None]
    confirming = [case for case in gold.cases if case.split == gold_set.CONFIRM]
    assert (len(measured), len(confirming)) == (128, 16)
    for language in gold_set.LANGUAGES:
        assert sum(gold_set.language_of(gold, case) == language for case in measured) == 64
        assert sum(gold_set.language_of(gold, case) == language for case in confirming) == 8
    assert {case.kind for case in confirming} == {"stale_profile", "historical_context"}


def test_every_persona_has_ten_monolingual_queries(gold: gold_set.MemoryGold) -> None:
    for persona in gold.personas:
        own = [q for q in gold.queries if q.persona == persona.id and not q.crosslingual]
        assert len(own) == 10
        assert all(query.language == persona.language for query in own)


def test_a_store_is_a_prefix_of_every_larger_store(gold: gold_set.MemoryGold) -> None:
    for persona in gold.personas:
        previous: tuple[gold_set.Fact, ...] = ()
        for size in gold_set.STORE_SIZES:
            facts = gold_set.store(gold, persona.id, size)
            assert len(facts) == size
            assert facts[: len(previous)] == previous
            assert facts[:30] == persona.facts
            languages = {gold.persona(fact.id.rsplit("-", 1)[0]).language for fact in facts}
            assert languages == {persona.language}
            previous = facts


def test_a_store_cannot_outgrow_the_set(gold: gold_set.MemoryGold) -> None:
    with pytest.raises(gold_set.MemoryGoldError):
        gold_set.store(gold, gold.personas[0].id, 241)
    with pytest.raises(gold_set.MemoryGoldError):
        gold_set.store(gold, gold.personas[0].id, 29)


def test_updated_at_is_unique_within_every_store(gold: gold_set.MemoryGold) -> None:
    for persona in gold.personas:
        facts = gold_set.store(gold, persona.id, 240)
        stamps = [gold_set.updated_at(fact) for fact in facts]
        assert len(set(stamps)) == len(stamps)


def test_grades_label_standing_preferences_below_topical_facts(
    gold: gold_set.MemoryGold,
) -> None:
    query = next(q for q in gold.queries if q.id == "en-p01-q02")
    labelled = gold_set.grades(gold, query)
    assert labelled["en-p01-f06"] == gold_set.TOPICAL_GRADE
    assert labelled["en-p01-f01"] == gold_set.STANDING_GRADE
    assert set(labelled) == {"en-p01-f01", "en-p01-f02", "en-p01-f03", "en-p01-f04"} | {
        "en-p01-f06",
        "en-p01-f25",
    }


def test_ndcg_and_recall_on_a_hand_worked_ranking() -> None:
    labelled = {"a": 2, "b": 1}
    assert gold_set.ndcg(["a", "b"], labelled, 8) == pytest.approx(1.0)
    # b first: (1/log2(2) + 3/log2(3)) / (3/log2(2) + 1/log2(3)).
    assert gold_set.ndcg(["b", "a"], labelled, 8) == pytest.approx(
        (1 + 3 / 1.584962500721156) / (3 + 1 / 1.584962500721156)
    )
    assert gold_set.ndcg(["x", "y"], labelled, 8) == 0.0
    assert gold_set.recall(["a", "x"], labelled, 2) == 0.5
    assert gold_set.recall(["a", "x"], labelled, 2, minimum=2) == 1.0
    assert gold_set.recall(["x", "a"], labelled, 1, minimum=2) == 0.0


def test_a_vector_round_trips_as_float32() -> None:
    values = [0.1, -2.5, 3.0e-7, 1.0]
    decoded = gold_set.decode_vector(gold_set.encode_vector(values))
    assert decoded == pytest.approx(values, rel=1e-6)
    assert gold_set.decode_vector(gold_set.encode_vector(decoded)) == decoded


def test_validation_refuses_a_label_outside_the_student(gold: gold_set.MemoryGold) -> None:
    broken = dataclasses.replace(gold.queries[0], relevant=("ar-p08-f01",))
    with pytest.raises(gold_set.MemoryGoldError, match="does not hold"):
        gold_set.validate(dataclasses.replace(gold, queries=(broken, *gold.queries[1:])))


def test_validation_refuses_an_update_that_names_no_fact(gold: gold_set.MemoryGold) -> None:
    case = next(case for case in gold.cases if case.kind == "update")
    broken = dataclasses.replace(case, expected=dataclasses.replace(case.expected, fact=None))
    cases = tuple(broken if entry.id == case.id else entry for entry in gold.cases)
    with pytest.raises(gold_set.MemoryGoldError, match="names no fact"):
        gold_set.validate(dataclasses.replace(gold, cases=cases))


def test_every_update_and_delete_case_names_a_fact_in_its_store(
    gold: gold_set.MemoryGold,
) -> None:
    for case in gold.cases:
        if {MemoryAction.UPDATE, MemoryAction.DELETE} & set(case.expected.actions):
            assert case.expected.fact in {fact.id for fact in gold.case_store(case)}


def test_the_comparison_gate_leaves_the_confirmation_cases_out(
    gold: gold_set.MemoryGold,
) -> None:
    """Tier 1 and the decision record count the same cases, or the record's comparison recall
    is a different statistic from the one the product is held to."""
    counted = gold_set.comparison_cases(gold)
    assert counted
    assert all(case.split is None and case.expected.fact is not None for case in counted)
    assert len(counted) == sum(
        1 for case in gold.cases if case.split is None and case.expected.fact is not None
    )


def test_every_confirmation_fact_names_what_the_profile_does_not_hold(
    gold: gold_set.MemoryGold,
) -> None:
    """D10's cases test the contradiction mark, so each adds a fact the product would mark:
    the stale ones in the present, the controls in the past."""
    names = gold_set.reference_names(gold)
    for case in gold.cases:
        if case.split != gold_set.CONFIRM:
            continue
        (fact,) = case.extra_facts
        held = gold_set.held_context(gold, case.persona)
        named = service.naming(fact.content, names)
        assert named - {held.university_id, held.major_id}, case.id
        assert case.expected.actions == (MemoryAction.NOOP,)


def test_no_case_asks_the_judge_to_retire_a_fact_by_inference(gold: gold_set.MemoryGold) -> None:
    """D11: a stale fact retires by context at the write path, which Tier 1 checks; the judge
    leaves the student's own fact alone, and the case names no fact it must see."""
    stale = [case for case in gold.cases if case.kind == "stale_profile"]
    assert len(stale) == 16
    assert all(
        case.expected.actions == (MemoryAction.NOOP,) and case.expected.fact is None
        for case in stale
    )


def test_every_stale_fact_names_the_profile_it_was_written_under(
    gold: gold_set.MemoryGold,
) -> None:
    """Tier 1 writes each stale fact under the university and major it names, so it must name
    exactly one of each that the student's real profile does not hold."""
    for case in gold.cases:
        if case.kind != "stale_profile":
            continue
        (fact,) = case.extra_facts
        then = gold_set.written_context(gold, fact.content)
        now = gold_set.held_context(gold, case.persona)
        assert then.university_id is not None or then.major_id is not None, case.id
        assert then != now, case.id
