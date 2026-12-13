"""The provider's timing, drawn from the repository's own committed live measurements.

The simulated provider must take as long as the real one does, or every queue the simulation reports
is a queue of a different system. **Every measurement here was taken on the previous provider**
serving the same model family (DeepSeek-V4-Flash); DeepSeek's own speeds for `deepseek-flash` are
unmeasured, so a run describes Eulen under the previous provider's timing. Nothing here is a
constant somebody chose: each distribution is the empirical set of values a live run recorded, and
the file it came from is named and pinned by digest in every run's manifest (`provenance`).

**The model of one call** is the one the evidence supports and no richer:

    duration = time_to_first_token(uncached prompt tokens) + output_tokens / decode_rate

- **Time to first token** is linear in the uncached prompt, fitted through the medians of the
  cold arms of `eval/launch/load_test_256k/` (24K and 262K prompts; see `_prefill` for why the
  partly cached arm is excluded), times a multiplicative noise factor resampled from those same
  requests' observed/fitted ratios — so the long tail the run saw (a p95 about twice the median)
  is reproduced rather than smoothed away.
- **Decode rate** is resampled from production-length generations, not from the 256K run's
  64-token answers (whose early-token rate has a slow tail that, paired with a 20,000-token
  answer, doubled the simulated mean). `eval/thinking/`'s ungrounded turns are fitted as
  `latency = overhead + output_tokens / rate`; the fitted overhead is the turn's router call and
  two prefills, and each turn's implied rate `output_tokens / (latency - overhead)` is one
  observation (`_decode_rates`).
- **Output length** is resampled per purpose and reasoning setting from the hold calibration's
  1,110 non-embedding model calls (`eval/economics/holds/calls.jsonl`), which are real turns'
  router, answer, memory-judge and title calls through the production path.
- **Reasoning share** — how much of the output is reasoning rather than answer — is resampled
  per wire effort from `eval/thinking/`'s complete turns, so a stream emits its reasoning
  before its answer in the proportion the route actually produced.

**Validated, not assumed** (`tests/tools/test_capacity_sim_evidence.py`): given the measured
turns' own answer lengths, a simulated router call plus answer reproduces the median and the mean
of `eval/thinking/`'s measured ungrounded turns within `VALIDATION_TOLERANCE` at every
reasoning setting — and errs long, never short, so the simulation overstates slot occupancy
rather than flattering it. The *lengths* the simulation draws are the hold calibration's, which
run longer than the thinking sweep's at the default setting (a mean of 6,383 tokens against
4,705); that is a difference between two measured corpora, not a timing error, and it is the
one the product's holds are sized from.

**Two known simplifications, both stated where they are used.** Output length and decode rate
are drawn independently, and the provider's speed does not degrade with concurrency — the
evidence on that is the 256K run at concurrency 1 and 8 and the thinking sweep at 8, which showed
none, and no evidence exists above 8 in flight. A scenario may set `slowdown_per_in_flight` to
test the system's sensitivity to that assumption.
"""

from __future__ import annotations

import json
import math
import random
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from tools.paths import REPOSITORY_ROOT, fingerprint

CALLS: Final = REPOSITORY_ROOT / "eval" / "economics" / "holds" / "calls.jsonl"
THINKING_RUNS: Final = (
    REPOSITORY_ROOT / "eval" / "thinking" / "runs" / "primary.jsonl",
    REPOSITORY_ROOT / "eval" / "thinking" / "runs" / "holdout.jsonl",
)
LOAD_TEST_256K: Final = (
    REPOSITORY_ROOT / "eval" / "launch" / "load_test_256k" / "observations.jsonl"
)

EVIDENCE_FILES: Final = (CALLS, *THINKING_RUNS, LOAD_TEST_256K)

COLD_CACHED_SHARE: Final = 0.05
"""An arm whose prompt tokens were served from cache above this share is not a cold prefill.

The 256K run's `control` (0.00%) and `primary` (2.65%) arms are under it; `load` (18.69%) is
not, which is the split that run's own README draws."""

VALIDATION_TOLERANCE: Final = 0.20
"""How far a simulated turn's median or mean may sit from the measured one, as a fraction."""

MIN_GENERATION_SECONDS: Final = 10.0
"""The least generation time, beyond the fitted overhead, a turn must show to yield a rate."""

