"""Exactly-once accounting under a stop, and under a broker that stops answering (§18.5,
§18.6, §20.5).

Two defects meet here, and both are about a line that should exist and did not.

**A stopped stream could be charged twice.** The provider's stream is driven through an
eager pump (`chat.turn._racing_batches`), so its `usage` block — the last chunk it sends —
can already have been filed at the provider's own count when the turn hears about a stop.
`record_interrupted` then filed an estimate of the same tokens on top.

**A broken breaker could take the evidence with it.** `AdmissionController.record_*` is
bookkeeping about a call whose outcome is already known, so a broker error escaping it
replaced that outcome — and in `Turn.stream` it meant the billing line after the report
never ran at all, so the call's tokens were never filed.

The `Turn` here is built directly, over a stand-in for the metering it asks (`_Budget`):
nothing below opens a transaction or prices a call. The rest is real — the subscription, the
client, and a controller over a broker that fails on demand (`test_admission_degradation`), so
the outage is the same one those tests inject.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import cast

import pytest

from config import Environment, load_settings
from eulen.accounts.credits import CallClearance, CreditService, Recorded
from eulen.accounts.ledger import Purpose, Reservation
from eulen.accounts.metering import AbsorbedCause, Attribution
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice, default_catalog
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.data.engine import Database
from eulen.inference.client import (
    EmptyResponseError,
    InferenceClient,
    InferenceRequest,
    WireContractViolationError,
)
from eulen.inference.metered import Turn
from eulen.inference.structured import StructuredOutput
from eulen.inference.tokens import (
    REQUEST_FRAMING_TOKENS,
    THINKING_FRAMING_TOKENS,
    TOOLS_FRAMING_TOKENS,
    count_messages,
    count_tools,
)
from eulen.inference.tools import ToolDefinition, ToolRegistry, select_tools
from eulen.inference.wire import Message, serialise
from tests.eulen.inference.conftest import (
    build_client,
    chunk_payload,
    stream_response,
    usage_payload,
)
from tests.eulen.inference.test_admission_degradation import _controller, _Scripts

STREAM = [
    chunk_payload(delta={"content": "Newton"}),
    chunk_payload(delta={"content": " explained"}, finish_reason="stop"),
    chunk_payload(usage=usage_payload(prompt_tokens=900, completion_tokens=40)),
]
"""The provider's own order: content, the finish chunk, then the usage block last."""


def _request() -> InferenceRequest:
    return InferenceRequest(
        messages=(Message.user("what are Newton's laws?"),),
        purpose=Purpose.CHAT,
        effort="high",
    )


def _turn(
    client: InferenceClient, scripts: _Scripts | None = None, *, paused: bool = False
) -> Turn:
    """A turn over `_Budget`, whose database is a session nothing is read from."""
    return Turn(
        client=client,
        structured=StructuredOutput(client),
        admission=_controller(scripts if scripts is not None else _Scripts()),
        metering=cast("CreditService", _Budget(paused=paused)),
        database=cast("Database", SimpleNamespace(session=nullcontext)),
        subscription=Subscription(
            user_id=uuid.uuid4(), tier=Tier.PLUS, status=SubscriptionStatus.ACTIVE
        ),
        reservation=cast("Reservation", SimpleNamespace(id=uuid.uuid4())),
    )


class _Budget:
    """What a turn reads from metering here: its settings, a price, whether the provider's
    account is `paused` for the day, a call's clearance, and an absorbed budget that covers a
    structured call's retry."""

    settings = load_settings(Environment.TEST)

    def __init__(self, *, paused: bool = False) -> None:
        self.paused = paused
        self.fuse = self

    def model_account(self, model: str) -> str:
        return model

    async def closed(self, _account: str, _at: datetime) -> bool:
        return self.paused

    def model_price(self, at: datetime) -> ModelPrice:
        return default_catalog().model_price(
            ModelKey(provider="deepseek", model="deepseek-flash", service_tier="standard"), at
        )

    async def open_call(self, *_: object, **__: object) -> CallClearance:
        return CallClearance(allowed=True, exposure=uuid.uuid4())

    async def absorbed_remaining(self, *_: object) -> Decimal:
        return Decimal("Infinity")

    def price_calls(self, _reservation: object, calls: Sequence[Recorded]) -> list[SimpleNamespace]:
        return [SimpleNamespace(credits=Decimal(0)) for _ in calls]

    def predicted_output(self, _purpose: str, _level: str, *, cap: int, at: datetime) -> int:
        return cap


# ------------------------------------------------------------- the stop, exactly once ---


async def test_a_stream_whose_usage_arrived_is_charged_once() -> None:
    """The race §7.9's eager pump opened: the exact count is in hand, so the estimate is not
    filed on top of it."""
    turn = _turn(build_client(lambda _: stream_response(STREAM)))

    async for _ in turn.stream(_request()):
        pass
    turn.record_interrupted(
        Purpose.CHAT,
        input_tokens=850,
        output_tokens=40,
        started=datetime.now(UTC),
        reasoning_level="high",
    )

    assert [(call.input_tokens, call.output_tokens) for call in turn.calls] == [(900, 40)]
    assert not any(call.estimated for call in turn.calls)


