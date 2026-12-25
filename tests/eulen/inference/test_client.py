"""The client's half of §9.3, against recorded provider fixtures (§29.3, §29.2).

Every case here is a rule with a named failure mode. The ordering rule and the credential
rules are asserted by observing what the client did *not* do — no credential read, no
payload assembly, no socket — because "capability checks precede any credential,
attachment or network I/O" is a statement about order, and only order can falsify it.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import replace
from typing import Any

import httpx2
import openai
import pytest

from config import Environment, load_settings
from eulen.accounts.errors import ErrorCode
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import FailureCause
from eulen.inference.client import (
    PURPOSE_HEADER,
    TRUNCATION_REASON,
    CapabilityState,
    Completion,
    ContentDelta,
    CredentialError,
    CredentialReference,
    EmptyResponseError,
    Finished,
    InferenceClient,
    InferenceNotConfiguredError,
    InferenceRequest,
    InterruptedResponseError,
    ModelNotServedError,
    ProviderBusyError,
    ProviderConnectionLostError,
    ProviderError,
    ProviderRefusal,
    ProviderRejectedRequestError,
    ProviderServerError,
    ProviderTimeoutError,
    ReasoningDelta,
    TruncatedCompletionError,
    Usage,
    UsageReported,
    WireContractViolationError,
    answer_of,
    failure_facts,
    failure_of,
    provider_user_id,
    translate,
)
from eulen.inference.runtime import build_gateway_client
from eulen.inference.wire import Attachment, Message, ToolCall, WireContractError, WireRole
from tests.eulen.inference.conftest import (
    API_KEY,
    ATTACHMENT_BYTE_BUDGET,
    BASE_URL,
    CONTEXT_WINDOW,
    MODEL,
    OUTPUT_CAPS,
    Recorder,
    build_client,
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)


def chat(
    *messages: Message,
    purpose: Purpose = Purpose.CHAT,
    effort: str = "high",
) -> InferenceRequest:
    return InferenceRequest(
        messages=messages or (Message.user("question"),), purpose=purpose, effort=effort
    )


# ------------------------------------------------- the empty-response rule (§9.3) ---


async def test_a_completion_with_no_answer_text_is_refused_rather_than_returned() -> None:
    """A well-formed response that says nothing is not an answer.

    §9.3's `null`-content rule — a provider's `None` becomes `""` so a durable session log
    can never hold a `null` — is `wire.assistant_from_provider`'s and is held by
    `test_wire.py`. What is asserted here is what the client does with the result: the
    provider completed the call, the call was billed, and there is nothing to answer with,
    so the turn must fail rather than be stored as a completion. The measured consequence of
    storing it was a turn that reached a student as an answer that arrived blank.
    """
    client = build_client(lambda _: httpx2.Response(200, json=completion_payload(content=None)))

    with pytest.raises(EmptyResponseError) as raised:
        await client.complete(chat())

    assert raised.value.usage.output_tokens == usage_payload()["completion_tokens"]
    assert raised.value.finish_reason == "stop"


async def test_a_stream_that_answers_with_nothing_is_refused_before_its_events() -> None:
    """The same rule on the streamed path, and **before** `UsageReported` is emitted.

    The ordering is load-bearing rather than incidental: `UsageReported` is what the metered
    layer records a call from, so raising after it would file one call twice — once at the
    provider's real counts and once as the abandoned estimate the stream's error handler
    adds. Nothing is announced, so the caller's handler files this exactly once.
    """
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"role": "assistant"}),
                chunk_payload(delta={}, finish_reason="stop"),
                chunk_payload(usage=usage_payload()),
            ]
        )
    )

    with pytest.raises(EmptyResponseError) as raised:
        _ = [event async for event in client.stream(chat())]

    assert raised.value.usage.output_tokens == usage_payload()["completion_tokens"]


async def test_a_completion_of_whitespace_alone_is_refused() -> None:
    """`"\\n\\n"` is content to a check written `if message.content:`, and nothing to a reader:
    both entry points ask `answered`, the predicate `answer_of` asks."""
    client = build_client(lambda _: httpx2.Response(200, json=completion_payload(content="\n\n")))

    with pytest.raises(EmptyResponseError):
        await client.complete(chat())


async def test_a_stream_of_whitespace_alone_is_refused_before_its_usage() -> None:
    """Whitespace arrives as deltas, so some events are out before the answer can be judged
    empty — but `UsageReported` is not, which is the ordering the metered layer files by."""
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "\n"}),
                chunk_payload(delta={"content": " \n"}),
                chunk_payload(delta={}, finish_reason="stop"),
                chunk_payload(usage=usage_payload()),
            ]
        )
    )
    seen: list[object] = []

    with pytest.raises(EmptyResponseError):
        async for event in client.stream(chat()):
            seen.append(event)

    assert not any(isinstance(event, UsageReported) for event in seen)


@pytest.mark.parametrize("finish_reason", ["insufficient_system_resource", "aborted"])
async def test_a_completion_the_provider_interrupted_is_its_failure_not_an_answer(
    finish_reason: str,
) -> None:
    """The route documents both reasons as the provider stopping the generation itself. The
    text that came is not the whole answer, so it is refused as the provider's failure — with
    the usage it billed, filed exactly as an empty response's is — and reported as a server
    failure rather than as an empty reply."""
    client = build_client(
        lambda _: httpx2.Response(
            200, json=completion_payload(content="The first half of", finish_reason=finish_reason)
        )
    )

    with pytest.raises(InterruptedResponseError) as raised:
        await client.complete(chat())

    assert isinstance(raised.value, EmptyResponseError)
    assert raised.value.finish_reason == finish_reason
    assert raised.value.usage.output_tokens == usage_payload()["completion_tokens"]
    assert failure_of(raised.value) == (ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.SERVER)


async def test_a_stream_the_provider_interrupted_is_refused_before_its_usage() -> None:
    """Deltas are out before the finish reason arrives; `UsageReported` is not, so the metered
    layer files the call once, from the error."""
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "The first half of"}),
                chunk_payload(delta={}, finish_reason="aborted"),
                chunk_payload(usage=usage_payload()),
            ]
        )
    )
    seen: list[object] = []

    with pytest.raises(InterruptedResponseError):
        async for event in client.stream(chat()):
            seen.append(event)

    assert seen == [ContentDelta(text="The first half of")]


async def test_an_answer_the_content_filter_withheld_is_an_empty_response() -> None:
    """`content_filter` means the provider took the answer back, whatever had streamed: the
    call answered nothing, so it is the empty response it is — billed, and not an outage."""
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "Text the review then withdrew"}),
                chunk_payload(delta={}, finish_reason="content_filter"),
                chunk_payload(usage=usage_payload()),
            ]
        )
    )

    with pytest.raises(EmptyResponseError) as raised:
        _ = [event async for event in client.stream(chat())]

    assert not isinstance(raised.value, InterruptedResponseError)
    assert raised.value.finish_reason == "content_filter"
    assert failure_of(raised.value) == (ErrorCode.EMPTY_RESPONSE, FailureCause.EMPTY_RESPONSE)


# --------------------------------------------------------------- reasoning_content ---


async def test_reasoning_content_is_captured_from_a_completion() -> None:
    client = build_client(
        lambda _: httpx2.Response(200, json=completion_payload(reasoning_content="step by step"))
    )

    completion = await client.complete(chat())

    assert completion.message.reasoning_content == "step by step"


async def test_a_turn_with_no_reasoning_replays_without_the_key() -> None:
    """Absent and null are different messages, and only one of them is meant (§9.3)."""
    recorder = Recorder()
    client = build_client(
        lambda _: httpx2.Response(200, json=completion_payload()), recorder=recorder
    )
    first = await client.complete(chat())

    await client.complete(chat(Message.user("question"), first.message))

    replayed = recorder.body()["messages"][-1]
    assert replayed["role"] == "assistant"
    assert "reasoning_content" not in replayed


async def test_a_reasoning_carrying_turn_is_replayed_with_its_trace() -> None:
    recorder = Recorder()
    client = build_client(
        lambda _: httpx2.Response(200, json=completion_payload(reasoning_content="why")),
        recorder=recorder,
    )
    first = await client.complete(chat())

    await client.complete(chat(Message.user("question"), first.message))

    assert recorder.body()["messages"][-1]["reasoning_content"] == "why"


async def test_reasoning_deltas_are_emitted_and_assembled() -> None:
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"reasoning_content": "think"}),
                chunk_payload(delta={"reasoning_content": "ing"}),
                chunk_payload(delta={"content": "answer"}, finish_reason="stop"),
                chunk_payload(usage=usage_payload()),
            ]
        )
    )

    events = [event async for event in client.stream(chat())]

    assert [event.text for event in events if isinstance(event, ReasoningDelta)] == [
        "think",
        "ing",
    ]
    finished = events[-1]
    assert isinstance(finished, Finished)
    assert finished.message.reasoning_content == "thinking"
    assert finished.message.content == "answer"


# ------------------------------------------------------------ include_usage and order ---


async def test_include_usage_is_always_set_on_a_streamed_request() -> None:
    """§9.3: without it there are no settle-time token counts to reconcile against.

    Set by the client rather than by a caller, because a caller that could omit it is a
    caller that eventually will — and the turn it forgot on would settle against nothing.
    """
    recorder = Recorder()
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "a"}, finish_reason="stop"),
                chunk_payload(usage=usage_payload()),
            ]
        ),
        recorder=recorder,
    )

    async for _ in client.stream(chat()):
        pass

    body = recorder.body()
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}


async def test_the_last_usage_a_stream_reports_is_the_one_that_counts() -> None:
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "a"}, usage={"prompt_tokens": 800}),
                chunk_payload(delta={}, finish_reason="stop"),
                chunk_payload(usage=usage_payload()),
            ]
        )
    )

    events = [event async for event in client.stream(chat())]

    assert [event.usage.output_tokens for event in events if isinstance(event, UsageReported)] == [
        700
    ]


async def test_usage_is_emitted_before_completion() -> None:
    """§9.3's ordering rule, as the property it actually protects.

    The provider puts the usage chunk *after* the one carrying `finish_reason` — the
    fixture does exactly that — so this asserts the client's own guarantee: nothing
    downstream learns the call finished before the token counts are in hand.
    """
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "answer"}),
                chunk_payload(delta={}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=900, completion_tokens=100)),
            ]
        )
    )

    events = [event async for event in client.stream(chat())]
    kinds = [type(event) for event in events]

    assert kinds.index(UsageReported) < kinds.index(Finished)
    reported = events[kinds.index(UsageReported)]
    assert isinstance(reported, UsageReported)
    assert reported.usage.input_tokens == 900
    assert reported.usage.output_tokens == 100


async def test_a_stream_that_ends_without_usage_is_a_contract_violation() -> None:
    """Absorbing this silently would make a turn free by accident (§18.6, §25.2)."""
    client = build_client(
        lambda _: stream_response(
            [chunk_payload(delta={"content": "answer"}, finish_reason="stop")]
        )
    )

    with pytest.raises(WireContractViolationError):
        async for _ in client.stream(chat()):
            pass


class _StallingTransport(httpx2.AsyncBaseTransport):
    """A provider that accepts the request and then does not answer in time.

    The shape that matters: it is not a dropped connection and not a refused request.
    It is a call that stays open, which is what `eval/thinking/`'s 26-minute turn looked
    like from this side, and what a between-bytes read timeout cannot catch.
    """

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(30)  # pragma: no cover - cancelled by the deadline
        raise AssertionError("the deadline should have fired long before this")


async def test_a_stream_that_never_answers_fails_instead_of_running_forever() -> None:
    """§20.5's honest failure needs a bound the transport does not give it.

    `inference_request_timeout_seconds` reaches `httpx2` as a gap *between* bytes, so a
    call that keeps the connection alive is bounded by nothing. That is not theoretical:
    during `eval/thinking/`'s sweep one turn streamed for 26 minutes, and from outside
    the process that is indistinguishable from a stall.

    What must happen is a `ProviderTimeoutError` — the same type a transport timeout
    translates to, because "the provider did not answer in time" is one fact to a
    student however the clock that noticed it was wired.
    """
    client = InferenceClient(
        base_url=BASE_URL,
        model=MODEL,
        credential=CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: API_KEY),
        timeout_seconds=5.0,
        stream_deadline_seconds=0.2,
        max_retries=0,
        attachment_byte_budget=ATTACHMENT_BYTE_BUDGET,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        http_client=httpx2.AsyncClient(transport=_StallingTransport()),
    )

    with pytest.raises(ProviderTimeoutError):
        async for _ in client.stream(chat()):
            pass


async def test_a_stream_inside_the_deadline_is_untouched() -> None:
    """The guard must bound the pathological case and nothing else.

    The deadline is sized to the level's own output cap
    (`inference_stream_deadline_seconds_by_level` — 2,400 s at `high` and 3,200 at `max`, with
    `none` and `low` on the 1,800 s fallback), which is above the worst turn
    every rung was measured to take (`eval/thinking/REPORT.md` §3.5: 657 s at wire `high`,
    874 s at wire `max`). A deadline that clipped ordinary turns would be trading a rare
    silent stall for a common honest failure, which is a worse bargain.
    """
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "answer"}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=900, completion_tokens=100)),
            ]
        ),
        stream_deadline_seconds=30.0,
    )

    events = [event async for event in client.stream(chat())]

    assert any(isinstance(event, Finished) for event in events)


# ------------------------------------------- which clock bounds which rung (§20.5) ---
#
# A stream's bound is resolved per request rather than per client: the three rungs a
# student's dial reaches each carry a deadline sized to their own output cap, because a
# longer answer needs longer and one number cannot be both tight at the cheapest rung and
# sufficient at the dearest. The fallback covers every other effort — the internal `low`
# rung the router, the memory judge and titling run on.


def test_a_rungs_own_deadline_takes_precedence_over_the_fallback() -> None:
    client = build_client(
        stream_deadline_seconds=30.0,
        stream_deadlines={"high": 2_400.0},
    )

    assert client.stream_deadline(chat(effort="high")) == 2_400.0


def test_a_rung_with_no_deadline_of_its_own_takes_the_fallback() -> None:
    client = build_client(
        stream_deadline_seconds=1_800.0,
        stream_deadlines={"high": 2_400.0},
    )

    assert client.stream_deadline(chat(effort="low")) == 1_800.0


def test_a_client_with_neither_bound_has_no_stream_deadline() -> None:
    assert build_client().stream_deadline(chat()) is None


async def test_a_rung_bounded_by_its_own_deadline_outlives_the_fallback() -> None:
    """The resolution reaches the clock: the fallback would have fired on this stream.

    Asserted through behaviour rather than through the attribute, because the value being
    right is only half of it — `stream` has to arm the clock the request resolves to.
    """
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "answer"}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=900, completion_tokens=100)),
            ]
        ),
        stream_deadline_seconds=0.01,
        stream_deadlines={"high": 30.0},
    )

    events = [event async for event in client.stream(chat(effort="high"))]

    assert any(isinstance(event, Finished) for event in events)


async def test_a_rung_with_no_deadline_of_its_own_is_still_bounded_by_the_fallback() -> None:
    client = build_client(
        lambda _: httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_OpenBody(b"")
        ),
        stream_deadline_seconds=0.2,
        stream_deadlines={"high": 30.0},
    )

    with pytest.raises(ProviderTimeoutError):
        async for _ in client.stream(chat(effort="low")):
            pass


# ------------------------------------ deadline ownership across the yield (§20.5) ---
#
# The deadline bounds the provider's *reads*, not the consumer's iteration. An
# `asyncio.timeout` wrapped around a generator that `yield`s belongs to whichever task is
# iterating it, so a clock set by the client used to cancel a pump task, an SSE writer or
# anything else downstream — with a `CancelledError` where §20.5 promised a
# `ProviderTimeoutError`, and no way for that consumer to tell the two apart.


def _unterminated(chunks: Sequence[dict[str, Any]]) -> bytes:
    """SSE events with no `[DONE]`: a provider that spoke and has not finished speaking."""
    return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode("utf-8")


class _OpenBody(httpx2.AsyncByteStream):
    """A response body that delivers its events and then keeps the connection open.

    Not a failed connection and not a closed stream: the shape §20.5's deadline exists to
    bound, where a between-bytes read timeout has nothing to fire on.
    """

    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._payload
        await asyncio.sleep(30)  # pragma: no cover - cancelled by the deadline

    async def aclose(self) -> None:
        self.closed = True


def _open_client(body: _OpenBody, *, deadline: float) -> InferenceClient:
    return build_client(
        lambda _: httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=body),
        stream_deadline_seconds=deadline,
    )


async def test_a_deadline_that_passes_during_a_consumers_work_does_not_cancel_the_consumer() -> (
    None
):
    """The defect, stated as the property that fixes it.

    The consumer spends longer than the deadline inside its own loop body — a pump
    forwarding to a bounded queue, an SSE writer flushing — and must be allowed to finish
    that work. The clock is only ever armed for a provider read, so a deadline that passed
    while the consumer worked is observed at the *next read* and raised as the provider
    failure it is (`ProviderTimeoutError`), never delivered into the consumer as a
    cancellation.
    """
    body = _OpenBody(_unterminated([chunk_payload(delta={"content": "an"})]))
    client = _open_client(body, deadline=0.1)
    consumer_finished_its_own_work = False

    with pytest.raises(ProviderTimeoutError):
        async for _event in client.stream(chat()):
            await asyncio.sleep(0.3)
            consumer_finished_its_own_work = True

    assert consumer_finished_its_own_work, "the deadline cancelled the consumer's own work"


async def test_a_stream_that_already_reported_usage_finishes_rather_than_failing() -> None:
    """Usage is the last thing the provider sends, so a late deadline learns nothing new.

    Failing here would discard the exact token counts and the answer already in hand and
    file the call as an estimate — the state §9.3's ordering rule exists to avoid. What
    remains after the report is the connection closing, and waiting for that is not a
    failure to answer.
    """
    body = _OpenBody(
        _unterminated(
            [
                chunk_payload(delta={"content": "answer"}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=900, completion_tokens=100)),
            ]
        )
    )
    client = _open_client(body, deadline=0.1)

    events = [event async for event in client.stream(chat())]

    reported = next(event for event in events if isinstance(event, UsageReported))
    assert reported.usage.input_tokens == 900
    assert reported.usage.output_tokens == 100
    finished = events[-1]
    assert isinstance(finished, Finished)
    assert finished.message.content == "answer"


async def test_a_deadline_that_ends_a_stream_closes_the_provider_response() -> None:
    """The socket is released on the failure path, not when the response is collected.

    A connection left open is a call still running on the provider's side, against the
    limit admission granted (§20.2).
    """
    body = _OpenBody(_unterminated([chunk_payload(delta={"content": "an"})]))
    client = _open_client(body, deadline=0.1)

    with pytest.raises(ProviderTimeoutError):
        async for _event in client.stream(chat()):
            pass

    assert body.closed


async def test_closing_the_stream_releases_the_provider_connection() -> None:
    """The abandonment path: a consumer that has what it needs stops iterating, and the
    generator it closes releases the connection rather than leaking it."""
    body = _OpenBody(_unterminated([chunk_payload(delta={"content": "an"})]))
    client = _open_client(body, deadline=30.0)

    async with contextlib.aclosing(client.stream(chat())) as stream:
        first = await anext(stream)
        assert isinstance(first, ContentDelta)

    assert body.closed


async def test_a_consumers_own_cancellation_is_not_reported_as_a_provider_timeout() -> None:
    """Stopping the consumer and the provider's clock expiring are different facts.

    A deadline that owns the consumer conflates them: cancelling the consumer and the
    provider's clock expiring both arrive as a `CancelledError`, so the turn cannot tell an
    honest provider failure from its own shutdown.
    """
    body = _OpenBody(_unterminated([chunk_payload(delta={"content": "an"})]))
    client = _open_client(body, deadline=30.0)
    started = asyncio.Event()

    async def consume() -> None:
        async for _event in client.stream(chat()):
            started.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), timeout=2.0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


class _BrokenBody(httpx2.AsyncByteStream):
    """A response body whose connection fails: while its next event is read, or on closing."""

    def __init__(
        self, chunks: Sequence[dict[str, Any]], *, reading: Exception | None, closing: bool
    ) -> None:
        self._payload = _unterminated(chunks)
        self._reading = reading
        self._closing = closing

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._payload
        if self._reading is not None:
            raise self._reading

    async def aclose(self) -> None:
        if self._closing:
            raise ConnectionResetError("reset while closing")


_BREAKS = pytest.mark.parametrize(
    ("reading", "closing"),
    [
        (httpx2.RemoteProtocolError("peer closed connection (incomplete chunked read)"), False),
        (httpx2.ReadError("reset"), True),
        (None, True),
    ],
    ids=["reading", "reading and closing", "closing"],
)
"""The SDK wraps the first two in its own error, and lets the last through as it came."""


def _broken_client(
    chunks: Sequence[dict[str, Any]], reading: Exception | None, closing: bool
) -> InferenceClient:
    body = _BrokenBody(chunks, reading=reading, closing=closing)
    return build_client(
        lambda _: httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=body)
    )


@_BREAKS
async def test_a_stream_the_provider_cuts_short_is_a_provider_failure(
    reading: Exception | None, closing: bool
) -> None:
    """Untranslated it reached the turn's caller raw — the measured corpus lost a unit to
    exactly this — and a raw transport error is not something §20.5's breaker or a retry can
    act on."""
    client = _broken_client([chunk_payload(delta={"content": "par"})], reading, closing)

    with pytest.raises(ProviderConnectionLostError):
        async for _ in client.stream(chat()):
            pass


@_BREAKS
async def test_a_finished_answer_survives_a_connection_that_breaks_after_it(
    reading: Exception | None, closing: bool
) -> None:
    """Its usage is reported, so nothing is missing: the student keeps the answer they were
    shown, charged at its exact counts."""
    client = _broken_client(
        [
            chunk_payload(delta={"content": "answer"}, finish_reason="stop"),
            chunk_payload(usage=usage_payload(prompt_tokens=900, completion_tokens=100)),
        ],
        reading,
        closing,
    )

    events = [event async for event in client.stream(chat())]

    finished = events[-1]
    assert isinstance(finished, Finished)
    assert finished.message.content == "answer"
    assert finished.finish_reason == "stop"
    [reported] = [event for event in events if isinstance(event, UsageReported)]
    assert (reported.usage.input_tokens, reported.usage.output_tokens) == (900, 100)


async def test_a_completion_without_usage_is_a_contract_violation() -> None:
    client = build_client(
        lambda _: httpx2.Response(200, json=completion_payload(include_usage=False))
    )

    with pytest.raises(WireContractViolationError):
        await client.complete(chat())


async def test_cached_input_is_reported_apart_from_the_uncached_remainder() -> None:
    """§25.3 watches the cached-versus-uncached ratio for prefix-cache regressions.

    Folding the two together would bill the cached portion at the full rate and flatten
    the one metric that detects a silent cost increase.
    """
    client = build_client(
        lambda _: httpx2.Response(
            200,
            json=completion_payload(prompt_tokens=1000, cached_tokens=600, completion_tokens=50),
        )
    )

    completion = await client.complete(chat())

    assert completion.usage.input_tokens == 400
    assert completion.usage.cached_input_tokens == 600
    assert completion.usage.output_tokens == 50


async def test_the_cache_hit_count_is_read_from_the_field_the_route_requires() -> None:
    """The served route declares `prompt_cache_hit_tokens` required and the OpenAI-shaped
    `prompt_tokens_details` optional. A response carrying only the first must still split the
    cached tokens out, or they would be billed at the uncached rate."""
    payload = completion_payload(prompt_tokens=1000, completion_tokens=50)
    del payload["usage"]["prompt_tokens_details"]
    payload["usage"] |= {"prompt_cache_hit_tokens": 640, "prompt_cache_miss_tokens": 360}
    client = build_client(lambda _: httpx2.Response(200, json=payload))

    completion = await client.complete(chat())

    assert completion.usage.input_tokens == 360
    assert completion.usage.cached_input_tokens == 640


async def test_the_required_cache_hit_field_wins_where_both_are_sent() -> None:
    """Where both are sent they are documented equal; where they ever differ, the required field
    is the one the route stands behind."""
    payload = completion_payload(prompt_tokens=1000, cached_tokens=100, completion_tokens=50)
    payload["usage"] |= {"prompt_cache_hit_tokens": 512, "prompt_cache_miss_tokens": 488}
    client = build_client(lambda _: httpx2.Response(200, json=payload))

    completion = await client.complete(chat())

    assert completion.usage.cached_input_tokens == 512
    assert completion.usage.input_tokens == 488


# ------------------------------------------------------------- purpose and the wire ---


@pytest.mark.parametrize("purpose", [Purpose.CHAT, Purpose.ROUTER, Purpose.COUNCIL_TAKE])
async def test_every_request_carries_its_purpose_as_a_transport_header(
    purpose: Purpose,
) -> None:
    """§9.3: without it internal traffic is inseparable from student generation."""
    recorder = Recorder()
    client = build_client(
        lambda _: httpx2.Response(200, json=completion_payload()), recorder=recorder
    )

    await client.complete(chat(purpose=purpose))

    assert recorder.header(PURPOSE_HEADER) == purpose.value


async def test_the_reasoning_effort_reaches_the_wire_in_the_providers_vocabulary() -> None:
    recorder = Recorder()
    client = build_client(
        lambda _: httpx2.Response(200, json=completion_payload()), recorder=recorder
    )

    await client.complete(chat(effort="max"))

    assert recorder.body()["reasoning_effort"] == "max"


async def test_a_students_call_carries_their_pseudonym_and_no_one_elses_call_does() -> None:
    """The route isolates content safety, KV cache and scheduling per `user_id`
    (`eval/launch/deepseek_api_contract.json`). A student's call carries a stable pseudonym
    that holds nothing of the account; a call made for no one carries no `user_id` at all."""
    recorder = Recorder()
    client = build_client(
        lambda _: httpx2.Response(200, json=completion_payload()), recorder=recorder
    )
    student = uuid.UUID("0b6a0f3e-8a1f-4e8e-9d55-0c1f7d4c2a11")

    await client.complete(dataclasses.replace(chat(), end_user=provider_user_id(student)))
    await client.complete(chat())

    sent = recorder.body(0)["user_id"]
    assert sent == provider_user_id(student) == provider_user_id(uuid.UUID(str(student)))
    assert re.fullmatch(r"[0-9a-f]{64}", sent)
    assert str(student) not in sent and student.hex not in sent
    assert provider_user_id(uuid.uuid4()) != sent
    assert "user_id" not in recorder.body(1)


async def test_the_configured_model_is_what_goes_on_the_wire() -> None:
    """§9.1: the model identifier is configuration, never hardcoded."""
    recorder = Recorder()
    client = build_client(
        lambda _: httpx2.Response(200, json=completion_payload()), recorder=recorder
    )

    await client.complete(chat())

    assert recorder.body()["model"] == MODEL


async def test_tool_results_reach_the_wire_as_their_own_role() -> None:
    recorder = Recorder()
    client = build_client(
        lambda _: httpx2.Response(200, json=completion_payload()), recorder=recorder
    )

    await client.complete(
        chat(
            Message.user("question"),
            Message.assistant_from_provider(
                None, tool_calls=(ToolCall(id="c1", name="search", arguments="{}"),)
            ),
            Message.tool_result(tool_call_id="c1", content="result"),
        )
    )

    roles = [entry["role"] for entry in recorder.body()["messages"]]
    assert roles == ["user", "assistant", "tool"]


async def test_tool_calls_are_read_back_from_a_completion() -> None:
    """An assistant turn that dropped its calls would leave every result unaddressable."""
    client = build_client(
        lambda _: httpx2.Response(
            200,
            json=completion_payload(
                content=None,
                tool_calls=[
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "search", "arguments": '{"q":"x"}'},
                    }
                ],
                finish_reason="tool_calls",
            ),
        )
    )

    completion = await client.complete(chat())

    assert completion.message.tool_calls == (
        ToolCall(id="c1", name="search", arguments='{"q":"x"}'),
    )


async def test_streamed_tool_calls_are_accumulated_by_index() -> None:
    """The provider streams a call's name and arguments in fragments addressed by index."""
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(
                    delta={
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "c1",
                                "type": "function",
                                "function": {"name": "search", "arguments": '{"q":'},
                            }
                        ]
                    }
                ),
                chunk_payload(
                    delta={"tool_calls": [{"index": 0, "function": {"arguments": '"biology"}'}}]},
                    finish_reason="tool_calls",
                ),
                chunk_payload(usage=usage_payload()),
            ]
        )
    )

    events = [event async for event in client.stream(chat())]
    finished = events[-1]

    assert isinstance(finished, Finished)
    assert finished.message.tool_calls == (
        ToolCall(id="c1", name="search", arguments='{"q":"biology"}'),
    )


