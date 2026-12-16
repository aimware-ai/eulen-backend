"""DeepSeek's and the model gateway's documented wire contracts, answered on loopback — the
simulation's only paid boundary.

```
uv run --frozen python -m tools.capacity_sim.provider --port 18080 --run-dir <dir>
```

**What it answers, route for route, as the backend calls it** (`eval/economics/calibration.env`
is the production layout these mirror):

The chat account's routes sit under `/deepseek` (its base URL in production is
`https://api.deepseek.com`, with no path) and the gateway's under `/api/v1`, as on
`https://openrouter.ai/api/v1`, so one loopback port answers both base URLs:

- `POST /deepseek/chat/completions`, for `InferenceClient.complete` and `.stream` and for
  `StructuredOutput`: OpenAI chat completions; SSE chunks with `reasoning_content` deltas before
  content; a `usage` chunk carrying `prompt_tokens_details.cached_tokens` and
  `completion_tokens_details.reasoning_tokens`; `finish_reason` `length` when `max_tokens` cut
  the output.
- `GET /deepseek/models`, for readiness's provider probe: the catalogue, its entry shaped as
  DeepSeek's documented example (`eval/launch/deepseek_pricing.json`), `effort` included.
- `POST /api/v1/embeddings`, for `InferenceClient.embed` and `VisualEmbeddingClient`: text
  inputs embed at the requested `dimensions` (1,024 unless asked otherwise), a multimodal input
  (`{"content": [...]}`) at 2,048; `usage.prompt_tokens` either way.
- `POST /api/v1/rerank`, for `HostedReranker`: `results` of `index` and `relevance_score`,
  best first and at most `top_n`, with `usage.total_tokens`.
- `GET /.well-known/jwks.json`, for `OidcIdentityProvider`: the simulation's signing key.

**The capacity contract** is DeepSeek's (`eval/launch/deepseek_pricing.json`, read 2026-11-07):
**2,500 concurrent requests** for `deepseek-flash` per account; "a request counts as one
concurrent connection from the time it is sent until the model response is complete"; above it,
HTTP 429. The gateway documents no concurrency limit, so none is enforced on its models unless a
scenario sets one (`gateway_concurrency_limit`). Only the status code is load-bearing for the
backend (`eulen.inference.client.translate` classifies on it alone), so the body is a short
message and nothing more.

**Timing** is `evidence.TimingModel`: prefill, then reasoning tokens, then answer tokens, one SSE
chunk per token at the drawn decode rate, so the backend's per-delta Redis traffic is what a real
stream produces. Prompt caching is not simulated — every prompt is a cold prefill, which is the
conservative direction for latency.

**Structured answers** are valid instances of the backend's own response models, chosen per
schema (`structured_answer`), because an answer that fails validation makes the backend pay a
second call and a simulation whose every classification failed would measure that instead.

**Controlled at run time** through `POST /_sim/behaviour` (the limit, busy 429s, 5xx, outages,
stalls, a concurrency slowdown) so one scenario can inject a provider event mid-run, and read
through `GET /_sim/metrics`, which the sampler polls. Every request is recorded and written to
`provider-requests.jsonl` when the process stops.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import itertools
import json
import logging
import math
import random
import re
import signal
import struct
import time
from collections import Counter
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Final

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from eulen.inference.tokens import count_messages, count_text
from tools.capacity_sim.evidence import TimingModel, load
from tools.capacity_sim.identity import SigningKey

logger = logging.getLogger(__name__)

API_KEY: Final = "capacity-sim-not-a-credential"
"""The bearer the backend is configured with. It authenticates the backend to this process and
nothing else; it is not, and cannot be mistaken for, a provider key."""

PURPOSE_HEADER: Final = "x-eulen-purpose"
TEXT_EMBEDDING_DIMENSIONS: Final = 1024
VISUAL_EMBEDDING_DIMENSIONS: Final = 2048
RATE_LIMITED: Final = "Rate limited"
CHAT_MODEL: Final = "deepseek-flash"
CHAT_CATALOGUE_ENTRY: Final[Mapping[str, Any]] = {
    "id": CHAT_MODEL,
    "object": "model",
    "owned_by": "sim",
    "context_window": 1_048_576,
    "max_output_tokens": 393_216,
    "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"},
}
"""The chat model's catalogue entry, as DeepSeek's documented example lists it
(`eval/launch/deepseek_pricing.json`, `declared_by_list_models_example`): the readiness probe
checks the configured levels against `effort.supported_levels`."""
MIN_TICK_SECONDS: Final = 0.01

VOCABULARY: Final = (
    "the", "cell", "divides", "when", "its", "chromosomes", "have", "been", "copied", "and",
    "aligned", "so", "that", "each", "daughter", "receives", "one", "complete", "set", "which",
    "is", "why", "mitosis", "preserves", "the", "genome", "across", "generations", "while",
    "meiosis", "halves", "it", "for", "reproduction", "and", "shuffles", "alleles", "by",
    "crossing", "over",
)  # fmt: skip
"""Words a simulated answer is made of: one SSE chunk per token, so its size is a word's."""


