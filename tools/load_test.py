"""§33.1 item 3: throughput and latency at the real operating point (§20.2, §20.4).

```
uv run python -m tools.load_test --concurrency 4 8 16 --prompt-tokens 24000 --requests 32
```

**What this decides.** Two things §20.2 and §8.1 currently hold as safe defaults: the size
of the admission semaphore, and whether the 256K context ceiling is practical at all. The
assembler runs a lower practical budget until this has been run (§0.3's own note), and the
semaphore is sized "to confirmed provider capacity" — a number nobody has, because nobody
has asked the endpoint.

**It measures at RAG-loaded prompt lengths, not at toy ones.** A grounded turn carries
region A, a dynamic context snapshot and a page of retrieved passages (§8.2); latency and
throughput at 400 tokens say nothing about the shape of the curve at 24,000. The prompt is
built from a repeated filler paragraph sized in tokens by the same tokenizer the context
assembler counts with (`eulen/inference/tokens.py`), so the number on the command line is
the number the provider sees.

**It walks a ladder of concurrency levels and reports each.** §20.4's question is where
throughput stops rising and latency starts — the knee — and one level cannot show a knee.
The output is one row per level, so the semaphore is sized on a measured curve rather than
on a conservative guess.

**Its spend is §18.9 Group D, `activity = load_test`** (§32.72). Every call is recorded
through `tools/spend.py`'s development recorder with the provider's own reported `usage`,
and the run report carries the same total — so a run against an unconfigured Tinybird is
still attributable afterwards.

**It never touches a student's buckets and cannot.** The recorder refuses `product`, and a
cost row with no `user_id` moves no bucket by construction (§18.9). This talks to the
provider directly rather than through `MeteredInference`, which is the honest shape: there
is no student, no reservation and no entitlement to check, and inventing one to satisfy the
metered path would be inventing a student.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from eulen.analytics.activity import Activity
from eulen.inference.tokens import count_text
from tools.spend import DevelopmentSpend, recorder, usage_from

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2
"""Two outcomes. There is no "breach" here — a load test measures, it does not gate."""

FILLER: Final = (
    "The retrieved passage below is course material a student asked about. "
    "It is reproduced verbatim so the answer can quote it exactly. "
)
"""One paragraph of realistic prose, repeated to reach the requested prompt size.

Prose rather than random tokens, because a tokenizer compresses natural language and does
not compress noise — a prompt padded with random characters would reach the requested
token count at a fraction of the character count a real RAG payload has, and would
therefore measure a different request.
"""

QUESTION: Final = "Summarise the passage above in two sentences."
"""The instruction after the filler. Short and bounded, so output length is roughly
constant across levels and the latency difference is the input's."""


@dataclass(slots=True)
class LevelResult:
    """One concurrency level's measurement."""

    concurrency: int
    requests: int
    failures: int
    wall_seconds: float
    latencies: list[float] = field(default_factory=list)

    @property
    def throughput(self) -> float:
        """Completed requests per second at this level — the curve §20.4 asks about."""
        if self.wall_seconds <= 0:
            return 0.0
        return (self.requests - self.failures) / self.wall_seconds

    def _percentile(self, fraction: float) -> float | None:
        if not self.latencies:
            return None
        ordered = sorted(self.latencies)
        index = min(int(fraction * len(ordered)), len(ordered) - 1)
        return ordered[index]

    def as_json(self) -> dict[str, Any]:
        return {
            "concurrency": self.concurrency,
            "requests": self.requests,
            "failures": self.failures,
            "wall_seconds": round(self.wall_seconds, 3),
            "throughput_per_second": round(self.throughput, 4),
            "latency_seconds": {
                "mean": (round(statistics.fmean(self.latencies), 3) if self.latencies else None),
                "p50": _round(self._percentile(0.50)),
                "p95": _round(self._percentile(0.95)),
                "max": round(max(self.latencies), 3) if self.latencies else None,
            },
        }


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


