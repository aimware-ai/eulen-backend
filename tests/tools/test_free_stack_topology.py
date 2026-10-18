"""The joint topology decision, on synthetic scores (C4 close-out, pre-registration §7, §8).

Each case builds score vectors in which one rule is the only thing that can decide the outcome, so a
failure names the rule. The real scores are evidence, reproduced from committed files.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

from tools import free_stack_lattice as lattice
from tools import free_stack_topology as topology
from tools.free_stack_topology import Plan

A4_AR = lattice.family_config({"openalex-en", "crossref-en", "openalex-ar"})
A4_EN = lattice.family_config({"openalex-en", "crossref-en"})
SHIPPING = A4_AR.name
RESAMPLES = 400
QUERIES = 40


def vector(mean: float, *, seed: int, spread: float = 0.01) -> list[float]:
    rng = random.Random(seed)
    return [min(1.0, max(0.0, mean + rng.uniform(-spread, spread))) for _ in range(QUERIES)]


def plan(arabic: set[str]) -> Plan:
    config = lattice.family_config(arabic)
    return Plan(
        arabic=config,
        english=lattice.family_config({s for s in arabic if s.endswith("-en")}),
    )


OPERATIONS: dict[str, dict[str, Any]] = {
    "openalex": {"p90_call_ms": 2200.0, "calls_per_query": 1.3},
    "crossref": {"p90_call_ms": 900.0, "calls_per_query": 1.0},
    "core": {"p90_call_ms": 2600.0, "calls_per_query": 1.4},
    "semanticscholar": {"p90_call_ms": 2400.0, "calls_per_query": 1.5},
    "doaj": {"p90_call_ms": 400.0, "calls_per_query": 1.6},
}


def matrix(scores: dict[str, tuple[float, float]]) -> dict[str, dict[str, list[float]]]:
    """`name -> (arabic mean, english mean)` as vectors, keyed by configuration in each language."""
    vectors: dict[str, dict[str, list[float]]] = {"ar": {}, "en": {}}
    for index, (name, (arabic, english)) in enumerate(scores.items()):
        vectors["ar"][name] = vector(arabic, seed=index)
        vectors["en"][name] = vector(english, seed=1000 + index)
    return vectors


def vectors_for(
    plans_: list[Plan], means: dict[str, tuple[float, float]]
) -> dict[str, dict[str, list[float]]]:
    """Arabic vectors keyed by the plan's Arabic configuration, English by its English half."""
    vectors: dict[str, dict[str, list[float]]] = {"ar": {}, "en": {}}
    for index, item in enumerate(plans_):
        arabic, english = means[item.name]
        vectors["ar"][item.arabic.name] = vector(arabic, seed=index)
        vectors["en"].setdefault(item.english.name, vector(english, seed=1000 + index))
    return vectors


DISCIPLINES = {
    "ar": [f"d{index % 4}" for index in range(QUERIES)],
    "en": [f"d{index % 4}" for index in range(QUERIES)],
}


def test_a_plan_is_the_english_sources_asked_of_everyone_plus_the_arabic_ones_asked_of_arabic() -> (
    None
):
    item = plan({"openalex-en", "crossref-en", "core-ar", "openalex-ar"})

    assert item.english.primary == {"openalex-en", "crossref-en"}
    assert item.arabic.primary == {"openalex-en", "crossref-en", "core-ar", "openalex-ar"}
    assert item.providers == {"openalex", "crossref", "core"}
    assert item.size == 3


def test_joint_plans_need_an_english_half_in_the_english_shortlist() -> None:
    with_half = plan({"openalex-en", "crossref-en", "openalex-ar"})
    only_arabic = lattice.family_config({"openalex-ar"})

    found = topology.joint_plans(
        [with_half.arabic.name, only_arabic.name, plan({"core-en", "core-ar"}).arabic.name],
        [with_half.english.name],
    )

    assert [p.name for p in found] == [with_half.arabic.name]