@dataclass(frozen=True, slots=True)
class Behaviour:
    """What the provider does, changeable mid-run through `POST /_sim/behaviour`."""

    concurrency_limit: int = 2_500
    """The chat model's limit: DeepSeek's documented 2,500 per account for `deepseek-flash`."""
    gateway_concurrency_limit: int | None = None
    """The limit on each gateway model, or none: the gateway documents no concurrency limit."""
    busy_429_probability: float = 0.0
    """A 429 under the limit: a sensitivity test of the backend's retry, not a documented event."""
    error_5xx_probability: float = 0.0
    outage: bool = False
    """Every request answered 503 while true: a provider outage, for §20.5's breaker."""
    stall_probability: float = 0.0
    stall_seconds: float = 0.0
    """A gap between two bytes of a stream: what `inference_stream_deadline_seconds` bounds."""
    slowdown_per_in_flight: float = 0.0
    """Fractional slowdown of prefill and decode per concurrent request on the same model. Zero
    is what the evidence supports (see `evidence`); non-zero is a sensitivity test."""
    retrieval_share: float = 0.5
    """The share of router classifications that ask for retrieval."""

    def __post_init__(self) -> None:
        if self.concurrency_limit < 1:
            raise ValueError("The concurrency limit must be at least 1.")
        if self.gateway_concurrency_limit is not None and self.gateway_concurrency_limit < 1:
            raise ValueError("The gateway's concurrency limit must be at least 1, or none.")
        for name in ("busy_429_probability", "error_5xx_probability", "stall_probability"):
            value = getattr(self, name)
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be a probability, not {value}.")
        if not 0.0 <= self.retrieval_share <= 1.0:
            raise ValueError(f"retrieval_share must be a probability, not {self.retrieval_share}.")
        if self.stall_seconds < 0 or self.slowdown_per_in_flight < 0:
            raise ValueError("Stall time and slowdown must be non-negative.")

    def updated(self, changes: Mapping[str, Any]) -> Behaviour:
        known = {item.name for item in fields(self)}
        unknown = set(changes) - known
        if unknown:
            raise ValueError(f"Unknown behaviour fields {sorted(unknown)}.")
        return replace(self, **dict(changes))


@dataclass(slots=True)
class Ledger:
    """Every count the sampler reads, and every request the run report is built from."""

    started: float = field(default_factory=time.monotonic)
    in_flight: Counter[str] = field(default_factory=Counter)
    peak_in_flight: Counter[str] = field(default_factory=Counter)
    outcomes: Counter[str] = field(default_factory=Counter)
    by_purpose: Counter[str] = field(default_factory=Counter)
    tokens_streamed: int = 0
    requests: list[dict[str, Any]] = field(default_factory=list)
    behaviour_changes: list[dict[str, Any]] = field(default_factory=list)

    def elapsed(self) -> float:
        return time.monotonic() - self.started


