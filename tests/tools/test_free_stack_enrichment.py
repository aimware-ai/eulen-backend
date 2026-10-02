"""The enrichment analysis: its rules, each held to a case small enough to check by hand.

`FREE_STACK_ENRICHMENT_PREREGISTRATION.md` fixes the decision before the data: which pages are
arrival states, when a unit is delivered, which grace is admissible, which depth qualifies. These
tests are those sentences. The committed figures are reproduced from the committed evidence in
`test_free_stack_core_s2_evidence.py`.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest

from tools import free_stack_data as data
from tools import free_stack_enrichment as enrichment
from tools import free_stack_lattice as lattice
from tools import free_stack_rank as rank
from tools import free_stack_topology as topology

NOTHING: frozenset[str] = frozenset()
EVERYTHING = frozenset(enrichment.UNITS)


# ------------------------------------------------------------------ the arrival states ---


def test_there_are_four_arrival_states_none_first() -> None:
    states = enrichment.arrival_states()

    assert len(states) == 4
    assert states[0] == NOTHING
    assert states[-1] == EVERYTHING


@pytest.mark.parametrize(
    ("language", "delivered", "name"),
    [
        ("ar", NOTHING, "F:crossref-en+openalex-ar+openalex-en"),
        ("ar", {"core"}, "F:core-ar+core-en+crossref-en+openalex-ar+openalex-en"),
        (
            "ar",
            {"semanticscholar"},
            "F:crossref-en+openalex-ar+openalex-en+semanticscholar-ar+semanticscholar-en",
        ),
        ("en", NOTHING, "F:crossref-en+openalex-en"),
        ("en", {"core"}, "F:core-en+crossref-en+openalex-en"),
        ("en", EVERYTHING, "F:core-en+crossref-en+openalex-en+semanticscholar-en"),
    ],
)
def test_a_state_is_the_family_configuration_of_a4_plus_the_delivered_units(
    language: str, delivered: set[str], name: str
) -> None:
    assert enrichment.state_config(language, delivered) == name
    assert lattice.lookup(name).primary  # a configuration the family can replay


def test_a4_is_the_page_of_the_state_with_nothing_delivered() -> None:
    """The A4 of the topology decision, named the way the family names it."""
    assert enrichment.state_config("ar", NOTHING) == "F:crossref-en+openalex-ar+openalex-en"
    assert enrichment.state_config("en", NOTHING) == "F:crossref-en+openalex-en"


def test_the_ranking_plan_names_only_what_has_not_been_ranked() -> None:
    arabic = enrichment.plan("ar")
    english = enrichment.plan("en")

    assert set(arabic) == {"depth60", "deep", "depth120", "question"}
    assert set(english) == {"depth20", "depth30", "question"}
    assert arabic["question"] == [enrichment.state_config("ar", EVERYTHING)]
    assert english["question"] == [enrichment.state_config("en", EVERYTHING)]
    # A4's page at eighty was ranked by the sealed set's depth experiment already.
    assert enrichment.state_config("ar", NOTHING) not in arabic["deep"]
    assert len(arabic["deep"]) == 3
    assert all(len(configs) == 4 for key, configs in arabic.items() if key.startswith("depth"))
    assert all(len(configs) == 4 for key, configs in english.items() if key.startswith("depth"))


def test_every_depth_in_the_grid_has_a_variant_the_ranking_stage_records() -> None:
    for language, grid in enrichment.DEPTH_GRID.items():
        for depth in grid:
            variant = enrichment.VARIANT_OF_DEPTH[depth]
            assert variant in rank.VARIANTS, (language, depth)
            assert depth == enrichment.SHIPPING_DEPTH or rank.shortlist_for(variant) == depth


def test_the_ranking_stage_hands_the_reranker_the_variants_shortlist() -> None:
    assert rank.shortlist_for("question") is None
    assert rank.shortlist_for("english") is None
    assert rank.shortlist_for("deep") == 80
    assert [rank.shortlist_for(f"depth{n}") for n in (20, 30, 60, 120)] == [20, 30, 60, 120]


def test_the_enrichment_works_ranked_lines_have_a_file_of_their_own() -> None:
    split_ = data.Split.CONFIRM
    config = enrichment.state_config("ar", EVERYTHING)

    assert rank.destination(split_, config, enriched=True) == data.enriched_ranked_path(split_)
    assert rank.destination(split_, config) == data.added_ranked_path(split_)
    assert rank.destination(split_, "A4") == data.lattice_ranked_path(split_)


# ----------------------------------------------------------------------------- delivery ---


def clock(baseline: float, **units: tuple[float, bool]) -> enrichment.Timing:
    return enrichment.Timing(baseline_ms=baseline, units=units)


@pytest.mark.parametrize(
    ("grace", "delivered", "wait"),
    [
        (0, set(), 0.0),  # neither is in by the time A4 finishes
        (150, set(), 150.0),  # the first is 200 ms behind
        (250, {"core"}, 250.0),
        (800, {"core", "semanticscholar"}, 800.0),  # the wait ends when the last one does
        (5_000, {"core", "semanticscholar"}, 800.0),  # a longer grace is never waited for
    ],
)
def test_a_unit_is_delivered_if_it_answered_by_the_end_of_the_fan_out(
    grace: int, delivered: set[str], wait: float
) -> None:
    timing = clock(1_000.0, core=(1_200.0, True), semanticscholar=(1_800.0, True))

    got, added = enrichment.deliver(timing, grace)

    assert got == delivered
    assert added == pytest.approx(wait)


def test_a_unit_that_did_not_answer_is_never_delivered_however_long_the_grace() -> None:
    timing = clock(1_000.0, core=(1_200.0, False), semanticscholar=(1_300.0, True))

    got, _ = enrichment.deliver(timing, 2_000)

    assert got == {"semanticscholar"}


def test_enrichment_that_finished_before_a4_costs_the_turn_nothing() -> None:
    timing = clock(1_500.0, core=(900.0, True), semanticscholar=(1_400.0, True))

    got, added = enrichment.deliver(timing, 0)

    assert got == EVERYTHING
    assert added == 0.0


def test_the_fan_out_never_outlasts_the_providers_share_of_the_turn() -> None:
    timing = clock(3_900.0, core=(4_500.0, True))

    got, added = enrichment.deliver(timing, 2_000)

    assert added == pytest.approx(topology.SHARE_MS - 3_900.0)
    assert got == set()  # it had not answered by the end of the share


# ------------------------------------------------------------------------ the timings ---


def call(
    arm: str, query_id: str, provider: str, language: str, *attempts: tuple[str, float]
) -> Any:
    return {
        "kind": "call",
        "arm": arm,
        "query_id": query_id,
        "language": language,
        "provider": provider,
        "outcome": attempts[-1][0],
        "attempts": [{"outcome": outcome, "call_ms": ms} for outcome, ms in attempts],
    }


def test_the_recorded_attempts_give_each_cells_completion_under_the_production_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(data, "ROOT", tmp_path)
    events = [
        call("after", "cf-en-001", "openalex", "en", ("answered", 900.0)),
        call("after", "cf-en-001", "crossref", "en", ("answered", 400.0)),
        call("added-en", "cf-en-001", "core", "en", ("answered", 1_500.0)),
        # Semantic Scholar: refused twice, answered on the third try (1.1 s between tries).
        call(
            "added-en",
            "cf-en-001",
            "semanticscholar",
            "en",
            ("rate_limited", 300.0),
            ("rate_limited", 300.0),
            ("answered", 600.0),
        ),
    ]
    data.calls_path(data.Split.CONFIRM).write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )

    found = enrichment.timings(data.Split.CONFIRM)["cf-en-001"]

    assert found.baseline_ms == 900.0
    assert found.units["core"] == (1_500.0, True)
    done, answered = found.units["semanticscholar"]
    assert answered
    assert done == pytest.approx(300.0 + 300.0 + 600.0 + 2 * 1_100.0)


def test_a_query_without_a_baseline_cell_has_no_timing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(data, "ROOT", tmp_path)
    events = [call("added-en", "cf-en-002", "core", "en", ("answered", 800.0))]
    data.calls_path(data.Split.CONFIRM).write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )

    assert enrichment.timings(data.Split.CONFIRM) == {}


def test_the_first_event_of_a_cell_is_the_cell_not_a_later_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn meets the first attempt's refusal, not the campaign's later retry."""
    monkeypatch.setattr(data, "ROOT", tmp_path)
    events = [
        call("after", "cf-en-003", "openalex", "en", ("answered", 500.0)),
        call("after", "cf-en-003", "crossref", "en", ("answered", 500.0)),
        call("added-en", "cf-en-003", "core", "en", ("timeout", 3_000.0)),
        call("added-en", "cf-en-003", "core", "en", ("answered", 800.0)),
    ]
    data.calls_path(data.Split.CONFIRM).write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )

    found = enrichment.timings(data.Split.CONFIRM)["cf-en-003"]

    assert found.units["core"][1] is False


