"""The analytic half: does the repository's own expected demand fit in Eulen's 400 slots?

```
uv run --frozen python -m tools.capacity_sim.capacity --out <dir> [--measured <analysis.json>...]
```

**Little's law, nothing more exotic.** At most `C` requests of the chat model are in flight at
once. A turn holds a slot for the seconds its calls run — router, answer, then the post-turn
memory judge and (on a thread's first turn) the title — so with `λ` turns per second arriving,
the mean number of slots demanded is `λ × W`, where `W` is a turn's mean slot-seconds. Demand
above `C` cannot be served at that rate; it queues (§20.1) and the queue grows for as long as the
excess lasts.

**Every input is the repository's own, and labelled as what it is:**

- `C`, slots: **400** — `INFERENCE_MAX_CONCURRENCY` (founder, 2026-11-07), the semaphore that
  binds before DeepSeek's documented 2,500 concurrent requests per account
  (`eval/launch/deepseek_pricing.json`) is reached.
- Turns per concurrent session: **3 per 600 s** — `economics/eulen_economics/scenarios.py`
  (`avg_session_duration_seconds`, "~3 messages per session"); ASSUMED in the repository.
- Concurrent sessions: **"hundreds" at launch** (`EULEN_BACKEND_ARCHITECTURE.md` §20.4, DECIDED)
  and **1,692 to 84,601** by growth scenario (`EULEN_UNIT_ECONOMICS.md` §11.2, modelled).
- `W`, slot-seconds per turn: a Monte Carlo of the timing model (`evidence.py`, measured inputs)
  or a simulation run's own measurement (`analysis.json`).

**What it cannot say.** Whether DeepSeek serves 400 concurrent streams at the speeds the timing
model draws — those were measured on the previous provider serving the same model family, and
DeepSeek's own speeds are unmeasured (`evidence.py`). This model answers the demand-side question
the repository says it leaves open (`EULEN_UNIT_ECONOMICS.md` §6.3, §9, §11.2): does the projected
peak sit beneath the ceiling.
"""

from __future__ import annotations

import argparse
import json
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean
from typing import Any, Final

from tools.capacity_sim.evidence import TimingModel, load, measured_turns, quantile

SLOTS: Final = 400
"""`INFERENCE_MAX_CONCURRENCY`'s default (`config/base.py`): Eulen's own bound on in-flight chat
calls, beneath DeepSeek's documented per-account limit."""
TPM_LIMIT_CLAIMED: Final = 1_100_000
"""`tpm_rate_limit` as `config/base.py` and `OPERATIONS.md` record a 2026-10-06 read of
`GET /v1/me/rate_limit`. No response body is committed, so this is a documented claim, not
evidence; it is used only to say whether the claim would bind."""
SESSION_TURNS: Final = 3.0
SESSION_SECONDS: Final = 600.0
LAUNCH_SESSIONS: Final = (100, 200, 300, 500, 900)
""""Hundreds of concurrent users at launch" (§20.4, DECIDED) spans these; no single figure is
decided, so the range is evaluated."""
GROWTH_SESSIONS: Final[Mapping[str, int]] = {
    "conservative_year1": 1_692,
    "base_year1": 5_076,
    "base_mature": 42_301,
    "optimistic_mature": 84_601,
}
"""`EULEN_UNIT_ECONOMICS.md` §11.2's peak-concurrent-session table."""
OUTPUT_CAPS: Final[Mapping[str, int]] = {"high": 96_000, "max": 128_000}
"""`max_tokens` on the answer call at each modelled level (`inference_max_output_tokens`,
`config/base.py`). Only `high` (the default) and `max` are modelled: each goes on the wire as
itself, and the evidence measured student answers at exactly those two wire efforts; `low` and
`none` were never measured for a student answer."""
DRAWS: Final = 200_000


@dataclass(frozen=True, slots=True)
class SlotTime:
    """A turn's mean slot-seconds and its parts."""

    router: float
    answer: float
    memory_judge: float
    title: float

    @property
    def total(self) -> float:
        return self.router + self.answer + self.memory_judge + self.title


