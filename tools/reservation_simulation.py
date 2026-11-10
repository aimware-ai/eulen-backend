"""How the two ways of enforcing the 31-day ceiling behave on real calls (§32.108).

```
uv run --frozen python -m tools.reservation_simulation run
uv run --frozen python -m tools.reservation_simulation run --check
```

Spends nothing and calls nothing. It replays turns measured in
`eval/economics/holds_deepseek/`, at today's prices, against a student who keeps sending until
refused, with up to three actions running and a share of calls failing in the way that costs Eulen
most. Two gates are compared:

- **per action**, as first built: every running message counted at a generic worst case;
- **per call**, as now: each call counted at the bound of its real prompt.

Two questions: does real cost ever pass the ceiling, and how much of the ceiling can a student
reach before being refused? The windows are left out on purpose, because this is a test of the
ceiling alone. Reproducible from its seed, and `--check` fails if the committed report differs.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.cost_ceiling import ceiling_breakdown
from eulen.accounts.pricing.bounds import input_bound, output_bound
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice, default_catalog
from eulen.accounts.pricing.holds import HoldPolicy
from eulen.accounts.subscriptions import Tier

REPORT: Final = Path("eval/reservations/simulation/report.json")
CALLS: Final = Path("eval/economics/holds_deepseek/calls.jsonl")
TURNS: Final = Path("eval/economics/holds_deepseek/turns.jsonl")
SERVED: Final = ModelKey(provider="deepseek", model="deepseek-flash", service_tier="standard")

SEED: Final = 20261108
TRIALS: Final = 200
CONCURRENT_ACTIONS: Final = 3
LOST_CALL_SHARE: Final = 0.02
"""Calls that end the worst way: nobody saw how, so Eulen records them at their full bound.
Far above anything observed (0 such failures in 1,989 calls), to stress the arithmetic."""

START_SHARE: Final = 0.7
"""How often the student starts another call rather than waiting for one, while room remains."""

ROUTER_CAP: Final = 4_096
AUXILIARY_CAP: Final = 16_000
ANSWER_CAPS: Final = {"none": 16_000, "low": 16_000, "high": 96_000, "max": 128_000}
"""The cap a turn's answer carries today, by the level the evidence measured it at."""


@dataclass(frozen=True, slots=True)
class Call:
    bound: float
    cost: float


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _cap_of(purpose: str, dial: str) -> int:
    if purpose == "router":
        return ROUTER_CAP
    if purpose == "chat":
        return ANSWER_CAPS[dial]
    return AUXILIARY_CAP


def measured_turns(price: ModelPrice) -> list[list[Call]]:
    """Every measured turn's model calls, each with its real cost and the bound it would carry."""
    dials = {row["reservation_id"]: row["dial"] for row in _lines(TURNS)}
    calls: dict[str, list[Call]] = defaultdict(list)
    for row in _lines(CALLS):
        reservation = str(row.get("reservation_id"))
        if reservation not in dials or row["purpose"] not in (
            "chat",
            "router",
            "memory_lifecycle",
            "title",
        ):
            continue
        prompt = int(row["input_tokens"]) + int(row["cached_input_tokens"])
        cap = _cap_of(row["purpose"], dials[reservation])
        bound = price.cost_usd(input_tokens=input_bound(prompt), output_tokens=output_bound(cap))
        cost = price.cost_usd(
            input_tokens=int(row["input_tokens"]),
            cached_input_tokens=int(row["cached_input_tokens"]),
            output_tokens=int(row["output_tokens"]),
        )
        calls[reservation].append(Call(bound=float(bound) * 1000, cost=float(cost) * 1000))
    return [turn for turn in calls.values() if turn]


