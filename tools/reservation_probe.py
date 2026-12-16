"""Measure what the provider does that the 31-day ceiling depends on (§32.108).

```
uv run --frozen python -m tools.reservation_probe run --out eval/reservations/probe/<run> \\
    --budget-usd 1.50 --cases contract
```

**Spends money. Only ever dispatched by CI's `reservation_probe` input, with an approved cap.**
The protocol and its decision rules are `eval/reservations/PROTOCOL.md`, written before any run.
Every request is held at its worst case against `--budget-usd` before it leaves, and a request the
cap cannot hold is not sent. Every response is kept, unedited, beside what was asked
(`journal.jsonl`), with no header and no credential.

The four facts, none of which recorded usage can settle because they concern the served route:

- `max_tokens`: does it bound the whole output, reasoning included, on every level?
- input: how far above the local estimate does the provider's count land, at each size?
- cache: does the usage block report cached input where the ledger reads it?
- disconnect: is a stream the client closed billed for what was delivered, or for all of it?

`council` measures what a Council session's calls write, which nothing has recorded. `gateway`
compares what OpenRouter reports charging with what the catalog would charge. `tokenizer`,
`titles` and `search` are `tools.deepseek_probe`'s.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import math
import statistics
import sys
import time
import uuid
import wave
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import httpx
import httpx2

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.accounts.ledger import Purpose
from eulen.accounts.models import Language
from eulen.accounts.pricing.bounds import (
    EMBEDDING_SEGMENT_TOKENS,
    INPUT_TOLERANCE,
    OUTPUT_TOLERANCE,
    input_bound,
)
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice, default_catalog
from eulen.agent.council import (
    PANELIST_ROLES,
    SYNTHESIS_INSTRUCTION,
    review_message,
    take_message,
)
from eulen.chat.runtime import pooled_vector
from eulen.inference.prompt import region_a
from eulen.inference.tokens import count_messages, count_prompt, count_text
from eulen.inference.wire import Message, serialise
from tools import deepseek_probe
from tools import spend as development_spend

ACTIVITY: Final = Activity.LOAD_TEST
"""The §18.9 Group D member this spend is filed under: like the load test, it measures how the
route behaves. Adding a member of its own would be the founder's decision (§32.72)."""

DEEPSEEK: Final = "https://api.deepseek.com"
OPENROUTER: Final = "https://openrouter.ai/api/v1"
CHAT_MODEL: Final = "deepseek-flash"
EMBEDDING_MODEL: Final = "qwen/qwen3-embedding-4b"
RERANK_MODEL: Final = "cohere/rerank-5-fast"
PAGE_EMBEDDING_MODEL: Final = "cohere/embed-5-fast"
ALLOWED_HOSTS: Final = frozenset({"api.deepseek.com", "openrouter.ai"})

LEVELS: Final = ("none", "low", "high", "max")
OUTPUT_CAPS: Final = (64, 512, 2048)
SIZES: Final = (1_000, 8_000, 64_000, 262_144)
FULL_OUTPUT: Final = 30_000
"""The output each disconnect request may write: long enough that being billed for all of it
is unmistakable against being billed for the little that was delivered."""

CONTROL_REQUESTS: Final = 5
DISCONNECTED_REQUESTS: Final = 15
ABANDONED_REQUESTS: Final = 5
CHUNKS_BEFORE_DISCONNECT: Final = 64
ABANDON_AFTER_SECONDS: Final = 5.0
SETTLING_SECONDS: Final = 720.0
"""How long to wait before reading a balance after any arm. Run 42537274896 measured the lag: five
completed requests had not been billed 92 seconds after they ended, and had been within 9.5
minutes. A 30,000-token answer takes about 90 seconds to generate if the provider keeps going after
the client leaves, so anything shorter than this could read a charge that has not landed yet."""

MINIMUM_RESOLVABLE_USD: Final = Decimal("0.10")
"""The smallest full bill the balance can tell apart from none: it reads to the cent, so a share
of anything smaller is mostly rounding."""

BALANCE_POLL_SECONDS: Final = 30.0
BALANCE_STABLE_POLLS: Final = 3
BALANCE_MAX_POLLS: Final = 20

LONG_ANSWER: Final = (
    "Write the integers from 1 to 40000 in order, one per line, with no other text. "
    "Do not stop early and do not summarise."
)
LONG_REASONING: Final = (
    "A 0.500 g sample of an unknown diprotic acid is titrated with 0.1000 M NaOH. Derive, in "
    "exhaustive step-by-step detail, the full titration curve at every 0.5 mL from 0 to 100 mL, "
    "checking each value twice. Show every calculation."
)


class BudgetExceededError(RuntimeError):
    """The next request could cost more than the approved cap has left. It was not sent."""


def peak_price() -> ModelPrice:
    """The catalogued peak rate. Off-peak the invoice is half of this; the hold never assumes so."""
    return default_catalog().model_price(
        ModelKey(provider="deepseek", model=CHAT_MODEL, service_tier="standard"),
        datetime.now(UTC),
    )


def worst_case_usd(price: ModelPrice, *, estimated_input: int, max_tokens: int) -> Decimal:
    """What a request can cost at most: its prompt at the tolerance, uncached, and its full cap."""
    return price.cost_usd(
        input_tokens=input_bound(estimated_input),
        output_tokens=int(Decimal(max_tokens) * OUTPUT_TOLERANCE) + 1,
    )