# --------------------------------------------------------------------- the grace rule ---


def row(low: float, p90: float, mean: float) -> dict[str, Any]:
    return {"minus_A4": {"low": low}, "added_wait_ms": {"p90": p90}, "mean": mean}


def curve(**by_grace: dict[str, Any]) -> dict[str, Any]:
    return {"graces": {grace.removeprefix("g"): value for grace, value in by_grace.items()}}


def both(**rows: dict[str, Any]) -> dict[str, Any]:
    empty = {str(g): row(-0.01, 0.0, 0.5) for g in enrichment.GRACES_MS}
    return {
        "ar": curve(**{f"g{g}": rows.get(f"g{g}", empty[str(g)]) for g in enrichment.GRACES_MS}),
        "en": curve(**{f"g{g}": rows.get(f"g{g}", empty[str(g)]) for g in enrichment.GRACES_MS}),
    }


def test_the_chosen_grace_is_the_best_mean_among_those_that_gain_in_both_languages_in_budget() -> (
    None
):
    per_language = both(
        g250=row(0.01, 250.0, 0.60),
        g500=row(0.02, 500.0, 0.62),
        g1000=row(0.03, 900.0, 0.65),  # the best, and over the wait budget
    )

    verdict = enrichment.choose_grace(per_language)

    assert verdict["admissible"] == [250, 500]
    assert verdict["chosen"] == 500


