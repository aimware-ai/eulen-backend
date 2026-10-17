"""The client's half of §9.3, against recorded provider fixtures (§29.3, §29.2).

Every case here is a rule with a named failure mode. The ordering rule and the credential
rules are asserted by observing what the client did *not* do — no credential read, no
payload assembly, no socket — because "capability checks precede any credential,
attachment or network I/O" is a statement about order, and only order can falsify it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import httpx
import openai
import pytest

from eulen.accounts.ledger import Purpose
from eulen.inference.client import (
    PURPOSE_HEADER,
    CapabilityState,
    ContentDelta,
    ContextWindowExceededError,
    CredentialError,
    CredentialReference,
    EmptyCompletionError,
    Finished,
    InferenceClient,
    InferenceNotConfiguredError,
    InferenceRequest,
    ProviderBusyError,
    ProviderError,
    ProviderRefusal,
    ProviderRejectedRequestError,
    ProviderTimeoutError,
    ReasoningDelta,
    UsageReported,
    WireContractViolationError,
    translate,
    truncated,
)
from eulen.inference.reasoning import ReasoningEffort
from eulen.inference.wire import Attachment, Message, ToolCall
from tests.eulen.inference.conftest import (
    API_KEY,
    ATTACHMENT_BYTE_BUDGET,
    BASE_URL,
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
    effort: ReasoningEffort = ReasoningEffort.HIGH,
) -> InferenceRequest:
    return InferenceRequest(
        messages=messages or (Message.user("question"),), purpose=purpose, effort=effort
    )


# ---------------------------------- the null-content rule, and what makes a call empty ---


async def test_a_null_content_response_is_an_empty_completion() -> None:
    """§9.3's null-content rule, and the failure §18.5 makes of it.

    A response that carries no content is not an answer with nothing in it: the provider
    billed the call, the student was shown nothing, and there is nothing a thread can
    store. It is raised as `EmptyCompletionError` at the boundary so every consumer of
    `complete` meets one typed failure rather than each having to notice an empty string —
    and it carries the `usage`, because the cost is real and belongs on §18.9's
    `failed_action` line.
    """
    client = build_client(
        lambda _: httpx.Response(200, json=completion_payload(content=None, completion_tokens=2))
    )

    with pytest.raises(EmptyCompletionError) as raised:
        await client.complete(chat())

    assert raised.value.usage.output_tokens == 2
    assert raised.value.provider_request_id == "cmpl-recorded"


async def test_an_empty_stream_raises_after_the_usage_it_reported() -> None:
    """The same rule on the streamed path, and the order it is raised in.

    `UsageReported` is yielded **before** the failure, so the consumer records the tokens
    the provider actually billed and §18.9's `failed_action` row reports a measurement
    instead of guessing the request's bound. Raised first, the line would be lost.
    """
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"role": "assistant"}),
                chunk_payload(delta={}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(completion_tokens=2)),
            ]
        )
    )

    events = []
    with pytest.raises(EmptyCompletionError) as raised:
        async for event in client.stream(chat()):
            events.append(event)

    assert isinstance(events[-1], UsageReported)
    assert events[-1].usage.output_tokens == 2
    assert raised.value.usage.output_tokens == 2


async def test_a_reasoning_only_completion_is_empty_too() -> None:
    """A thinking trace is not an answer, and Eulen is stricter here than the reference.

    The route reports `reasoning_content` on its own channel and the client renders it as a
    thinking view, so a turn whose only output is a trace has shown the student nothing to
    read — which is the shape the recorded 1-in-982 production case produced: three
    characters of reasoning, two output tokens, and a settled charge.
    """
    client = build_client(
        lambda _: httpx.Response(
            200, json=completion_payload(content=None, reasoning_content="hmm")
        )
    )

    with pytest.raises(EmptyCompletionError):
        await client.complete(chat())


async def test_a_tool_call_with_no_content_is_not_empty() -> None:
    """A tool call is the answer, for as long as the model is still working.

    `content` is `""` on every tool-calling turn, so a rule that read content alone would
    fail every round of §14.4's loop before it could dispatch anything.
    """
    client = build_client(
        lambda _: httpx.Response(
            200,
            json=completion_payload(
                content=None,
                finish_reason="tool_calls",
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "search", "arguments": "{}"},
                    }
                ],
            ),
        )
    )

    completion = await client.complete(chat())

    assert completion.message.tool_calls[0].name == "search"


def test_only_the_output_bound_counts_as_truncation() -> None:
    """`truncated` is the single reader of a finish reason, so it is the single subject."""
    assert truncated("length")
    assert not truncated("stop")
    assert not truncated("tool_calls")
    assert not truncated(None)


# --------------------------------------------------------------- reasoning_content ---


async def test_reasoning_content_is_captured_from_a_completion() -> None:
    client = build_client(
        lambda _: httpx.Response(200, json=completion_payload(reasoning_content="step by step"))
    )

    completion = await client.complete(chat())

    assert completion.message.reasoning_content == "step by step"


async def test_a_turn_with_no_reasoning_replays_without_the_key() -> None:
    """Absent and null are different messages, and only one of them is meant (§9.3)."""
    recorder = Recorder()
    client = build_client(
        lambda _: httpx.Response(200, json=completion_payload()), recorder=recorder
    )
    first = await client.complete(chat())

    await client.complete(chat(Message.user("question"), first.message))

    replayed = recorder.body()["messages"][-1]
    assert replayed["role"] == "assistant"
    assert "reasoning_content" not in replayed


async def test_a_reasoning_carrying_turn_is_replayed_with_its_trace() -> None:
    recorder = Recorder()
    client = build_client(
        lambda _: httpx.Response(200, json=completion_payload(reasoning_content="why")),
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


class _StallingTransport(httpx.AsyncBaseTransport):
    """A provider that accepts the request and then does not answer in time.

    The shape that matters: it is not a dropped connection and not a refused request.
    It is a call that stays open, which is what `eval/thinking/`'s 26-minute turn looked
    like from this side, and what a between-bytes read timeout cannot catch.
    """

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)  # pragma: no cover - cancelled by the deadline
        raise AssertionError("the deadline should have fired long before this")


async def test_a_stream_that_never_answers_fails_instead_of_running_forever() -> None:
    """§20.5's honest failure needs a bound the transport does not give it.

    `inference_request_timeout_seconds` reaches `httpx` as a gap *between* bytes, so a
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
        http_client=httpx.AsyncClient(transport=_StallingTransport()),
    )

    with pytest.raises(ProviderTimeoutError):
        async for _ in client.stream(chat()):
            pass