class Provider:
    """The process's state: timing, behaviour, ledger, and a seeded random source."""

    def __init__(self, model: TimingModel, behaviour: Behaviour, key: SigningKey, seed: int):
        self.model = model
        self.behaviour = behaviour
        self.key = key
        self.ledger = Ledger()
        self.rng = random.Random(seed)
        self._ids = itertools.count(1)

    # ------------------------------------------------------------------ admission ---

    def admit(self, model_name: str, *, gateway: bool = False) -> str | None:
        """Count the request against its model, or say why it is refused."""
        behaviour = self.behaviour
        current = self.ledger.in_flight[model_name]
        limit = behaviour.gateway_concurrency_limit if gateway else behaviour.concurrency_limit
        if behaviour.outage:
            return "outage_503"
        if limit is not None and current >= limit:
            return "over_limit_429"
        if self.rng.random() < behaviour.busy_429_probability:
            return "busy_429"
        if self.rng.random() < behaviour.error_5xx_probability:
            return "error_5xx"
        self.ledger.in_flight[model_name] = current + 1
        if current + 1 > self.ledger.peak_in_flight[model_name]:
            self.ledger.peak_in_flight[model_name] = current + 1
        return None

    def release(self, model_name: str) -> None:
        self.ledger.in_flight[model_name] -= 1

    def slowdown(self, model_name: str) -> float:
        return 1.0 + self.behaviour.slowdown_per_in_flight * max(
            self.ledger.in_flight[model_name] - 1, 0
        )

    def record(self, entry: dict[str, Any]) -> None:
        self.ledger.outcomes[str(entry["outcome"])] += 1
        self.ledger.by_purpose[str(entry["purpose"])] += 1
        self.ledger.requests.append(entry)

    def next_id(self) -> str:
        return f"chatcmpl-sim-{next(self._ids)}"


def refusal(reason: str) -> Response:
    if reason in ("over_limit_429", "busy_429"):
        return JSONResponse({"detail": RATE_LIMITED}, status_code=429)
    return JSONResponse({"detail": "Service unavailable"}, status_code=503)


def unit_vector(text: str, dimensions: int) -> list[float]:
    """A deterministic unit vector for `text`: the same input always embeds the same way."""
    values: list[float] = []
    counter = 0
    while len(values) < dimensions:
        block = hashlib.sha256(f"{counter}:{text}".encode()).digest()
        values.extend((number / 2**31) - 1.0 for number in struct.unpack(">8I", block))
        counter += 1
    vector = values[:dimensions]
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [round(value / norm, 6) for value in vector]


def requested_schema(body: Mapping[str, Any]) -> str | None:
    """The response model a JSON-object request asks for, or `None` for any other request.

    `StructuredOutput.parse` sends `response_format: {"type": "json_object"}` with the model's
    JSON Schema inlined in a trailing user message after `SCHEMA_INSTRUCTION`'s fixed text; the
    schema's `title` is the model's name.
    """
    response_format = body.get("response_format")
    messages = body.get("messages")
    if not isinstance(response_format, dict) or response_format.get("type") != "json_object":
        return None
    if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
        return None
    content = messages[-1].get("content")
    if not isinstance(content, str) or "\n\n{" not in content:
        return None
    try:
        schema = json.loads(content[content.index("\n\n{") + 2 :])
    except json.JSONDecodeError:
        return None
    title = schema.get("title") if isinstance(schema, dict) else None
    return title if isinstance(title, str) else None


def structured_answer(name: str, behaviour: Behaviour, rng: random.Random) -> str:
    """A valid instance of the backend's response model `name` (`StructuredOutput.parse`).

    One answer per model the backend parses — `RoutingDecision` (`eulen/knowledge/routing.py`),
    `MemoryJudgements` (`eulen/memory/lifecycle.py`), `ReviewJudgement`
    (`eulen/memory/consolidation.py`), and `DeepResearchPlan` and `NextTasks`
    (`eulen/agent/deep_research.py`) — each tested against the model itself
    (`tests/tools/test_capacity_sim_provider.py`). The router asks for retrieval at the
    behaviour's `retrieval_share`; the memory judge remembers nothing and the review retires
    nothing, which are the outcomes that add no write the evidence does not measure.
    """
    if name == "RoutingDecision":
        retrieve = rng.random() < behaviour.retrieval_share
        return json.dumps(
            {
                "needs_retrieval": retrieve,
                "sources": [],
                "scope_hint": None,
                "is_course_specific": False,
                "deep_research_score": 0.0,
                "detected_language": "en",
                "retrieval_terms": ["mitosis", "cell division"] if retrieve else [],
                "retrieval_phrases": ["how does mitosis work"] if retrieve else [],
            }
        )
    if name == "MemoryJudgements":
        return json.dumps({"operations": []})
    if name == "ReviewJudgement":
        return json.dumps({"retire": []})
    if name == "DeepResearchPlan":
        angles = ["mechanism", "evidence", "open questions"]
        # A round at its widest: the load a run puts on the provider at once.
        tasks = [
            {"angle": number, "question": f"What is known about the {angle}?"}
            for number, angle in enumerate(angles, start=1)
        ]
        return json.dumps({"angles": angles, "tasks": tasks})
    if name == "NextTasks":
        # Nothing new, so the run takes the sub-questions still open.
        return json.dumps({"angles": [], "tasks": []})
    raise ValueError(f"No structured answer is defined for response model {name!r}.")