WIRE_TO_ACTION: Final[Mapping[str, str]] = {
    "medium": "low_reasoning_message",
    "high": "medium_reasoning_message",
    "max": "high_reasoning_message",
}
"""Which calibration action a student-effort call at each wire effort belongs to, in the evidence.

When the evidence was measured, the dial's Low, Medium and High went on the wire as `medium`,
`high` and `max`, and the hold calibration labelled each call with the action (the dial) the
student chose; this is that ladder read backwards. The levels `high` and `max` go on the wire as
themselves now, so these are their shapes; a student answer at `low` or `none` was never
measured and draws the internal rung's shape (`output_key`)."""

INTERNAL_PURPOSES: Final = frozenset({"router", "memory_lifecycle", "title"})
"""The purposes that run on the internal rung and have their own measured lengths."""

STUDENT_EFFORT_PURPOSES: Final = frozenset(
    {
        "chat",
        "deep_research_plan",
        "deep_research_round",
        "deep_research_synthesis",
        "council_take",
        "council_review",
        "council_synthesis",
        "compaction",
        "agent_task",
        "skill_selection",
        "work_record",
    }
)
"""Every other generating purpose. Only `chat` was measured at production lengths, so each of
these draws from the answer distribution at the same wire effort — the closest measured shape
of a call generated at the student's own reasoning setting."""


class EvidenceError(ValueError):
    """A committed evidence file does not hold what this model is built from."""


@dataclass(frozen=True, slots=True)
class Empirical:
    """A non-empty set of observed values, resampled with replacement."""

    values: tuple[float, ...]

    def __post_init__(self) -> None:
        if not self.values:
            raise EvidenceError("An empirical distribution needs at least one observation.")
        if any(not math.isfinite(value) for value in self.values):
            raise EvidenceError("An empirical distribution holds a non-finite value.")

    def draw(self, rng: random.Random) -> float:
        return self.values[rng.randrange(len(self.values))]

    def quantile(self, probability: float) -> float:
        """Linear-interpolation quantile (Hyndman & Fan type 7, numpy's default)."""
        return quantile(self.values, probability)

    def __len__(self) -> int:
        return len(self.values)