async def test_content_deltas_are_emitted_as_they_arrive() -> None:
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "an"}),
                chunk_payload(delta={"content": "swer"}, finish_reason="stop"),
                chunk_payload(usage=usage_payload()),
            ]
        )
    )

    events = [event async for event in client.stream(chat())]

    assert [event.text for event in events if isinstance(event, ContentDelta)] == [
        "an",
        "swer",
    ]


# --------------------------------------------------------- capability, then credential ---


def test_an_unconfigured_provider_reports_absent_rather_than_ok() -> None:
    """§32.44: configuration is not availability, read in the other direction."""
    client = build_client(base_url=None, model=None)

    assert client.capability() is CapabilityState.ABSENT
    assert not client.is_configured


async def test_the_capability_check_precedes_any_credential_read() -> None:
    """§9.3's ordering rule, falsifiable only by observing what did not happen.

    A rejected request must cost no credential resolution and no attachment assembly —
    "wasted spend and confusing errors on a rejected request" is the failure it names.
    """
    reads: list[str] = []

    def read() -> str:
        reads.append("resolved")
        return API_KEY

    client = build_client(base_url=None, model=None, reader=read)

    with pytest.raises(InferenceNotConfiguredError):
        await client.complete(
            chat(Message.user("q", (Attachment(id="a", label="f.pdf", text="body"),)))
        )
    assert reads == []


