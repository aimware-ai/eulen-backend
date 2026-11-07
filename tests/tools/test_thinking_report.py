"""The thinking-effort statistics (`eval/thinking/PREREGISTRATION.md` §9-§11).

**The committed statistics are reproduced from the committed rows, byte for byte.** That is
the claim `tools/thinking_report.py` makes about itself — "the numbers in the report are
reproducible from the raw rows beside them". The credit model is an input rather than a
lookup, so the record reproduces under the model it states: the fixed $0.001 credit and the
decided capacities, since 2026-09-27. The statistical primitives the decision rests on are
pinned separately, on inputs whose answers are known.
"""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path

import pytest

from config import Environment, load_settings
from tools import thinking_report as report

RECORDED_UNDER = report.CreditModel(
    credit_usd=0.001,
    windows={
        "idle": (123.0, 400.0),
        "mach": (203.0, 660.0),
        "escape": (627.0, 2040.0),
    },
)
"""§18's model the committed statistics state: the fixed $0.001 credit and the six decided
general-pool capacities (founder, 2026-09-27). It is the record's model, kept as history: Idle's
windows were re-sized to 69 / 225 on 2026-11-07 (§32.104), and the record is not re-projected
under them, as the previous provider's measurements are not re-priced."""


@pytest.mark.parametrize("split", ["primary", "holdout"])
def test_the_committed_statistics_are_reproduced_byte_for_byte(split: str) -> None:
    payload = report._finite(report.analyse(split, credit_model=RECORDED_UNDER))

    committed = (report.THINKING / f"statistics-{split}.json").read_text(encoding="utf-8")
    assert report.render(payload) == committed


def test_the_projection_follows_the_model_it_is_given() -> None:
    """A turn is charged its cost, so the credits per turn follow the credit's value and the
    turns a window buys follow the capacities — which is why the model must be an input."""
    today = report.CreditModel.from_settings(load_settings(Environment.LOCAL))
    doubled = report.CreditModel(credit_usd=today.credit_usd * 2, windows=today.windows)
    payload = report.analyse("holdout", credit_model=today)["subscription_projection"]
    cheaper = report.analyse("holdout", credit_model=doubled)["subscription_projection"]

    assert today.credit_usd == RECORDED_UNDER.credit_usd
    assert today.windows["idle"] == (69.0, 225.0)  # §32.104; the record states 123 / 400
    arm, figures = next(iter(payload["by_arm"].items()))
    assert figures["credits_per_turn"] == round(figures["usd_per_turn"] / today.credit_usd, 3)
    assert cheaper["by_arm"][arm]["credits_per_turn"] == pytest.approx(
        figures["credits_per_turn"] / 2, abs=0.001
    )
    assert payload["usd_per_exhausted_window"]["idle"]["five_day"] == round(
        today.windows["idle"][1] * today.credit_usd, 4
    )


def test_main_writes_the_statistics_where_it_is_pointed(tmp_path: Path) -> None:
    for kind in ("runs", "judgments"):
        (tmp_path / kind).mkdir()
        shutil.copy(report.THINKING / kind / "holdout.jsonl", tmp_path / kind / "holdout.jsonl")

    assert report.main(["--split", "holdout", "--directory", str(tmp_path)]) == 0

    written = json.loads((tmp_path / "statistics-holdout.json").read_text(encoding="utf-8"))
    assert written["split"] == "holdout"
    assert written["decision"]["rule"] == "eval/thinking/PREREGISTRATION.md §10"


def test_a_split_with_no_evidence_reports_that_rather_than_a_ranking(tmp_path: Path) -> None:
    assert report.main(["--split", "primary", "--directory", str(tmp_path)]) == 2
    written = json.loads((tmp_path / "statistics-primary.json").read_text(encoding="utf-8"))
    assert written == {"error": "missing runs or judgments for split 'primary'"}


# ---------------------------------------------------------------- the primitives ---


def test_an_unrepresentable_number_is_written_as_null() -> None:
    assert report._finite({"a": [math.nan, 1.0, {"b": math.inf}]}) == {
        "a": [None, 1.0, {"b": None}]
    }


def test_the_bootstrap_resamples_scenarios_and_is_seeded() -> None:
    values = {"s1": [1.0, 1.0], "s2": [3.0], "s3": [2.0, 2.0, 2.0]}

    first = report.bootstrap_mean(values, resamples=500, seed=7)
    again = report.bootstrap_mean(values, resamples=500, seed=7)

    assert first == again
    point, low, high = first
    assert point == pytest.approx(11.0 / 6.0)
    assert 1.0 <= low <= point <= high <= 3.0
    assert all(math.isnan(v) for v in report.bootstrap_mean({}, resamples=10, seed=1))
    assert all(math.isnan(v) for v in report.bootstrap_difference({}, resamples=10, seed=1))