async def test_a_stream_stopped_before_its_usage_arrived_is_charged_for_what_it_did() -> None:
    """The control: a stop that lands mid-answer reported nothing, and the estimate is the
    only evidence the work happened (§18.5)."""
    turn = _turn(build_client(lambda _: stream_response(STREAM)))
    produced = asyncio.Event()
    held = asyncio.Event()
    """The pump's own backpressure: what it is doing when the stop arrives."""

    async def pump() -> None:
        async for _ in turn.stream(_request()):
            produced.set()
            await held.wait()

    pumping = asyncio.create_task(pump())
    await produced.wait()
    pumping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pumping

    turn.record_interrupted(
        Purpose.CHAT,
        input_tokens=850,
        output_tokens=12,
        started=datetime.now(UTC),
        reasoning_level="high",
    )

    assert [(call.input_tokens, call.output_tokens) for call in turn.calls] == [(850, 12)]
    assert turn.calls[0].estimated


async def test_a_call_stopped_as_it_was_cleared_gives_its_clearance_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record of what it could cost may be written before the stop is heard. Its call never
    left, so the turn closes that record as one that cost nothing."""
    written: list[uuid.UUID] = []

    async def stopped(self: _Budget, *_: object, exposure: uuid.UUID, **__: object) -> None:
        written.append(exposure)
        raise asyncio.CancelledError

    monkeypatch.setattr(_Budget, "open_call", stopped)
    turn = _turn(build_client(lambda _: stream_response(STREAM)))

    with pytest.raises(asyncio.CancelledError):
        async for _ in turn.stream(_request()):
            pass

    assert turn.resolved == tuple(written) != ()
    assert not turn.unresolved


# --------------------------------------------------- the broker, and what it cannot take ---


async def test_a_broken_breaker_does_not_take_an_empty_responses_usage_with_it() -> None:
    """The provider answered nothing, and billed for it (§9.3, §18.9).

    `record_failure` runs before the usage is filed, so while it could raise, the broker's
    `ConnectionError` reached the caller in place of the `EmptyResponseError` the turn
    degrades on — and the call's tokens were never recorded, because the line after it
    never ran.
    """
    scripts = _Scripts()
    scripts.broken.add("record")
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=800, completion_tokens=700)),
            ]
        )
    )
    turn = _turn(client, scripts)

    with pytest.raises(EmptyResponseError) as failed:
        async for _ in turn.stream(_request()):
            pass  # pragma: no cover — the client raises before yielding an event

    [recorded] = turn.recorded
    assert recorded.attribution is Attribution.PLATFORM
    assert recorded.cause is AbsorbedCause.FAILED_ACTION
    assert (recorded.call.input_tokens, recorded.call.output_tokens) == (800, 700)
    assert failed.value.usage.input_tokens == 800


async def test_a_broken_breaker_does_not_take_a_broken_streams_estimate_with_it() -> None:
    """A stream that broke part-way is the other estimate `Turn.stream` files.

    Same order, same loss: the failure report ran first, and a broker error there ended the
    handler before `record_abandoned` was reached.
    """
    scripts = _Scripts()
    scripts.broken.add("record")
    client = build_client(
        lambda _: stream_response([chunk_payload(delta={"content": "half an ans"})])
    )
    turn = _turn(client, scripts)

    with pytest.raises(WireContractViolationError):
        async for _ in turn.stream(_request()):
            pass

    [recorded] = turn.recorded
    assert recorded.cause is AbsorbedCause.FAILED_ACTION
    assert recorded.call.estimated, "the output nobody counted is filed as an estimate"
    assert recorded.call.output_tokens > 0, "what the stream did deliver is filed"


# ------------------------------------------------- the abandon path is the hold's figure ---


async def test_an_abandoned_call_offering_tools_is_estimated_with_them() -> None:
    """§20.5's estimate is documented as "the prompt's estimate ... the figure the hold was
    sized from", and the hold's figure counts the tool array (§9.3).

    `_abandoned_call` is the second place a prompt is priced, and it is not the one the hold
    goes through, so the tool term can go missing from it while every held call still
    counts correctly. A tool-bearing action that times out is exactly the call whose bound
    this line exists to approximate, so the two must price the same prompt the same way.
    """
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="search_corpus",
            description="Search the student's own sources.",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        )
    )
    request = InferenceRequest(
        messages=(Message.user("what are Newton's laws?"),),
        purpose=Purpose.CHAT,
        effort="high",
        tools=select_tools(registry),
    )
    turn = _turn(build_client(lambda _: stream_response(STREAM)))

    turn.record_abandoned(request, started=datetime.now(UTC))

    [recorded] = turn.recorded
    budget = _Budget.settings.inference_attachment_byte_budget
    messages_only = count_messages(serialise(request.messages, attachment_byte_budget=budget))
    assert request.tool_payloads(), "the request must actually offer a tool"
    # At the bound, because nobody saw how the call ended: tools included, at the tolerance.
    framing = REQUEST_FRAMING_TOKENS + THINKING_FRAMING_TOKENS[request.effort]
    estimate = messages_only + TOOLS_FRAMING_TOKENS + count_tools(request.tool_payloads()) + framing
    assert recorded.call.input_tokens == input_bound(estimate)
    assert estimate > messages_only