async def test_the_credential_is_resolved_before_the_payload_is_assembled() -> None:
    """The rest of the ordering rule: no attachment is read for a request that cannot go.

    A malformed credential fails before serialization, which is what keeps a thread with
    forty attachments from being assembled for a request the provider will never see.
    """
    client = build_client(api_key="  ")

    with pytest.raises(CredentialError):
        await client.complete(
            chat(Message.user("q", (Attachment(id="a", label="f.pdf", text="body"),)))
        )


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "short", "has whitespace inside the key", f"{API_KEY}\n"],
)
async def test_a_malformed_credential_is_refused_with_the_entry_point_named(
    value: str | None,
) -> None:
    """§9.3, §21.1: the error names the failing entry point and never the key."""
    client = build_client(api_key=value)

    with pytest.raises(CredentialError) as raised:
        await client.complete(chat())

    assert "INFERENCE_API_KEY" in str(raised.value)
    if value and value.strip():
        assert value.strip() not in str(raised.value)


async def test_a_well_formed_credential_reaches_the_provider() -> None:
    recorder = Recorder()
    client = build_client(
        lambda _: httpx2.Response(200, json=completion_payload()), recorder=recorder
    )

    await client.complete(chat())

    assert recorder.header("authorization") == f"Bearer {API_KEY}"


