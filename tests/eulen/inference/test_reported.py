"""`metered.reported` and `AdmissionController.retain`: what a call's outcome does to the
breaker, and when an abandoned call's slot comes back — against a real Redis (§29.3)."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from eulen.accounts.entitlements import QueuePriority
from eulen.accounts.ledger import Purpose
from eulen.data.redis import RedisConnection
from eulen.inference.admission import AdmissionController, BreakerState, Lease
from eulen.inference.client import (
    InferenceRequest,
    ProviderBusyError,
    ProviderError,
    ProviderTimeoutError,
)
from eulen.inference.metered import ABANDONED_DECODE_FLOOR, abandoned_hold, reported
from eulen.inference.reasoning import ReasoningEffort
from eulen.inference.wire import Message
from tests.eulen.inference.conftest import OUTPUT_CAPS, build_client

pytestmark = pytest.mark.usefixtures("redis")

REQUEST = InferenceRequest(
    messages=(Message.user("q"),), purpose=Purpose.ROUTER, effort=ReasoningEffort.LOW
)


def controller(redis: RedisConnection, *, threshold: int = 2) -> AdmissionController:
    return AdmissionController(
        redis,
        capacity=1,
        aging=timedelta(seconds=1),
        lease=timedelta(seconds=30),
        namespace=f"test-{uuid.uuid4().hex}",
        failure_threshold=threshold,
    )


async def test_busy_answers_never_open_the_breaker(redis: RedisConnection) -> None:
    """A `429` is the provider's backpressure. Counted as an outage, five of them closed all
    admission for a whole cooldown (the capacity simulation's throughput collapse)."""
    admission = controller(redis)
    client = build_client()
    for _ in range(5):
        with pytest.raises(ProviderBusyError):
            async with (
                admission.admit(QueuePriority.HIGHEST) as lease,
                reported(admission, client, lease, REQUEST),
            ):
                raise ProviderBusyError("busy")

    assert await admission.breaker_state() is BreakerState.CLOSED


async def test_provider_failures_still_open_it(redis: RedisConnection) -> None:
    admission = controller(redis)
    client = build_client()
    for _ in range(2):
        with pytest.raises(ProviderError):
            async with (
                admission.admit(QueuePriority.HIGHEST) as lease,
                reported(admission, client, lease, REQUEST),
            ):
                raise ProviderError("down")

    assert await admission.breaker_state() is BreakerState.OPEN


async def test_a_timed_out_call_keeps_its_slot_and_the_caller_does_not_wait(
    redis: RedisConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider may still be generating it: the slot is not handed on until it could no
    longer be, but the turn that gave up is not made to wait for that."""
    monkeypatch.setattr(
        "eulen.inference.metered.ABANDONED_DECODE_FLOOR", OUTPUT_CAPS[ReasoningEffort.LOW] / 1.0
    )
    admission = controller(redis, threshold=10)
    client = build_client()
    started = asyncio.get_running_loop().time()

    with pytest.raises(ProviderTimeoutError):
        async with (
            admission.admit(QueuePriority.HIGHEST) as lease,
            reported(admission, client, lease, REQUEST),
        ):
            raise ProviderTimeoutError("slow")

    assert asyncio.get_running_loop().time() - started < 0.5
    assert await admission.in_flight() == 1, "the abandoned call still holds its slot"
    for _ in range(100):
        if await admission.in_flight() == 0:
            break
        await asyncio.sleep(0.05)
    assert await admission.in_flight() == 0, "and gives it back once it could be done"


async def test_a_cancelled_call_keeps_its_slot_too(
    redis: RedisConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "eulen.inference.metered.ABANDONED_DECODE_FLOOR", OUTPUT_CAPS[ReasoningEffort.LOW] / 1.0
    )
    admission = controller(redis)
    client = build_client()
    entered = asyncio.Event()

    async def call() -> None:
        async with (
            admission.admit(QueuePriority.HIGHEST) as lease,
            reported(admission, client, lease, REQUEST),
        ):
            entered.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(call())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await admission.in_flight() == 1
    for _ in range(100):
        if await admission.in_flight() == 0:
            break
        await asyncio.sleep(0.05)
    assert await admission.in_flight() == 0


def test_the_hold_is_the_output_cap_at_the_decode_floor_less_the_time_already_run() -> None:
    client = build_client()
    bound = OUTPUT_CAPS[ReasoningEffort.LOW] / ABANDONED_DECODE_FLOOR
    fresh = _lease(admitted_at=datetime.now(UTC))
    older = _lease(admitted_at=datetime.now(UTC) - timedelta(seconds=bound / 2))
    expired = _lease(admitted_at=datetime.now(UTC) - timedelta(seconds=bound * 2))

    assert abandoned_hold(client, REQUEST, fresh) == pytest.approx(bound, abs=1.0)
    assert abandoned_hold(client, REQUEST, older) == pytest.approx(bound / 2, abs=1.0)
    assert abandoned_hold(client, REQUEST, expired) == 0.0


def _lease(*, admitted_at: datetime) -> Lease:
    return Lease(
        token=uuid.uuid4().hex,
        priority=QueuePriority.HIGHEST,
        queued=False,
        admitted_at=admitted_at,
    )


def test_an_abandoned_call_is_held_for_its_own_bound_not_its_rungs() -> None:
    """The router's tighter bound is what it could still be generating, so it is what its slot
    is kept for."""
    client = build_client()
    bounded = dataclasses.replace(REQUEST, max_output_tokens=OUTPUT_CAPS[ReasoningEffort.LOW] // 4)
    fresh = _lease(admitted_at=datetime.now(UTC))

    assert abandoned_hold(client, bounded, fresh) == pytest.approx(
        OUTPUT_CAPS[ReasoningEffort.LOW] // 4 / ABANDONED_DECODE_FLOOR, abs=1.0
    )