def _call(
    model: TimingModel,
    purpose: str,
    wire: str,
    cap: int,
    prompts: Sequence[float],
    rng: random.Random,
) -> tuple[float, float, float]:
    """One call's duration, prompt tokens and output tokens."""
    prompt = prompts[rng.randrange(len(prompts))]
    produced, _ = model.output_length(purpose, wire, cap, rng)
    seconds = model.time_to_first_token(int(prompt), rng) + produced / model.decode_rate(rng)
    return seconds, prompt, float(produced)


@dataclass(frozen=True, slots=True)
class TokenRates:
    """Tokens per slot-second, split, because which of the two a TPM limit counts is unknown."""

    prompt: float
    output: float


def slot_time(model: TimingModel, level: str, *, seed: int = 1) -> tuple[SlotTime, TokenRates]:
    """Monte Carlo mean slot-seconds per turn at `level`, and tokens per slot-second.

    Prompt sizes are resampled from `eval/thinking/`'s measured answer prompts for every call — the
    router replays the same history the answer does (§9.4 rule 1), and the post-turn calls read
    the exchange, so the answer's prompt is the measured stand-in for each.
    """
    prompts = [
        float(row["generation_input_tokens"])
        for row in measured_turns()
        if isinstance(row.get("generation_input_tokens"), int | float)
    ]
    rng = random.Random(seed)
    parts: dict[str, list[float]] = {"router": [], "chat": [], "memory_lifecycle": [], "title": []}
    prompt_tokens = 0.0
    output_tokens = 0.0
    seconds = 0.0
    for _ in range(DRAWS):
        for purpose, call_wire, cap in (
            ("router", "low", 16_000),
            ("chat", level, OUTPUT_CAPS[level]),
            ("memory_lifecycle", "low", 16_000),
            ("title", "low", 16_000),
        ):
            duration, prompt, produced = _call(model, purpose, call_wire, cap, prompts, rng)
            parts[purpose].append(duration)
            weight = 1.0 / SESSION_TURNS if purpose == "title" else 1.0
            prompt_tokens += prompt * weight
            output_tokens += produced * weight
            seconds += duration * weight
    return (
        SlotTime(
            router=fmean(parts["router"]),
            answer=fmean(parts["chat"]),
            memory_judge=fmean(parts["memory_lifecycle"]),
            title=fmean(parts["title"]) / SESSION_TURNS,
        ),
        TokenRates(prompt=prompt_tokens / seconds, output=output_tokens / seconds),
    )


def erlang_c(servers: int, offered: float) -> float:
    """Probability an arrival waits in M/M/c with `offered` Erlangs; 1.0 when unstable."""
    if offered >= servers:
        return 1.0
    blocking = 1.0
    for k in range(1, servers + 1):
        blocking = offered * blocking / (k + offered * blocking)
    return servers * blocking / (servers - offered * (1 - blocking))


def demand(sessions: float, slot_seconds: float, turns: float, seconds: float) -> dict[str, Any]:
    rate = sessions * turns / seconds
    offered = rate * slot_seconds
    waiting = erlang_c(SLOTS, offered)
    result: dict[str, Any] = {
        "sessions": sessions,
        "turns_per_second": round(rate, 4),
        "slots_demanded": round(offered, 1),
        "ratio_to_slots": round(offered / SLOTS, 3),
        "fits": offered < SLOTS,
        "probability_a_turn_waits": round(waiting, 4),
    }
    if offered < SLOTS:
        result["mean_wait_seconds"] = round(waiting * slot_seconds / (SLOTS - offered), 3)
    else:
        result["mean_wait_seconds"] = None
        result["backlog_growth_turns_per_minute"] = round((rate - SLOTS / slot_seconds) * 60, 1)
    return result


def break_even(slot_seconds: float, turns: float, seconds: float) -> float:
    """Concurrent sessions at which demand equals the slots."""
    return SLOTS * seconds / (turns * slot_seconds)