async def test_the_credential_is_resolved_on_every_request_not_captured_once() -> None:
    """§9.3: resolved per request from a reference, so a rotation needs no deploy."""
    stored = [API_KEY]
    recorder = Recorder()
    client = build_client(
        lambda _: httpx2.Response(200, json=completion_payload()),
        recorder=recorder,
        reader=lambda: stored[0],
    )

    await client.complete(chat())
    stored[0] = f"{API_KEY}-rotated"
    await client.complete(chat())

    assert recorder.header("authorization", 0) == f"Bearer {API_KEY}"
    assert recorder.header("authorization", -1) == f"Bearer {API_KEY}-rotated"


# ------------------------------------------------------------- the failure taxonomy ---


async def test_a_provider_five_hundred_is_a_transient_failure() -> None:
    """§20.5: retryable, reservation released, and it counts toward the breaker."""
    client = build_client(lambda _: httpx2.Response(503, json={"error": "unavailable"}))

    with pytest.raises(ProviderError):
        await client.complete(chat())


async def test_a_four_hundred_is_not_a_transient_failure() -> None:
    """A malformed request is Eulen's bug, and queueing cannot resolve it.

    Counting it toward §20.5's breaker would trip the whole admission layer into a queued
    posture over something waiting will never fix.
    """
    client = build_client(lambda _: httpx2.Response(400, json={"error": "bad request"}))

    with pytest.raises(ProviderRejectedRequestError) as raised:
        await client.complete(chat())
    assert not isinstance(raised.value, ProviderError)