MARKER: Final = re.compile(r"\[sim:([0-9a-f]{16})\]")
"""The tag the load generator puts in every message it sends (`driver.marked`)."""


def turn_marker(messages: Sequence[Mapping[str, Any]]) -> str | None:
    """The last simulation marker in a prompt: the turn this provider call serves.

    The *last*, because a prompt replays the thread's history before the message it answers, so
    earlier turns' markers precede the current one; the post-turn judge and the title read the
    exchange they are about, whose marker is likewise the latest in their prompt.
    """
    found: str | None = None
    for message in messages:
        content = message.get("content")
        texts = (
            [content]
            if isinstance(content, str)
            else [part.get("text") for part in content if isinstance(part, dict)]
            if isinstance(content, list)
            else []
        )
        for text in texts:
            if isinstance(text, str):
                for match in MARKER.finditer(text):
                    found = match.group(1)
    return found


def _messages(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    messages = body.get("messages")
    if not isinstance(messages, list) or not all(isinstance(item, dict) for item in messages):
        raise ValueError("`messages` must be a list of objects.")
    return messages


def _usage(prompt: int, completion: int, reasoning: int) -> dict[str, Any]:
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "prompt_tokens_details": {"cached_tokens": 0},
        "completion_tokens_details": {"reasoning_tokens": reasoning},
    }


def _chunk(identifier: str, created: int, model: str, delta: Mapping[str, Any]) -> bytes:
    payload = {
        "id": identifier,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": dict(delta), "finish_reason": None}],
    }
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


@dataclass(frozen=True, slots=True)
class Plan:
    """One call's timing and output, decided on arrival."""

    prompt_tokens: int
    output_tokens: int
    reasoning_tokens: int
    truncated: bool
    first_token_seconds: float
    tokens_per_second: float
    stall_after: int | None
    stall_seconds: float


def plan_call(
    provider: Provider, model_name: str, purpose: str, effort: str, prompt: int, max_tokens: int
) -> Plan:
    timing = provider.model
    rng = provider.rng
    slowdown = provider.slowdown(model_name)
    produced, truncated = timing.output_length(purpose, effort, max_tokens, rng)
    reasoning = timing.reasoning_tokens(effort, produced, rng)
    behaviour = provider.behaviour
    stall_after = (
        rng.randrange(produced) if produced and rng.random() < behaviour.stall_probability else None
    )
    return Plan(
        prompt_tokens=prompt,
        output_tokens=produced,
        reasoning_tokens=reasoning,
        truncated=truncated,
        first_token_seconds=timing.time_to_first_token(prompt, rng) * slowdown,
        tokens_per_second=timing.decode_rate(rng) / slowdown,
        stall_after=stall_after,
        stall_seconds=behaviour.stall_seconds,
    )


