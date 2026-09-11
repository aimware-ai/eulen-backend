"""§33.1 item 2's calibration: from the measured auxiliary cost to a configured `w_aux`.

```
uv run python -m tools.aux_calibration --out eval/launch/aux_calibration.json
```

**What is being traded.** A user turn is charged `min(weight, its own measured cost) +
w_aux` (`eulen/accounts/ledger.py`'s `settle`): the generation is settled against reality
and `w_aux` is a flat charge for the auxiliary work — the router in the turn, the memory
judge and the title after it. Raising it recovers more of that work from the turn that
caused it, and every extra credit is also a turn fewer per window for a student at their
limit, which is a provider request fewer. So one number moves four things at once: credit
consumption, turns per window, auxiliary-cost recovery and provider load. This computes all
four for any value, from `eval/launch/aux_overhead.json` and the configuration alone.

**The rule, fixed before the numbers.**

1. **Floor — the tier ceilings hold.** Every tier's capacity was sized as its monthly COGS
   ceiling divided by `CREDIT_COST_USD` (`EULEN_UNIT_ECONOMICS.md` §5.2), so a student at
   their limit stays inside the ceiling only while each charged credit costs no more than
   that. The floor is the smallest `w_aux` at which the heaviest measured turn — a fresh,
   titled thread — meets it.
2. **Ceiling — nobody overpays for auxiliary work.** The lightest measured turn (a
   follow-up, with no title call) must not be charged more than its auxiliary calls cost.
3. **Within that band, the lowest value** — it keeps the most turns per window — rounded
   **up** to one decimal place, so the floor still holds after rounding.

**Medium turns only, deliberately.** Medium is the dial every account starts on, and it is
the only one the measurement drove; Low and High own-work costs were not measured, so
nothing here is extrapolated to them.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from config.base import AppSettings

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent
MEASUREMENT: Final = REPOSITORY_ROOT / "eval" / "launch" / "aux_overhead.json"

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2

INITIAL_W_AUX: Final = Decimal("0.4")
"""§18.3's initial value, and the allowance students were told a turn costs against. The
reference every capacity change below is stated relative to."""

STEP: Final = Decimal("0.1")
"""The rounding step: one decimal place, rounded up."""

QUANTUM: Final = Decimal("0.0001")


@dataclass(frozen=True, slots=True)
class Turn:
    """A measured Medium turn, in credits, from `tools.aux_overhead`'s report."""

    own_work: Decimal
    """The generation — what the turn is settled against."""
    auxiliary_fresh: Decimal
    """Router, memory judge and title: a turn that opens a thread."""
    auxiliary_follow_up: Decimal
    """The same without the title call: a turn in an existing thread."""
    requests: Decimal
    """Provider requests per turn, the generation included."""
    one_credit_usd: Decimal


def measured_turn(report: dict[str, Any]) -> Turn:
    """The inputs, read from the measurement rather than restated."""
    turns = Decimal(report["turns_measured"])
    one_credit = Decimal(report["one_credit_usd"])
    purposes = report["by_purpose"]

    def in_credits(purpose: str) -> Decimal:
        return Decimal(purposes[purpose]["cost_usd"]) / turns / one_credit

    auxiliary = sum((in_credits(p) for p in purposes if p != "chat"), Decimal(0))
    title = in_credits("title") if "title" in purposes else Decimal(0)
    return Turn(
        own_work=in_credits("chat"),
        auxiliary_fresh=auxiliary,
        auxiliary_follow_up=auxiliary - title,
        requests=sum((Decimal(entry["calls"]) for entry in purposes.values()), Decimal(0)) / turns,
        one_credit_usd=one_credit,
    )


def evaluate(turn: Turn, w_aux: Decimal, settings: AppSettings) -> dict[str, Any]:
    """Credit consumption, turns per window, recovery and load for one value."""
    weight = Decimal(str(settings.credit_weight_medium))
    charge = min(weight, turn.own_work) + w_aux
    reference = weight + INITIAL_W_AUX
    allowance = Decimal(str(settings.credit_cost_usd))

    def per_credit(auxiliary: Decimal) -> Decimal:
        return (turn.own_work + auxiliary) * turn.one_credit_usd / charge

    windows = {
        "idle": settings.credits_idle_5h,
        "mach": settings.credits_mach_5h,
        "escape": settings.credits_escape_5h,
    }
    return {
        "w_aux": str(w_aux),
        "medium_turn_charge": str(charge.quantize(QUANTUM)),
        "medium_turns_per_5h_window": {
            tier: int(Decimal(str(capacity)) / charge) for tier, capacity in windows.items()
        },
        "medium_turns_vs_initial": str((reference / charge).quantize(QUANTUM)),
        "auxiliary_recovered": {
            "fresh_thread": str((w_aux / turn.auxiliary_fresh).quantize(QUANTUM)),
            "follow_up": str((w_aux / turn.auxiliary_follow_up).quantize(QUANTUM)),
        },
        "real_cost_per_charged_credit_usd": {
            "fresh_thread": str(per_credit(turn.auxiliary_fresh).quantize(Decimal("1e-7"))),
            "follow_up": str(per_credit(turn.auxiliary_follow_up).quantize(Decimal("1e-7"))),
        },
        "within_cogs_ceiling": per_credit(turn.auxiliary_fresh) <= allowance,
        "overcharges_follow_ups": w_aux > turn.auxiliary_follow_up,
        "provider_requests_per_charged_credit": str((turn.requests / charge).quantize(QUANTUM)),
    }