def test_a_grace_that_does_not_gain_in_one_language_is_not_admissible() -> None:
    per_language = both(g250=row(0.01, 250.0, 0.6), g500=row(0.02, 500.0, 0.7))
    per_language["en"]["graces"]["500"] = row(-0.001, 500.0, 0.7)

    assert enrichment.choose_grace(per_language)["admissible"] == [250]


def test_a_tie_is_broken_to_the_smaller_grace() -> None:
    per_language = both(g250=row(0.01, 250.0, 0.6000), g500=row(0.01, 500.0, 0.6004))

    assert enrichment.choose_grace(per_language)["chosen"] == 250


def test_nothing_is_chosen_when_no_grace_is_admissible_and_the_reason_is_given() -> None:
    verdict = enrichment.choose_grace(both(g500=row(0.02, 501.0, 0.9)))

    assert verdict["chosen"] is None
    assert verdict["admissible"] == []
    assert "reason" in verdict


# ------------------------------------------------------------------------- the depth rule ---


def values_with(language: str, columns: dict[int, list[float]]) -> enrichment.Values:
    """`Values` over one state, built without the evidence: depth -> per-query scores."""
    built = object.__new__(enrichment.Values)
    n = len(next(iter(columns.values())))
    built.ids = [f"q{i}" for i in range(n)]
    built.by_depth = {
        (state, depth): scores
        for state in enrichment.arrival_states()
        for depth, scores in columns.items()
    }
    return built


def noisy(centre: float, n: int = 100, seed: int = 1) -> list[float]:
    rng = random.Random(seed)
    return [min(1.0, max(0.0, centre + rng.gauss(0.0, 0.05))) for _ in range(n)]


def timing_for(ids: list[str]) -> dict[str, enrichment.Timing]:
    return {q: clock(1_000.0) for q in ids}