async def _emit(
    provider: Provider,
    plan: Plan,
    identifier: str,
    model_name: str,
    created: int,
) -> AsyncIterator[bytes]:
    """Prefill, then one chunk per token at the plan's rate, then usage and `[DONE]`."""
    await asyncio.sleep(plan.first_token_seconds)
    yield _chunk(identifier, created, model_name, {"role": "assistant", "content": ""})
    decode_started = time.monotonic()
    emitted = 0
    stalled = 0.0
    while emitted < plan.output_tokens:
        if plan.stall_after is not None and emitted == plan.stall_after and stalled == 0.0:
            # The gap is taken out of the decode clock, so the tokens after it are not
            # released in one burst to "catch up" — a stalled stream resumes at its rate.
            stalled = max(plan.stall_seconds, MIN_TICK_SECONDS)
            await asyncio.sleep(stalled)
        due = min(
            plan.output_tokens,
            int((time.monotonic() - decode_started - stalled) * plan.tokens_per_second) + 1,
        )
        while emitted < due:
            word = VOCABULARY[emitted % len(VOCABULARY)] + " "
            key = "reasoning_content" if emitted < plan.reasoning_tokens else "content"
            yield _chunk(identifier, created, model_name, {key: word})
            emitted += 1
            provider.ledger.tokens_streamed += 1
        if emitted < plan.output_tokens:
            await asyncio.sleep(max(MIN_TICK_SECONDS, 1.0 / plan.tokens_per_second))
    finished = {
        "id": identifier,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "choices": [
            {"index": 0, "delta": {}, "finish_reason": "length" if plan.truncated else "stop"}
        ],
    }
    yield f"data: {json.dumps(finished, separators=(',', ':'))}\n\n".encode()
    usage = {
        "id": identifier,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "choices": [],
        "usage": _usage(plan.prompt_tokens, plan.output_tokens, plan.reasoning_tokens),
    }
    yield f"data: {json.dumps(usage, separators=(',', ':'))}\n\n".encode()
    yield b"data: [DONE]\n\n"