async def test_a_rejected_credential_never_echoes_the_key_back() -> None:
    """§21.1: a provider that echoes a key inside its error must not propagate it."""
    client = build_client(
        lambda _: httpx2.Response(401, json={"error": {"message": f"bad key {API_KEY}"}})
    )

    with pytest.raises(ProviderRejectedRequestError) as raised:
        await client.complete(chat())

    assert API_KEY not in str(raised.value)
    assert "INFERENCE_API_KEY" in str(raised.value)


def test_a_timeout_is_classified_as_a_transient_failure() -> None:
    assert isinstance(
        translate(openai.APITimeoutError(httpx2.Request("POST", "http://x"))), ProviderTimeoutError
    )


def test_a_rate_limit_is_transient_rather_than_a_rejected_request() -> None:
    """429 is saturation on the provider's side, which §20.5 absorbs by queueing."""
    error = openai.RateLimitError(
        "rate limited",
        response=httpx2.Response(429, request=httpx2.Request("POST", "http://x")),
        body=None,
    )

    translated = translate(error)

    assert isinstance(translated, ProviderError)
    assert not isinstance(translated, ProviderRejectedRequestError)


def test_a_connection_that_dies_mid_response_is_transient_rather_than_raw() -> None:
    """A transport error reaches `translate` as it came when it is closing the stream that fails.

    A `RemoteProtocolError` is a transient provider failure like a refused connection, so
    it must not be mistaken for a rejected request — one is retried or queued, the other
    is deliberately not, and counting it as Eulen's fault would trip the breaker over the
    provider's dropped socket.
    """
    translated = translate(httpx2.RemoteProtocolError("peer closed connection"))

    assert isinstance(translated, ProviderError)
    assert not isinstance(translated, (ProviderRejectedRequestError, ProviderTimeoutError))