async def test_a_stream_inside_the_deadline_is_untouched() -> None:
    """The guard must bound the pathological case and nothing else.

    900 s was chosen because over 504 measured turns it would have fired on two, and on
    none at the production default. A deadline that clipped ordinary turns would be
    trading a rare silent stall for a common honest failure, which is a worse bargain.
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


class _TruncatedBody(httpx.AsyncByteStream):
    """A response body that ends the way a dropped connection does."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield (
            b'data: {"id":"gen-truncated","model":"'
            + MODEL.encode()
            + b'","choices":[{"index":0,"delta":{"content":"par"}}]}\n\n'
        )
        raise httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body (incomplete chunked read)"
        )

    async def aclose(self) -> None:
        return None


def _truncated(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=_TruncatedBody()
    )


async def test_a_stream_the_provider_cuts_short_is_a_provider_failure() -> None:
    """A body that ends early is a failure the SDK's wrappers do not cover (§20.5).

    It wraps a failure to *make* the request; a connection that dies while the body is
    being read raises from the byte stream instead. Untranslated it reached the turn's
    caller raw — the measured corpus lost a unit to exactly this — and a raw transport
    error is not something §20.5's breaker or a retry can act on.
    """
    client = build_client(_truncated)

    with pytest.raises(ProviderError) as raised:
        async for _ in client.stream(chat()):
            pass

    assert not isinstance(raised.value, ProviderRejectedRequestError)


async def test_a_completion_without_usage_is_a_contract_violation() -> None:
    client = build_client(
        lambda _: httpx.Response(200, json=completion_payload(include_usage=False))
    )

    with pytest.raises(WireContractViolationError):
        await client.complete(chat())


async def test_cached_input_is_reported_apart_from_the_uncached_remainder() -> None:
    """§25.3 watches the cached-versus-uncached ratio for prefix-cache regressions.

    Folding the two together would bill the cached portion at the full rate and flatten
    the one metric that detects a silent cost increase.
    """
    client = build_client(
        lambda _: httpx.Response(
            200,
            json=completion_payload(prompt_tokens=1000, cached_tokens=600, completion_tokens=50),
        )
    )

    completion = await client.complete(chat())

    assert completion.usage.input_tokens == 400
    assert completion.usage.cached_input_tokens == 600
    assert completion.usage.output_tokens == 50


# ------------------------------------------------------------- purpose and the wire ---


