"""A hold is judged on whole scenarios it was not derived from (§18.5)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from tools import hold_validation
from tools.hold_validation import Turn


def turns(scenario: str, dial: str, *costs: int) -> list[Turn]:
    return [Turn(scenario=scenario, dial=dial, credits=Decimal(cost)) for cost in costs]


def test_a_scenario_is_never_judged_by_a_hold_that_contains_it() -> None:
    corpus = [
        *turns("cheap-a", "high", 1, 2, 3),
        *turns("cheap-b", "high", 2, 3, 4),
        *turns("proofs", "high", 90, 95, 99),
    ]

    result = hold_validation.leave_one_scenario_out(corpus)

    # Left in, 99 would hold the proof turns; left out, the rest cannot predict them.
    assert result["high"]["over_their_hold"] == 3
    assert result["high"]["turns"] == 9


def test_the_forward_test_counts_only_scenarios_the_holds_never_saw() -> None:
    earlier = turns("seen", "low", 10, 20)
    later = [*turns("seen", "low", 500), *turns("new", "low", 15, 25)]

    result = hold_validation.forward(earlier, later)

    assert result["low"]["hold_credits"] == 20
    assert result["low"]["turns"] == 2
    assert result["low"]["over_their_hold"] == 1


def test_the_smallest_share_is_judged_at_every_level_not_their_pool() -> None:
    calm = [turns(f"s{index}", "low", 5, 5, 5) for index in range(20)]
    wild = [turns(f"s{index}", "max", 5, 5, 5 + 100 * (index == 0)) for index in range(20)]
    corpus = [turn for group in (*calm, *wild) for turn in group]

    assert hold_validation.smallest_share_meeting_target(corpus) >= Decimal("0.95")


def test_the_interval_covers_the_rate() -> None:
    low, high = hold_validation.wilson(5, 100)

    assert low < 0.05 < high


def test_a_turn_costs_what_the_shipped_record_says_it_cost() -> None:
    """The validation judges the holds the product ships, so it must price turns as they were
    derived: `input_tokens` is the uncached remainder, and subtracting the cached count again
    understated every cached turn."""
    record = json.loads(
        Path("eulen/accounts/pricing/calibration/deepseek/standard/deepseek-flash.json").read_text(
            encoding="utf-8"
        )
    )
    measured = hold_validation.load(hold_validation.CURRENT)

    for dial, shapes in record["turns"].items():
        expected = sorted(
            (
                input_tokens * hold_validation.PEAK_INPUT
                + cached * hold_validation.PEAK_CACHED
                + output * hold_validation.PEAK_OUTPUT
            )
            / Decimal(1000)
            for input_tokens, cached, output in shapes
        )
        assert sorted(turn.credits for turn in measured if turn.dial == dial) == expected


def test_a_council_session_is_judged_against_the_hold_the_others_derive() -> None:
    costs = [Decimal(value) for value in (10, 20, 30, 40)]

    report = hold_validation.council_report({"high": costs})

    assert report["levels"]["high"]["over_their_hold"] == 1, "only the costliest"
    assert report["levels"]["high"]["expected_rate"] == 0.2
    assert report["overall"]["turns"] == 4


def test_the_committed_report_is_what_its_evidence_derives(tmp_path: Path) -> None:
    written = tmp_path / "report.json"

    assert hold_validation.main(["--out", str(written)]) == 0

    derived = json.loads(written.read_text(encoding="utf-8"))
    committed = json.loads(Path("eval/reservations/hold_validation.json").read_text("utf-8"))
    assert derived == committed
    assert Decimal(str(derived["at_the_configured_share"]["overall"]["rate"])) <= (
        hold_validation.TARGET
    )
