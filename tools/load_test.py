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

**Cold prefill, not cache hits.** The original run sent one byte-identical prompt on every
request, so after the first call the whole prefix was a cache hit (98.3% of its prompt tokens
were cached, `eval/launch/load_test.json`) — a workload no grounded turn resembles, because
region B2's retrieved passages change on every turn (§8.2.1). `--unique` prefixes each
request with a distinct nonce, so every prompt is a **cold prefill** and the measurement is
the conservative one. `--unique` off reproduces the historical cache-hot behaviour, which is
what keeps this run comparable to that artifact.

**TTFT and prefill.** `--stream` records time-to-first-token, which is the prefill cost at
long context; with `--max-tokens 64` the total latency is prefill plus a few decodes, so the
two together bound the input's contribution.

**A spend fuse, because a wrong script is a bill.** `--max-spend-usd` charges each request's
expected upper bound (prompt tokens at the uncached rate plus `max_tokens` at the output
rate) before it is dispatched and stops the run when the projection reaches the ceiling. The
projection can only overstate a call, never understate it, so the fuse cannot be crossed by
an accepted request.

**Its spend is §18.9 Group D, `activity = load_test`** (§32.72). Every call is recorded
through `tools/spend.py`'s development recorder with the provider's own reported `usage`,
and the run report carries the same total — so a run against an unconfigured Tinybird is
still attributable afterwards. `--evidence-dir` additionally preserves the complete raw
record (`tools/evidence.py`): every request, response and timing, hashed and reproducible.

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
import platform
import statistics
import subprocess
import sys
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from itertools import count
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import httpx2

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice, default_catalog
from eulen.inference.tokens import count_text
from eulen.observability.logging import build_redactor
from tools.evidence import (
    CHECKSUMS,
    MANIFEST,
    OBSERVATIONS,
    REPORT,
    EvidenceRecorder,
    sha256_file,
    sha256_text,
)
from tools.spend import DevelopmentSpend, Usage, recorder, usage_from

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2
EXIT_OVER_BUDGET: Final = 3
EXIT_UNVERIFIED: Final = 4
"""Four outcomes. There is no "breach" here — a load test measures, it does not gate — but a
run whose projected spend would exceed its fuse refuses before it spends rather than after,
and a dataset whose reported figures do not reproduce from its own raw files is a failure."""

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

NONCE_HEADER: Final = "[request {nonce}]"
"""The per-request marker `--unique` prepends.

At the **front**, deliberately: a prefix cache keys on the leading bytes, so a nonce at the
end would leave the whole 256K body cache-eligible between requests and measure a warm
prefill. A distinct first line invalidates the shared prefix by construction, which is what
makes the measurement cold."""


@dataclass(frozen=True, slots=True)
class Cell:
    """One level of the matrix: a concurrency, a prompt size and a request count."""

    label: str
    concurrency: int
    prompt_tokens: int
    requests: int

    @property
    def max_in_flight(self) -> int:
        """The most requests this cell can actually have in flight.

        Recorded because it is not always `concurrency`: `_level` creates one task per
        request, so in-flight is bounded by the *smaller* of the two. A row that says
        `concurrency: 200` while running 40 requests is a mislabel, and this is the number
        that makes it visible.
        """
        return min(self.concurrency, self.requests)


