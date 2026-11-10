"""How often a hold is exceeded by turns it was not derived from (§18.5, §32.108).

```
uv run python -m tools.hold_validation --out eval/reservations/hold_validation.json
```

**A hold is a prediction, so it is judged on turns it has not seen.** The unit left out is a whole
scenario, because the turns of one scenario resemble each other far more than turns of two: holding
out single turns would leave each one's siblings in the sample and flatter the result. The first
measurement (`eval/reservations/calibration_nine_scenarios/`) missed its target for exactly this
reason: 7 of 72 held-out turns went over, and every one but one was a single proof-heavy scenario.

Two tests, both offline and free:

- **Leave one scenario out**, over the whole measured corpus.
- **Forward**: the holds the first nine scenarios derive, against the nine scenarios that were not
  measured until afterwards.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from eulen.accounts.pricing.holds import HOLD_QUANTILE, held_quantile

CURRENT: Final = Path("eval/economics/holds_deepseek")
EARLIER: Final = Path("eval/reservations/calibration_nine_scenarios")
TARGET: Final = Decimal("0.05")
"""The founder's: no more than one turn in twenty costs more than its hold."""

CHAT_MODEL: Final = "deepseek-flash"
PEAK_INPUT: Final = Decimal("0.30")
PEAK_CACHED: Final = Decimal("0.006")
PEAK_OUTPUT: Final = Decimal("1.20")


@dataclass(frozen=True, slots=True)
class Turn:
    scenario: str
    dial: str
    credits: Decimal


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def load(directory: Path) -> list[Turn]:
    """Each measured turn at what its chat-model calls cost at the peak price, in credits."""
    turns = _rows(directory / "turns.jsonl")
    cost: dict[str, Decimal] = defaultdict(Decimal)
    for call in _rows(directory / "calls.jsonl"):
        if call.get("model_served", call.get("model")) != CHAT_MODEL:
            continue
        cached = int(call["cached_input_tokens"])
        uncached = int(call["input_tokens"]) - cached
        output = int(call["output_tokens"])
        cost[str(call["reservation_id"])] += (
            uncached * PEAK_INPUT + cached * PEAK_CACHED + output * PEAK_OUTPUT
        ) / Decimal(1000)
    return [
        Turn(scenario=row["scenario_id"], dial=row["dial"], credits=cost[row["reservation_id"]])
        for row in turns
    ]


def wilson(misses: int, total: int) -> list[float]:
    """The 95% Wilson interval on a rate."""
    if total == 0:
        return [0.0, 1.0]
    z = 1.959964
    rate = misses / total
    centre = (rate + z * z / (2 * total)) / (1 + z * z / total)
    spread = (z * math.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total))) / (
        1 + z * z / total
    )
    return [round(max(0.0, centre - spread), 4), round(min(1.0, centre + spread), 4)]


def _summary(misses: int, total: int) -> dict[str, Any]:
    return {
        "turns": total,
        "over_their_hold": misses,
        "rate": round(misses / total, 4) if total else None,
        "interval": wilson(misses, total),
    }


def leave_one_scenario_out(
    turns: Sequence[Turn], share: Decimal = HOLD_QUANTILE
) -> dict[str, dict[str, Any]]:
    """Each scenario's turns against the hold every other scenario derives, per level."""
    per_dial: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for dial in sorted({turn.dial for turn in turns}):
        scoped = [turn for turn in turns if turn.dial == dial]
        for scenario in sorted({turn.scenario for turn in scoped}):
            rest = [turn.credits for turn in scoped if turn.scenario != scenario]
            hold = held_quantile(rest, share)
            mine = [turn for turn in scoped if turn.scenario == scenario]
            per_dial[dial][0] += sum(1 for turn in mine if turn.credits > hold)
            per_dial[dial][1] += len(mine)
    return {dial: _summary(misses, total) for dial, (misses, total) in per_dial.items()}


def overall(by_dial: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    return _summary(
        sum(int(row["over_their_hold"]) for row in by_dial.values()),
        sum(int(row["turns"]) for row in by_dial.values()),
    )


def forward(
    earlier: Sequence[Turn], later: Sequence[Turn], share: Decimal = HOLD_QUANTILE
) -> dict[str, dict[str, Any]]:
    """The holds `earlier` derives, against turns of scenarios it never contained."""
    seen = {turn.scenario for turn in earlier}
    result: dict[str, dict[str, Any]] = {}
    for dial in sorted({turn.dial for turn in earlier}):
        hold = held_quantile([turn.credits for turn in earlier if turn.dial == dial], share)
        unseen = [turn for turn in later if turn.dial == dial and turn.scenario not in seen]
        result[dial] = {
            "hold_credits": round(float(hold), 2),
            **_summary(sum(1 for turn in unseen if turn.credits > hold), len(unseen)),
        }
    return result


def smallest_share_meeting_target(turns: Sequence[Turn]) -> Decimal:
    """The least coverage whose leave-one-scenario-out rate is within the target at every level.

    Every level, not their pool: a hold that is good on average and poor at Max is poor at Max.
    """
    for hundredths in range(95, 100):
        share = Decimal(hundredths) / 100
        by_dial = leave_one_scenario_out(turns, share)
        if all(Decimal(str(row["rate"])) <= TARGET for row in by_dial.values()):
            return share
    return Decimal("0.99")


def report(earlier_directory: Path, current_directory: Path) -> dict[str, Any]:
    earlier, current = load(earlier_directory), load(current_directory)
    by_dial = leave_one_scenario_out(current)
    chosen = smallest_share_meeting_target(current)
    return {
        "target": str(TARGET),
        "unit_held_out": "a whole scenario",
        "scenarios": {
            "earlier": len({turn.scenario for turn in earlier}),
            "current": len({turn.scenario for turn in current}),
        },
        "at_the_configured_share": {
            "share": str(HOLD_QUANTILE),
            "leave_one_scenario_out": by_dial,
            "overall": overall(by_dial),
            "forward": forward(earlier, current),
        },
        "smallest_share_meeting_the_target_at_every_level": {
            "share": str(chosen),
            "leave_one_scenario_out": leave_one_scenario_out(current, chosen),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools.hold_validation", description=__doc__)
    parser.add_argument("--earlier", type=Path, default=EARLIER)
    parser.add_argument("--current", type=Path, default=CURRENT)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    rendered = json.dumps(report(args.earlier, args.current), indent=1)
    args.out.write_text(rendered + "\n", encoding="utf-8")
    sys.stdout.write(rendered + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