def test_the_smaller_plan_wins_when_both_languages_are_within_the_margin() -> None:
    big = plan({"openalex-en", "crossref-en", "core-en", "openalex-ar"})
    small = plan({"openalex-en", "crossref-en", "openalex-ar"})
    means = {big.name: (0.66, 0.72), small.name: (0.655, 0.718)}
    plans_ = [big, small]

    verdict = topology.choose(
        plans_, vectors_for(plans_, means), OPERATIONS, shipping=SHIPPING, resamples=RESAMPLES
    )

    assert set(verdict["admissible"]) == {big.name, small.name}
    assert verdict["chosen"] == small.name


def test_a_plan_better_for_one_language_but_worse_for_the_other_by_the_margin_is_refused() -> None:
    """The guard: improving one language by giving the other more than δ back is refused."""
    arabic_heavy = plan({"openalex-en", "core-en", "core-ar", "openalex-ar"})
    balanced = plan({"openalex-en", "crossref-en", "core-en", "openalex-ar"})
    means = {arabic_heavy.name: (0.70, 0.60), balanced.name: (0.695, 0.72)}
    plans_ = [arabic_heavy, balanced]

    verdict = topology.choose(
        plans_, vectors_for(plans_, means), OPERATIONS, shipping=SHIPPING, resamples=RESAMPLES
    )

    assert verdict["plans"][arabic_heavy.name]["languages"]["en"]["non_inferior"] is False
    assert verdict["plans"][arabic_heavy.name]["admissible"] is False
    assert verdict["admissible"] == [balanced.name]
    assert verdict["chosen"] == balanced.name


def test_no_admissible_plan_chooses_nothing_and_says_why() -> None:
    a = plan({"openalex-en", "core-en", "openalex-ar"})
    b = plan({"crossref-en", "semanticscholar-en", "openalex-ar"})
    means = {a.name: (0.75, 0.55), b.name: (0.55, 0.75)}
    plans_ = [a, b]

    verdict = topology.decision(
        plans_,
        vectors_for(plans_, means),
        DISCIPLINES,
        OPERATIONS,
        shipping=SHIPPING,
        resamples=RESAMPLES,
    )

    assert verdict["decided"] is False
    assert verdict["chosen"] is None
    assert "both languages" in verdict["reason"]


def test_a_plan_with_a_provider_that_failed_its_gate_is_gated_not_scored() -> None:
    gated = plan({"openalex-en", "semanticscholar-en", "openalex-ar"})
    fine = plan({"openalex-en", "crossref-en", "openalex-ar"})
    means = {gated.name: (0.90, 0.90), fine.name: (0.60, 0.60)}
    plans_ = [gated, fine]

    verdict = topology.choose(
        plans_,
        vectors_for(plans_, means),
        OPERATIONS,
        shipping=SHIPPING,
        eligible=frozenset({"openalex", "crossref", "core"}),
        resamples=RESAMPLES,
    )

    assert verdict["plans"][gated.name] == {"gated": True}
    assert verdict["chosen"] == fine.name
    assert verdict["best"]["ar"] == fine.arabic.name, "a gated source cannot set the bar"


def test_a_tie_on_everything_before_it_goes_to_the_shipping_plan() -> None:
    shipping = plan({"openalex-en", "crossref-en", "openalex-ar"})
    rival = plan({"openalex-en", "doaj-en", "openalex-ar"})
    operations = {**OPERATIONS, "doaj": {"p90_call_ms": 900.0, "calls_per_query": 1.0}}
    means = {shipping.name: 0.675, rival.name: 0.675}

    kept = topology.order(shipping, means, operations, shipping=SHIPPING)
    other = topology.order(rival, means, operations, shipping=SHIPPING)

    assert kept[:-2] == other[:-2], "nothing before the last resort separates them"
    assert kept < other


def test_the_order_is_providers_then_speed_then_searches_then_mean_then_the_shipping_plan() -> None:
    few = plan({"openalex-en", "openalex-ar"})
    many = plan({"openalex-en", "crossref-en", "openalex-ar"})
    means = {few.name: 0.5, many.name: 0.9}

    assert topology.order(few, means, OPERATIONS, shipping=SHIPPING) < topology.order(
        many, means, OPERATIONS, shipping=SHIPPING
    ), "fewer providers beats a higher mean"

    fast = plan({"crossref-en", "openalex-ar"})
    slow = plan({"core-en", "openalex-ar"})
    means = {fast.name: 0.5, slow.name: 0.5}
    assert (
        topology.order(fast, means, OPERATIONS, shipping=SHIPPING)[:2]
        < topology.order(slow, means, OPERATIONS, shipping=SHIPPING)[:2]
    )