@dataclass(slots=True)
class LevelResult:
    """One concurrency level's measurement."""

    concurrency: int
    requests: int
    failures: int
    wall_seconds: float
    latencies: list[float] = field(default_factory=list)
    first_token_latencies: list[float] = field(default_factory=list)
    failure_classes: dict[str, int] = field(default_factory=dict)
    label: str = ""
    prompt_tokens: int = 0
    skipped: int = 0

    @property
    def throughput(self) -> float:
        """Completed requests per second at this level — the curve §20.4 asks about."""
        if self.wall_seconds <= 0:
            return 0.0
        return (self.requests - self.failures - self.skipped) / self.wall_seconds

    @property
    def max_in_flight(self) -> int:
        return min(self.concurrency, self.requests)

    def _percentile(self, fraction: float) -> float | None:
        if not self.latencies:
            return None
        ordered = sorted(self.latencies)
        index = min(int(fraction * len(ordered)), len(ordered) - 1)
        return ordered[index]

    def as_json(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "concurrency": self.concurrency,
            "max_in_flight": self.max_in_flight,
            "prompt_tokens": self.prompt_tokens,
            "requests": self.requests,
            "failures": self.failures,
            "skipped": self.skipped,
            "failure_classes": dict(self.failure_classes),
            "wall_seconds": round(self.wall_seconds, 3),
            "throughput_per_second": round(self.throughput, 4),
            "latency_seconds": {
                "mean": (round(statistics.fmean(self.latencies), 3) if self.latencies else None),
                "p50": _round(self._percentile(0.50)),
                "p95": _round(self._percentile(0.95)),
                "max": round(max(self.latencies), 3) if self.latencies else None,
            },
            "first_token_seconds": {
                "mean": (
                    round(statistics.fmean(self.first_token_latencies), 3)
                    if self.first_token_latencies
                    else None
                ),
                "p50": _first_token_percentile(self.first_token_latencies, 0.50),
                "p95": _first_token_percentile(self.first_token_latencies, 0.95),
            },
        }