@pytest.mark.parametrize("purpose", [Purpose.CHAT, Purpose.ROUTER, Purpose.COUNCIL_TAKE])
async def test_every_request_carries_its_purpose_as_a_transport_header(
    purpose: Purpose,
) -> None:
    """§9.3: without it internal traffic is inseparable from student generation."""
    recorder = Recorder()
    client = build_client(
        lambda _: httpx.Response(200, json=completion_payload()), recorder=recorder
    )

    await client.complete(chat(purpose=purpose))

    assert recorder.header(PURPOSE_HEADER) == purpose.value


async def test_the_reasoning_effort_reaches_the_wire_in_the_providers_vocabulary() -> None:
    recorder = Recorder()
    client = build_client(
        lambda _: httpx.Response(200, json=completion_payload()), recorder=recorder
    )

    await client.complete(chat(effort=ReasoningEffort.MAX))

    assert recorder.body()["reasoning_effort"] == "max"


async def test_the_configured_model_is_what_goes_on_the_wire() -> None:
    """§9.1: the model identifier is configuration, never hardcoded."""
    recorder = Recorder()
    client = build_client(
        lambda _: httpx.Response(200, json=completion_payload()), recorder=recorder
    )

    await client.complete(chat())

    assert recorder.body()["model"] == MODEL