def test_a_transport_timeout_that_escapes_the_sdk_is_still_a_timeout() -> None:
    assert isinstance(translate(httpx2.ConnectTimeout("slow")), ProviderTimeoutError)


# --------------------------------------------------------------------- the probe ---


async def test_the_readiness_probe_reads_the_model_catalogue_rather_than_generating() -> None:
    """§25.5 and §18.9 Group A: reachability and model presence, at no token cost.

    **The catalogue, because the single-record path does not exist on the served route.**
    `GET /models/{id}` answers `404` for an id containing the provider's namespace separator
    (`deepseek-ai/...`), so the first version of this probe reported a healthy deployment's
    provider as failing on every readiness check. `GET /models` answers with the catalogue and
    the configured model in it — measured on 2026-10-17, and what this pins.
    """
    recorder = Recorder()
    client = build_client(
        lambda _: httpx2.Response(200, json={"object": "list", "data": [{"id": MODEL}]}),
        recorder=recorder,
    )

    await client.probe()

    assert recorder.last.method == "GET"
    assert recorder.last.url.path.endswith("/models")


async def test_a_model_the_catalogue_does_not_offer_fails_the_probe() -> None:
    """A reachable endpoint and a good credential still cannot serve an absent identifier.

    Readiness reporting this as a failing dependency is the honest state: nothing will fix it
    by retrying, and nothing else about the deployment is wrong.
    """
    client = build_client(
        lambda _: httpx2.Response(200, json={"object": "list", "data": [{"id": "other/model"}]})
    )

    with pytest.raises(ModelNotServedError):
        await client.probe()


async def test_the_probe_refuses_when_no_provider_is_configured() -> None:
    client = build_client(base_url=None, model=None)

    with pytest.raises(InferenceNotConfiguredError):
        await client.probe()


# ------------------------------------------------------------ the classification ---


def _status(code: int) -> openai.APIStatusError:
    return openai.APIStatusError(
        f"status {code}",
        response=httpx2.Response(code, request=httpx2.Request("POST", "http://x")),
        body=None,
    )


def _connection_failure(cause: Exception) -> openai.APIConnectionError:
    """As the SDK raises it: a connection error from the transport failure beneath it, and its
    own timeout for any of the transport's."""
    request = httpx2.Request("POST", "http://x")
    error = (
        openai.APITimeoutError(request)
        if isinstance(cause, httpx2.TimeoutException)
        else openai.APIConnectionError(request=request)
    )
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "expected", "rejected"),
    [
        (_connection_failure(httpx2.ConnectError("refused")), "reached", False),
        (_connection_failure(httpx2.ConnectTimeout("no route")), "reached", False),
        (_connection_failure(httpx2.ReadTimeout("silent")), "did not answer", False),
        (_connection_failure(httpx2.ReadError("reset")), "connection failed", False),
        (_status(403), "INFERENCE_API_KEY", True),
        (_status(404), "status 404", True),
        (_status(502), "status 502", False),
        (openai.APIError("odd", httpx2.Request("POST", "http://x"), body=None), "failed", False),
        (RuntimeError("not the SDK's"), "failed", False),
    ],
    ids=[
        "unreachable",
        "never-opened",
        "silent",
        "lost",
        "forbidden",
        "not-found",
        "bad-gateway",
        "sdk-other",
        "foreign",
    ],
)
def test_every_failure_lands_on_one_side_of_the_transient_split(
    error: Exception, expected: str, rejected: bool
) -> None:
    """§20.5: a refusal the provider understood must never trip the breaker, and a
    transport failure must never be reported as the student's request being wrong."""
    translated = translate(error)

    assert isinstance(translated, ProviderRejectedRequestError if rejected else ProviderError)
    assert expected in str(translated)


# ------------------------------------------------------ refusals, kept apart (F2) ---
#
# Four causes the client used to collapse into one identical message. What each of these
# asserts is the *fact* surviving — the cause, the status, the provider's own request id —
# because none of it reaches a client (§26.3) and a log that lost it made the recorded
# production run unattributable (§4a of `eval/thinking/REPORT.md`).


def _refusal(
    status: int, body: object, *, headers: dict[str, str] | None = None
) -> openai.APIStatusError:
    response = httpx2.Response(
        status,
        json=body,
        headers=headers or {},
        request=httpx2.Request("POST", "http://x"),
    )
    return openai.APIStatusError(f"status {status}", response=response, body=body)


def test_a_spending_limit_is_classified_as_quota() -> None:
    translated = translate(
        _refusal(
            402,
            {"error": {"message": "You have exceeded your spending limit.", "type": "quota"}},
            headers={"x-request-id": "req-402"},
        )
    )

    assert isinstance(translated, ProviderRejectedRequestError)
    assert translated.refusal is ProviderRefusal.QUOTA
    assert translated.status_code == 402
    assert failure_facts(translated) == {
        "provider_status": 402,
        "provider_refusal": "quota",
        "provider_request_id": "req-402",
    }


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"code": "context_length_exceeded", "message": "payload rejected"}},
        {"error": {"type": "context_window_exceeded"}},
        {"error": {"message": "This model's maximum context length is 65,536 tokens."}},
        {"detail": "Input length 70,000 exceeds the maximum number of tokens"},
    ],
    ids=["declared code", "declared type", "message", "top-level detail"],
)
def test_the_providers_own_overflow_signals_are_read(body: object) -> None:
    """The status cannot say this: an oversized request and a malformed parameter are both
    400 on this route. What separates them first is the request's own measured size (the test
    below), then a field the provider declares — `code`/`type` from a vocabulary its clients
    branch on — and only then the wording of a message, which is nobody's contract."""
    translated = translate(_refusal(400, body))

    assert isinstance(translated, ProviderRejectedRequestError)
    assert translated.refusal is ProviderRefusal.CONTEXT_WINDOW_EXCEEDED


async def test_a_prompt_this_process_measured_as_oversized_is_an_overflow() -> None:
    """**The signal that is Eulen's own**, and the reason the cause no longer depends on a
    third party's phrasing.

    The body says nothing about length, so only the comparison can classify this: the client
    counted the prompt it was about to send against the window it was configured with. That is
    what makes an overflow answerable from our own records rather than from a phrase list — and
    what `test_live_provider.py` then re-measures against the route's real refusal.
    """
    client = build_client(
        lambda _: httpx2.Response(400, json={"error": {"message": "payload rejected"}}),
        context_window_tokens=64,
    )

    with pytest.raises(ProviderRejectedRequestError) as raised:
        await client.complete(chat(Message.user("Explain mitosis in detail. " * 40)))

    assert raised.value.refusal is ProviderRefusal.CONTEXT_WINDOW_EXCEEDED
    assert raised.value.status_code == 400