def _first_token_percentile(values: Sequence[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(int(fraction * len(ordered)), len(ordered) - 1)
    return round(ordered[index], 3)


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


PARAGRAPH_SEP: Final = "\n\n"
"""Between filler paragraphs, and the reason sizing is iterative rather than a division.

Concatenating one paragraph lets the tokenizer merge across the joins, so
`prompt_tokens // count_text(FILLER)` copies can undershoot the target by several percent —
measured at 5.6% short for the 256K target, which would have tested ~243K while claiming the
ceiling. Joining with a blank line and rescaling against the whole string converges."""


@lru_cache(maxsize=8)
def _sized_body(prompt_tokens: int) -> str:
    """The filler, sized so `count_text(body)` lands within one paragraph of the target.

    Cached per size: the iteration measures a ~1 MB string a few times, and every request in
    a cell sends the same body with a different nonce, so doing it once per cell rather than
    once per request keeps the instrument's own CPU out of the measurement.
    """
    per_paragraph = max(count_text(FILLER), 1)
    repeats = max(prompt_tokens // per_paragraph, 1)
    body = PARAGRAPH_SEP.join([FILLER] * repeats) + "\n\n" + QUESTION
    for _ in range(8):
        measured = count_text(body)
        if measured <= 0 or abs(measured - prompt_tokens) <= per_paragraph:
            break
        repeats = max(1, round(repeats * prompt_tokens / measured))
        body = PARAGRAPH_SEP.join([FILLER] * repeats) + "\n\n" + QUESTION
    return body


def build_prompt(prompt_tokens: int, *, nonce: str | None = None) -> str:
    """A prompt of approximately `prompt_tokens`, measured with Eulen's own tokenizer.

    "Approximately" is honest: the result lands within one paragraph of the target, and the
    count is reported in the run's output so a reader compares against what was actually sent
    rather than what was asked for.

    With `nonce`, one distinct first line is prepended so the prompt is not byte-identical to
    any other request's — see `NONCE_HEADER` for why it goes at the front.
    """
    body = _sized_body(prompt_tokens)
    if nonce is None:
        return body
    return NONCE_HEADER.format(nonce=nonce) + "\n" + body


@dataclass(slots=True)
class Attempt:
    """One request's outcome, raw enough that the evidence writer can keep all of it."""

    ok: bool
    latency: float
    first_token: float | None = None
    failure_class: str | None = None
    error: str | None = None
    usage: Usage = field(default_factory=Usage)
    request: dict[str, Any] = field(default_factory=dict)
    response: dict[str, Any] = field(default_factory=dict)


def _classify(error: BaseException) -> str:
    """The failure's class, so a report can say *how* a request failed, not only that it did."""
    status = getattr(error, "status_code", None)
    if isinstance(status, int):
        if status == 413:
            return "context_too_large"
        if status == 400:
            return "bad_request"
        if status == 429:
            return "rate_limited"
        if 500 <= status < 600:
            return "server_error"
        return f"http_{status}"
    name = type(error).__name__.lower()
    if "timeout" in name:
        return "timeout"
    if "connection" in name:
        return "connection"
    return "other"


def _usage_record(usage: Usage) -> dict[str, int]:
    """The provider's counts as the evidence file states them: total prompt, cached, output."""
    return {
        "prompt_tokens": usage.input_tokens + usage.cached_input_tokens,
        "cached_input_tokens": usage.cached_input_tokens,
        "output_tokens": usage.output_tokens,
    }


async def _one(
    client: Any,
    model: str,
    prompt: str,
    *,
    request_id: str,
    max_tokens: int,
    stream: bool,
) -> Attempt:
    """One completion — streamed or not — returning its latency, timings and raw bodies."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
    }
    if stream:
        payload["stream"] = True
        # The usage block is the whole reason the spend can be audited rather than estimated;
        # on a stream the route only sends it when asked.
        payload["stream_options"] = {"include_usage": True}

    started = time.perf_counter()
    first_token: float | None = None
    content_parts: list[str] = []
    usage_block: Any = None
    finish_reason: str | None = None
    generation_id: str | None = None
    try:
        if stream:
            streamed = await client.chat.completions.create(**payload)
            async for chunk in streamed:
                if generation_id is None:
                    generation_id = getattr(chunk, "id", None)
                for choice in getattr(chunk, "choices", None) or ():
                    delta = getattr(choice, "delta", None)
                    piece = getattr(delta, "content", None) if delta is not None else None
                    if piece:
                        content_parts.append(piece)
                        if first_token is None:
                            first_token = time.perf_counter() - started
                    reason = getattr(choice, "finish_reason", None)
                    if reason:
                        finish_reason = reason
                if getattr(chunk, "usage", None) is not None:
                    usage_block = chunk.usage
        else:
            completion = await client.chat.completions.create(**payload)
            usage_block = getattr(completion, "usage", None)
            generation_id = getattr(completion, "id", None)
            choices = getattr(completion, "choices", None) or ()
            if choices:
                finish_reason = getattr(choices[0], "finish_reason", None)
                message = getattr(choices[0], "message", None)
                piece = getattr(message, "content", None) if message is not None else None
                if piece:
                    content_parts.append(piece)
    except Exception as error:
        # A load test must classify every failure rather than abort on the first one — a
        # provider that returns 429 under load is a measurement, not a crash.
        return Attempt(
            ok=False,
            latency=time.perf_counter() - started,
            failure_class=_classify(error),
            error=f"{type(error).__name__}: {error}",
            request=payload,
        )

    elapsed = time.perf_counter() - started
    usage = usage_from(usage_block)
    response = {
        "id": generation_id,
        "streamed": stream,
        "finish_reason": finish_reason,
        "content": "".join(content_parts),
        "usage": _usage_record(usage),
    }
    return Attempt(
        ok=True,
        latency=elapsed,
        first_token=first_token,
        usage=usage,
        request=payload,
        response=response,
    )


@dataclass(slots=True)
class Budget:
    """A running upper bound on spend, checked before every dispatch (§33.1 item 3's fuse).

    The bound is the *projected* cost of the requests actually sent — prompt tokens at the
    uncached rate plus `max_tokens` at the output rate — which can only overstate a real
    call. A fuse that could understate would be decoration.
    """

    limit: Decimal | None = None
    projected: Decimal = Decimal(0)

    @property
    def exhausted(self) -> bool:
        return self.limit is not None and self.projected >= self.limit


async def _cell(
    client: Any,
    model: str,
    cell: Cell,
    spend: DevelopmentSpend,
    *,
    max_tokens: int,
    stream: bool,
    unique: bool,
    unit_cost: Decimal | None,
    budget: Budget,
    evidence: EvidenceRecorder | None,
    seed: str,
) -> LevelResult:
    """Run one cell: `requests` calls with at most `concurrency` in flight.

    A semaphore rather than batched `gather`, because batching measures the slowest request
    in each batch rather than sustained throughput — and sustained throughput is what
    §20.2's semaphore is sized against.
    """
    base_prompt = build_prompt(cell.prompt_tokens)
    result = LevelResult(
        concurrency=cell.concurrency,
        requests=cell.requests,
        failures=0,
        wall_seconds=0.0,
        label=cell.label,
        prompt_tokens=count_text(base_prompt),
    )
    gate = asyncio.Semaphore(cell.concurrency)
    indices = count()
    aborted = False

    async def guarded() -> None:
        nonlocal aborted
        index = next(indices)
        request_id = f"{cell.label}-{index:04d}"
        async with gate:
            if aborted:
                result.skipped += 1
                return
            if budget.exhausted:
                aborted = True
                result.skipped += 1
                return
            if unit_cost is not None:
                budget.projected += unit_cost
            nonce = f"{seed}-{index:04d}" if unique else None
            prompt = build_prompt(cell.prompt_tokens, nonce=nonce)
            estimated = count_text(prompt)
            attempt = await _one(
                client,
                model,
                prompt,
                request_id=request_id,
                max_tokens=max_tokens,
                stream=stream,
            )
            if attempt.ok:
                result.latencies.append(attempt.latency)
                if attempt.first_token is not None:
                    result.first_token_latencies.append(attempt.first_token)
                await spend.record(attempt.usage)
            else:
                result.failures += 1
                failure_class = attempt.failure_class or "other"
                result.failure_classes[failure_class] = (
                    result.failure_classes.get(failure_class, 0) + 1
                )
            if evidence is not None:
                _record_evidence(
                    evidence,
                    cell=cell,
                    request_id=request_id,
                    index=index,
                    estimated=estimated,
                    max_tokens=max_tokens,
                    stream=stream,
                    attempt=attempt,
                )

    started = time.perf_counter()
    await asyncio.gather(*(guarded() for _ in range(cell.requests)))
    result.wall_seconds = time.perf_counter() - started
    return result


def _record_evidence(
    evidence: EvidenceRecorder,
    *,
    cell: Cell,
    request_id: str,
    index: int,
    estimated: int,
    max_tokens: int,
    stream: bool,
    attempt: Attempt,
) -> None:
    """File one request's raw bodies and its observation, scrubbed, into the dataset."""
    payload_text = json.dumps(attempt.request, ensure_ascii=False)
    evidence.request(
        {"_request_id": request_id, **attempt.request},
        payload_sha256=sha256_text(payload_text),
    )
    evidence.response({"_request_id": request_id, **attempt.response})
    provider = attempt.response.get("usage", {})
    evidence.observation(
        {
            "request_id": request_id,
            "cell": cell.label,
            "index": index,
            "concurrency": cell.concurrency,
            "prompt_tokens_target": cell.prompt_tokens,
            "estimated_prompt_tokens": estimated,
            "provider_prompt_tokens": provider.get("prompt_tokens"),
            "cached_input_tokens": provider.get("cached_input_tokens"),
            "output_tokens": provider.get("output_tokens"),
            "reconciliation_divergence": _divergence(estimated, provider.get("prompt_tokens")),
            "max_tokens": max_tokens,
            "stream": stream,
            "ok": attempt.ok,
            "failure_class": attempt.failure_class,
            "error": attempt.error,
            "latency_seconds": round(attempt.latency, 6),
            "first_token_seconds": (
                None if attempt.first_token is None else round(attempt.first_token, 6)
            ),
        }
    )


def _divergence(estimated: int, actual: object) -> float | None:
    """§8.7's signed relative error, where the provider reported a count."""
    if not isinstance(actual, int) or actual <= 0:
        return None
    return round((estimated - actual) / actual, 6)


def _price(settings: Any) -> ModelPrice:
    """The catalogued price in force for the configured model, for the fuse and the manifest."""
    key = ModelKey(
        provider=settings.inference_provider,
        model=settings.inference_model,
        service_tier=settings.inference_service_tier,
    )
    return default_catalog().model_price(key, datetime.now(UTC))


def _cells_from_args(arguments: argparse.Namespace) -> tuple[Cell, ...]:
    """The matrix, either from explicit `--arm` specs or from the ladder flags."""
    if arguments.arm:
        return tuple(_parse_arm(spec) for spec in arguments.arm)
    return tuple(
        Cell(
            label=f"concurrency_{level}",
            concurrency=level,
            prompt_tokens=arguments.prompt_tokens,
            requests=arguments.requests,
        )
        for level in sorted(set(arguments.concurrency))
    )


def _parse_arm(spec: str) -> Cell:
    """`label:concurrency:prompt_tokens:requests`."""
    parts = spec.split(":")
    if len(parts) != 4:
        raise argparse.ArgumentTypeError(
            f"--arm expects label:concurrency:prompt_tokens:requests, got {spec!r}"
        )
    label, concurrency, prompt_tokens, requests = parts
    return Cell(
        label=label,
        concurrency=int(concurrency),
        prompt_tokens=int(prompt_tokens),
        requests=int(requests),
    )


async def run(
    *,
    levels: Sequence[int] | None = None,
    prompt_tokens: int | None = None,
    requests: int | None = None,
    cells: Sequence[Cell] | None = None,
    max_tokens: int = 128,
    stream: bool = False,
    unique: bool = False,
    fuse: float | None = None,
    evidence_dir: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Walk the matrix against the configured endpoint."""
    settings = load_settings(Environment.LOCAL)
    model = settings.inference_model
    if settings.inference_base_url is None or model is None:
        return EXIT_UNRUNNABLE, {
            "error": "The inference provider is not configured, so there is nothing to load."
        }

    if cells is None:
        if levels is None or prompt_tokens is None or requests is None:
            return EXIT_UNRUNNABLE, {
                "error": "Provide either `cells` or the `levels`/`prompt_tokens`/`requests` triple."
            }
        cells = tuple(
            Cell(
                label=f"concurrency_{level}",
                concurrency=level,
                prompt_tokens=prompt_tokens,
                requests=requests,
            )
            for level in sorted(set(levels))
        )

    price = _price(settings)
    limit = None if fuse is None else Decimal(str(fuse))
    budget = Budget(limit=limit)

    async with httpx2.AsyncClient() as http:
        spend = recorder(settings, http, Activity.LOAD_TEST)
        evidence = (
            EvidenceRecorder(Path(evidence_dir), build_redactor(settings))
            if evidence_dir is not None
            else None
        )

        # Pre-flight: refuse before spending if the whole matrix cannot fit the fuse. The
        # per-request projection is charged live as well, so a run whose cost drifts above
        # the estimate stops mid-matrix rather than after it.
        projected_total = sum(
            (
                price.cost_usd(
                    input_tokens=cell.requests * cell.prompt_tokens,
                    cached_input_tokens=0,
                    output_tokens=cell.requests * max_tokens,
                )
                for cell in cells
            ),
            Decimal(0),
        )
        if limit is not None and projected_total > limit:
            return EXIT_OVER_BUDGET, {
                "error": "The matrix's projected cost exceeds the fuse before any call was made.",
                "projected_cost_usd": str(projected_total),
                "fuse_usd": str(limit),
                "cells": [cell.label for cell in cells],
            }

        from openai import AsyncOpenAI

        client = AsyncOpenAI(
            api_key=settings.inference_api_key or "",
            base_url=settings.inference_base_url,
            timeout=settings.inference_request_timeout_seconds,
        )
        seed = uuid.uuid4().hex
        results = [
            await _cell(
                client,
                model,
                cell,
                spend,
                max_tokens=max_tokens,
                stream=stream,
                unique=unique,
                unit_cost=price.cost_usd(
                    input_tokens=cell.prompt_tokens,
                    cached_input_tokens=0,
                    output_tokens=max_tokens,
                ),
                budget=budget,
                evidence=evidence,
                seed=seed,
            )
            for cell in cells
        ]
        await client.close()

        payload: dict[str, Any] = {
            "activity": Activity.LOAD_TEST.value,
            # Named in the report because a latency curve is a property of a model on a
            # route, not of the tool. A number without the model it was measured against
            # cannot be compared with the next one.
            "model": model,
            "provider": settings.inference_provider,
            "configured_max_concurrency": settings.inference_max_concurrency,
            "context_budget_tokens": settings.context_budget_tokens,
            "requested_prompt_tokens": cells[0].prompt_tokens,
            "measured_prompt_tokens": results[0].prompt_tokens,
            "requests_per_level": cells[0].requests,
            "max_tokens": max_tokens,
            "stream": stream,
            "unique": unique,
            "seed": seed,
            "cells": [
                {
                    "label": cell.label,
                    "concurrency": cell.concurrency,
                    "max_in_flight": cell.max_in_flight,
                    "prompt_tokens": cell.prompt_tokens,
                    "requests": cell.requests,
                }
                for cell in cells
            ],
            "levels": [result.as_json() for result in results],
            "projected_cost_usd": str(budget.projected),
            "fuse_usd": None if limit is None else str(limit),
            "spend": spend.report(),
        }
        if evidence is not None:
            evidence.finalize(
                manifest=_manifest(settings, model, cells, payload, results, budget),
                report=payload,
            )
        return EXIT_OK, payload


def _manifest(
    settings: Any,
    model: str,
    cells: Sequence[Cell],
    payload: dict[str, Any],
    results: Sequence[LevelResult],
    budget: Budget,
) -> dict[str, Any]:
    """The provenance a reader needs to reproduce and audit the run (§33.1 item 3)."""
    price = _price(settings)
    revision, dirty = _git_state()
    return {
        "activity": Activity.LOAD_TEST.value,
        "measured_at": datetime.now(UTC).isoformat(),
        "git_revision": revision,
        "working_tree_dirty": dirty,
        "tool_sha256": sha256_file(Path(__file__)),
        "host": platform.node(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "model": model,
        "provider": settings.inference_provider,
        "service_tier": settings.inference_service_tier,
        "base_url_host": urlsplit(settings.inference_base_url or "").netloc,
        "tokenizer": {
            "encoding": "deepseek_v4_tokenizer",
            "note": "eulen/inference/tokens.py count_text, the served model's own tokenizer",
        },
        "generation": {
            "max_tokens": payload["max_tokens"],
            "stream": payload["stream"],
            "unique": payload["unique"],
            "seed": payload["seed"],
            "request_timeout_seconds": settings.inference_request_timeout_seconds,
            "max_retries": settings.inference_max_retries,
        },
        "price": {
            "version": price.version,
            "input_per_million": str(price.input_per_million),
            "cached_input_per_million": (
                None
                if price.cached_input_per_million is None
                else str(price.cached_input_per_million)
            ),
            "output_per_million": str(price.output_per_million),
            "source": price.source,
        },
        "cells": [
            {
                "label": cell.label,
                "concurrency": cell.concurrency,
                "max_in_flight": cell.max_in_flight,
                "prompt_tokens": cell.prompt_tokens,
                "requests": cell.requests,
            }
            for cell in cells
        ],
        "totals": {
            "requests": sum(result.requests for result in results),
            "failures": sum(result.failures for result in results),
            "skipped": sum(result.skipped for result in results),
            "projected_cost_usd": str(budget.projected),
            "real_cost_usd": payload["spend"]["real_cost_usd"],
        },
    }


RE_DERIVABLE_FIELDS: Final[tuple[str, ...]] = (
    "label",
    "concurrency",
    "max_in_flight",
    "requests",
    "failures",
    "skipped",
    "failure_classes",
    "latency_seconds",
    "first_token_seconds",
)
"""Level fields a reader can rebuild from `observations.jsonl` alone.

`wall_seconds` and `throughput_per_second` are deliberately absent: they are measured by the
live run and are not recoverable from a per-request record, so a verifier that claimed them
would be inventing them. Everything else a report asserts about a level is reproduced here."""


def verify_evidence(directory: Path) -> tuple[int, dict[str, Any]]:
    """Re-derive a dataset's reported figures from its raw observations, and check the hashes.

    This is the mechanism behind "independently auditable": a reader who trusts nothing but
    the raw files can run this and watch the report's numbers come back, or see exactly which
    one did not.
    """
    problems: list[str] = []
    manifest = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
    report = json.loads((directory / REPORT).read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = [
        json.loads(line)
        for line in (directory / OBSERVATIONS).read_text(encoding="utf-8").splitlines()
    ]

    for line in (directory / CHECKSUMS).read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        if sha256_file(directory / name) != digest:
            problems.append(f"checksum mismatch: {name}")

    by_cell: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_cell.setdefault(str(row["cell"]), []).append(row)
    live = {level["label"]: level for level in report["levels"]}
    for cell in manifest["cells"]:
        result = LevelResult(
            concurrency=cell["concurrency"],
            requests=cell["requests"],
            failures=0,
            wall_seconds=0.0,
            label=cell["label"],
        )
        for row in by_cell.get(cell["label"], []):
            if row["ok"]:
                result.latencies.append(row["latency_seconds"])
                if row["first_token_seconds"] is not None:
                    result.first_token_latencies.append(row["first_token_seconds"])
            else:
                result.failures += 1
                key = str(row["failure_class"] or "other")
                result.failure_classes[key] = result.failure_classes.get(key, 0) + 1
        derived = result.as_json()
        claimed = live.get(cell["label"])
        if claimed is None:
            problems.append(f"level missing from report: {cell['label']}")
            continue
        for name in RE_DERIVABLE_FIELDS:
            got, want = derived[name], claimed[name]
            if got != want:
                problems.append(f"{cell['label']}.{name}: {got!r} != {want!r}")

    price = manifest["price"]
    uncached = sum(
        (row["provider_prompt_tokens"] or 0) - (row["cached_input_tokens"] or 0) for row in rows
    )
    cached = sum(row["cached_input_tokens"] or 0 for row in rows)
    output = sum(row["output_tokens"] or 0 for row in rows)
    spend = report["spend"]
    for name, value in (
        ("input_tokens", uncached),
        ("cached_input_tokens", cached),
        ("output_tokens", output),
    ):
        if spend[name] != value:
            problems.append(f"spend.{name}: derived {value} != report {spend[name]}")
    cost = (
        Decimal(uncached) * Decimal(price["input_per_million"])
        + Decimal(cached) * Decimal(price["cached_input_per_million"])
        + Decimal(output) * Decimal(price["output_per_million"])
    ) / Decimal(1_000_000)
    if abs(Decimal(spend["real_cost_usd"]) - cost) > Decimal("0.000001"):
        problems.append(f"spend.real_cost_usd: derived {cost} != report {spend['real_cost_usd']}")

    return (EXIT_OK if not problems else EXIT_UNVERIFIED), {
        "activity": Activity.LOAD_TEST.value,
        "directory": str(directory),
        "verified": not problems,
        "problems": problems,
        "requests": len(rows),
        "derived_cost_usd": f"{cost:.8f}",
    }


def _git_state() -> tuple[str | None, bool]:
    """The commit the run was made from and whether the tree was dirty, so a result is pinned.

    Both, because a revision alone is not a reproduction: a run made from uncommitted changes
    would otherwise point a reader at a tree that does not contain the instrument that ran.
    The dirty flag says so, and `tool_sha256` in the manifest names the file that actually did.
    """
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False, timeout=10
        )
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None, False
    revision = head.stdout.strip() or None if head.returncode == 0 else None
    dirty = bool(status.stdout.strip()) if status.returncode == 0 else False
    return revision, dirty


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
    parser.add_argument(
        "--arm",
        action="append",
        default=[],
        help="Explicit cell as label:concurrency:prompt_tokens:requests; repeatable.",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=128,
        help="Output bound per call; small, so latency is the input's (§20.5 reserves aside).",
    )
    parser.add_argument(
        "--stream",
        action="store_true",
        help="Stream, to record time-to-first-token (the prefill cost at long context).",
    )
    parser.add_argument(
        "--unique",
        action="store_true",
        help="Distinct nonce per request, so the prompt is a cold prefill rather than a cache hit.",
    )
    parser.add_argument(
        "--max-spend-usd",
        type=float,
        default=None,
        help="Refuse before spending, and stop mid-run, once projected cost reaches this ceiling.",
    )
    parser.add_argument(
        "--evidence-dir",
        default=None,
        help="Directory for the complete raw evidence dataset (tools/evidence.py).",
    )
    parser.add_argument(
        "--verify-evidence",
        default=None,
        help="Verify a dataset's checksums and re-derive its report from the raw observations.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the matrix and print its report as JSON.

    JSON on stdout for the reason `tools/retrieval_eval.py` gives: the two readers are a
    person scanning a log and a job archiving the run, and a format that serves both is
    the one that serves the second.
    """
    arguments = _parser().parse_args(argv)
    if arguments.verify_evidence is not None:
        status, payload = verify_evidence(Path(arguments.verify_evidence))
    else:
        cells = _cells_from_args(arguments)
        status, payload = asyncio.run(
            run(
                cells=cells,
                max_tokens=arguments.max_tokens,
                stream=arguments.stream,
                unique=arguments.unique,
                fuse=arguments.max_spend_usd,
                evidence_dir=arguments.evidence_dir,
            )
        )
    print(json.dumps(payload, ensure_ascii=False, indent=2))  # noqa: T201 — this is a CLI
    return status


if __name__ == "__main__":
    sys.exit(main())