def test_a_depth_that_is_clearly_better_after_correction_is_chosen() -> None:
    base = noisy(0.5)
    columns = {
        40: base,
        60: [x + 0.02 for x in base],
        80: [x + 0.05 for x in base],
        120: [x + 0.049 for x in base],
    }
    values = values_with("ar", columns)

    section = enrichment.depth_section(values, timing_for(values.ids), None, "ar", seed=7)

    assert section["chosen"] == 80
    assert section["minus_forty"]["80"]["holm_adjusted_p"] < 0.05


def test_a_depth_that_gains_but_is_too_slow_for_the_reranker_is_not_chosen() -> None:
    """Deviation D2: each depth must be inside the reranker's latency bound itself."""
    base = noisy(0.5)
    columns = {
        40: base,
        60: [x + 0.02 for x in base],
        80: [x + 0.05 for x in base],
        120: [x + 0.08 for x in base],
    }
    values = values_with("ar", columns)
    clocks = timing_for(values.ids)

    slow_best = enrichment.depth_section(
        values, clocks, None, "ar", seed=7, within_latency=[40, 60, 80]
    )
    all_fast = enrichment.depth_section(values, clocks, None, "ar", seed=7, within_latency=None)

    assert slow_best["chosen"] == 80
    assert all_fast["chosen"] == 120


def test_no_depth_is_adopted_for_a_gain_the_correction_cannot_tell_from_noise() -> None:
    base = noisy(0.5)
    other = noisy(0.5, seed=2)
    columns = {40: base, 60: other, 80: noisy(0.5, seed=3), 120: noisy(0.5, seed=4)}
    values = values_with("ar", columns)

    section = enrichment.depth_section(values, timing_for(values.ids), None, "ar", seed=7)

    assert section["chosen"] == enrichment.SHIPPING_DEPTH


def test_a_worse_depth_is_never_chosen_however_significant() -> None:
    base = noisy(0.5)
    columns = {20: [x - 0.1 for x in base], 30: [x - 0.05 for x in base], 40: base}
    values = values_with("en", columns)

    section = enrichment.depth_section(values, timing_for(values.ids), None, "en", seed=7)

    assert section["chosen"] == enrichment.SHIPPING_DEPTH
    assert section["minus_forty"]["20"]["difference"] < 0.0


def test_the_depth_curve_on_policy_pages_reads_the_state_each_query_was_in() -> None:
    """Delivered states pick the page: at grace zero with no unit in time, every query is A4's."""
    none_state = {(NOTHING, d): [0.1] * 4 for d in enrichment.DEPTH_GRID["en"]}
    full_state = {(EVERYTHING, d): [0.9] * 4 for d in enrichment.DEPTH_GRID["en"]}
    values = object.__new__(enrichment.Values)
    values.ids = ["a", "b", "c", "d"]
    values.by_depth = {**none_state, **full_state}
    clocks = {
        "a": clock(1_000.0, core=(5_000.0, True), semanticscholar=(5_000.0, True)),
        "b": clock(1_000.0, core=(900.0, True), semanticscholar=(900.0, True)),
        "c": clock(1_000.0, core=(5_000.0, True), semanticscholar=(5_000.0, True)),
        "d": clock(1_000.0, core=(900.0, True), semanticscholar=(900.0, True)),
    }

    scores, waits = values.policy(clocks, 0.0, enrichment.SHIPPING_DEPTH)

    assert scores == [0.1, 0.9, 0.1, 0.9]
    assert waits == [0.0, 0.0, 0.0, 0.0]


def test_the_derivation_the_preregistration_proposed_is_kept_only_to_report_it_fails() -> None:
    """With a pointwise scorer over works, depth `d` is the 80-deep order restricted to the fused
    first `d`; the check that it matches the recorded page is what failed (deviation D1)."""
    fused = ["a", "b", "c", "d", "e"]
    deep = ["e", "c", "a", "d", "b"]

    assert enrichment.derived_page(fused, deep, 3) == ["c", "a", "b", "d", "e"]
    assert enrichment.derived_page(fused, deep, 5) == deep