def test_a_paired_difference_is_the_mean_of_the_differences() -> None:
    point, low, high = report.bootstrap_difference(
        {"s1": [(3.0, 1.0)], "s2": [(2.0, 1.0), (4.0, 1.0)]}, resamples=200, seed=3
    )

    assert point == pytest.approx(2.0)
    assert low <= point <= high


def test_cliffs_delta_and_matched_dominance() -> None:
    assert report.cliffs_delta([3.0, 4.0], [1.0, 2.0]) == 1.0
    assert report.cliffs_delta([1.0], [1.0]) == 0.0
    assert math.isnan(report.cliffs_delta([], [1.0]))
    assert report.matched_dominance([(2.0, 1.0), (1.0, 2.0), (3.0, 1.0)]) == pytest.approx(1 / 3)
    assert math.isnan(report.matched_dominance([]))


def test_wilcoxon_reads_no_difference_as_no_evidence() -> None:
    assert report.wilcoxon([]) == 1.0
    assert report.wilcoxon([(1.0, 1.0), (2.0, 2.0)]) == 1.0
    assert 0.0 < report.wilcoxon([(float(i + 2), float(i)) for i in range(10)]) < 0.05


def test_holm_adjusts_in_order_and_never_decreases() -> None:
    adjusted = report.holm({"a": 0.01, "b": 0.04, "c": 0.03})

    assert adjusted == {"a": 0.03, "c": 0.06, "b": 0.06}
    assert report.holm({"only": 0.9}) == {"only": 0.9}
    assert report.holm({"x": 0.6, "y": 0.7}) == {"x": 1.0, "y": 1.0}


def test_krippendorff_alpha_on_known_agreement() -> None:
    assert report.krippendorff_alpha_interval([[1.0, 1.0], [3.0, 3.0], [2.0, 2.0]]) == 1.0
    assert report.krippendorff_alpha_interval([[1.0, 3.0], [3.0, 1.0]]) < 0
    assert math.isnan(report.krippendorff_alpha_interval([[1.0]]))
    assert math.isnan(report.krippendorff_alpha_interval([[2.0, 2.0], [2.0, 2.0]]))


def test_a_dominated_arm_is_off_the_frontier() -> None:
    arms = {
        "low": {"composite": 3.0, "usd": 1.0, "latency_p90": 10.0},
        "medium": {"composite": 3.5, "usd": 2.0, "latency_p90": 20.0},
        "high": {"composite": 3.4, "usd": 3.0, "latency_p90": 30.0},
    }

    assert report.pareto(arms) == ["low", "medium"]


def test_economics_ignores_failed_turns_and_pairs_reasoning_with_output() -> None:
    rows = [
        {
            "arm": "low",
            "unit": "u",
            "language": "en",
            "latency_seconds": 2.0,
            "first_delta_seconds": 1.0,
            "real_cost_usd": 0.01,
            "generation_reasoning_tokens": 50,
            "generation_output_tokens": 100,
            "answer_words": 10,
            "grounded": True,
        },
        {
            "arm": "low",
            "unit": "u",
            "language": "ar",
            "latency_seconds": 4.0,
            "real_cost_usd": 0.02,
            "generation_output_tokens": 300,
            "answer_words": 20,
            "grounded": False,
        },
        {"arm": "low", "error": "timeout", "latency_seconds": 99.0},
    ]

    [low] = report.economics(rows).values()

    assert low["turns"] == 2
    assert low["latency_seconds"]["max"] == 4.0
    assert low["generation_tokens"]["reasoning_share_of_output"] == 0.5
    assert low["generation_tokens"]["reasoning_reported_turns"] == 1
    assert low["by_language"]["ratio_ar_over_en"] == 2.0
    assert low["usd_per_conversation_mean"] is None  # no unit reached three turns
    assert low["grounded_rate"] == 0.5


def test_the_decision_rule_needs_an_eligible_arm() -> None:
    decision = report.apply_decision_rule(
        items=[],
        per_arm={},
        money={},
        eligible=[],
        difficult_keys=set(),
        languages=[],
        cost_ceiling_usd=None,
    )

    assert decision == {"selected": None, "why": "no eligible arms"}
