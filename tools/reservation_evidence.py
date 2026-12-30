"""What usage already recorded says about reservations, and the predictions derived from it.

```
uv run --frozen python -m tools.reservation_evidence derive
uv run --frozen python -m tools.reservation_evidence derive --check
```

Spends nothing and calls nothing. Every number comes from provider usage this repository already
holds, recorded by earlier paid runs, read here under the prices in today's catalog:

- `eval/thinking/runs/*.jsonl`: 1,091 turns, with the local input estimate beside the provider's
  count, and each answer's output tokens by the effort sent on the wire.
- `eval/economics/holds/`: 324 whole turns, 1,989 calls, each with its purpose.
- `eval/stop/validation/evidence/workload-38659510195-1.jsonl`: eight real Deep Research runs.
- `eval/launch/load_test_256k/`: 240 requests, including the full context budget.

`derive` writes two files, and `--check` fails if either differs from what the evidence yields:

- the call-shape record (`eulen/accounts/pricing/call_shapes/`), which predictions read;
- `eval/reservations/recorded/report.json`, the statistics the investigation's findings cite.

**What this evidence cannot say.** All of it was measured on an earlier checkpoint of the served
model behind a different provider. It establishes method and magnitude. Whether the served model
behaves the same is what a measurement on it establishes.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.pricing.bounds import (
    INPUT_TOLERANCE,
    OUTPUT_TOLERANCE,
    call_bound_usd,
    output_cap,
)
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice, default_catalog
from eulen.accounts.pricing.holds import CALIBRATION_SCHEMA, HOLD_QUANTILE, call_shapes_path
from eulen.accounts.reasoning import reasoning_levels

THINKING_RUNS: Final = (
    Path("eval/thinking/runs/primary.jsonl"),
    Path("eval/thinking/runs/holdout.jsonl"),
    Path("eval/thinking/runs/layout-ab.jsonl"),
)
HOLD_CALLS: Final = Path("eval/economics/holds/calls.jsonl")
HOLD_TURNS: Final = Path("eval/economics/holds/turns.jsonl")
SERVED_CALLS: Final = Path("eval/economics/holds_deepseek/calls.jsonl")
PROBES: Final = Path("eval/reservations/probe")
COUNCIL_RUNS: Final = ("42548144907", "42795630635", "42816853084")
"""The probe runs that measured whole Council sessions, oldest first."""
COUNCIL_CALLS: Final = (
    *(["council_take"] * 4),
    *(["council_review"] * 4),
    "council_synthesis",
)
"""One session's calls, in the order the journal holds them: the sessions ran one at a time."""
COUNCIL_LEVEL: Final = "high"
HTTP_OK: Final = 200
"""The level the Council measurement sent: the product's default. Others predict from chat."""
DEEP_RESEARCH_RUNS: Final = Path("eval/stop/validation/evidence/workload-42811009575-1.jsonl")
LOAD_TEST: Final = Path("eval/launch/load_test_256k/observations.jsonl")
REPORT: Final = Path("eval/reservations/recorded/report.json")

MEASURED: Final = ModelKey(
    provider="deepinfra", model="deepseek-ai/DeepSeek-V4-Flash-0731", service_tier="standard"
)
SERVED: Final = ModelKey(provider="deepseek", model="deepseek-flash", service_tier="standard")

CHAT_LEVELS: Final = ("none", "low", "high", "max")
"""The wire efforts the served model is sent, which the evidence recorded by the same names."""

POOLED_PURPOSES: Final = ("router", "memory_lifecycle", "title", "compaction")
"""Sent only at the internal level, so one distribution each."""

RESEARCH_PURPOSES: Final = ("deep_research_plan", "deep_research_synthesis")

GENERIC_AUXILIARY_CALLS: Final = 9
"""The internal-level calls the first design counted beside a message's answer, each at a whole
context budget: the router, the memory judge and the title, and the six calls of its post-turn
work (`generic_worst_case_message_usd`)."""

BOOTSTRAP_SEED: Final = 20261108
BOOTSTRAP_ROUNDS: Final = 2000