async def test_tool_results_reach_the_wire_as_their_own_role() -> None:
    recorder = Recorder()
    client = build_client(
        lambda _: httpx.Response(200, json=completion_payload()), recorder=recorder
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
        lambda _: httpx.Response(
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
        lambda _: httpx.Response(200, json=completion_payload()), recorder=recorder
    )

    await client.complete(chat())

    assert recorder.header("authorization") == f"Bearer {API_KEY}"


async def test_the_credential_is_resolved_on_every_request_not_captured_once() -> None:
    """§9.3: resolved per request from a reference, so a rotation needs no deploy."""
    stored = [API_KEY]
    recorder = Recorder()
    client = build_client(
        lambda _: httpx.Response(200, json=completion_payload()),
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
    client = build_client(lambda _: httpx.Response(503, json={"error": "unavailable"}))

    with pytest.raises(ProviderError):
        await client.complete(chat())


async def test_a_four_hundred_is_not_a_transient_failure() -> None:
    """A malformed request is Eulen's bug, and queueing cannot resolve it.

    Counting it toward §20.5's breaker would trip the whole admission layer into a queued
    posture over something waiting will never fix.
    """
    client = build_client(lambda _: httpx.Response(400, json={"error": "bad request"}))

    with pytest.raises(ProviderRejectedRequestError) as raised:
        await client.complete(chat())
    assert not isinstance(raised.value, ProviderError)


async def test_a_rejected_credential_never_echoes_the_key_back() -> None:
    """§21.1: a provider that echoes a key inside its error must not propagate it."""
    client = build_client(
        lambda _: httpx.Response(401, json={"error": {"message": f"bad key {API_KEY}"}})
    )

    with pytest.raises(ProviderRejectedRequestError) as raised:
        await client.complete(chat())

    assert API_KEY not in str(raised.value)
    assert "INFERENCE_API_KEY" in str(raised.value)


def test_a_timeout_is_classified_as_a_transient_failure() -> None:
    assert isinstance(
        translate(openai.APITimeoutError(httpx.Request("POST", "http://x"))), ProviderTimeoutError
    )


def test_a_rate_limit_is_transient_rather_than_a_rejected_request() -> None:
    """429 is saturation on the provider's side, which §20.5 absorbs by queueing."""
    error = openai.RateLimitError(
        "rate limited",
        response=httpx.Response(429, request=httpx.Request("POST", "http://x")),
        body=None,
    )

    translated = translate(error)

    assert isinstance(translated, ProviderError)
    assert not isinstance(translated, ProviderRejectedRequestError)


def test_a_connection_that_dies_mid_response_is_transient_rather_than_raw() -> None:
    """`httpx` errors reach `translate` because the SDK does not wrap every one of them.

    A `RemoteProtocolError` is a transient provider failure like a refused connection, so
    it must not be mistaken for a rejected request — one is retried or queued, the other
    is deliberately not, and counting it as Eulen's fault would trip the breaker over the
    provider's dropped socket.
    """
    translated = translate(httpx.RemoteProtocolError("peer closed connection"))

    assert isinstance(translated, ProviderError)
    assert not isinstance(translated, (ProviderRejectedRequestError, ProviderTimeoutError))


def test_a_transport_timeout_that_escapes_the_sdk_is_still_a_timeout() -> None:
    assert isinstance(translate(httpx.ConnectTimeout("slow")), ProviderTimeoutError)


# --------------------------------------------------------------------- the probe ---


async def test_the_readiness_probe_reads_the_model_rather_than_generating() -> None:
    """§25.5 and §18.9 Group A: reachability, at no token cost."""
    recorder = Recorder()
    client = build_client(
        lambda _: httpx.Response(200, json={"id": MODEL, "object": "model"}),
        recorder=recorder,
    )

    await client.probe()

    assert recorder.last.method == "GET"
    assert recorder.last.url.path.endswith(f"/models/{MODEL}")


async def test_the_probe_refuses_when_no_provider_is_configured() -> None:
    client = build_client(base_url=None, model=None)

    with pytest.raises(InferenceNotConfiguredError):
        await client.probe()


# ------------------------------------------------------------ the classification ---


def _status(code: int) -> openai.APIStatusError:
    return openai.APIStatusError(
        f"status {code}",
        response=httpx.Response(code, request=httpx.Request("POST", "http://x")),
        body=None,
    )


@pytest.mark.parametrize(
    ("error", "expected", "rejected"),
    [
        (openai.APIConnectionError(request=httpx.Request("POST", "http://x")), "reached", False),
        (_status(403), "INFERENCE_API_KEY", True),
        (_status(404), "status 404", True),
        (_status(502), "status 502", False),
        (openai.APIError("odd", httpx.Request("POST", "http://x"), body=None), "failed", False),
        (RuntimeError("not the SDK's"), "failed", False),
    ],
    ids=["unreachable", "forbidden", "not-found", "bad-gateway", "sdk-other", "foreign"],
)
def test_every_failure_lands_on_one_side_of_the_transient_split(
    error: Exception, expected: str, rejected: bool
) -> None:
    """§20.5: a refusal the provider understood must never trip the breaker, and a
    transport failure must never be reported as the student's request being wrong."""
    translated = translate(error)

    assert isinstance(translated, ProviderRejectedRequestError if rejected else ProviderError)
    assert expected in str(translated)


def _refusal(
    status: int, body: object, *, headers: dict[str, str] | None = None
) -> openai.APIStatusError:
    """One 4xx as the SDK builds it, from the response and the envelope it parsed."""
    return openai.APIStatusError(
        f"status {status}",
        response=httpx.Response(
            status, request=httpx.Request("POST", "http://x"), headers=headers or {}
        ),
        body=body,
    )


def test_a_spending_limit_is_told_apart_from_a_malformed_request() -> None:
    """§20.5: the recorded production interruption was this refusal, and it had no name.

    The run that stopped at 121 of 504 turns (`eval/thinking/REPORT.md` §4a) arrived as the
    same class with the same message as a malformed parameter, differing only in an
    attribute nothing logged. An operator needs the two apart: one is a billing limit to
    raise, the other is a bug to fix.
    """
    translated = translate(
        _refusal(402, {"detail": "You have reached your user-set spending limit"})
    )

    assert isinstance(translated, ProviderRejectedRequestError)
    assert not isinstance(translated, ProviderError)
    assert translated.refusal is ProviderRefusal.QUOTA
    assert translated.status_code == 402
    assert "spending limit" in str(translated)


def test_a_context_overflow_is_classified_rather_than_left_generic() -> None:
    """The one refusal a student can act on, and so the one that crosses to a client code.

    A plain `400` is what both an overflow and a bad parameter arrive as, so the envelope is
    read as well as the status — `context_length_exceeded` is the code the route's own
    dialect uses for it. A `ProviderRejectedRequestError` still, so callers that branch on
    "the provider understood and refused" are unaffected.
    """
    translated = translate(
        _refusal(
            400,
            {
                "error": {
                    "code": "context_length_exceeded",
                    "type": "invalid_request_error",
                    "message": "This model's maximum context length is 1048576 tokens.",
                }
            },
        )
    )

    assert isinstance(translated, ContextWindowExceededError)
    assert translated.refusal is ProviderRefusal.CONTEXT_WINDOW
    assert translated.status_code == 400


async def test_the_turn_meets_the_context_overflow_as_its_own_client_code() -> None:
    """§26.3's additive code: an overflow is not a retryable provider failure.

    `provider_unavailable` tells a client to offer "try again", which is wrong here — the
    same prompt fails identically every time — and tells a student nothing they can do. The
    refusal reaches `chat.turn` as its own class, which maps it to the code whose copy asks
    them to shorten the message or start a new thread.
    """
    client = build_client(
        lambda _: httpx.Response(
            400,
            json={"error": {"message": "the prompt is too long for this model"}},
            request=httpx.Request("POST", "http://x"),
        )
    )

    with pytest.raises(ContextWindowExceededError):
        await client.complete(chat())


def test_a_refusal_keeps_the_providers_own_request_id() -> None:
    """A refusal has no completion body, so the header is the only handle on the call.

    Without it there is nothing that joins Eulen's log line to the provider's record of the
    same request, which is the whole of what a support question about a refusal needs.
    """
    translated = translate(_refusal(402, None, headers={"X-Request-Id": "req-9f2c"}))

    assert isinstance(translated, ProviderRejectedRequestError)
    assert translated.provider_request_id == "req-9f2c"


def test_a_refusal_never_carries_the_providers_own_text() -> None:
    """§21.1, §26.3: the envelope is read to classify and then dropped.

    A provider's refusal message can quote a credential or an internal identifier back, and
    what propagates from here is Eulen's own sentence about the cause.
    """
    translated = translate(
        _refusal(400, {"error": {"message": f"malformed request carrying {API_KEY}"}})
    )

    assert API_KEY not in str(translated)
    assert isinstance(translated, ProviderRejectedRequestError)
    assert translated.refusal is ProviderRefusal.REQUEST


def test_a_quota_named_by_wording_rather_than_by_status_is_still_a_quota() -> None:
    """A gateway in front of the model need not preserve the status it was told.

    `deepseek-harness` maps a refusal to its quota code on the status *or* the wording, and
    the wording half is what survives a proxy that rewrites a `402` into a `400`.
    """
    translated = translate(_refusal(400, {"error": {"message": "insufficient_quota"}}))

    assert isinstance(translated, ProviderRejectedRequestError)
    assert translated.refusal is ProviderRefusal.QUOTA


def test_a_credential_failure_outranks_whatever_its_body_says() -> None:
    """A `403` carrying account prose is a credential failure, and stays one.

    The order inside `_refusal_of` is the precedence rather than a series of independent
    tests, because an operator reading "insufficient balance" off a forbidden response would
    go looking at the bill instead of the key.
    """
    translated = translate(_refusal(403, {"error": {"message": "insufficient quota"}}))

    assert isinstance(translated, ProviderRejectedRequestError)
    assert translated.refusal is ProviderRefusal.CREDENTIAL
    assert "INFERENCE_API_KEY" in str(translated)


def test_an_unconfigured_client_names_no_sdk_and_no_model() -> None:
    client = build_client(base_url=None, model=None)

    with pytest.raises(InferenceNotConfiguredError):
        _ = client.sdk
    with pytest.raises(InferenceNotConfiguredError):
        _ = client.model


async def test_a_completion_with_no_choices_violates_the_wire_contract() -> None:
    payload = completion_payload()
    payload["choices"] = []
    client = build_client(lambda _: httpx.Response(200, json=payload))

    with pytest.raises(WireContractViolationError, match="no choices"):
        await client.complete(chat())


async def test_embedding_refuses_unconfigured_and_translates_a_provider_failure() -> None:
    with pytest.raises(InferenceNotConfiguredError):
        await build_client(base_url=None, model=None).embed(("a",), model="bge-m3")

    refusing = build_client(lambda _: httpx.Response(422, json={"detail": "too many"}))
    with pytest.raises(ProviderRejectedRequestError, match="status 422"):
        await refusing.embed(("a",), model="bge-m3")


# ------------------------------------- a timed-out request is never sent twice (§20.2) ---


def _counted(
    handler: Callable[[httpx.Request], Awaitable[httpx.Response]], timeout: float, retries: int
) -> tuple[InferenceClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    async def respond(request: httpx.Request) -> httpx.Response:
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
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    return client, seen


async def test_a_timed_out_request_is_not_retried() -> None:
    """The provider may still be generating a request the client gave up on, counted against
    its limit; a retry would put a second copy beside it, past the limit admission granted."""

    async def slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5.0)
        return httpx.Response(200, json=completion_payload())

    client, seen = _counted(slow, timeout=0.3, retries=2)
    started = asyncio.get_running_loop().time()

    with pytest.raises(ProviderTimeoutError):
        await client.complete(chat())

    assert len(seen) == 1
    assert asyncio.get_running_loop().time() - started < 2.0


async def test_a_busy_provider_is_still_retried_and_then_reported_as_busy() -> None:
    async def busy(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"detail": "Rate limited"}, headers={"retry-after-ms": "1"})

    client, seen = _counted(busy, timeout=5.0, retries=2)

    with pytest.raises(ProviderBusyError) as raised:
        await client.complete(chat())

    assert len(seen) == 3
    assert isinstance(raised.value, ProviderError), "still a transient failure to its caller"


def test_the_sdk_timeout_sits_above_the_outer_bound() -> None:
    client = build_client()
    assert client.transport_timeout > client.request_timeout