def select(turn: Turn, settings: AppSettings) -> tuple[Decimal | None, Decimal, Decimal]:
    """The rule in this module's docstring: `(chosen, floor, ceiling)`, `chosen` being
    `None` when the band is empty."""
    weight = Decimal(str(settings.credit_weight_medium))
    allowance = Decimal(str(settings.credit_cost_usd))
    heaviest = (turn.own_work + turn.auxiliary_fresh) * turn.one_credit_usd
    floor = max(heaviest / allowance - min(weight, turn.own_work), Decimal(0))
    ceiling = turn.auxiliary_follow_up
    chosen = (floor / STEP).to_integral_value(rounding=ROUND_CEILING) * STEP
    return (chosen if chosen <= ceiling else None), floor, ceiling


def calibrate(report: dict[str, Any], settings: AppSettings) -> tuple[int, dict[str, Any]]:
    turn = measured_turn(report)
    chosen, floor, ceiling = select(turn, settings)
    five_times = INITIAL_W_AUX * 5
    # The value at which a Medium turn is charged what the initial allowance promised — the
    # "no fewer Medium turns" end of the trade.
    unchanged_capacity = (
        Decimal(str(settings.credit_weight_medium))
        + INITIAL_W_AUX
        - min(Decimal(str(settings.credit_weight_medium)), turn.own_work)
    )
    candidates = {
        "initial": INITIAL_W_AUX,
        "unchanged_medium_capacity": unchanged_capacity.quantize(QUANTUM),
        "five_times_initial": five_times,
        "full_measured_fresh_thread": turn.auxiliary_fresh.quantize(QUANTUM),
    }
    if chosen is not None:
        candidates["chosen"] = chosen
    payload: dict[str, Any] = {
        "item": "§33.1 item 2 — calibrating w_aux from its measurement",
        "measurement": "eval/launch/aux_overhead.json",
        "measured_medium_turn_credits": {
            "own_work": str(turn.own_work.quantize(QUANTUM)),
            "auxiliary_fresh_thread": str(turn.auxiliary_fresh.quantize(QUANTUM)),
            "auxiliary_follow_up": str(turn.auxiliary_follow_up.quantize(QUANTUM)),
            "provider_requests": str(turn.requests.quantize(QUANTUM)),
        },
        "credit_cost_usd": str(settings.credit_cost_usd),
        "floor": str(floor.quantize(QUANTUM)),
        "ceiling": str(ceiling.quantize(QUANTUM)),
        "chosen": None if chosen is None else str(chosen),
        "candidates": {name: evaluate(turn, value, settings) for name, value in candidates.items()},
    }
    if chosen is None:
        payload["error"] = (
            "No value keeps the heaviest turn inside the COGS ceiling without overcharging "
            "the lightest for auxiliary work; that is a bucket-sizing question, not a "
            "coefficient one."
        )
        return EXIT_UNRUNNABLE, payload
    return EXIT_OK, payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aux_calibration", description="§33.1 item 2's w_aux calibration."
    )
    parser.add_argument("--measurement", type=Path, default=MEASUREMENT)
    parser.add_argument("--out", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if not arguments.measurement.exists():
        print(f"No measurement at {arguments.measurement}; run tools.aux_overhead first.")  # noqa: T201
        return EXIT_UNRUNNABLE
    report = json.loads(arguments.measurement.read_text(encoding="utf-8"))
    status, payload = calibrate(report, load_settings(Environment.LOCAL))
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if arguments.out is not None:
        arguments.out.parent.mkdir(parents=True, exist_ok=True)
        arguments.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)  # noqa: T201 — this is a CLI
    return status


if __name__ == "__main__":
    sys.exit(main())