def build_prompt(prompt_tokens: int) -> str:
    """A prompt of approximately `prompt_tokens`, measured with Eulen's own tokenizer.

    "Approximately" is honest: the filler is repeated in whole paragraphs, so the result
    lands within one paragraph of the target. The count is reported in the run's output so
    a reader compares against what was actually sent rather than what was asked for.
    """
    per_paragraph = max(count_text(FILLER), 1)
    repeats = max(prompt_tokens // per_paragraph, 1)
    return FILLER * repeats + "\n\n" + QUESTION


async def _one(client: Any, model: str, prompt: str, spend: DevelopmentSpend) -> tuple[float, bool]:
    """One non-streamed completion. Returns its latency and whether it succeeded."""
    started = time.perf_counter()
    try:
        completion = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=128,
        )
    except Exception:
        return time.perf_counter() - started, False
    elapsed = time.perf_counter() - started
    await spend.record(usage_from(getattr(completion, "usage", None)))
    return elapsed, True


async def _level(
    client: Any,
    model: str,
    prompt: str,
    spend: DevelopmentSpend,
    *,
    concurrency: int,
    requests: int,
) -> LevelResult:
    """Run `requests` calls with at most `concurrency` in flight.

    A semaphore rather than batched `gather`, because batching measures the slowest request
    in each batch rather than sustained throughput — and sustained throughput is what
    §20.2's semaphore is sized against.
    """
    gate = asyncio.Semaphore(concurrency)
    result = LevelResult(concurrency=concurrency, requests=requests, failures=0, wall_seconds=0.0)

    async def guarded() -> None:
        async with gate:
            elapsed, ok = await _one(client, model, prompt, spend)
            if ok:
                result.latencies.append(elapsed)
            else:
                result.failures += 1

    started = time.perf_counter()
    await asyncio.gather(*(guarded() for _ in range(requests)))
    result.wall_seconds = time.perf_counter() - started
    return result


async def run(
    *, levels: tuple[int, ...], prompt_tokens: int, requests: int
) -> tuple[int, dict[str, Any]]:
    """Walk the concurrency ladder against the configured endpoint."""
    settings = load_settings(Environment.LOCAL)
    if settings.inference_base_url is None or settings.inference_model is None:
        return EXIT_UNRUNNABLE, {
            "error": "The inference provider is not configured, so there is nothing to load."
        }

    from openai import AsyncOpenAI

    prompt = build_prompt(prompt_tokens)
    measured_tokens = count_text(prompt)

    async with httpx2.AsyncClient() as http:
        spend = recorder(settings, http, Activity.LOAD_TEST)
        client = AsyncOpenAI(
            api_key=settings.inference_api_key or "",
            base_url=settings.inference_base_url,
            timeout=settings.inference_request_timeout_seconds,
        )
        results = [
            await _level(
                client,
                settings.inference_model,
                prompt,
                spend,
                concurrency=level,
                requests=requests,
            )
            for level in levels
        ]
        await client.close()

        return EXIT_OK, {
            "activity": Activity.LOAD_TEST.value,
            # Named in the report because a latency curve is a property of a model on a
            # route, not of the tool. A number without the model it was measured against
            # cannot be compared with the next one.
            "model": settings.inference_model,
            "configured_max_concurrency": settings.inference_max_concurrency,
            "requested_prompt_tokens": prompt_tokens,
            "measured_prompt_tokens": measured_tokens,
            "requests_per_level": requests,
            "levels": [result.as_json() for result in results],
            "spend": spend.report(),
        }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="load_test", description="§33.1 item 3's throughput and latency run."
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        nargs="+",
        default=[2, 4, 8, 16],
        help="Concurrency levels to walk. One row per level in the report.",
    )
    parser.add_argument(
        "--prompt-tokens",
        type=int,
        default=24_000,
        help="Approximate prompt size, at a realistic RAG-loaded length.",
    )
    parser.add_argument("--requests", type=int, default=32, help="Requests per level.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the ladder and print its report as JSON.

    JSON on stdout for the reason `tools/retrieval_eval.py` gives: the two readers are a
    person scanning a log and a job archiving the run, and a format that serves both is
    the one that serves the second.
    """
    arguments = _parser().parse_args(argv)
    status, payload = asyncio.run(
        run(
            levels=tuple(sorted(set(arguments.concurrency))),
            prompt_tokens=arguments.prompt_tokens,
            requests=arguments.requests,
        )
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201 — this is a CLI
    return status


if __name__ == "__main__":
    sys.exit(main())