def per_call_trial(turns: list[list[Call]], cap: float, generator: random.Random) -> float:
    """Spend until a call is refused, with up to three in flight. Returns the final real cost.

    Each call is cleared at its bound, against what has been spent and everything in flight, the
    rule `CreditService.open_call` applies. What was in flight when the refusal came still
    finishes and still counts, which is what makes the final figure the test.
    """
    spent = 0.0
    flying: list[Call] = []
    waiting: list[Call] = []

    def finish(call: Call) -> float:
        return call.bound if generator.random() < LOST_CALL_SHARE else call.cost

    while True:
        if not flying or (len(flying) < CONCURRENT_ACTIONS and generator.random() < START_SHARE):
            if not waiting:
                waiting = list(generator.choice(turns))
            call = waiting[0]
            if spent + sum(other.bound for other in flying) + call.bound > cap:
                break
            flying.append(waiting.pop(0))
        else:
            spent += finish(flying.pop(generator.randrange(len(flying))))
    return spent + sum(finish(call) for call in flying)


def per_action_trial(
    turns: list[list[Call]],
    cap: float,
    message_bound: float,
    generator: random.Random,
    *,
    running: int,
) -> float:
    """Spend until the generic worst-case gate refuses, with `running` messages in flight."""
    spent = 0.0
    while spent + running * message_bound <= cap:
        for call in generator.choice(turns):
            spent += call.bound if generator.random() < LOST_CALL_SHARE else call.cost
    return spent


def _settings_at(settings: AppSettings, annual: int, monthly: int) -> AppSettings:
    return settings.model_copy(
        update={"plan_price_max_year_usd": annual, "plan_price_max_month_usd": monthly}
    )


def report() -> dict[str, Any]:
    settings = load_settings(Environment.TEST)
    price = default_catalog().model_price(SERVED, datetime(2026, 11, 8, tzinfo=UTC))
    turns = measured_turns(price)
    policy = HoldPolicy(settings)
    message_bound = float(
        (policy.turn_usd(price, "max", None) + policy.retention_usd(price, None)) * 1000
    )
    plans = {
        "Plus, today ($200/yr)": (settings, Tier.PLUS),
        "Pro, today ($600/yr)": (settings, Tier.MAX),
        "At $89/yr": (_settings_at(settings, 89, 9), Tier.MAX),
        "At $179/yr": (_settings_at(settings, 179, 19), Tier.MAX),
        "At $359/yr": (_settings_at(settings, 359, 39), Tier.MAX),
    }
    results: dict[str, Any] = {}
    for name, (configured, tier) in plans.items():
        cap = float(ceiling_breakdown(configured, tier, price).usage_cap_credits)
        generator = random.Random(SEED)
        reached = [per_call_trial(turns, cap, generator) / cap for _ in range(TRIALS)]
        old: dict[int, list[float]] = {}
        for running in (1, CONCURRENT_ACTIONS):
            generator = random.Random(SEED)
            old[running] = [
                per_action_trial(turns, cap, message_bound, generator, running=running) / cap
                for _ in range(TRIALS)
            ]
        results[name] = {
            "usage_cap_credits": round(cap, 2),
            "per_call_gate_share_of_cap_reached": {
                "min": round(min(reached), 4),
                "mean": round(sum(reached) / TRIALS, 4),
            },
            "per_action_gate_share_of_cap_reached": {
                "one_message_at_a_time": round(sum(old[1]) / TRIALS, 4),
                "three_at_once": round(sum(old[CONCURRENT_ACTIONS]) / TRIALS, 4),
            },
            "per_call_gate_largest_share_reached": round(max(reached), 4),
            "ceiling_ever_exceeded": max(reached) > 1.0,
        }
    return {
        "note": (
            "A student who never stops. Turns measured on the served model on 2026-11-09, at "
            "today's catalogued peak price; windows are left out on purpose."
        ),
        "seed": SEED,
        "trials_per_plan": TRIALS,
        "concurrent_actions": CONCURRENT_ACTIONS,
        "lost_call_share": LOST_CALL_SHARE,
        "turns_replayed": len(turns),
        "generic_worst_case_message_credits": round(message_bound, 2),
        "plans": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools.reservation_simulation", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run")
    runner.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    text = json.dumps(report(), indent=1, sort_keys=True) + "\n"
    if args.check:
        if not REPORT.exists() or REPORT.read_text(encoding="utf-8") != text:
            sys.stderr.write(f"{REPORT} differs from a fresh simulation.\n")
            return 1
        return 0
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