async def test_a_prompt_within_the_window_is_not_read_as_an_overflow() -> None:
    """The other direction, and the reason the comparison is against the *window*: a client
    that called every unclassified 400 an overflow would report a malformed parameter as a
    message the student should shorten."""
    client = build_client(
        lambda _: httpx2.Response(400, json={"error": {"message": "unknown parameter 'foo'"}})
    )

    with pytest.raises(ProviderRejectedRequestError) as raised:
        await client.complete(chat())

    assert raised.value.refusal is ProviderRefusal.INVALID_REQUEST


def test_a_generic_bad_request_stays_an_invalid_request() -> None:
    translated = translate(
        _refusal(
            400,
            {"error": {"message": "unknown parameter 'foo'", "type": "invalid_request_error"}},
        )
    )

    assert isinstance(translated, ProviderRejectedRequestError)
    assert translated.refusal is ProviderRefusal.INVALID_REQUEST
    assert "invalid_request" in str(translated)


def test_a_credential_refusal_is_classified_without_echoing_the_key() -> None:
    translated = translate(
        _refusal(401, {"error": {"message": f"bad key {API_KEY}"}}, headers={"x-request-id": "r"})
    )

    assert isinstance(translated, ProviderRejectedRequestError)
    assert translated.refusal is ProviderRefusal.AUTH
    assert API_KEY not in str(translated)


def test_a_rate_limit_keeps_the_pause_the_provider_asked_for() -> None:
    """Recorded, never obeyed: the SDK honours it and §20.2 queues. What it buys is that one
    incident's log says whether the provider asked for a pause, and how long."""
    translated = translate(
        _refusal(429, {"error": "busy"}, headers={"retry-after": "12", "x-request-id": "r-429"})
    )

    assert isinstance(translated, ProviderBusyError)
    assert translated.retry_after_seconds == 12
    assert failure_facts(translated) == {
        "provider_request_id": "r-429",
        "provider_retry_after_seconds": 12,
    }


def test_a_rate_limit_without_a_delta_keeps_no_pause() -> None:
    """The header's HTTP-date form is not converted: no provider on this route sends one, and
    converting it would put a clock into a classifier."""
    translated = translate(_refusal(429, {"error": "busy"}, headers={"retry-after": "later"}))

    assert isinstance(translated, ProviderBusyError)
    assert translated.retry_after_seconds is None


# ------------------------------------------------- the answer a completion carries ---


def _answer(
    content: str, *, finish_reason: str | None = "stop", output_tokens: int = 3
) -> Completion:
    return Completion(
        message=Message.assistant(content),
        usage=Usage(input_tokens=5, cached_input_tokens=0, output_tokens=output_tokens),
        finish_reason=finish_reason,
        provider_request_id="req-1",
    )


@pytest.mark.parametrize("content", ["", "   ", "\n\n"])
def test_a_completion_that_carried_no_answer_is_refused(content: str) -> None:
    """Reasoning is not an answer: a response that spent its whole bound thinking and wrote
    nothing usable is the case this names (F1)."""
    completion = _answer(content)

    with pytest.raises(EmptyResponseError) as raised:
        answer_of(completion)

    # The one empty failure the entry points raise too, carrying the call's own counts.
    assert raised.value.usage == completion.usage
    assert raised.value.provider_request_id == "req-1"


def test_a_completion_that_stopped_at_the_bound_is_refused() -> None:
    with pytest.raises(TruncatedCompletionError) as raised:
        answer_of(_answer("half a sen", finish_reason=TRUNCATION_REASON, output_tokens=32_000))

    assert raised.value.output_tokens == 32_000


def test_a_finished_answer_passes_through_unchanged() -> None:
    assert answer_of(_answer("the whole answer")) == "the whole answer"


def test_an_unconfigured_client_names_no_sdk_and_no_model() -> None:
    client = build_client(base_url=None, model=None)

    with pytest.raises(InferenceNotConfiguredError):
        _ = client.sdk
    with pytest.raises(InferenceNotConfiguredError):
        _ = client.model


async def test_a_completion_with_no_choices_violates_the_wire_contract() -> None:
    payload = completion_payload()
    payload["choices"] = []
    client = build_client(lambda _: httpx2.Response(200, json=payload))

    with pytest.raises(WireContractViolationError, match="no choices"):
        await client.complete(chat())


@pytest.mark.parametrize(
    "unreadable",
    [
        httpx2.Response(200, html="<html>Service restarting</html>"),
        httpx2.Response(200, json={"error": {"message": "overloaded"}}),
        httpx2.Response(200, content=b'{"id": "x', headers={"content-type": "application/json"}),
        httpx2.Response(
            200, json=completion_payload() | {"data": [{"embedding": [0.5]}], "usage": {}}
        ),
    ],
    ids=["a web page", "an error object", "cut off", "usage without counts"],
)
async def test_an_answer_the_sdk_cannot_read_violates_the_wire_contract(
    unreadable: httpx2.Response,
) -> None:
    """The SDK does not check a `200`, so the plain error that reading one raises is the
    provider's broken contract: transient, and possibly billed."""
    client = build_client(lambda _: unreadable)

    with pytest.raises(WireContractViolationError):
        await client.complete(chat())
    with pytest.raises(WireContractViolationError):
        await client.embed(("a",), model="qwen/qwen3-embedding-4b")


@pytest.mark.parametrize(
    "part",
    [
        {"choices": [{"index": 0, "finish_reason": "stop"}]},
        {"usage": {"prompt_tokens": 9, "completion_tokens": None}},
    ],
    ids=["a choice with no message", "no count of the output"],
)
async def test_a_completion_with_a_part_missing_violates_the_wire_contract(
    part: dict[str, Any],
) -> None:
    client = build_client(lambda _: httpx2.Response(200, json=completion_payload() | part))

    with pytest.raises(WireContractViolationError):
        await client.complete(chat())


@pytest.mark.parametrize(
    "event",
    [
        '{"id": "x',
        "null",
        '"overloaded"',
        json.dumps(chunk_payload() | {"choices": [{"index": 0}]}),
        json.dumps(chunk_payload(usage={})),
        json.dumps(
            chunk_payload(
                delta={"tool_calls": [{"id": "a"}, {"index": 0, "id": "b"}]}, usage=usage_payload()
            )
        ),
    ],
    ids=[
        "cut off",
        "null",
        "a string",
        "a choice with no delta",
        "usage without counts",
        "a tool call with no place",
    ],
)
async def test_an_event_that_cannot_be_read_violates_the_wire_contract(event: str) -> None:
    body = f"data: {event}\n\ndata: [DONE]\n\n".encode()
    client = build_client(
        lambda _: httpx2.Response(200, content=body, headers={"content-type": "text/event-stream"})
    )

    with pytest.raises(WireContractViolationError):
        _ = [event async for event in client.stream(chat())]


async def test_a_text_that_cannot_be_encoded_is_a_refusal_and_never_sent() -> None:
    """Half an emoji has no UTF-8 form. Asking again cannot fix it and nothing left, so it is
    neither an outage nor a call that may have been billed."""
    recorder = Recorder()
    client = build_client(recorder=recorder)

    with pytest.raises(ProviderRejectedRequestError):
        await client.complete(chat(Message.user("what is \ud83d?")))

    assert recorder.requests == []