class Spend:
    """Hold every request's worst case before it leaves. The cap cannot be crossed."""

    def __init__(self, cap: Decimal) -> None:
        if not cap.is_finite() or cap <= 0:
            raise ValueError("An approved, finite cap is required.")
        self.cap = cap
        self.held = Decimal(0)

    def hold(self, usd: Decimal) -> None:
        if self.held + usd > self.cap:
            raise BudgetExceededError(f"{self.held + usd} would exceed the approved {self.cap}.")
        self.held += usd

    def settle(self, held: Decimal, actual: Decimal) -> None:
        """Replace a request's worst case with what the provider says it cost."""
        self.held += actual - held


class Journal:
    """Everything sent and received, in order, without a header or a credential."""

    def __init__(self, directory: Path) -> None:
        self.path = directory / "journal.jsonl"
        if self.path.exists():
            raise ValueError("A probe's journal is written once: use a fresh directory.")
        directory.mkdir(parents=True, exist_ok=True)

    def write(self, event: str, **fields: Any) -> None:
        record = {"at": datetime.now(UTC).isoformat(), "event": event, **fields}
        with self.path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _digested(body: Mapping[str, Any]) -> dict[str, Any]:
    """A request as journalled: a very large prompt is kept as its length and digest."""
    text = json.dumps(body, ensure_ascii=False, sort_keys=True)
    if len(text) <= 65_536:
        return dict(body)
    return {
        **{key: value for key, value in body.items() if key != "messages"},
        "messages_characters": len(text),
        "messages_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


@dataclass(frozen=True, slots=True)
class Observed:
    """One provider answer, as far as the client saw it."""

    usage: Mapping[str, Any] | None
    finish_reason: str | None
    delivered_characters: int
    status: int
    answer: str = ""
    title: str | None = None
    """The conversation title a stream carried (`title: {"enabled": true}`), if one came."""
    held_open_seconds: float | None = None
    """How long a stream stayed open after its answer's last token."""


def wire_body(
    messages: Sequence[Message], *, level: str, max_tokens: int, stream: bool = False
) -> dict[str, Any]:
    """The body production sends (`InferenceClient.payload`), minus its transport headers."""
    body: dict[str, Any] = {
        "model": CHAT_MODEL,
        "messages": serialise(tuple(messages), attachment_byte_budget=262_144),
        "reasoning_effort": level,
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if stream:
        body["stream_options"] = {"include_usage": True}
    return body


def provider_cost(price: ModelPrice, usage: Mapping[str, Any]) -> Decimal:
    """What a usage block costs at the catalogued peak rate, the cached share read as Eulen does."""
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    return price.cost_usd(
        input_tokens=max(int(usage["prompt_tokens"]) - cached, 0),
        cached_input_tokens=cached,
        output_tokens=int(usage["completion_tokens"]),
    )


class Probe:
    """The registered provider calls, each held and journalled."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        deepseek_key: str,
        gateway_key: str | None,
        spend: Spend,
        journal: Journal,
        sleep: Callable[[float], Any] = asyncio.sleep,
        register: development_spend.DevelopmentSpend | None = None,
    ) -> None:
        self.register = register
        self.client = client
        self.deepseek_key = deepseek_key
        self.gateway_key = gateway_key
        self.spend = spend
        self.journal = journal
        self.price = peak_price()
        self.sleep = sleep

    def _url(self, base: str, path: str) -> httpx.URL:
        url = httpx.URL(f"{base}{path}")
        if url.scheme != "https" or url.host not in ALLOWED_HOSTS:
            raise ValueError("A probe may call only its registered provider routes.")
        return url

    def _headers(self, key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {key}"}

    def _hold(self, body: Mapping[str, Any]) -> Decimal:
        worst = worst_case_usd(
            self.price,
            estimated_input=count_prompt(
                body["messages"], body.get("tools", ()), effort=body.get("reasoning_effort")
            ),
            max_tokens=int(body["max_tokens"]),
        )
        self.spend.hold(worst)
        return worst

    async def complete(self, case: str, body: dict[str, Any]) -> Observed:
        worst = self._hold(body)
        self.journal.write("request", case=case, body=_digested(body), held_usd=str(worst))
        response = await self.client.post(
            self._url(DEEPSEEK, "/chat/completions"),
            headers=self._headers(self.deepseek_key),
            json=body,
        )
        return await self._closed(case, worst, response)

    async def _file(self, case: str, usage: Mapping[str, Any]) -> None:
        """Put this call's spend in §18.9's register, under its own purpose where it has one."""
        if self.register is None:
            return
        purposes = {purpose.value: purpose for purpose in COUNCIL_PURPOSES}
        await self.register.record(
            development_spend.usage_from(usage),
            purpose=purposes.get(case, Purpose.CHAT),
            at=datetime.now(UTC),
            model=CHAT_MODEL,
        )

    async def _closed(self, case: str, worst: Decimal, response: httpx.Response) -> Observed:
        payload = response.json()
        self.journal.write("response", case=case, status=response.status_code, body=payload)
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if usage is None:
            return Observed(None, None, 0, response.status_code)
        self.spend.settle(worst, provider_cost(self.price, usage))
        await self._file(case, usage)
        choice = (payload.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        return Observed(
            usage,
            choice.get("finish_reason"),
            len(message.get("content") or "") + len(message.get("reasoning_content") or ""),
            response.status_code,
            answer=str(message.get("content") or ""),
        )

    async def stream(
        self, case: str, body: dict[str, Any], *, stop_after_chunks: int | None = None
    ) -> Observed:
        """A streamed request, closed by the client after `stop_after_chunks` if given."""
        worst = self._hold(body)
        self.journal.write(
            "request",
            case=case,
            body=_digested(body),
            held_usd=str(worst),
            stop_after_chunks=stop_after_chunks,
        )
        usage: Mapping[str, Any] | None = None
        finish: str | None = None
        delivered = 0
        chunks = 0
        answer: list[str] = []
        title: str | None = None
        last_content: float | None = None
        async with self.client.stream(
            "POST",
            self._url(DEEPSEEK, "/chat/completions"),
            headers=self._headers(self.deepseek_key),
            json=body,
        ) as response:
            async for line in response.aiter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                chunk = json.loads(line.removeprefix("data: "))
                chunks += 1
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        answer.append(str(delta["content"]))
                        last_content = time.monotonic()
                    if delta.get("title"):
                        title = str(delta["title"])
                    delivered += len(delta.get("content") or "")
                    delivered += len(delta.get("reasoning_content") or "")
                    finish = choice.get("finish_reason") or finish
                if stop_after_chunks is not None and chunks >= stop_after_chunks:
                    break
        ended = time.monotonic()
        self.journal.write(
            "stream_end",
            case=case,
            chunks=chunks,
            delivered_characters=delivered,
            usage=usage,
            finish_reason=finish,
            status=response.status_code,
            title=title,
        )
        if usage is not None:
            self.spend.settle(worst, provider_cost(self.price, usage))
            await self._file(case, usage)
        return Observed(
            usage,
            finish,
            delivered,
            response.status_code,
            answer="".join(answer),
            title=title,
            held_open_seconds=None if last_content is None else round(ended - last_content, 3),
        )

    async def abandon(self, case: str, body: dict[str, Any], *, after: float) -> None:
        """A non-streamed request the client walks away from after `after` seconds."""
        worst = self._hold(body)
        self.journal.write("request", case=case, body=_digested(body), held_usd=str(worst))
        try:
            async with asyncio.timeout(after):
                await self.client.post(
                    self._url(DEEPSEEK, "/chat/completions"),
                    headers=self._headers(self.deepseek_key),
                    json=body,
                    timeout=after * 2,
                )
        except TimeoutError:
            self.journal.write("abandoned", case=case)

    async def balance(self) -> Decimal:
        response = await self.client.get(
            self._url(DEEPSEEK, "/user/balance"), headers=self._headers(self.deepseek_key)
        )
        payload = response.json()
        self.journal.write("balance", body=payload)
        return usd_balance(payload)

    async def stable_balance(self) -> Decimal:
        """The balance once it has stopped moving: billing lands some time after a call ends."""
        previous = await self.balance()
        unchanged = 0
        for _ in range(BALANCE_MAX_POLLS):
            await self.sleep(BALANCE_POLL_SECONDS)
            current = await self.balance()
            unchanged = unchanged + 1 if current == previous else 0
            previous = current
            if unchanged >= BALANCE_STABLE_POLLS:
                break
        return previous

    async def embed_text(self, case: str, text: str) -> dict[str, Any]:
        """Embed `text` and say what the provider read of it, against what was estimated."""
        payload = await self.embed(case, text)
        usage = payload.get("usage") or {}
        return {
            "estimated_tokens": count_text(text),
            "provider_tokens": usage.get("prompt_tokens"),
            "answered": bool(payload.get("data")),
            "error": payload.get("error"),
        }

    async def embed_vector(self, case: str, text: str) -> list[float]:
        payload = await self.embed(case, text)
        return list(payload["data"][0]["embedding"])

    async def rerank_call(self, case: str, query: str, documents: Sequence[str]) -> int:
        """One production-sized rerank; what it billed, in tokens."""
        if self.gateway_key is None:
            raise ValueError("The rerank case needs a gateway key.")
        price = default_catalog().model_price(
            ModelKey(provider="openrouter", model=RERANK_MODEL, service_tier="standard"),
            datetime.now(UTC),
        )
        estimate = count_text(query) + sum(count_text(document) for document in documents)
        worst = price.cost_usd(input_tokens=input_bound(estimate))
        self.spend.hold(worst)
        response = await self.client.post(
            self._url(OPENROUTER, "/rerank"),
            headers=self._headers(self.gateway_key),
            json={
                "model": RERANK_MODEL,
                "query": query,
                "documents": list(documents),
                "top_n": len(documents),
            },
        )
        payload = response.json()
        self.journal.write(
            "response",
            case=case,
            status=response.status_code,
            body={key: value for key, value in payload.items() if key != "results"},
        )
        tokens = int((payload.get("usage") or {}).get("total_tokens") or 0)
        self.spend.settle(worst, price.cost_usd(input_tokens=tokens))
        return tokens

    async def embed(self, case: str, text: str) -> dict[str, Any]:
        if self.gateway_key is None:
            raise ValueError("The gateway case needs a gateway key.")
        price = default_catalog().model_price(
            ModelKey(provider="openrouter", model=EMBEDDING_MODEL, service_tier="standard"),
            datetime.now(UTC),
        )
        worst = price.cost_usd(input_tokens=input_bound(count_text(text)))
        self.spend.hold(worst)
        response = await self.client.post(
            self._url(OPENROUTER, "/embeddings"),
            headers=self._headers(self.gateway_key),
            json={
                "model": EMBEDDING_MODEL,
                "input": [text],
                "dimensions": 1024,
                "usage": {"include": True},
            },
        )
        payload = response.json()
        self.journal.write(
            "response",
            case=case,
            status=response.status_code,
            body={key: value for key, value in payload.items() if key != "data"},
        )
        tokens = (payload.get("usage") or {}).get("prompt_tokens")
        if tokens is not None:
            self.spend.settle(worst, price.cost_usd(input_tokens=int(tokens)))
        return dict(payload)


def usd_balance(payload: Mapping[str, Any]) -> Decimal:
    """The account's USD balance from `GET /user/balance`."""
    usd = next(info for info in payload["balance_infos"] if info["currency"] == "USD")
    return Decimal(str(usd["total_balance"]))


async def record_balance(key: str, record: Path, label: str) -> None:
    """Append the balance to `record`, for reconciling a run against what it was charged."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        response = await client.get(
            f"{DEEPSEEK}/user/balance", headers={"Authorization": f"Bearer {key}"}
        )
    record.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "label": label,
        "at": datetime.now(UTC).isoformat(),
        "usd": str(usd_balance(response.json())),
    }
    with record.open("a", encoding="utf-8") as output:
        output.write(json.dumps(entry) + "\n")


def _user(text: str) -> Message:
    return Message.user(text)


def _corpus_text(language: str | None, tokens: int, corpus: Path) -> str:
    """Real academic text in `language` (both when `None`), repeated to reach about `tokens`."""
    documents = [json.loads(line) for line in corpus.read_text(encoding="utf-8").splitlines()]
    passages = [
        str(chunk["text"]) if isinstance(chunk, dict) else str(chunk)
        for document in documents
        if language is None or document["language"] == language
        for chunk in document["chunks"]
    ]
    text = "\n\n".join(passages)
    while count_messages([{"role": "user", "content": text}]) < tokens:
        text = f"{text}\n\n{text}"
    characters = len(text)
    low, high = 0, characters
    while high - low > 64:
        middle = (low + high) // 2
        if count_messages([{"role": "user", "content": text[:middle]}]) < tokens:
            low = middle
        else:
            high = middle
    return text[:high]


async def contract(probe: Probe, corpus: Path) -> dict[str, Any]:
    """`max_tokens`, the input estimator and the cache fields: what a call's bound rests on."""
    bounded: list[dict[str, Any]] = []
    for level in LEVELS:
        for cap in OUTPUT_CAPS:
            prompt = _user(LONG_REASONING if level != "none" else LONG_ANSWER)
            seen = await probe.complete(
                "max_tokens", wire_body([prompt], level=level, max_tokens=cap)
            )
            if seen.usage is not None:
                bounded.append(
                    {
                        "level": level,
                        "cap": cap,
                        "stream": False,
                        "output": int(seen.usage["completion_tokens"]),
                        "finish_reason": seen.finish_reason,
                    }
                )
        seen = await probe.stream(
            "max_tokens_stream",
            wire_body([_user(LONG_REASONING)], level=level, max_tokens=512, stream=True),
        )
        if seen.usage is not None:
            bounded.append(
                {
                    "level": level,
                    "cap": 512,
                    "stream": True,
                    "output": int(seen.usage["completion_tokens"]),
                    "finish_reason": seen.finish_reason,
                }
            )

    estimates: list[dict[str, Any]] = []
    for language in ("en", "ar", None):
        for size in SIZES:
            nonce = uuid.uuid4().hex
            content = f"{nonce}\n\n{_corpus_text(language, size, corpus)}"
            body = wire_body([_user(content)], level="none", max_tokens=1)
            seen = await probe.complete("input_estimator", body)
            if seen.usage is not None:
                estimate = count_prompt(
                    body["messages"], body.get("tools", ()), effort=body.get("reasoning_effort")
                )
                estimates.append(
                    {
                        "language": language or "mixed",
                        "target": size,
                        "estimate": estimate,
                        "provider": int(seen.usage["prompt_tokens"]),
                        "ratio": round(int(seen.usage["prompt_tokens"]) / estimate, 5),
                    }
                )

    prefix = f"{uuid.uuid4().hex}\n\n{_corpus_text('en', 8_000, corpus)}"
    cache: list[Mapping[str, Any]] = []
    for attempt in range(3):
        seen = await probe.complete("cache", wire_body([_user(prefix)], level="none", max_tokens=1))
        if seen.usage is not None:
            cache.append(seen.usage)
        if attempt < 2:
            await probe.sleep(10.0)

    return {
        "max_tokens": bounded,
        "largest_output_over_cap": max(
            (row["output"] / row["cap"] for row in bounded), default=None
        ),
        "tolerance": str(OUTPUT_TOLERANCE),
        "input_estimator": estimates,
        "largest_input_ratio": max((row["ratio"] for row in estimates), default=None),
        "input_tolerance": str(INPUT_TOLERANCE),
        "cache_usage": cache,
    }


def disconnect_verdict(
    *,
    control_expected_usd: Decimal,
    control_charged_usd: Decimal,
    disconnected_full_usd: Decimal,
    disconnected_charged_usd: Decimal,
) -> dict[str, Any]:
    """Read the balance deltas under the rules registered in `PROTOCOL.md`.

    The control arm calibrates the instrument: its usage is known, so charged / expected is the
    rate actually applied (peak or off-peak) and shows the balance can be read at all. An
    instrument off by more than 25% from the rate it should find settles nothing.
    """
    if control_expected_usd <= 0:
        return {"verdict": "inconclusive", "reason": "the control produced no usage"}
    rate = control_charged_usd / control_expected_usd
    usable = abs(rate - Decimal(1)) <= Decimal("0.25") or abs(rate - Decimal("0.5")) <= Decimal(
        "0.125"
    )
    if not usable:
        return {
            "verdict": "inconclusive",
            "reason": "the balance did not track known usage",
            "control_rate": str(rate),
        }
    expected_if_full = disconnected_full_usd * rate
    if expected_if_full < MINIMUM_RESOLVABLE_USD:
        return {
            "verdict": "inconclusive",
            "reason": "the generations were too short for the balance to resolve them",
            "control_rate": str(rate),
        }
    share = disconnected_charged_usd / expected_if_full
    if share <= Decimal("0.20"):
        verdict = "billing_stops_at_disconnect"
    elif share >= Decimal("0.80"):
        verdict = "billed_in_full"
    else:
        verdict = "inconclusive"
    return {"verdict": verdict, "control_rate": str(rate), "share_of_full": str(round(share, 4))}


async def disconnect(probe: Probe) -> dict[str, Any]:
    """Is a stream the client closes billed for what arrived, or for the whole generation?"""
    body = wire_body([_user(LONG_ANSWER)], level="none", max_tokens=FULL_OUTPUT, stream=True)
    start = await probe.stable_balance()
    control = await asyncio.gather(
        *(probe.stream("disconnect_control", dict(body)) for _ in range(CONTROL_REQUESTS))
    )
    await probe.sleep(SETTLING_SECONDS)
    after_control = await probe.stable_balance()
    completed = [seen for seen in control if seen.usage is not None]
    expected = sum((provider_cost(probe.price, seen.usage or {}) for seen in completed), Decimal(0))
    mean_full = expected / len(completed) if completed else Decimal(0)
    cut = await asyncio.gather(
        *(
            probe.stream("disconnect_cut", dict(body), stop_after_chunks=CHUNKS_BEFORE_DISCONNECT)
            for _ in range(DISCONNECTED_REQUESTS)
        )
    )
    await probe.sleep(SETTLING_SECONDS)
    after_cut = await probe.stable_balance()
    plain = wire_body([_user(LONG_ANSWER)], level="none", max_tokens=FULL_OUTPUT)
    await asyncio.gather(
        *(
            probe.abandon("abandoned_nonstream", dict(plain), after=ABANDON_AFTER_SECONDS)
            for _ in range(ABANDONED_REQUESTS)
        )
    )
    await probe.sleep(SETTLING_SECONDS)
    after_abandon = await probe.stable_balance()
    return {
        "balances": [str(item) for item in (start, after_control, after_cut, after_abandon)],
        "control_expected_usd": str(expected),
        "delivered_characters_per_cut_stream": [seen.delivered_characters for seen in cut],
        "stream": disconnect_verdict(
            control_expected_usd=expected,
            control_charged_usd=start - after_control,
            disconnected_full_usd=mean_full * DISCONNECTED_REQUESTS,
            disconnected_charged_usd=after_control - after_cut,
        ),
        "nonstream": disconnect_verdict(
            control_expected_usd=expected,
            control_charged_usd=start - after_control,
            disconnected_full_usd=mean_full * ABANDONED_REQUESTS,
            disconnected_charged_usd=after_cut - after_abandon,
        ),
    }


COUNCIL_LEVEL: Final = "high"
COUNCIL_CAP: Final = 96_000


async def council(
    probe: Probe,
    scenarios: Sequence[tuple[str, Language]],
    *,
    level: str = COUNCIL_LEVEL,
    cap: int = COUNCIL_CAP,
) -> dict[str, Any]:
    """What each stage of a Council session writes and reads, at one reasoning level.

    The session's real structure and real prompts (`eulen.agent.council`), each stage reading
    what the one before it wrote, so what a review or a synthesis reads is measured too.
    """
    written: dict[str, list[int]] = {purpose.value: [] for purpose in COUNCIL_PURPOSES}
    read: dict[str, list[int]] = {purpose.value: [] for purpose in COUNCIL_PURPOSES}

    async def stage(purpose: Purpose, prompts: Sequence[tuple[Message, ...]]) -> list[str]:
        seen = await asyncio.gather(
            *(
                probe.complete(
                    purpose.value,
                    wire_body(prompt, level=level, max_tokens=cap),
                )
                for prompt in prompts
            )
        )
        _note(written, read, purpose.value, seen)
        return [observed.answer for observed in seen]

    for question, language in scenarios:
        probe.journal.write("council_session", level=level, language=language.value)
        prefix = (region_a(language), Message.user(question))
        takes = await stage(
            Purpose.COUNCIL_TAKE,
            [(*prefix, Message.user(take_message(index))) for index in range(len(PANELIST_ROLES))],
        )
        reviews = await stage(
            Purpose.COUNCIL_REVIEW,
            [
                (
                    *prefix,
                    Message.user(
                        review_message(
                            "\n\n".join(
                                take for other, take in enumerate(takes) if other != position
                            )
                        )
                    ),
                )
                for position in range(len(takes))
            ],
        )
        await stage(
            Purpose.COUNCIL_SYNTHESIS,
            [
                (
                    *prefix,
                    Message.user(
                        SYNTHESIS_INSTRUCTION.format(deliberation="\n\n".join([*takes, *reviews]))
                    ),
                )
            ],
        )
    return {"output_tokens": written, "input_tokens": read}


"""The served model's default level, which a Council session runs at unless its student chose."""

"""The output cap production sends at that level."""

COUNCIL_PURPOSES: Final = (
    Purpose.COUNCIL_TAKE,
    Purpose.COUNCIL_REVIEW,
    Purpose.COUNCIL_SYNTHESIS,
)


def _note(
    written: dict[str, list[int]],
    read: dict[str, list[int]],
    purpose: str,
    seen: Sequence[Observed],
) -> None:
    for observed in seen:
        if observed.usage is not None:
            written[purpose].append(int(observed.usage["completion_tokens"]))
            read[purpose].append(int(observed.usage["prompt_tokens"]))


async def gateway(probe: Probe) -> dict[str, Any]:
    """OpenRouter's reported charge beside the catalog's, for the 5.5% fee and the base rate."""
    price = default_catalog().model_price(
        ModelKey(provider="openrouter", model=EMBEDDING_MODEL, service_tier="standard"),
        datetime.now(UTC),
    )
    rows: list[dict[str, Any]] = []
    texts = ("الكيمياء التحليلية " * 40, "analytical chemistry " * 40, "statistics " * 400)
    for text in texts:
        payload = await probe.embed("gateway_embedding", text)
        usage = payload.get("usage") or {}
        tokens = int(usage.get("prompt_tokens") or 0)
        rows.append(
            {
                "tokens": tokens,
                "reported_cost_usd": usage.get("cost"),
                "catalogued_usd": str(price.cost_usd(input_tokens=tokens)),
            }
        )
    return {"embeddings": rows}


EMBEDDING_CONTEXT: Final = 32_768
"""What the served text embedder reads of one input, from the gateway's own listing."""


def _topic_text(subject: str, characters: int) -> str:
    sentence = f"This passage is about {subject} and nothing else at all. "
    return (sentence * (characters // len(sentence) + 1))[:characters]


async def embedding(probe: Probe, corpus: Path) -> dict[str, Any]:
    """What the embedder does at the size of one piece, past its context, and with a pooled text.

    A piece the size `build_embedder` sends must be read in full, in both languages. A text past
    the context shows what cutting it into pieces is protecting against. The last check asks
    the question pooling exists for: whether a long text's pooled vector still points at a
    subject that is only one part of it.
    """
    report: dict[str, Any] = {"pieces": [], "past_the_context": []}
    for language in ("en", "ar"):
        text = _corpus_text(language, EMBEDDING_SEGMENT_TOKENS, corpus)
        report["pieces"].append(await probe.embed_text(f"piece:{language}", text))
    long_text = _corpus_text("en", EMBEDDING_CONTEXT * 2, corpus)
    report["past_the_context"].append(await probe.embed_text("past", long_text))
    subjects = ("photosynthesis in plants", "the Roman senate", "prime number theory")
    pieces = [_topic_text(subject, 60_000) for subject in subjects]
    vectors = [(await probe.embed_vector("topic", piece)) for piece in pieces]
    pooled = pooled_vector(vectors, [1, 1, 1])
    answers = {}
    for subject, expected in zip(subjects, vectors, strict=True):
        query = await probe.embed_vector("query", f"Tell me about {subject}.")
        unrelated = await probe.embed_vector("query", "A recipe for lentil soup.")
        answers[subject] = {
            "pooled_to_query": _cosine(pooled, query),
            "pooled_to_unrelated": _cosine(pooled, unrelated),
            "piece_to_query": _cosine(expected, query),
        }
    report["pooled"] = answers
    return report


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True)) / math.sqrt(
        sum(a * a for a in left) * sum(b * b for b in right)
    )


RERANK_CALLS: Final = 30
RERANK_DOCUMENTS: Final = 40
RERANK_DOCUMENT_CHARACTERS: Final = 1_800


async def rerank(probe: Probe, corpus: Path) -> dict[str, Any]:
    """The reranker's contract and timing on production-sized requests, in both languages."""
    latencies: dict[str, list[float]] = {"en": [], "ar": []}
    ratios: list[float] = []
    for language in ("en", "ar"):
        text = _corpus_text(language, 80_000, corpus)
        documents = [
            text[start : start + RERANK_DOCUMENT_CHARACTERS]
            for start in range(
                0, RERANK_DOCUMENTS * RERANK_DOCUMENT_CHARACTERS, RERANK_DOCUMENT_CHARACTERS
            )
        ]
        query = documents[7][:160]
        estimate = count_text(query) + sum(count_text(document) for document in documents)
        for _ in range(RERANK_CALLS):
            started = time.monotonic()
            usage = await probe.rerank_call(f"rerank:{language}", query, documents)
            latencies[language].append(round(time.monotonic() - started, 3))
            ratios.append(usage / estimate)
    return {
        "latency_seconds": {
            language: {
                "median": statistics.median(values),
                "p90": statistics.quantiles(values, n=10)[-1],
                "largest": max(values),
            }
            for language, values in latencies.items()
        },
        "billed_over_estimate_largest": max(ratios),
    }


DATA_POLICIES: Final[dict[str, dict[str, Any]]] = {
    "no_retention_or_training": {"data_collection": "deny"},
    "zero_data_retention": {"zdr": True},
    "invalid_control": {"data_collection": "not-a-policy"},
}
"""What each gateway route is asked to honour. The invalid one says whether the route reads the
field at all: a route that ignored it would answer all three alike."""

POLICY_ROUTES: Final[dict[str, tuple[str, dict[str, Any]]]] = {
    "text_embedding": (
        "/embeddings",
        {"model": EMBEDDING_MODEL, "input": ["a short sentence"], "dimensions": 1024},
    ),
    "page_embedding": (
        "/embeddings",
        {
            "model": PAGE_EMBEDDING_MODEL,
            "input": [{"content": [{"type": "text", "text": "a short sentence"}]}],
            "input_type": "search_query",
            "encoding_format": "float",
            "dimensions": 2048,
        },
    ),
    "rerank": (
        "/rerank",
        {"model": RERANK_MODEL, "query": "a question", "documents": ["one", "two"], "top_n": 2},
    ),
}

TRANSCRIPTION_MODEL: Final = "openai/whisper-large-v3-turbo"

POLICY_CALL_BOUND_USD: Final = Decimal("0.0002")
"""Far above what one of these few-token calls can cost, and what each is held at."""


async def data_policy(probe: Probe) -> dict[str, Any]:
    """Whether each gateway route answers when a provider may not keep or train on what it reads.

    Student questions, passages and book pages go through these routes. Vectors are not kept.
    """
    if probe.gateway_key is None:
        raise ValueError("The data_policy case needs a gateway key.")
    found: dict[str, dict[str, Any]] = {}
    for route_name, (path, body) in POLICY_ROUTES.items():
        found[route_name] = {}
        for policy_name, policy in DATA_POLICIES.items():
            probe.spend.hold(POLICY_CALL_BOUND_USD)
            response = await probe.client.post(
                probe._url(OPENROUTER, path),
                headers=probe._headers(probe.gateway_key),
                json={**body, "provider": policy},
            )
            payload = response.json()
            error = payload.get("error") if isinstance(payload, dict) else None
            probe.journal.write(
                "response",
                case=f"data_policy:{route_name}:{policy_name}",
                status=response.status_code,
                error=error,
            )
            probe.spend.settle(POLICY_CALL_BOUND_USD, POLICY_CALL_BOUND_USD)
            found[route_name][policy_name] = {"status": response.status_code, "error": error}
    found["transcription"] = await _transcription_data_policy(probe, probe.gateway_key, _bracketed)
    found["transcription_json_field"] = await _transcription_data_policy(
        probe, probe.gateway_key, _json_field
    )
    return found


def _bracketed(policy: Mapping[str, Any]) -> dict[str, str]:
    """How the SDK encodes a nested `extra_body` in a form."""
    return {
        f"provider[{name}]": str(value).lower() if isinstance(value, bool) else str(value)
        for name, value in policy.items()
    }


def _json_field(policy: Mapping[str, Any]) -> dict[str, str]:
    """The same policy as one form field holding JSON."""
    return {"provider": json.dumps(dict(policy))}


def _silence(seconds: int = 2, rate: int = 16_000) -> bytes:
    """A real, valid recording of nothing, so no one's voice is sent to find this out."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(b"\0\0" * (seconds * rate))
    return buffer.getvalue()


async def _transcription_data_policy(
    probe: Probe, key: str, encode: Callable[[Mapping[str, Any]], dict[str, str]]
) -> dict[str, Any]:
    """The audio route takes a form, so the policy has to be encoded as form fields."""
    found: dict[str, Any] = {}
    for policy_name, policy in DATA_POLICIES.items():
        probe.spend.hold(POLICY_CALL_BOUND_USD)
        response = await probe.client.post(
            probe._url(OPENROUTER, "/audio/transcriptions"),
            headers=probe._headers(key),
            data={
                "model": TRANSCRIPTION_MODEL,
                "response_format": "verbose_json",
                **encode(policy),
            },
            files={"file": ("silence.wav", _silence(), "audio/wav")},
        )
        payload = response.json()
        error = payload.get("error") if isinstance(payload, dict) else None
        probe.journal.write(
            "response",
            case=f"data_policy:transcription:{encode.__name__}:{policy_name}",
            status=response.status_code,
            error=error,
        )
        probe.spend.settle(POLICY_CALL_BOUND_USD, POLICY_CALL_BOUND_USD)
        found[policy_name] = {"status": response.status_code, "error": error}
    return found


CASES: Final = (
    "contract",
    "disconnect",
    "council",
    "gateway",
    "embedding",
    "rerank",
    "data_policy",
    "tokenizer",
    "titles",
    "search",
)


async def run(
    client: httpx.AsyncClient,
    *,
    out: Path,
    budget: Decimal,
    cases: Sequence[str],
    deepseek_key: str,
    gateway_key: str | None,
    corpus: Path,
    scenarios: Sequence[tuple[str, Language]],
    sleep: Callable[[float], Any] = asyncio.sleep,
    register: development_spend.DevelopmentSpend | None = None,
    council_levels: Sequence[str] = (COUNCIL_LEVEL,),
    council_scenarios: Mapping[str, Sequence[tuple[str, Language]]] | None = None,
) -> dict[str, Any]:
    council_scenarios = council_scenarios or {}
    spend = Spend(budget)
    journal = Journal(out)
    probe = Probe(
        client,
        deepseek_key=deepseek_key,
        gateway_key=gateway_key,
        spend=spend,
        journal=journal,
        sleep=sleep,
        register=register,
    )
    report: dict[str, Any] = {"budget_usd": str(budget), "cases": list(cases)}
    # A run that stops still leaves its report: what was measured was paid for.
    try:
        for case in cases:
            if case == "contract":
                report["contract"] = await contract(probe, corpus)
            elif case == "disconnect":
                report["disconnect"] = await disconnect(probe)
            elif case == "council":
                settings = load_settings(Environment.TEST)
                report["council"] = {
                    level: await council(
                        probe,
                        council_scenarios.get(level, scenarios),
                        level=level,
                        cap=settings.inference_max_output_tokens[level],
                    )
                    for level in council_levels
                }
            elif case == "embedding":
                report["embedding"] = await embedding(probe, corpus)
            elif case == "rerank":
                report["rerank"] = await rerank(probe, corpus)
            elif case == "gateway":
                report["gateway"] = await gateway(probe)
            elif case == "data_policy":
                report["data_policy"] = await data_policy(probe)
            elif case == "tokenizer":
                report["tokenizer"] = await deepseek_probe.tokenizer(probe, corpus)
            elif case == "titles":
                report["titles"] = await deepseek_probe.title_comparison(probe, scenarios)
            elif case == "search":
                report["search"] = await deepseek_probe.search(probe, scenarios)
    finally:
        report["held_at_end_usd"] = str(spend.held)
        (out / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    return report


def _scenarios(path: Path, first: int = 0, last: int = 3) -> list[tuple[str, Language]]:
    document = json.loads(path.read_text(encoding="utf-8"))
    chosen = document["scenarios"][first:last]
    return [
        (scenario["turns"][0][language.value], language)
        for scenario in chosen
        for language in (Language.EN, Language.AR)
    ]


CORPUS_OF_SCENARIOS: Final = Path("eval/thinking/corpus.json")


def council_plan(spec: str, corpus: Path) -> dict[str, list[tuple[str, Language]]]:
    """`high:3:9,low:3:5` as the sessions each level runs; a bare level takes the first three."""
    plan: dict[str, list[tuple[str, Language]]] = {}
    for item in filter(None, (part.strip() for part in spec.split(","))):
        level, _, bounds = item.partition(":")
        first, _, last = bounds.partition(":")
        plan[level] = _scenarios(corpus, int(first or 0), int(last or 3))
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools.reservation_probe", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run")
    runner.add_argument("--out", type=Path, required=True)
    runner.add_argument("--budget-usd", type=Decimal, required=True)
    runner.add_argument("--cases", required=True, help=f"Comma-separated, from {', '.join(CASES)}")
    runner.add_argument(
        "--council-levels",
        default="high",
        help="Comma-separated levels, each optionally LEVEL:FIRST:LAST for its corpus scenarios.",
    )
    balance_reader = commands.add_parser(
        "balance", help="Append the account's USD balance to a file. Reads only; costs nothing."
    )
    balance_reader.add_argument("--record", type=Path, required=True)
    balance_reader.add_argument("--label", required=True)
    args = parser.parse_args(argv)
    settings = load_settings(Environment.LOCAL)
    deepseek_key = settings.inference_api_key
    if not deepseek_key:
        sys.stderr.write("INFERENCE_API_KEY is required.\n")
        return 2
    if args.command == "balance":
        asyncio.run(record_balance(deepseek_key, args.record, args.label))
        return 0
    cases = [case.strip() for case in args.cases.split(",")]
    if not set(cases) <= set(CASES):
        parser.error(f"Unknown case in {cases}")

    plan = council_plan(args.council_levels, CORPUS_OF_SCENARIOS)

    async def launch() -> None:
        async with (
            httpx.AsyncClient(timeout=httpx.Timeout(1800.0, connect=30.0)) as client,
            httpx2.AsyncClient() as register_http,
        ):
            await run(
                client,
                out=args.out,
                budget=args.budget_usd,
                cases=cases,
                deepseek_key=deepseek_key,
                gateway_key=settings.model_gateway_api_key,
                corpus=Path("eval/gold/v2/corpus.jsonl"),
                scenarios=_scenarios(CORPUS_OF_SCENARIOS),
                register=development_spend.recorder(settings, register_http, ACTIVITY),
                council_levels=tuple(plan),
                council_scenarios=plan,
            )

    asyncio.run(launch())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