def test_the_fewest_metered_searches_break_a_tie_of_speed() -> None:
    with_arabic_openalex = plan({"crossref-en", "openalex-ar"})
    without = plan({"crossref-en", "core-ar"})
    operations = {**OPERATIONS, "core": {"p90_call_ms": 900.0, "calls_per_query": 1.0}}

    assert (
        topology.tie_break(with_arabic_openalex, operations)[1]
        > topology.tie_break(without, operations)[1]
    )


def test_cross_validation_reports_the_share_of_folds_that_choose_the_same_plan() -> None:
    small = plan({"openalex-en", "crossref-en", "openalex-ar"})
    big = plan({"openalex-en", "crossref-en", "core-en", "openalex-ar"})
    means = {small.name: (0.65, 0.70), big.name: (0.66, 0.71)}
    plans_ = [small, big]

    verdict = topology.decision(
        plans_,
        vectors_for(plans_, means),
        DISCIPLINES,
        OPERATIONS,
        shipping=SHIPPING,
        resamples=RESAMPLES,
    )

    assert verdict["decided"] is True
    assert verdict["chosen"] == small.name
    assert verdict["cross_validation"]["agreement"] >= 0.7
    assert set(verdict["cross_validation"]["folds"]) == {"d0", "d1", "d2", "d3"}


# ----------------------------------------------------------------------- operations ---


def call(
    provider: str,
    outcomes: list[str],
    *,
    query: str = "q1",
    arm: str = "after",
    call_ms: int = 500,
    chars: int = 900,
) -> dict[str, Any]:
    attempts = [
        {"outcome": outcome, "call_ms": call_ms, "wait_ms": 0, "exchanges": []}
        for outcome in outcomes
    ]
    answered = outcomes[-1] in {"answered", "empty"}
    return {
        "kind": "call",
        "arm": arm,
        "query_id": query,
        "provider": provider,
        "outcome": outcomes[-1],
        "call_ms": call_ms if answered else None,
        "attempts": attempts,
        "works": [{"chars": chars}] if answered else [],
    }


def test_a_provider_with_three_attempts_is_available_if_it_answers_within_them_and_the_share() -> (
    None
):
    events = [
        call("semanticscholar", ["answered"], query="q1"),
        call("semanticscholar", ["rate_limited", "answered"], query="q2"),
        call("semanticscholar", ["rate_limited", "rate_limited", "answered"], query="q3"),
        call(
            "semanticscholar",
            ["rate_limited", "rate_limited", "rate_limited", "answered"],
            query="q4",
        ),
        call("semanticscholar", ["rate_limited"] * 3, query="q5"),
    ]

    row = topology.scorecard(events)["semanticscholar"]

    assert row["first_attempt_measured"]["count"] == 1
    assert row["answered_within_policy"]["count"] == 3, "the fourth try is not production's"
    assert row["answered_within_policy"]["attempts_allowed"] == 3
    assert row["cells_asked"] == 5


def test_a_single_attempt_provider_is_available_only_on_its_first_try() -> None:
    events = [
        call("crossref", ["answered"], query="q1"),
        call("crossref", ["rate_limited", "answered"], query="q2"),
    ]

    row = topology.scorecard(events)["crossref"]

    assert row["first_attempt_measured"]["count"] == 1
    assert row["answered_within_policy"]["count"] == 1


def test_an_answer_that_arrives_after_the_provider_s_share_does_not_count() -> None:
    slow = call("semanticscholar", ["rate_limited", "rate_limited", "answered"], call_ms=1800)

    row = topology.scorecard([slow])["semanticscholar"]

    assert row["answered_within_policy"]["count"] == 0, "1.8 s x 3 tries + two waits exceeds 4 s"