async def test_embedding_refuses_unconfigured_and_translates_a_provider_failure() -> None:
    with pytest.raises(InferenceNotConfiguredError):
        await build_client(base_url=None, model=None).embed(("a",), model="qwen/qwen3-embedding-4b")

    refusing = build_client(lambda _: httpx2.Response(422, json={"detail": "too many"}))
    with pytest.raises(ProviderRejectedRequestError, match="status 422"):
        await refusing.embed(("a",), model="qwen/qwen3-embedding-4b")


# ------------------------------------- a timed-out request is never sent twice (§20.2) ---


def _counted(
    handler: Callable[[httpx2.Request], Awaitable[httpx2.Response]], timeout: float, retries: int
) -> tuple[InferenceClient, list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    async def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return await handler(request)

    client = InferenceClient(
        base_url=BASE_URL,
        model=MODEL,
        credential=CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: API_KEY),
        timeout_seconds=timeout,
        max_retries=retries,
        attachment_byte_budget=65_536,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )
    return client, seen


async def test_a_timed_out_request_is_not_retried() -> None:
    """The provider may still be generating a request the client gave up on, counted against
    its limit; a retry would put a second copy beside it, past the limit admission granted."""

    async def slow(_request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(5.0)
        return httpx2.Response(200, json=completion_payload())

    client, seen = _counted(slow, timeout=0.3, retries=2)
    started = asyncio.get_running_loop().time()

    with pytest.raises(ProviderTimeoutError):
        await client.complete(chat())

    assert len(seen) == 1
    assert asyncio.get_running_loop().time() - started < 2.0


async def test_a_busy_provider_is_still_retried_and_then_reported_as_busy() -> None:
    async def busy(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            429, json={"detail": "Rate limited"}, headers={"retry-after-ms": "1"}
        )

    client, seen = _counted(busy, timeout=5.0, retries=2)

    with pytest.raises(ProviderBusyError) as raised:
        await client.complete(chat())

    assert len(seen) == 3
    assert isinstance(raised.value, ProviderError), "still a transient failure to its caller"


async def test_a_connection_that_never_opened_is_retried() -> None:
    """Nothing reached the provider, so a second attempt cannot be a second bill."""
    outcomes = iter([httpx2.ConnectError("refused"), None])

    async def flaky(_request: httpx2.Request) -> httpx2.Response:
        failure = next(outcomes)
        if failure is not None:
            raise failure
        return httpx2.Response(200, json=completion_payload())

    client, seen = _counted(flaky, timeout=5.0, retries=2)

    await client.complete(chat())

    assert len(seen) == 2


@pytest.mark.parametrize(
    "lost", [httpx2.ReadError("reset"), httpx2.RemoteProtocolError("closed mid-response")]
)
async def test_a_connection_lost_after_sending_is_never_sent_again(lost: Exception) -> None:
    """The provider may have generated and billed it. A second copy would be a bill the ledger
    could never name (§32.108)."""

    async def dropped(_request: httpx2.Request) -> httpx2.Response:
        raise lost

    client, seen = _counted(dropped, timeout=5.0, retries=2)

    with pytest.raises(ProviderConnectionLostError):
        await client.complete(chat())

    assert len(seen) == 1


async def test_a_server_error_is_retried_and_then_reported() -> None:
    async def failing(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, json={"error": "down"}, headers={"retry-after-ms": "1"})

    client, seen = _counted(failing, timeout=5.0, retries=2)

    with pytest.raises(ProviderServerError):
        await client.complete(chat())

    assert len(seen) == 3


async def test_a_request_timeout_status_is_retried_and_then_reported_as_transient() -> None:
    """A `408` is the provider giving up on receiving the request: nothing ran, so it is retried
    like a transport failure, and once retries run out it is reported as one rather than as a
    refusal that retrying could not fix."""

    async def slow_upload(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(408, json={"error": {"message": "Request Timeout"}})

    client, seen = _counted(slow_upload, timeout=5.0, retries=2)

    with pytest.raises(ProviderError) as raised:
        await client.complete(chat())

    assert len(seen) == 3
    assert not isinstance(raised.value, ProviderRejectedRequestError)
    assert failure_of(raised.value) == (ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.CONNECTION)


def test_the_sdk_timeout_sits_above_the_outer_bound() -> None:
    client = build_client()
    assert client.transport_timeout > client._timeout


def test_a_request_bound_tightens_its_efforts_cap_and_never_loosens_it() -> None:
    """The router's own bound (founder decision, 2026-10-22) is sent as `max_tokens`, and a
    request can never widen what its effort's cap allows."""
    client = build_client()
    cap = client.max_output_tokens("low")
    request = InferenceRequest(messages=(Message.user("hi"),), purpose=Purpose.ROUTER, effort="low")

    assert client.output_bound(request) == cap
    tighter = dataclasses.replace(request, max_output_tokens=cap // 4)
    assert client.output_bound(tighter) == cap // 4
    assert client.payload(tighter)["max_tokens"] == cap // 4
    assert client.output_bound(dataclasses.replace(request, max_output_tokens=cap * 2)) == cap


async def test_the_gateway_tells_its_providers_not_to_keep_what_they_embed() -> None:
    """§32.109: a student's text goes through this route, and the gateway's default allows a
    provider to store it and train on it."""
    sent: list[dict[str, Any]] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "model": "a-model",
                "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
                "usage": {"prompt_tokens": 3, "total_tokens": 3},
            },
        )

    settings = load_settings(Environment.TEST).model_copy(
        update={
            "model_gateway_base_url": BASE_URL,
            "model_gateway_api_key": API_KEY,
            "embedding_model": "a-model",
        }
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer)) as http:
        await build_gateway_client(settings, http_client=http).embed(
            ["a sentence"], model="a-model", dimensions=2
        )

    assert sent[0]["provider"] == {"data_collection": "deny"}
    assert sent[0]["dimensions"] == 2


# ----------------------------------------------- Prefix Completion goes to the beta path ---


async def test_a_continuation_is_sent_to_the_beta_path_with_its_prefix() -> None:
    async def answer(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=completion_payload())

    client, seen = _counted(answer, timeout=5.0, retries=0)
    continued = replace(
        chat(),
        messages=(*chat().messages, Message.continuation("Half an ", reasoning_content="r")),
    )

    await client.complete(chat())
    await client.complete(continued)

    assert "/beta/" not in seen[0].url.path
    assert seen[1].url.path.endswith("/beta/chat/completions")
    last = json.loads(seen[1].content)["messages"][-1]
    assert last == {
        "role": "assistant",
        "content": "Half an ",
        "reasoning_content": "r",
        "prefix": True,
    }


def test_only_an_assistant_answer_can_be_a_prefix() -> None:
    with pytest.raises(WireContractError):
        Message(role=WireRole.USER, content="x", prefix=True)