def quantile(values: Sequence[float], probability: float) -> float:
    """Type-7 sample quantile of `values`; raises on an empty sequence."""
    if not values:
        raise ValueError("No values to take a quantile of.")
    if not 0.0 <= probability <= 1.0:
        raise ValueError(f"Probability {probability} is outside [0, 1].")
    ordered = sorted(values)
    position = (len(ordered) - 1) * probability
    lower = math.floor(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


@dataclass(frozen=True, slots=True)
class TimingModel:
    """How long one provider call takes and how much it produces."""

    ttft_intercept_seconds: float
    ttft_seconds_per_uncached_token: float
    ttft_factor: Empirical
    decode_tokens_per_second: Empirical
    turn_overhead_seconds: float
    """The fitted fixed part of a measured ungrounded turn — recorded, not used in a call."""
    output_tokens: Mapping[str, Empirical]
    reasoning_share: Mapping[str, Empirical]
    provenance: tuple[Mapping[str, Any], ...] = ()

    def time_to_first_token(self, uncached_prompt_tokens: int, rng: random.Random) -> float:
        fitted = self.ttft_intercept_seconds + self.ttft_seconds_per_uncached_token * max(
            uncached_prompt_tokens, 0
        )
        return max(fitted, 0.0) * self.ttft_factor.draw(rng)

    def decode_rate(self, rng: random.Random) -> float:
        return self.decode_tokens_per_second.draw(rng)

    def output_key(self, purpose: str, wire_effort: str) -> str:
        """The distribution a call of `purpose` at `wire_effort` draws its length from."""
        if purpose in INTERNAL_PURPOSES:
            return purpose
        if purpose in STUDENT_EFFORT_PURPOSES and wire_effort in WIRE_TO_ACTION:
            return f"chat:{WIRE_TO_ACTION[wire_effort]}"
        # An internal-rung call of a purpose with no measured length of its own, or a
        # student-effort purpose sent at a rung no student can pick: the router's length is
        # the measured shape of a call at the internal rung.
        return "router"

    def output_length(
        self, purpose: str, wire_effort: str, max_tokens: int, rng: random.Random
    ) -> tuple[int, bool]:
        """Tokens this call produces, and whether `max_tokens` cut it off."""
        drawn = max(1, round(self.output_tokens[self.output_key(purpose, wire_effort)].draw(rng)))
        if drawn > max_tokens:
            return max_tokens, True
        return drawn, False

    def reasoning_tokens(self, wire_effort: str, output_tokens: int, rng: random.Random) -> int:
        share = self.reasoning_share.get(wire_effort) or self.reasoning_share["medium"]
        return min(output_tokens, max(0, round(output_tokens * share.draw(rng))))


def _rows(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise EvidenceError(f"Evidence file {path} is missing.")
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as error:
                raise EvidenceError(f"{path}:{number} is not JSON: {error}") from error
            if not isinstance(row, dict):
                raise EvidenceError(f"{path}:{number} is not an object.")
            rows.append(row)
    return rows


def _number(row: Mapping[str, Any], key: str) -> float | None:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def fit_line(points: Iterable[tuple[float, float]]) -> tuple[float, float]:
    """Ordinary least squares `y = a + b·x`; raises when `x` does not vary."""
    pairs = list(points)
    if len(pairs) < 2:
        raise EvidenceError("A line needs at least two points.")
    mean_x = sum(x for x, _ in pairs) / len(pairs)
    mean_y = sum(y for _, y in pairs) / len(pairs)
    spread = sum((x - mean_x) ** 2 for x, _ in pairs)
    if spread == 0:
        raise EvidenceError("Every point has the same x; no slope can be fitted.")
    slope = sum((x - mean_x) * (y - mean_y) for x, y in pairs) / spread
    return mean_y - slope * mean_x, slope


def _prefill(
    observations: Sequence[Mapping[str, Any]],
) -> tuple[float, float, Empirical]:
    """TTFT line and its noise factor, from the 256K run's streamed requests.

    **The line is fitted through each cold arm's median, not through every request.** Two
    reasons, both visible in the evidence. The `load` arm was partly served from the provider's
    cache (its README records 18.69%), so its time to first token is not a cold prefill and is
    left out of the fit, exactly as that README says a cold measurement must be. And a least-
    squares line through 240 individual requests is pulled by the 256K tail (one request took
    88 s), which put the intercept at 3.7 s against a measured 2.2 s at 24K — overstating every
    production-length prompt. Medians are the robust centre; the tail is not discarded, it is
    the noise factor, drawn from every cold request's observed/fitted ratio.
    """
    by_cell: dict[str, list[tuple[float, float, float]]] = {}
    for row in observations:
        if row.get("ok") is not True:
            continue
        prompt = _number(row, "provider_prompt_tokens")
        cached = _number(row, "cached_input_tokens") or 0.0
        first = _number(row, "first_token_seconds")
        cell = row.get("cell")
        if prompt is None or first is None or not isinstance(cell, str) or prompt <= 0:
            continue
        by_cell.setdefault(cell, []).append((prompt, cached, first))

    cold = {
        cell: rows
        for cell, rows in by_cell.items()
        if sum(cached for _, cached, _ in rows) / sum(prompt for prompt, _, _ in rows)
        < COLD_CACHED_SHARE
    }
    intercept, slope = fit_line(
        (
            quantile([prompt - cached for prompt, cached, _ in rows], 0.5),
            quantile([first for _, _, first in rows], 0.5),
        )
        for rows in cold.values()
    )
    if slope <= 0 or intercept <= 0:
        raise EvidenceError("The cold arms do not give a positive prefill line.")
    factors = tuple(
        first / (intercept + slope * (prompt - cached))
        for rows in cold.values()
        for prompt, cached, first in rows
    )
    return intercept, slope, Empirical(factors)


def _ungrounded(turns: Sequence[Mapping[str, Any]]) -> list[tuple[float, float]]:
    """(output tokens, latency) of every complete ungrounded turn at a student's effort."""
    pairs: list[tuple[float, float]] = []
    for row in turns:
        if row.get("status") != "complete" or row.get("grounded") is not False:
            continue
        if row.get("wire_effort") not in WIRE_TO_ACTION:
            continue
        produced = _number(row, "generation_output_tokens")
        latency = _number(row, "latency_seconds")
        if produced is not None and latency is not None and produced > 0 and latency > 0:
            pairs.append((produced, latency))
    return pairs


def _decode_rates(turns: Sequence[Mapping[str, Any]]) -> tuple[float, Empirical]:
    """The per-turn overhead and the production-length decode rates (see the module docstring).

    Ungrounded turns only: a grounded turn's answer is held for verification and may be
    regenerated, so its latency is not one generation. A turn whose latency is within
    `MIN_GENERATION_SECONDS` of the fitted overhead is excluded from the rates — its implied
    rate would be a ratio of two small, noisy numbers rather than a decode speed.
    """
    pairs = _ungrounded(turns)
    overhead, seconds_per_token = fit_line(pairs)
    if overhead < 0 or seconds_per_token <= 0:
        raise EvidenceError("The ungrounded turns do not give a positive overhead and rate.")
    rates = tuple(
        produced / (latency - overhead)
        for produced, latency in pairs
        if latency - overhead > MIN_GENERATION_SECONDS
    )
    return overhead, Empirical(rates)


def _lengths(calls: Sequence[Mapping[str, Any]]) -> dict[str, Empirical]:
    collected: dict[str, list[float]] = {}
    for row in calls:
        purpose = row.get("purpose")
        produced = _number(row, "output_tokens")
        if not isinstance(purpose, str) or produced is None or produced <= 0:
            continue
        if purpose == "chat":
            action = row.get("action")
            if not isinstance(action, str):
                continue
            collected.setdefault(f"chat:{action}", []).append(produced)
        elif purpose in INTERNAL_PURPOSES:
            collected.setdefault(purpose, []).append(produced)
    required = {*INTERNAL_PURPOSES, *(f"chat:{action}" for action in WIRE_TO_ACTION.values())}
    missing = required - collected.keys()
    if missing:
        raise EvidenceError(f"The calibration calls hold no lengths for {sorted(missing)}.")
    return {key: Empirical(tuple(values)) for key, values in collected.items()}


def _shares(turns: Sequence[Mapping[str, Any]]) -> dict[str, Empirical]:
    collected: dict[str, list[float]] = {}
    for row in turns:
        effort = row.get("wire_effort")
        produced = _number(row, "generation_output_tokens")
        reasoning = _number(row, "generation_reasoning_tokens")
        if row.get("status") != "complete" or not isinstance(effort, str):
            continue
        if produced is None or reasoning is None or produced <= 0:
            continue
        collected.setdefault(effort, []).append(min(1.0, reasoning / produced))
    if "medium" not in collected:
        raise EvidenceError("The thinking runs hold no reasoning share at wire effort `medium`.")
    return {effort: Empirical(tuple(values)) for effort, values in collected.items()}


def load(
    calls: Path = CALLS,
    thinking: Sequence[Path] = THINKING_RUNS,
    load_test: Path = LOAD_TEST_256K,
) -> TimingModel:
    """Build the timing model from the committed evidence, pinning every file it read."""
    intercept, slope, factor = _prefill(_rows(load_test))
    turns = [row for path in thinking for row in _rows(path)]
    overhead, decode = _decode_rates(turns)
    return TimingModel(
        ttft_intercept_seconds=intercept,
        ttft_seconds_per_uncached_token=slope,
        ttft_factor=factor,
        decode_tokens_per_second=decode,
        turn_overhead_seconds=overhead,
        output_tokens=_lengths(_rows(calls)),
        reasoning_share=_shares(turns),
        provenance=tuple(fingerprint(path) for path in (calls, *thinking, load_test)),
    )


def measured_turns(thinking: Sequence[Path] = THINKING_RUNS) -> list[dict[str, Any]]:
    """`eval/thinking/`'s complete turns, for the calibration check and the capacity model."""
    return [row for path in thinking for row in _rows(path) if row.get("status") == "complete"]


__all__ = [
    "CALLS",
    "COLD_CACHED_SHARE",
    "EVIDENCE_FILES",
    "INTERNAL_PURPOSES",
    "LOAD_TEST_256K",
    "MIN_GENERATION_SECONDS",
    "STUDENT_EFFORT_PURPOSES",
    "THINKING_RUNS",
    "VALIDATION_TOLERANCE",
    "WIRE_TO_ACTION",
    "Empirical",
    "EvidenceError",
    "TimingModel",
    "fit_line",
    "load",
    "measured_turns",
    "quantile",
]