def test_a_cells_completion_is_the_summed_calls_and_the_waits_between_tries() -> None:
    event = call("semanticscholar", ["rate_limited", "rate_limited", "answered"], call_ms=300)

    elapsed, answered = topology.completion_ms(event, attempts=3, delay_ms=1100.0)

    assert answered
    assert elapsed == 3 * 300 + 2 * 1100.0


def test_a_cell_that_never_answered_ends_at_its_last_permitted_try() -> None:
    event = call("semanticscholar", ["rate_limited"] * 4, call_ms=300)

    elapsed, answered = topology.completion_ms(event, attempts=3, delay_ms=1100.0)

    assert not answered
    assert elapsed == 3 * 300 + 2 * 1100.0, "the fourth try is not production's"


def test_a_cell_with_no_attempts_ends_at_zero() -> None:
    event = {**call("crossref", ["answered"]), "attempts": []}

    assert topology.completion_ms(event, attempts=1, delay_ms=0.0) == (0.0, False)


def test_the_legacy_arm_and_unavailable_cells_are_not_part_of_the_record() -> None:
    events = [
        call("openalex", ["answered"], arm="before"),
        {**call("openalex", ["answered"], query="q2"), "outcome": "unavailable"},
    ]

    assert topology.scorecard(events) == {}


def test_the_gates_use_the_policy_rate_and_a_fallback_only_provider_can_still_be_eligible() -> None:
    card = {
        "semanticscholar": {
            "answered_within_policy": {"low": 0.78},
            "p90_call_ms": 2300.0,
            "citable_text_share": 0.4,
        },
        "core": {
            "answered_within_policy": {"low": 0.97},
            "p90_call_ms": 2100.0,
            "citable_text_share": 0.9,
        },
    }
    capacities = {
        "core": {"loads": {"10000": {"sustained_participation": 1.0}}},
        "semanticscholar": {"loads": {"10000": {"sustained_participation": 0.5}}},
    }

    verdicts = topology.gates(card, capacities)

    assert verdicts["semanticscholar"]["eligible"] is False
    assert verdicts["semanticscholar"]["availability"] is False
    assert verdicts["core"]["eligible"] is True
    assert verdicts["core"]["sole_capable"] is True
    assert topology.eligible_providers(verdicts) == {"core"}


@pytest.mark.parametrize("provider", ["semanticscholar", "core", "openalex"])
def test_attempts_allowed_is_the_plan_tables(provider: str) -> None:
    expected = {"semanticscholar": 3, "core": 1, "openalex": 1}[provider]

    assert topology.attempts_allowed(provider) == expected


# ------------------------------------------------------------------ the evidence's own record ---


def test_a_redone_providers_old_cells_are_not_part_of_the_operational_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from tests.tools.v2 import event, write_lines
    from tools import free_stack_data as data

    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    old = {**event("q1", "core", arm="added-en"), "started_at": "2026-10-01T00:00:00+00:00"}
    new = {**event("q1", "core", arm="added-en"), "started_at": "2026-10-01T02:00:00+00:00"}
    other = {**event("q1", "openalex", arm="added-en"), "started_at": "2026-10-01T00:00:00+00:00"}
    refused_then_asked = {
        **event("q2", "semanticscholar", arm="added-en"),
        "started_at": "2026-10-01T00:00:00+00:00",
    }
    write_lines(data.calls_path(data.Split.HELD_OUT), [old, other, refused_then_asked, new])
    headers = [
        {
            "kind": "run",
            "stage": "discover",
            "split": "heldout",
            "started_at": "2026-10-01T00:00:00+00:00",
            "inputs": {"redo": ""},
        },
        {
            "kind": "run",
            "stage": "discover",
            "split": "heldout",
            "started_at": "2026-10-01T01:00:00+00:00",
            "inputs": {"redo": "core"},
        },
    ]
    write_lines(data.runs_path(), headers)

    kept = topology.current_events(data.Split.HELD_OUT)

    assert [(e["provider"], e["started_at"][11:13]) for e in kept] == [
        ("openalex", "00"),
        ("semanticscholar", "00"),
        ("core", "02"),
    ]