def build_app(provider: Provider, *, run_dir: Path | None = None) -> Starlette:
    """The provider as an ASGI application."""

    def authorised(request: Request) -> bool:
        return request.headers.get("authorization") == f"Bearer {API_KEY}"

    async def chat(request: Request) -> Response:
        if not authorised(request):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        arrived = provider.ledger.elapsed()
        body = await request.json()
        model_name = str(body.get("model", ""))
        purpose = request.headers.get(PURPOSE_HEADER, "unlabelled")
        effort = str(body.get("reasoning_effort", "medium"))
        max_tokens = int(body.get("max_tokens") or 16_000)
        stream = bool(body.get("stream"))
        entry: dict[str, Any] = {
            "t": round(arrived, 4),
            "route": "chat",
            "model": model_name,
            "purpose": purpose,
            "effort": effort,
            "stream": stream,
            "in_flight_at_arrival": provider.ledger.in_flight[model_name],
        }
        # Read before admission, so a refused call carries its turn too: a retry is then the
        # same turn and purpose arriving again, which is how the analysis traces retries.
        messages = _messages(body)
        entry["nonce"] = turn_marker(messages)
        refused = provider.admit(model_name)
        if refused is not None:
            provider.record({**entry, "outcome": refused})
            return refusal(refused)
        try:
            prompt = count_messages(messages)
            plan = plan_call(provider, model_name, purpose, effort, prompt, max_tokens)
        except Exception:
            provider.release(model_name)
            raise
        entry.update(
            prompt_tokens=prompt,
            output_tokens=plan.output_tokens,
            reasoning_tokens=plan.reasoning_tokens,
            first_token_seconds=round(plan.first_token_seconds, 4),
            tokens_per_second=round(plan.tokens_per_second, 3),
        )
        identifier = provider.next_id()
        created = int(time.time())

        if not stream:
            try:
                await asyncio.sleep(
                    plan.first_token_seconds + plan.output_tokens / plan.tokens_per_second
                )
                schema_name = requested_schema(body)
                content: str
                if schema_name is not None:
                    content = structured_answer(schema_name, provider.behaviour, provider.rng)
                else:
                    answer = plan.output_tokens - plan.reasoning_tokens
                    content = " ".join(VOCABULARY[i % len(VOCABULARY)] for i in range(answer))
                visible = count_text(content)
                reasoning = max(plan.output_tokens - visible, 0)
                payload = {
                    "id": identifier,
                    "object": "chat.completion",
                    "created": created,
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "length" if plan.truncated else "stop",
                        }
                    ],
                    "usage": _usage(prompt, visible + reasoning, reasoning),
                }
                provider.record(
                    {
                        **entry,
                        "outcome": "ok",
                        "duration": round(provider.ledger.elapsed() - arrived, 4),
                    }
                )
                return JSONResponse(payload)
            except asyncio.CancelledError:
                provider.record({**entry, "outcome": "client_gone"})
                raise
            finally:
                provider.release(model_name)

        async def streamed() -> AsyncIterator[bytes]:
            outcome = "client_gone"
            try:
                async for frame in _emit(provider, plan, identifier, model_name, created):
                    yield frame
                outcome = "ok"
            finally:
                provider.release(model_name)
                provider.record(
                    {
                        **entry,
                        "outcome": outcome,
                        "duration": round(provider.ledger.elapsed() - arrived, 4),
                    }
                )

        return StreamingResponse(streamed(), media_type="text/event-stream")

    async def embeddings(request: Request) -> Response:
        if not authorised(request):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        arrived = provider.ledger.elapsed()
        body = await request.json()
        model_name = str(body.get("model", ""))
        texts = body.get("input")
        inputs = [texts] if isinstance(texts, str) else list(texts or [])
        # A page is one multimodal input (`VisualEmbeddingClient`); text is a list of strings.
        visual = any(isinstance(item, dict) for item in inputs)
        kind = "visual_embedding" if visual else "embedding"
        dimensions = int(
            body.get("dimensions")
            or (VISUAL_EMBEDDING_DIMENSIONS if visual else TEXT_EMBEDDING_DIMENSIONS)
        )
        entry: dict[str, Any] = {
            "t": round(arrived, 4),
            "route": kind,
            "model": model_name,
            "purpose": kind,
            "in_flight_at_arrival": provider.ledger.in_flight[model_name],
        }
        refused = provider.admit(model_name, gateway=True)
        if refused is not None:
            provider.record({**entry, "outcome": refused})
            return refusal(refused)
        try:
            texts_in = [
                json.dumps(item, sort_keys=True) if isinstance(item, dict) else str(item)
                for item in inputs
            ]
            tokens = sum(
                max(1, len(text) // 4) if visual else count_text(text) for text in texts_in
            )
            await asyncio.sleep(provider.model.time_to_first_token(tokens, provider.rng))
            data = [
                {"object": "embedding", "index": index, "embedding": unit_vector(text, dimensions)}
                for index, text in enumerate(texts_in)
            ]
            provider.record(
                {
                    **entry,
                    "outcome": "ok",
                    "prompt_tokens": tokens,
                    "duration": round(provider.ledger.elapsed() - arrived, 4),
                }
            )
            return JSONResponse(
                {
                    "object": "list",
                    "data": data,
                    "model": model_name,
                    "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
                }
            )
        finally:
            provider.release(model_name)

    async def rerank(request: Request) -> Response:
        if not authorised(request):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        arrived = provider.ledger.elapsed()
        body = await request.json()
        model_name = str(body.get("model", ""))
        entry: dict[str, Any] = {
            "t": round(arrived, 4),
            "route": "rerank",
            "model": model_name,
            "purpose": "rerank",
            "in_flight_at_arrival": provider.ledger.in_flight[model_name],
        }
        refused = provider.admit(model_name, gateway=True)
        if refused is not None:
            provider.record({**entry, "outcome": refused})
            return refusal(refused)
        try:
            documents = [str(document) for document in body.get("documents") or []]
            query = str(body.get("query") or "")
            tokens = sum(count_text(text) for text in (query, *documents))
            await asyncio.sleep(provider.model.time_to_first_token(tokens, provider.rng))
            scored = sorted(
                ((index, provider.rng.random()) for index in range(len(documents))),
                key=lambda pair: pair[1],
                reverse=True,
            )
            top = int(body.get("top_n") or len(documents))
            payload: dict[str, Any] = {
                "model": model_name,
                "results": [
                    {"index": index, "relevance_score": score} for index, score in scored[:top]
                ],
                "usage": {"total_tokens": tokens},
            }
            provider.record(
                {
                    **entry,
                    "outcome": "ok",
                    "prompt_tokens": tokens,
                    "duration": round(provider.ledger.elapsed() - arrived, 4),
                }
            )
            return JSONResponse(payload)
        finally:
            provider.release(model_name)

    async def models(request: Request) -> Response:
        if not authorised(request):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        return JSONResponse({"object": "list", "data": [dict(CHAT_CATALOGUE_ENTRY)]})

    async def jwks(_request: Request) -> Response:
        return JSONResponse(provider.key.jwks())

    async def metrics(_request: Request) -> Response:
        ledger = provider.ledger
        return JSONResponse(
            {
                "elapsed": round(ledger.elapsed(), 3),
                "in_flight": dict(ledger.in_flight),
                "peak_in_flight": dict(ledger.peak_in_flight),
                "outcomes": dict(ledger.outcomes),
                "by_purpose": dict(ledger.by_purpose),
                "tokens_streamed": ledger.tokens_streamed,
                "behaviour": asdict(provider.behaviour),
            }
        )

    async def behaviour(request: Request) -> Response:
        changes = await request.json()
        if not isinstance(changes, dict):
            return JSONResponse({"detail": "A JSON object of behaviour fields is required."}, 422)
        try:
            provider.behaviour = provider.behaviour.updated(changes)
        except (TypeError, ValueError) as error:
            return JSONResponse({"detail": str(error)}, status_code=422)
        provider.ledger.behaviour_changes.append(
            {"t": round(provider.ledger.elapsed(), 3), "changes": changes}
        )
        return JSONResponse(asdict(provider.behaviour))

    async def flush(_request: Request) -> Response:
        if run_dir is not None:
            write_ledger(provider, run_dir)
        return JSONResponse({"requests": len(provider.ledger.requests)})

    return Starlette(
        routes=[
            Route("/deepseek/chat/completions", chat, methods=["POST"]),
            Route("/deepseek/models", models, methods=["GET"]),
            Route("/api/v1/embeddings", embeddings, methods=["POST"]),
            Route("/api/v1/rerank", rerank, methods=["POST"]),
            Route("/.well-known/jwks.json", jwks, methods=["GET"]),
            Route("/_sim/metrics", metrics, methods=["GET"]),
            Route("/_sim/behaviour", behaviour, methods=["POST"]),
            Route("/_sim/flush", flush, methods=["POST"]),
        ]
    )


def write_ledger(provider: Provider, run_dir: Path) -> None:
    """Every request and every behaviour change, as JSON lines."""
    with (run_dir / "provider-requests.jsonl").open("w", encoding="utf-8") as handle:
        for entry in provider.ledger.requests:
            handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
    summary = {
        "peak_in_flight": dict(provider.ledger.peak_in_flight),
        "outcomes": dict(provider.ledger.outcomes),
        "by_purpose": dict(provider.ledger.by_purpose),
        "tokens_streamed": provider.ledger.tokens_streamed,
        "behaviour_changes": provider.ledger.behaviour_changes,
        "final_behaviour": asdict(provider.behaviour),
        "timing_model": {
            "ttft_intercept_seconds": provider.model.ttft_intercept_seconds,
            "ttft_seconds_per_uncached_token": provider.model.ttft_seconds_per_uncached_token,
            "decode_tokens_per_second_p50": provider.model.decode_tokens_per_second.quantile(0.5),
            "turn_overhead_seconds": provider.model.turn_overhead_seconds,
            "provenance": list(provider.model.provenance),
        },
    }
    (run_dir / "provider-summary.json").write_text(json.dumps(summary, indent=2), "utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=20261010)
    parser.add_argument("--behaviour", type=str, default="{}", help="Initial behaviour, as JSON.")
    arguments = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    run_dir: Path = arguments.run_dir
    provider = Provider(
        load(),
        Behaviour().updated(json.loads(arguments.behaviour)),
        SigningKey.load(run_dir / "signing-key.json"),
        arguments.seed,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            build_app(provider, run_dir=run_dir),
            host="127.0.0.1",
            port=arguments.port,
            log_level="warning",
            access_log=False,
            backlog=4096,
            timeout_keep_alive=75,
        )
    )

    async def serve() -> None:
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        for signame in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(signame, stop.set)
        task = asyncio.create_task(server.serve())
        stopper = asyncio.create_task(stop.wait())
        await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
        server.should_exit = True
        await task

    try:
        asyncio.run(serve())
    finally:
        write_ledger(provider, run_dir)
    return 0


__all__ = [
    "API_KEY",
    "CHAT_CATALOGUE_ENTRY",
    "CHAT_MODEL",
    "RATE_LIMITED",
    "Behaviour",
    "Plan",
    "Provider",
    "build_app",
    "plan_call",
    "structured_answer",
    "unit_vector",
    "write_ledger",
]

if __name__ == "__main__":
    raise SystemExit(main())