def model(measured: Sequence[Path] = ()) -> dict[str, Any]:
    timing = load()
    levels: dict[str, Any] = {}
    for level in OUTPUT_CAPS:
        parts, rates = slot_time(timing, level)
        levels[level] = {
            "slot_seconds": {
                "router": round(parts.router, 2),
                "answer": round(parts.answer, 2),
                "memory_judge": round(parts.memory_judge, 2),
                "title_amortised": round(parts.title, 2),
                "total": round(parts.total, 2),
            },
            "break_even_sessions": round(break_even(parts.total, SESSION_TURNS, SESSION_SECONDS)),
            "tokens_per_minute_at_all_slots": {
                "prompt": round(rates.prompt * SLOTS * 60),
                "output": round(rates.output * SLOTS * 60),
            },
            "launch": [
                demand(s, parts.total, SESSION_TURNS, SESSION_SECONDS) for s in LAUNCH_SESSIONS
            ],
            "growth": {
                name: demand(s, parts.total, SESSION_TURNS, SESSION_SECONDS)
                for name, s in GROWTH_SESSIONS.items()
            },
        }
    whole_turns = [
        float(row["latency_seconds"])
        for row in measured_turns()
        if row.get("wire_effort") == "high"
    ]
    cross_check = {
        "measured_whole_turn_seconds_at_default": {
            "mean": round(fmean(whole_turns), 1),
            "p50": round(quantile(whole_turns, 0.5), 1),
            "n": len(whole_turns),
        },
        "note": (
            "A measured live turn at the default setting (router + answer, grounded and "
            "ungrounded, eval/thinking/) is an independent estimate of the foreground part of W."
        ),
    }
    sensitivity = [
        {
            "turns_per_10_minutes": turns,
            "break_even_sessions_at_default": round(
                break_even(levels["high"]["slot_seconds"]["total"], turns, SESSION_SECONDS)
            ),
        }
        for turns in (1.0, 2.0, 3.0, 4.0, 6.0)
    ]
    simulated: list[dict[str, Any]] = []
    for path in measured:
        analysis = json.loads(path.read_text("utf-8"))
        for phase in analysis.get("phases", []):
            occupancy = phase.get("occupancy")
            if not occupancy:
                continue
            measured_w = float(occupancy["slot_seconds_per_turn"]["estimate"])
            simulated.append(
                {
                    "run": analysis.get("scenario"),
                    "phase": phase.get("phase"),
                    "slot_seconds_per_turn": occupancy["slot_seconds_per_turn"],
                    "break_even_sessions": round(
                        break_even(measured_w, SESSION_TURNS, SESSION_SECONDS)
                    ),
                    "conservative_year1": demand(
                        GROWTH_SESSIONS["conservative_year1"],
                        measured_w,
                        SESSION_TURNS,
                        SESSION_SECONDS,
                    ),
                }
            )
    return {
        "slots": SLOTS,
        "session_shape": {"turns": SESSION_TURNS, "seconds": SESSION_SECONDS, "status": "ASSUMED"},
        "tpm_limit_claimed": TPM_LIMIT_CLAIMED,
        "by_level": levels,
        "cross_check": cross_check,
        "session_rate_sensitivity": sensitivity,
        "from_simulation": simulated,
        "timing_model": {
            "ttft_intercept_seconds": round(timing.ttft_intercept_seconds, 4),
            "ttft_seconds_per_uncached_token": timing.ttft_seconds_per_uncached_token,
            "decode_tokens_per_second_p50": round(timing.decode_tokens_per_second.quantile(0.5), 2),
            "provenance": list(timing.provenance),
        },
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--measured", type=Path, nargs="*", default=[])
    arguments = parser.parse_args(argv)
    arguments.out.mkdir(parents=True, exist_ok=True)
    result = model(arguments.measured)
    (arguments.out / "capacity.json").write_text(json.dumps(result, indent=2), "utf-8")
    return 0


__all__ = ["SLOTS", "break_even", "demand", "erlang_c", "main", "model", "slot_time"]

if __name__ == "__main__":
    raise SystemExit(main())