def _lines(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _nearest_rank(values: Sequence[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[max(math.ceil(share * len(ordered)), 1) - 1]


def _summary(values: Sequence[float], digits: int = 4) -> dict[str, Any]:
    return {
        "n": len(values),
        "p50": round(_nearest_rank(values, 0.5), digits),
        "p95": round(_nearest_rank(values, 0.95), digits),
        "p99": round(_nearest_rank(values, 0.99), digits),
        "max": round(max(values), digits),
    }


def _p95_interval(values: Sequence[float]) -> list[float]:
    """A 95% percentile-bootstrap interval for the 95th percentile. Seeded, so reproducible."""
    generator = random.Random(BOOTSTRAP_SEED)
    estimates = sorted(
        _nearest_rank(generator.choices(list(values), k=len(values)), 0.95)
        for _ in range(BOOTSTRAP_ROUNDS)
    )
    return [
        round(estimates[int(0.025 * BOOTSTRAP_ROUNDS)], 4),
        round(estimates[int(0.975 * BOOTSTRAP_ROUNDS) - 1], 4),
    ]


def _wilson(successes: int, total: int) -> list[float]:
    """A 95% Wilson interval for a proportion."""
    z = 1.959964
    share = successes / total
    denominator = 1 + z * z / total
    centre = (share + z * z / (2 * total)) / denominator
    margin = z * math.sqrt(share * (1 - share) / total + z * z / (4 * total * total)) / denominator
    return [round(max(0.0, centre - margin), 4), round(min(1.0, centre + margin), 4)]


def _credits(price: ModelPrice, *, uncached: int, cached: int, output: int) -> float:
    usd = price.cost_usd(input_tokens=uncached, cached_input_tokens=cached, output_tokens=output)
    return float(usd * 1000)


def _thinking_turns() -> list[dict[str, Any]]:
    return [row for path in THINKING_RUNS for row in _lines(path)]


def _research_rows() -> list[dict[str, Any]]:
    """Each Deep Research model call in the workload, as the cost ledger recorded it."""
    return [
        row["row"]
        for row in _lines(DEEP_RESEARCH_RUNS)
        if row.get("event") == "cost_ledger" and row["row"]["purpose"] in RESEARCH_PURPOSES
    ]


def call_shapes() -> dict[str, Any]:
    """The record predictions read: what each kind of call measurably read and wrote.

    The served model's own measurements, Deep Research's included (22 fresh runs, §32.109).
    """
    outputs: dict[str, dict[str, list[int]]] = {"chat": {level: [] for level in CHAT_LEVELS}}
    pooled: dict[str, list[int]] = defaultdict(list)
    for call in _lines(SERVED_CALLS):
        written = int(call["output_tokens"])
        if call["purpose"] == "chat":
            outputs["chat"][call["reasoning_level"]].append(written)
        elif call["purpose"] in POOLED_PURPOSES:
            pooled[call["purpose"]].append(written)
    for purpose, counts in sorted(pooled.items()):
        outputs[purpose] = {"*": counts}
    inputs: dict[str, dict[str, list[int]]] = {}
    for run in COUNCIL_RUNS:
        for level, measured in _council_report(run).items():
            for purpose, counts in measured["output_tokens"].items():
                outputs.setdefault(purpose, {}).setdefault(level, []).extend(counts)
            for purpose, counts in measured["input_tokens"].items():
                inputs.setdefault(purpose, {}).setdefault(level, []).extend(counts)
    inputs = {
        purpose: {level: sorted(counts) for level, counts in levels.items()}
        for purpose, levels in inputs.items()
    }
    for purpose in RESEARCH_PURPOSES:
        rows = [row for row in _research_rows() if row["purpose"] == purpose]
        outputs[purpose] = {"*": [int(row["output_tokens"]) for row in rows]}
        inputs[purpose] = {
            "*": sorted(int(row["input_tokens"]) + int(row["cached_input_tokens"]) for row in rows)
        }
    for levels in outputs.values():
        for level in levels:
            levels[level] = sorted(levels[level])
    return {
        "schema": CALIBRATION_SCHEMA,
        "provider": SERVED.provider,
        "model": SERVED.model,
        "service_tier": SERVED.service_tier,
        "measured_on": "2026-11-10",
        "evidence": [
            SERVED_CALLS.as_posix(),
            *((PROBES / run / "report.json").as_posix() for run in COUNCIL_RUNS),
            DEEP_RESEARCH_RUNS.as_posix(),
        ],
        "output_tokens": outputs,
        "input_tokens": inputs,
    }


def _council_report(run: str) -> dict[str, Any]:
    """A probe run's Council measurements by level. The first run measured one and named none."""
    measured = json.loads((PROBES / run / "report.json").read_text(encoding="utf-8"))["council"]
    return {COUNCIL_LEVEL: measured} if "output_tokens" in measured else measured


def council_sessions() -> dict[str, list[list[int]]]:
    """Each measured Council session by level, its calls summed: uncached, cached, output.

    A session one of whose calls the provider failed is left out: what it reports is not what a
    whole session costs, because the calls after the failure read less than they would have.
    """
    sessions: dict[str, list[list[int]]] = defaultdict(list)
    for run in COUNCIL_RUNS:
        for level, calls in _whole_sessions(_lines(PROBES / run / "journal.jsonl")):
            if any(call["status"] != HTTP_OK for call in calls):
                continue
            usages = [call["body"]["usage"] for call in calls]
            sessions[level].append(
                [
                    sum(int(usage["prompt_cache_miss_tokens"]) for usage in usages),
                    sum(int(usage["prompt_cache_hit_tokens"]) for usage in usages),
                    sum(int(usage["completion_tokens"]) for usage in usages),
                ]
            )
    return dict(sessions)


def _whole_sessions(
    rows: Sequence[Mapping[str, Any]],
) -> list[tuple[str, list[Mapping[str, Any]]]]:
    """A journal's Council responses grouped into sessions, each with the level it ran at."""
    size = len(COUNCIL_CALLS)
    found: list[tuple[str, list[Mapping[str, Any]]]] = []
    level = COUNCIL_LEVEL
    calls: list[Mapping[str, Any]] = []
    for row in rows:
        if row["event"] == "council_session":
            level = row["level"]
        elif row["event"] == "response" and row["case"] in COUNCIL_CALLS:
            calls.append(row)
            if len(calls) == size:
                if sorted(call["case"] for call in calls) != sorted(COUNCIL_CALLS):
                    raise ValueError("A Council journal is not whole sessions.")
                found.append((level, calls))
                calls = []
    return found


def _recorded_shapes() -> dict[str, Any]:
    """What the investigation first read: the earlier checkpoint's calls, kept for its report."""
    outputs: dict[str, dict[str, list[int]]] = {"chat": {level: [] for level in CHAT_LEVELS}}
    for row in _thinking_turns():
        if row.get("status") == "complete" and row["wire_effort"] in outputs["chat"]:
            outputs["chat"][row["wire_effort"]].append(int(row["generation_output_tokens"]))
    pooled: dict[str, list[int]] = defaultdict(list)
    for call in _lines(HOLD_CALLS):
        if call["purpose"] in POOLED_PURPOSES:
            pooled[call["purpose"]].append(int(call["output_tokens"]))
    for purpose, counts in sorted(pooled.items()):
        outputs[purpose] = {"*": sorted(counts)}
    inputs: dict[str, dict[str, list[int]]] = {}
    for purpose in RESEARCH_PURPOSES:
        rows = [row for row in _research_rows() if row["purpose"] == purpose]
        outputs[purpose] = {"*": sorted(int(row["output_tokens"]) for row in rows)}
        inputs[purpose] = {
            "*": sorted(int(row["input_tokens"]) + int(row["cached_input_tokens"]) for row in rows)
        }
    for levels in outputs.values():
        for level in levels:
            levels[level] = sorted(levels[level])
    return {
        "schema": CALIBRATION_SCHEMA,
        "provider": MEASURED.provider,
        "model": MEASURED.model,
        "service_tier": MEASURED.service_tier,
        "measured_on": "2026-11-04",
        "evidence": [
            *(str(path.as_posix()) for path in THINKING_RUNS),
            HOLD_CALLS.as_posix(),
            DEEP_RESEARCH_RUNS.as_posix(),
        ],
        "output_tokens": outputs,
        "input_tokens": inputs,
    }


def _estimator() -> dict[str, Any]:
    ratios: dict[str, list[float]] = defaultdict(list)
    for row in _thinking_turns():
        estimate = row.get("estimated_input_tokens")
        provider = (row.get("generation_input_tokens") or 0) + (
            row.get("generation_cached_input_tokens") or 0
        )
        if row.get("status") == "complete" and estimate and provider:
            ratios[row["language"]].append(provider / estimate)
    load = [
        row["provider_prompt_tokens"] / row["estimated_prompt_tokens"]
        for row in _lines(LOAD_TEST)
        if row.get("ok")
    ]
    total = sum(len(values) for values in ratios.values())
    largest = max(max(values) for values in ratios.values())
    return {
        "tolerance": str(INPUT_TOLERANCE),
        "provider_over_estimate": {
            language: _summary(values) for language, values in sorted(ratios.items())
        },
        "at_the_256k_operating_point": _summary(load, 5),
        "turns": total,
        "largest_ratio": round(largest, 4),
        "exceedances_of_tolerance": sum(
            1 for values in ratios.values() for value in values if value > float(INPUT_TOLERANCE)
        ),
        "rule_of_three_upper_bound_on_exceedance": round(3 / total, 5),
    }


def _outputs(shapes: Mapping[str, Any], caps: Mapping[str, int]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for level in CHAT_LEVELS:
        counts = shapes["output_tokens"]["chat"][level]
        found[level] = {
            **_summary(counts, 0),
            "p95_interval": _p95_interval(counts),
            "cap_sent_today": caps[level],
            "largest_as_share_of_cap": round(max(counts) / caps[level], 4),
        }
    overshoot = [
        row
        for row in _thinking_turns()
        if row.get("status") == "complete"
        and row["wire_effort"] == "low"
        and int(row["generation_output_tokens"]) > 16_000
    ]
    return {
        "chat_answer_output_tokens": found,
        "other_purposes_output_tokens": {
            purpose: _summary(levels["*"], 0)
            for purpose, levels in shapes["output_tokens"].items()
            if "*" in levels
        },
        "output_cap_exceeded": {
            "turns": len(overshoot),
            "largest_output_tokens": max(int(row["generation_output_tokens"]) for row in overshoot),
            "cap_sent": 16_000,
            "tolerance": str(OUTPUT_TOLERANCE),
        },
    }


def generic_worst_case_message_usd(settings: AppSettings, price: ModelPrice) -> Decimal:
    """What a message at the most intensive level was counted at before each call was cleared
    at the bound of its own prompt (§32.108): its answer and every call it could make beside
    it, each at the whole context budget and its full output cap.

    Nothing in the product reads this figure any more. It is kept here because the
    investigation's findings cite it, and the simulation's per-action gate is this gate.
    """
    budget = settings.context_budget_tokens
    answer = call_bound_usd(
        price, estimated_input_tokens=budget, max_output_tokens=output_cap(settings, "max")
    )
    auxiliary = call_bound_usd(
        price,
        estimated_input_tokens=budget,
        max_output_tokens=output_cap(settings, reasoning_levels(settings).internal),
    )
    return answer + auxiliary * GENERIC_AUXILIARY_CALLS


def _whole_turns(price: ModelPrice, settings: AppSettings) -> dict[str, Any]:
    turns = {row["reservation_id"]: row for row in _lines(HOLD_TURNS)}
    totals: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    post: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    counts: Counter[str] = Counter()
    for call in _lines(HOLD_CALLS):
        reservation = str(call.get("reservation_id"))
        if reservation not in turns or call.get("provider") == "":
            continue
        if call["purpose"] in ("embedding", "reranking"):
            continue
        counts[call["purpose"]] += 1
        for target in (totals[reservation],) + ((post[reservation],) if call["post_turn"] else ()):
            target[0] += int(call["input_tokens"])
            target[1] += int(call["cached_input_tokens"])
            target[2] += int(call["output_tokens"])
    by_dial: dict[str, list[float]] = defaultdict(list)
    split: dict[tuple[str, str], list[float]] = defaultdict(list)
    for reservation, (uncached, cached, output) in totals.items():
        turn = turns[reservation]
        cost = _credits(price, uncached=uncached, cached=cached, output=output)
        by_dial[turn["dial"]].append(cost)
        split[(turn["dial"], turn["split"])].append(cost)
    hold_coverage: dict[str, Any] = {}
    for dial in sorted(by_dial):
        hold = _nearest_rank(split[(dial, "primary")], float(HOLD_QUANTILE))
        unseen = split[(dial, "holdout")]
        overrun = sum(1 for cost in unseen if cost > hold)
        hold_coverage[dial] = {
            "hold_from_primary_split_credits": round(hold, 2),
            "holdout_turns": len(unseen),
            "holdout_turns_costing_more": overrun,
            "overrun_rate_interval": _wilson(overrun, len(unseen)),
        }
    return {
        "credits_at_todays_peak_price": {
            dial: _summary(values, 2) for dial, values in sorted(by_dial.items())
        },
        "post_turn_credits": _summary(
            [
                _credits(price, uncached=row[0], cached=row[1], output=row[2])
                for row in post.values()
            ],
            2,
        ),
        "held_from_primary_tested_on_holdout": hold_coverage,
        "generic_worst_case_message_credits": round(
            float(generic_worst_case_message_usd(settings, price) * 1000), 2
        ),
        "calls_by_purpose": dict(sorted(counts.items())),
    }


def _research(price: ModelPrice) -> dict[str, Any]:
    per_run: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    rows = _lines(DEEP_RESEARCH_RUNS)
    for event in rows:
        if event.get("event") != "cost_ledger":
            continue
        row = event["row"]
        if row["purpose"] not in RESEARCH_PURPOSES:
            continue
        total = per_run[event["phase"]]
        total[0] += int(row["input_tokens"])
        total[1] += int(row["cached_input_tokens"])
        total[2] += int(row["output_tokens"])
        total[3] += 1
    research_rows = _research_rows()
    runs = {
        phase: {
            "calls": total[3],
            "credits_at_todays_peak_price": round(
                _credits(price, uncached=total[0], cached=total[1], output=total[2]), 2
            ),
        }
        for phase, total in sorted(per_run.items())
    }
    credits_each = [value["credits_at_todays_peak_price"] for value in runs.values()]
    return {
        "runs": runs,
        "credits_per_run": _summary(credits_each, 2),
        "largest_input_tokens_of_any_call": max(
            int(row["input_tokens"]) + int(row["cached_input_tokens"]) for row in research_rows
        ),
        "largest_output_tokens_of_any_call": max(
            int(row["output_tokens"]) for row in research_rows
        ),
        "scope": "22 runs on a controlled corpus, so no web-search cost is included.",
    }


def report() -> dict[str, Any]:
    """Every statistic the investigation cites, from the recorded evidence alone."""
    settings = load_settings(Environment.TEST)
    price = default_catalog().model_price(SERVED, datetime(2026, 11, 8, tzinfo=UTC))
    shapes = _recorded_shapes()
    return {
        "note": (
            "Recorded on DeepSeek-V4-Flash-0731 behind the previous provider, priced at the "
            "served model's catalogued peak rates. No provider was called to produce this."
        ),
        "price_per_million": {
            "input": str(price.input_per_million),
            "cached_input": str(price.cached_input_per_million),
            "output": str(price.output_per_million),
        },
        "input_estimator": _estimator(),
        "output": _outputs(shapes, settings.inference_max_output_tokens),
        "whole_turns": _whole_turns(price, settings),
        "deep_research": _research(price),
    }


def serialise(document: Mapping[str, Any]) -> str:
    return json.dumps(document, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def _targets() -> Iterable[tuple[Path, str]]:
    yield call_shapes_path(SERVED), serialise(call_shapes())
    yield REPORT, serialise(report())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools.reservation_evidence", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    derived = commands.add_parser("derive")
    derived.add_argument("--check", action="store_true", help="Fail if a committed file differs.")
    args = parser.parse_args(argv)
    stale: list[str] = []
    for path, text in _targets():
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                stale.append(path.as_posix())
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
    if stale:
        sys.stderr.write(f"Differs from its evidence: {', '.join(stale)}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
