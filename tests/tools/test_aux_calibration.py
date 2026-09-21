"""§33.1 item 2's calibration rule — the arithmetic that picked the configured `w_aux`.

The first test is the one that matters most: it ties the configuration to the evidence. A
future change to either — a re-measurement, a new weight, a new credit cost — that moves
the selected value without the configuration following fails here rather than drifting.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from config.base import AppSettings
from tools import aux_calibration as ac


def report(*, chat: str, router: str, memory: str, title: str) -> dict[str, Any]:
    """A one-turn measurement at one credit = $0.0001, in `tools.aux_overhead`'s shape."""
    costs = {"chat": chat, "router": router, "memory_lifecycle": memory, "title": title}
    return {
        "turns_measured": 1,
        "one_credit_usd": "0.0001",
        "by_purpose": {purpose: {"calls": 1, "cost_usd": cost} for purpose, cost in costs.items()},
    }


# 2.0 credits of own work, 2.0 of auxiliary work on a fresh thread and 1.5 on a follow-up.
TURN = report(chat="0.0002", router="0.00005", memory="0.0001", title="0.00005")


def priced(settings: AppSettings, credit_cost_usd: str) -> AppSettings:
    return settings.model_copy(update={"credit_cost_usd": float(credit_cost_usd)})


def test_the_configured_w_aux_is_what_the_committed_measurement_selects(
    settings: AppSettings,
) -> None:
    measurement = json.loads(ac.MEASUREMENT.read_text(encoding="utf-8"))

    status, payload = ac.calibrate(measurement, settings)

    assert status == ac.EXIT_OK
    assert Decimal(payload["chosen"]) == Decimal(str(settings.credit_weight_auxiliary))


def test_the_inputs_are_read_from_the_measurement() -> None:
    turn = ac.measured_turn(TURN)

    assert turn.own_work == Decimal(2)
    assert turn.auxiliary_fresh == Decimal(2)
    assert turn.auxiliary_follow_up == Decimal("1.5")
    assert turn.requests == Decimal(4)


def test_a_floor_on_a_step_is_kept(settings: AppSettings) -> None:
    # $0.0004 of real cost at $0.000125 a credit needs 3.2 credits: 2.0 own work + 1.2.
    chosen, floor, _ = ac.select(ac.measured_turn(TURN), priced(settings, "0.000125"))

    assert floor == Decimal("1.2")
    assert chosen == Decimal("1.2")


def test_the_floor_is_rounded_up_not_to_nearest(settings: AppSettings) -> None:
    """Rounding 1.23 to 1.2 would put the heaviest turn back over the COGS ceiling — the
    one thing the floor exists to prevent."""
    chosen, floor, _ = ac.select(ac.measured_turn(TURN), priced(settings, "0.000124"))

    assert Decimal("1.2") < floor < Decimal("1.25")
    assert chosen == Decimal("1.3")


def test_an_empty_band_is_refused_rather_than_resolved(settings: AppSettings) -> None:
    """When holding the ceiling would overcharge a follow-up, no coefficient is honest, and
    the answer is a bucket-sizing decision for the founders (§33.1 item 2)."""
    status, payload = ac.calibrate(TURN, priced(settings, "0.0001"))

    assert status == ac.EXIT_UNRUNNABLE
    assert payload["chosen"] is None
    assert "bucket-sizing" in payload["error"]


def test_a_value_is_evaluated_on_all_four_quantities(settings: AppSettings) -> None:
    turn = ac.measured_turn(TURN)

    at = ac.evaluate(turn, Decimal("1.2"), priced(settings, "0.000125"))

    # Own work 2.0 is under Medium's 2.5 weight, so it is charged at cost plus the allowance.
    assert Decimal(at["medium_turn_charge"]) == Decimal("3.2")
    assert Decimal(at["auxiliary_recovered"]["fresh_thread"]) == Decimal("0.6")
    assert Decimal(at["auxiliary_recovered"]["follow_up"]) == Decimal("0.8")
    assert Decimal(at["provider_requests_per_charged_credit"]) == Decimal("1.25")
    assert at["within_cogs_ceiling"] is True
    assert at["overcharges_follow_ups"] is False
    assert at["medium_turns_per_5h_window"]["idle"] == int(
        Decimal(str(settings.credits_idle_5h)) / Decimal("3.2")
    )


def test_overcharging_a_follow_up_is_flagged(settings: AppSettings) -> None:
    at = ac.evaluate(ac.measured_turn(TURN), Decimal("1.6"), settings)

    assert at["overcharges_follow_ups"] is True


def test_the_cli_writes_what_it_prints(tmp_path: Path) -> None:
    measurement = tmp_path / "aux_overhead.json"
    measurement.write_text(json.dumps(TURN), encoding="utf-8")
    out = tmp_path / "nested" / "calibration.json"

    status = ac.main(["--measurement", str(measurement), "--out", str(out)])

    assert status in (ac.EXIT_OK, ac.EXIT_UNRUNNABLE)
    assert "candidates" in json.loads(out.read_text(encoding="utf-8"))


def test_a_missing_measurement_is_unrunnable(tmp_path: Path) -> None:
    assert ac.main(["--measurement", str(tmp_path / "absent.json")]) == ac.EXIT_UNRUNNABLE
