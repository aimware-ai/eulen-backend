"""The metered path: reserve, admit, call, settle — or release (§18.5, §18.6, §20.5).

Two of §29.2's non-optional tests land here in their Phase 5 form. The
**reservation-release** tests are the whole reason the release path is a `BaseException`
handler rather than an `except Exception`: a student is never left charged for work that
did not happen, and "did not happen" includes a cancelled turn as much as a failed one.

The plan's other named verification is here too — *"every model call appears in the ledger
with a correct `purpose` and settles against real `usage`"* — asserted against the real
`credit_ledger` row rather than against what the service returned.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import httpx2
import pytest
from pydantic import BaseModel
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts import ledger
from eulen.accounts.buckets import BucketEngine, Capacities
from eulen.accounts.cost_ceiling import ceiling_breakdown
from eulen.accounts.credits import CreditService, Recorded
from eulen.accounts.entitlements import QueuePriority, capacities_for
from eulen.accounts.errors import ApiError, ErrorCode
from eulen.accounts.events.activity import Activity
from eulen.accounts.events.tinybird import CostEvent, CostLedgerStream
from eulen.accounts.ledger import ComputePurpose, ModelCall, Purpose, Reservation
from eulen.accounts.metering import (
    AbsorbedCause,
    Action,
    Attribution,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
    LineKind,
    Pool,
    Window,
)
from eulen.accounts.models import User
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.reasoning import reasoning_levels
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.inference.admission import AdmissionController, BreakerState
from eulen.inference.client import (
    ContentDelta,
    FreeAllowanceSpentError,
    InferenceClient,
    InferenceError,
    InferenceRequest,
    ProviderBusyError,
    ProviderConnectionLostError,
    ProviderError,
    ProviderTimeoutError,
    StreamEvent,
    WireContractViolationError,
    attempt_failed,
)
from eulen.inference.metered import (
    CostCeilingReachedError,
    HoldExhaustedError,
    MeteredInference,
    request_bound,
    request_prediction,
)
from eulen.inference.structured import StructuredOutput
from eulen.inference.tokens import count_text
from eulen.inference.wire import Message
from tests.eulen.accounts.test_cost_ceiling import spent
from tests.eulen.inference.conftest import (
    Handler,
    Recorder,
    build_client,
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)
from tests.eulen.inference.test_admission import _open, controller

pytestmark = pytest.mark.usefixtures("database", "redis")


@pytest.fixture
def metering(
    api_settings: AppSettings, redis: RedisConnection, database: Database
) -> CreditService:
    """The metering service with an unconfigured analytics sink.

    Unconfigured deliberately, exactly as `tests/eulen/accounts/test_credits.py` builds
    it: §25.2's Tinybird append must never be able to fail a student's turn, so the settle
    path is exercised as it behaves when the sink is absent — which is also how a fresh
    deployment runs.
    """
    stream = CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
    return CreditService(
        api_settings, BucketEngine(redis), stream, database=database, overage_purchasable=True
    )


@pytest.fixture
async def student(database: Database) -> uuid.UUID:
    """A real account, because every metering table carries a foreign key to `users`.

    §4.2 puts an indexed, non-null `user_id` on every user-scoped table and the migrations
    make it a real constraint — so a synthetic id does not merely skip Phase 3, it fails
    the insert. Creating the row is the cheapest way to be honest about that.
    """
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


def subscription(user_id: uuid.UUID, tier: Tier = Tier.PLUS) -> Subscription:
    """The plan row a turn is metered against.

    Built rather than transitioned: what this module exercises is the settle path, and
    §19's transition machinery has its own tests.
    """
    return Subscription(user_id=user_id, tier=tier, status=SubscriptionStatus.ACTIVE)


def metered(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    handler: Handler | None = None,
    *,
    recorder: Recorder | None = None,
    admission: AdmissionController | None = None,
) -> MeteredInference:
    client = build_client(handler, recorder=recorder)
    return MeteredInference(
        database=database,
        metering=metering,
        admission=admission if admission is not None else controller(redis, capacity=4),
        client=client,
        structured=StructuredOutput(client),
    )


def chat(purpose: Purpose = Purpose.CHAT) -> InferenceRequest:
    return InferenceRequest(
        messages=(Message.user("question"),),
        purpose=purpose,
        effort="high",
    )


async def ledger_row(database: Database, reservation_id: uuid.UUID) -> CreditLedgerEntry:
    async with database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
        )
        row = found.scalars().one()
        session.expunge(row)
        return row


# ------------------------------------------------------------------- the happy path ---


async def test_a_completed_turn_settles_against_the_providers_own_usage(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """The plan's verification, asserted on the row rather than on a return value."""
    service = metered(
        database,
        redis,
        metering,
        lambda _: httpx.Response(
            200,
            json=completion_payload(prompt_tokens=1200, cached_tokens=200, completion_tokens=400),
        ),
    )
    plan = subscription(student)

    async with service.turn(plan, action=Action.REASONING_MESSAGE, reasoning_level="max") as turn:
        completion = await turn.complete(chat())
        reservation_id = turn.reservation.id

    assert completion.message.content == "answer"
    row = await ledger_row(database, reservation_id)
    assert row.status is LedgerStatus.SETTLED
    assert row.usage_input_tokens == 1000
    assert row.usage_cached_input_tokens == 200
    assert row.usage_output_tokens == 400
    assert row.settled_at is not None
    assert row.real_cost_usd is not None and row.real_cost_usd > 0


async def test_every_call_of_one_turn_settles_as_one_metered_action(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """§9.4 rule 2 and §18.6: an auxiliary call is billed to the turn that triggered it.

    This is what makes the charge exact rather than an allowance (§32.75): a turn that ran
    the router and then generated produces **one** `credit_ledger` row carrying
    both calls' tokens, and two Tinybird rows carrying the per-purpose split.
    """
    service = metered(
        database,
        redis,
        metering,
        lambda _: httpx.Response(
            200, json=completion_payload(prompt_tokens=100, completion_tokens=50)
        ),
    )
    plan = subscription(student)

    async with service.turn(plan, action=Action.REASONING_MESSAGE, reasoning_level="high") as turn:
        await turn.complete(chat(Purpose.ROUTER))
        await turn.complete(chat(Purpose.CHAT))
        await turn.complete(chat(Purpose.TITLE))
        recorded = turn.calls
        reservation_id = turn.reservation.id

    assert [call.purpose for call in recorded] == [
        Purpose.ROUTER,
        Purpose.CHAT,
        Purpose.TITLE,
    ]

    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == plan.user_id)
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].reservation_id == reservation_id
    assert rows[0].usage_input_tokens == 300
    assert rows[0].usage_output_tokens == 150


async def test_a_streamed_turn_records_its_usage_when_the_stream_reports_it(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    service = metered(
        database,
        redis,
        metering,
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "an"}),
                chunk_payload(delta={"content": "swer"}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=700, completion_tokens=300)),
            ]
        ),
    )
    plan = subscription(student)

    async with service.turn(plan, action=Action.REASONING_MESSAGE, reasoning_level="low") as turn:
        async for _ in turn.stream(chat()):
            pass
        reservation_id = turn.reservation.id

    row = await ledger_row(database, reservation_id)
    assert row.status is LedgerStatus.SETTLED
    assert row.usage_input_tokens == 700
    assert row.usage_output_tokens == 300


# ------------------------------------------------------- what the breaker hears (§20.5) ---


async def test_a_half_open_breaker_closes_at_the_streams_first_event(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """The probe's question is whether the provider answers. Waiting for a whole answer held
    capacity at one slot for as long as the probe took to finish (the capacity simulation's
    slow recovery)."""
    cooldown = timedelta(milliseconds=200)
    admission = controller(redis, capacity=4, failure_threshold=1, breaker_cooldown=cooldown)
    client = build_client(
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "an"}),
                chunk_payload(delta={"content": "swer"}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=7, completion_tokens=3)),
            ]
        )
    )
    service = MeteredInference(
        database=database,
        metering=metering,
        admission=admission,
        client=client,
        structured=StructuredOutput(client),
    )
    await _open(admission, 1)
    await asyncio.sleep(cooldown.total_seconds() * 1.5)

    seen: list[BreakerState] = []
    async with service.turn(
        subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="low"
    ) as turn:
        async for _ in turn.stream(chat()):
            seen.append(await admission.breaker_state())

    assert seen[0] is BreakerState.CLOSED


async def test_busy_answers_never_open_the_breaker(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """A `429` is the provider's backpressure, on the streamed path as on every other."""
    admission = controller(redis, capacity=4, failure_threshold=2)
    client = build_client(lambda _: httpx.Response(429, json={"detail": "Rate limited"}))
    service = MeteredInference(
        database=database,
        metering=metering,
        admission=admission,
        client=client,
        structured=StructuredOutput(client),
    )
    plan = subscription(student)

    for _ in range(3):
        with pytest.raises(ProviderBusyError):
            async with service.turn(
                plan, action=Action.REASONING_MESSAGE, reasoning_level="low"
            ) as turn:
                async for _ in turn.stream(chat()):
                    pass
    with pytest.raises(ProviderBusyError):
        async with service.turn(
            plan, action=Action.REASONING_MESSAGE, reasoning_level="low"
        ) as turn:
            await turn.complete(chat())

    assert await admission.breaker_state() is BreakerState.CLOSED


# ---------------------------------------------------------- reservation release (§29.2) ---


async def test_a_provider_failure_leaves_the_student_charged_for_nothing(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """§18.5, §20.5, and one of §29.2's tests that are not optional."""
    service = metered(
        database, redis, metering, lambda _: httpx.Response(503, json={"error": "down"})
    )
    plan = subscription(student)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(ProviderError):
        async with service.turn(
            plan, action=Action.REASONING_MESSAGE, reasoning_level="max"
        ) as turn:
            reservation_id = turn.reservation.id
            await turn.complete(chat())

    assert reservation_id is not None
    row = await ledger_row(database, reservation_id)
    assert row.status is LedgerStatus.RELEASED
    assert row.charged_credits == Decimal(0)


def _fails_then_answers(failures: int) -> Handler:
    remaining = [failures]

    def answer(_: httpx.Request) -> httpx.Response:
        if remaining[0] > 0:
            remaining[0] -= 1
            return httpx.Response(503, json={"error": "down"})
        return httpx.Response(
            200, json=completion_payload(prompt_tokens=100, cached_tokens=0, completion_tokens=50)
        )

    return answer


def _retrying(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    handler: Handler,
    monkeypatch: pytest.MonkeyPatch,
) -> MeteredInference:
    monkeypatch.setattr("eulen.inference.client._retry_delay", lambda *_: 0.0)
    client = build_client(handler, max_retries=2)
    return MeteredInference(
        database=database,
        metering=metering,
        admission=controller(redis, capacity=4),
        client=client,
        structured=StructuredOutput(client),
    )


async def test_a_server_error_that_is_retried_files_its_input_as_eulens_own(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§32.109: whether a `5xx` is billed is unknown, so the ledger cannot have a hole for it."""
    service = _retrying(database, redis, metering, _fails_then_answers(1), monkeypatch)

    async with service.turn(
        subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="max"
    ) as turn:
        reservation_id = turn.reservation.id
        await turn.complete(chat())

    lines = await ledger_lines(database, reservation_id)
    filed = [line for line in lines if line.attribution is Attribution.PLATFORM]
    student_lines = [line for line in lines if line.attribution is Attribution.STUDENT]
    assert len(filed) == 1
    assert filed[0].estimated
    assert (filed[0].input_tokens or 0) > 0
    assert filed[0].output_tokens == 0
    assert filed[0].cause is AbsorbedCause.FAILED_ACTION
    assert len(student_lines) == 1
    assert student_lines[0].input_tokens == 100


async def test_every_attempt_a_server_error_ends_is_filed_and_the_student_pays_for_none(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _retrying(database, redis, metering, _fails_then_answers(9), monkeypatch)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(ProviderError):
        async with service.turn(
            subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="max"
        ) as turn:
            reservation_id = turn.reservation.id
            await turn.complete(chat())

    assert reservation_id is not None
    row = await ledger_row(database, reservation_id)
    assert row.status is LedgerStatus.RELEASED
    assert row.charged_credits == Decimal(0)
    lines = await ledger_lines(database, reservation_id)
    assert len(lines) == 3, "the first send and both retries"
    assert all(line.estimated and line.output_tokens == 0 for line in lines)


async def test_a_refusal_is_not_filed_because_nothing_ran(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _retrying(
        database,
        redis,
        metering,
        lambda _: httpx.Response(400, json={"error": {"message": "invalid"}}),
        monkeypatch,
    )
    reservation_id: uuid.UUID | None = None

    with pytest.raises(InferenceError):
        async with service.turn(
            subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="max"
        ) as turn:
            reservation_id = turn.reservation.id
            await turn.complete(chat())

    assert reservation_id is not None
    assert await ledger_lines(database, reservation_id) == []


async def test_a_stream_files_the_attempts_a_server_error_ended(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _retrying(database, redis, metering, _fails_then_answers(9), monkeypatch)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(ProviderError):
        async with service.turn(
            subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="max"
        ) as turn:
            reservation_id = turn.reservation.id
            async for _ in turn.stream(chat()):
                pass

    assert reservation_id is not None
    lines = await ledger_lines(database, reservation_id)
    assert len(lines) == 3
    assert all(line.estimated and line.output_tokens == 0 for line in lines)
    assert attempt_failed.get() is None, "the stream leaves nothing behind for the next call"


async def ledger_lines(database: Database, reservation_id: uuid.UUID) -> list[LedgerLine]:
    async with database.session() as session:
        found = await session.execute(
            select(LedgerLine).where(LedgerLine.reservation_id == reservation_id)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
        return rows


async def _abandon(self: InferenceClient, request: InferenceRequest, **_kwargs: object) -> None:
    """A call that never came back — the injection both non-streamed tests use."""
    raise ProviderTimeoutError("the provider did not answer in time")


async def test_an_abandoned_call_is_recorded_as_a_platform_estimate(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**The one outcome this backend can neither observe nor rule out, and the ledger line
    that says so.**

    A timed-out request may have been generated and billed in full: the provider keeps going
    after the connection closes, which is exactly what `abandoned_hold` assumes when it keeps
    the admission slot rather than handing it on. The cost side had no equivalent, so a
    provider invoice could name a call this backend held no record of making — and §25.2's
    ledger is meant to be the complete record of what was spent.

    Filed at the request's own bound, attributed to Eulen, flagged `estimated`, and the student
    charged nothing for it.
    """
    service = metered(database, redis, metering)
    plan = subscription(student)
    monkeypatch.setattr(InferenceClient, "complete", _abandon)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(ProviderTimeoutError):
        async with service.turn(
            plan, action=Action.REASONING_MESSAGE, reasoning_level="max"
        ) as turn:
            reservation_id = turn.reservation.id
            await turn.complete(chat())

    assert reservation_id is not None
    row = await ledger_row(database, reservation_id)
    assert row.status is LedgerStatus.RELEASED
    assert row.charged_credits == Decimal(0)
    [line] = await ledger_lines(database, reservation_id)
    assert line.kind is LineKind.MODEL_CALL
    assert line.attribution is Attribution.PLATFORM
    assert line.cause is AbsorbedCause.FAILED_ACTION
    assert line.estimated is True
    assert line.credits > 0
    assert line.input_tokens is not None and line.input_tokens > 0
    # The **full output cap**, not zero: the estimate assumes the worst case for the one case
    # that cannot be measured, in the direction the absorbed budget is sized for.
    assert line.output_tokens == service.client.max_output_tokens("high")


async def test_an_abandoned_structured_call_is_recorded_too(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other non-streamed path: §9.6's structured call is abandoned the same way, and
    `parse`'s own docstring claims every attempt the provider billed is recorded."""

    async def abandon(self: StructuredOutput, *_args: object, **_kwargs: object) -> None:
        raise ProviderTimeoutError("the provider did not answer in time")

    service = metered(database, redis, metering)
    plan = subscription(student)
    monkeypatch.setattr(StructuredOutput, "parse", abandon)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(ProviderTimeoutError):
        async with service.turn(
            plan, action=Action.REASONING_MESSAGE, reasoning_level="max"
        ) as turn:
            reservation_id = turn.reservation.id
            await turn.parse(chat(), Decision)

    assert reservation_id is not None
    row = await ledger_row(database, reservation_id)
    assert row.status is LedgerStatus.RELEASED
    assert row.charged_credits == Decimal(0)
    [line] = await ledger_lines(database, reservation_id)
    assert line.attribution is Attribution.PLATFORM
    assert line.cause is AbsorbedCause.FAILED_ACTION
    assert line.estimated is True


async def test_a_structured_call_cancelled_while_queued_records_nothing(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """A call that never left the queue cannot have been billed, so nothing is filed.

    `admit` withdraws a waiting request rather than sending it (§20.2's `_ABANDON`), so the
    provider saw no request and its invoice will carry no line. `parse` filed the request's
    full bound here all the same, charging Eulen for a call nobody made; the dispatch flag
    inside the admitted block separates waiting from execution, exactly as `complete` does.
    """
    admission = controller(redis, capacity=1)
    service = metered(database, redis, metering, admission=admission)
    plan = subscription(student)

    async with service.turn(plan, action=Action.REASONING_MESSAGE, reasoning_level="max") as turn:
        # The controller's only slot, held for real: what makes the call below genuinely wait.
        async with admission.admit(QueuePriority.PRIORITY):
            queued = asyncio.Event()

            async def announce_queued() -> None:
                queued.set()

            call = asyncio.create_task(turn.parse(chat(), Decision, on_queued=announce_queued))
            await asyncio.wait_for(queued.wait(), timeout=20)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call

        assert turn.recorded == ()


async def test_a_broken_stream_records_the_prompt_and_the_tokens_that_arrived(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream that broke part-way is a *different* unknown, and the estimate says so.

    The prompt was certainly sent and the tokens that arrived were certainly generated, so
    those are what is filed — the request's own input estimate and the output actually
    yielded — rather than the full output cap. The student pays nothing either way; what this
    buys is that Eulen's cost of a broken stream is on the ledger instead of only on the
    provider's invoice.
    """
    sent = "Enthalpy is the heat content"

    async def broken(
        self: InferenceClient, request: InferenceRequest, **_kwargs: object
    ) -> AsyncIterator[StreamEvent]:
        yield ContentDelta(text="Enthalpy is ")
        yield ContentDelta(text="the heat content")
        raise ProviderError("the stream dropped")

    service = metered(database, redis, metering)
    plan = subscription(student)
    monkeypatch.setattr(InferenceClient, "stream", broken)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(ProviderError):
        async with service.turn(
            plan, action=Action.REASONING_MESSAGE, reasoning_level="low"
        ) as turn:
            reservation_id = turn.reservation.id
            async for _ in turn.stream(chat()):
                pass

    assert reservation_id is not None
    row = await ledger_row(database, reservation_id)
    assert row.status is LedgerStatus.RELEASED
    assert row.charged_credits == Decimal(0)
    [line] = await ledger_lines(database, reservation_id)
    assert line.attribution is Attribution.PLATFORM
    assert line.cause is AbsorbedCause.FAILED_ACTION
    assert line.estimated is True
    assert line.output_tokens == count_text(sent)


async def test_a_cancelled_turn_releases_its_reservation_too(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """ "A cancelled or failed generation" (§18.5) — the cancelled half.

    A student who closed the tab is exactly the case the rule names, and it arrives as a
    `BaseException` rather than an `Exception`, which is why the release path catches one.
    """
    service = metered(database, redis, metering)
    plan = subscription(student)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(asyncio_cancelled_error()):
        async with service.turn(
            plan, action=Action.REASONING_MESSAGE, reasoning_level="low"
        ) as turn:
            reservation_id = turn.reservation.id
            raise asyncio_cancelled_error()

    assert reservation_id is not None
    row = await ledger_row(database, reservation_id)
    assert row.status is LedgerStatus.RELEASED


def asyncio_cancelled_error() -> type[BaseException]:
    """`CancelledError` as a value, so the test reads as the case it is exercising."""
    import asyncio

    return asyncio.CancelledError


async def test_a_released_turn_returns_its_credits_to_the_bucket(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """The refund half: the balance a failed turn debited comes back."""
    service = metered(
        database, redis, metering, lambda _: httpx.Response(503, json={"error": "down"})
    )
    plan = subscription(student)

    async with database.session() as session:
        before = await metering.usage(session, plan, datetime.now(UTC))

    with pytest.raises(ProviderError):
        async with service.turn(
            plan, action=Action.REASONING_MESSAGE, reasoning_level="max"
        ) as turn:
            await turn.complete(chat())

    async with database.session() as session:
        after = await metering.usage(session, plan, datetime.now(UTC))

    assert after.general.remaining_5h >= before.general.remaining_5h - Decimal("0.001")


# ---------------------------------------------------------------- refusals before work ---


async def test_a_tier_gate_refuses_before_any_provider_call(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """§5.3 and §18.8: a tier gate is not a usage block, and it costs no model call."""
    recorder = Recorder()
    service = metered(database, redis, metering, recorder=recorder)
    plan = subscription(student, Tier.IDLE)

    with pytest.raises(ApiError) as raised:
        async with service.turn(plan, action=Action.DEEP_RESEARCH):
            pytest.fail("an unentitled action must never open a turn")

    assert raised.value.code is ErrorCode.NOT_ENTITLED
    assert recorder.requests == []


async def test_an_exhausted_window_refuses_with_the_facts_the_block_must_carry(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    api_settings: AppSettings,
    student: uuid.UUID,
) -> None:
    """§18.8: never a generic error, and never a cliff without a reset instant."""
    recorder = Recorder()
    service = metered(database, redis, metering, recorder=recorder)
    plan = subscription(student, Tier.IDLE)

    capacities: Capacities = capacities_for(api_settings, Tier.IDLE, Pool.GENERAL)
    async with database.session() as session:
        await BucketEngine(redis).spend(
            session,
            plan.user_id,
            pool=Pool.GENERAL,
            cost=capacities.five_hour,
            capacities=capacities,
            now=datetime.now(UTC),
        )

    with pytest.raises(ApiError) as raised:
        async with service.turn(plan, action=Action.REASONING_MESSAGE, reasoning_level="low"):
            pytest.fail("an exhausted window must never open a turn")

    error = raised.value
    assert error.code is ErrorCode.WINDOW_EXHAUSTED
    assert error.details is not None
    assert error.details["pool"] == Pool.GENERAL.value
    assert error.details["binding_window"] in {Window.FIVE_HOURS.value, Window.FIVE_DAYS.value}
    assert error.details["reset_at"] is not None
    assert recorder.requests == []


# ------------------------------------------------- the structured path, metered (§9.6) ---


class Decision(BaseModel):
    """A response model the shape §9.6's classifiers actually use."""

    needs_grounding: bool


async def test_a_structured_call_is_attributed_to_the_turn_that_made_it(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """§9.4 rule 2: the router descends from a turn, so it settles against that turn."""
    service = metered(
        database,
        redis,
        metering,
        lambda _: httpx.Response(
            200,
            json=completion_payload(
                content='{"needs_grounding": true}', prompt_tokens=90, completion_tokens=10
            ),
        ),
    )
    plan = subscription(student)

    async with service.turn(plan, action=Action.REASONING_MESSAGE, reasoning_level="low") as turn:
        result = await turn.parse(chat(Purpose.ROUTER), Decision)
        reservation_id = turn.reservation.id

    assert result.value.needs_grounding is True
    row = await ledger_row(database, reservation_id)
    assert row.usage_input_tokens == 90
    assert row.usage_output_tokens == 10


async def test_a_discarded_attempt_is_platform_cost_and_never_the_students(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """§18.9 Group B, end to end.

    The first attempt validated to nothing, so its tokens are held apart from the turn's: the
    ledger row carries only the accepted call, and the discarded one reaches the cost stream
    with no student attached.
    """
    attempts: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(
                200,
                json=completion_payload(
                    content='{"needs_grounding": "not a boolean"}',
                    prompt_tokens=500,
                    completion_tokens=50,
                ),
            )
        return httpx.Response(
            200,
            json=completion_payload(
                content='{"needs_grounding": false}', prompt_tokens=80, completion_tokens=5
            ),
        )

    service = metered(database, redis, metering, respond)
    plan = subscription(student)

    async with service.turn(plan, action=Action.REASONING_MESSAGE, reasoning_level="low") as turn:
        result = await turn.parse(chat(Purpose.ROUTER), Decision)
        platform = [r for r in turn.recorded if r.attribution is Attribution.PLATFORM]
        reservation_id = turn.reservation.id

    assert result.discarded[0].input_tokens == 500
    assert [r.call.input_tokens for r in platform] == [500]
    assert {r.cause for r in platform} == {AbsorbedCause.STRUCTURED_RETRY}

    row = await ledger_row(database, reservation_id)
    assert row.usage_input_tokens == 80, "the student pays for the accepted call only"
    assert row.usage_output_tokens == 5


async def test_a_discarded_attempt_is_recorded_before_a_retry_that_fails(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """The retry after an invalid answer is a second trip to a provider that can fail.

    When it does, the `ProviderError` escapes as itself — that is what the caller degrades
    on — and it carries no usage. Reading `StructuredOutputError.discarded` is what used to
    keep §18.9 Group B's cost on the ledger, and on this path there is no such error to
    read: the first attempt's tokens were billed and went unrecorded, so the provider's
    invoice named a call the register could not.
    """

    attempts: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(
                200,
                json=completion_payload(
                    content='{"needs_grounding": "not a boolean"}',
                    prompt_tokens=500,
                    completion_tokens=50,
                ),
            )
        return httpx.Response(503, json={"error": "down"})

    service = metered(database, redis, metering, respond)
    plan = subscription(student)
    reservation = await _reserved(database, metering, plan, Action.REASONING_MESSAGE)
    recorded: tuple[Recorded, ...] = ()

    with pytest.raises(ProviderError):
        async with service.adopt(plan, reservation) as turn:
            try:
                await turn.parse(chat(Purpose.ROUTER), Decision)
            except ProviderError:
                recorded = turn.recorded
                raise

    platform = [entry for entry in recorded if entry.attribution is Attribution.PLATFORM]
    assert [entry.cause for entry in platform] == [
        AbsorbedCause.STRUCTURED_RETRY,
        AbsorbedCause.FAILED_ACTION,
    ]
    assert platform[0].call.input_tokens == 500, "the attempt the provider answered and billed"
    assert platform[1].call.estimated, "the retry a 5xx ended, filed at its input (§32.109)"
    assert platform[1].call.output_tokens == 0
    assert (await ledger_row(database, reservation.id)).status is LedgerStatus.RELEASED


async def test_a_structured_call_that_fails_releases_the_turn(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    service = metered(
        database, redis, metering, lambda _: httpx.Response(503, json={"error": "down"})
    )
    plan = subscription(student)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(ProviderError):
        async with service.turn(
            plan, action=Action.REASONING_MESSAGE, reasoning_level="low"
        ) as turn:
            reservation_id = turn.reservation.id
            await turn.parse(chat(Purpose.ROUTER), Decision)

    assert reservation_id is not None
    assert (await ledger_row(database, reservation_id)).status is LedgerStatus.RELEASED


async def test_a_stream_that_fails_midway_releases_the_turn(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """A stream that never reports usage cannot be settled, so nothing is charged.

    §9.3 makes a missing usage block a contract violation, and §20.5 makes the honest
    outcome a released reservation rather than a turn that settled against zero.
    """
    service = metered(
        database,
        redis,
        metering,
        lambda _: stream_response(
            [chunk_payload(delta={"content": "half an ans"}, finish_reason="stop")]
        ),
    )
    plan = subscription(student)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(WireContractViolationError):
        async with service.turn(
            plan, action=Action.REASONING_MESSAGE, reasoning_level="low"
        ) as turn:
            reservation_id = turn.reservation.id
            async for _ in turn.stream(chat()):
                pass

    assert reservation_id is not None
    assert (await ledger_row(database, reservation_id)).status is LedgerStatus.RELEASED


# -------------------------------------------------- §18.9 Group A: no triggering turn ---


async def test_a_platform_call_reaches_the_stream_and_no_bucket(
    database: Database,
    redis: RedisConnection,
    api_settings: AppSettings,
) -> None:
    """§18.9 Group A's one shape: no reservation, no subscription, no student.

    The weekly recap's phrasing call (§17.3) and a readiness probe against the inference
    endpoint (§25.5) are the two concrete cases. Neither can go through `turn` or
    `attributed` — both take a `Subscription` and a `Reservation`, and synthesising one
    would be inventing a student, which is what the founder attribution rule forbids in the
    other direction.
    """
    recorded: list[CostEvent] = []

    class _Capturing(CostLedgerStream):
        async def record(self, *events: CostEvent) -> bool:
            recorded.extend(events)
            return True

    capturing = _Capturing(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
    service = metered(
        database,
        redis,
        CreditService(
            api_settings,
            BucketEngine(redis),
            capturing,
            database=database,
            overage_purchasable=False,
        ),
        lambda _: httpx.Response(
            200, json=completion_payload(prompt_tokens=11, completion_tokens=5)
        ),
    )

    async with service.platform() as work:
        completion = await work.complete(chat(Purpose.AGENT_TASK))

    assert completion.usage.output_tokens == 5
    assert len(recorded) == 1
    assert recorded[0].user_id is None
    assert recorded[0].reservation_id is None
    assert recorded[0].action is None
    assert recorded[0].purpose == Purpose.AGENT_TASK.value
    # `product`, because this is the request-path enum's default and a Group A call is
    # still Eulen's own product cost — §32.72's development activities are a different
    # axis entirely.
    assert recorded[0].activity is Activity.PRODUCT


async def test_a_failed_platform_call_records_nothing_and_raises(
    database: Database, redis: RedisConnection, metering: CreditService
) -> None:
    """A recap that could not be phrased is silence, which is §17.3's own default — but the
    caller is told, so it does not store an empty one."""
    service = metered(
        database, redis, metering, lambda _: httpx.Response(503, json={"error": "down"})
    )

    with pytest.raises(ProviderError):
        async with service.platform() as work:
            await work.complete(chat(Purpose.AGENT_TASK))


async def test_a_substituted_model_is_charged_at_the_requested_rate_and_flagged(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """A provider that served a model the catalog does not price is charged at the rate of
    the model Eulen asked for, and the line says so (§18.3) — the invoice reconciliation
    reads the flag, so a substitution is found rather than silently mispriced."""

    def substituted(_: httpx.Request) -> httpx.Response:
        payload = completion_payload(prompt_tokens=1000, cached_tokens=0, completion_tokens=500)
        payload["model"] = "someone-else/an-uncatalogued-model"
        return httpx.Response(200, json=payload)

    plan = subscription(student)
    service = metered(database, redis, metering, substituted)
    async with service.turn(plan, action=Action.REASONING_MESSAGE, reasoning_level="max") as turn:
        await turn.complete(chat())
        reservation_id = turn.reservation.id

    async with database.session() as session:
        [line] = (
            (
                await session.execute(
                    select(LedgerLine).where(LedgerLine.reservation_id == reservation_id)
                )
            )
            .scalars()
            .all()
        )
    requested = metering.model_price(datetime.now(UTC))
    assert line.model_served == "someone-else/an-uncatalogued-model"
    assert line.served_model_priced is False
    assert line.price_version == requested.version
    assert line.usd == requested.cost_usd(input_tokens=1000, output_tokens=500)


# ---------------------------------------------- stepped actions: one step at a time (§12.3) ---


async def _held(
    database: Database,
    metering: CreditService,
    plan: Subscription,
    *,
    action: Action,
    hold: Decimal,
) -> Reservation:
    admission = await metering.reserve(plan, action=action, now=datetime.now(UTC), hold=hold)
    assert admission.reservation is not None
    return admission.reservation


def _answered() -> Handler:
    return lambda _: httpx.Response(
        200, json=completion_payload(prompt_tokens=100, cached_tokens=0, completion_tokens=50)
    )


async def test_a_step_its_hold_cannot_cover_tops_the_hold_up_first(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """Deep Research holds each step's prediction just before it runs (§12.5, §32.108): an
    action opened on a one-credit hold makes its call only after the hold has grown to cover
    it."""
    plan = subscription(student, Tier.MAX)
    service = metered(database, redis, metering, _answered())
    reservation = await _held(
        database, metering, plan, action=Action.DEEP_RESEARCH, hold=Decimal(1)
    )

    async with service.adopt(plan, reservation) as turn:
        turn.enable_steps(protected=Decimal(0))
        predicted = request_prediction(metering, service.client, chat(), datetime.now(UTC))
        await turn.complete(chat())
        held = turn.reservation.credits

    assert held >= predicted > Decimal(1)
    row = await ledger_row(database, reservation.id)
    assert row.status is LedgerStatus.SETTLED
    assert row.held_credits == held


async def test_a_step_the_window_cannot_hold_is_never_made(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """A step that cannot be held ends the steps there — before the call, never mid-call —
    and the action's own report is what still runs (`eulen.agent.deep_research`)."""
    plan = subscription(student, Tier.MAX)
    five_hour = capacities_for(metering.settings, Tier.MAX, Pool.GENERAL).five_hour
    await _held(
        database,
        metering,
        plan,
        action=Action.ATTACHMENT_PROCESSING,
        hold=Decimal(str(five_hour)) - Decimal(1),
    )
    recorder = Recorder()
    service = metered(database, redis, metering, _answered(), recorder=recorder)
    reservation = await _held(
        database, metering, plan, action=Action.DEEP_RESEARCH, hold=Decimal(1)
    )

    with pytest.raises(HoldExhaustedError):
        async with service.adopt(plan, reservation) as turn:
            turn.enable_steps(protected=Decimal(0))
            await turn.complete(chat())

    assert recorder.requests == []
    assert (await ledger_row(database, reservation.id)).status is LedgerStatus.RELEASED


async def test_what_is_kept_for_the_report_is_not_spent_by_the_steps_before_it(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """The report's synthesis is held from the start and set aside (§12.5): a step whose
    bound the whole hold would cover still tops up, because the protected part is not its
    to spend."""
    plan = subscription(student, Tier.MAX)
    service = metered(database, redis, metering, _answered())
    predicted = request_prediction(metering, service.client, chat(), datetime.now(UTC))
    hold = hold_credits(usd_of(predicted)) + Decimal(1)
    reservation = await _held(database, metering, plan, action=Action.DEEP_RESEARCH, hold=hold)

    async with service.adopt(plan, reservation) as turn:
        turn.enable_steps(protected=hold)
        await turn.complete(chat())
        assert turn.reservation.credits >= hold + predicted


class _Together:
    """Answers each chat request only when the test says so, so calls overlap by arrangement."""

    def __init__(self, *questions: str) -> None:
        self.arrived = {question: asyncio.Event() for question in questions}
        self.released = {question: asyncio.Event() for question in questions}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        question = json.loads(request.content)["messages"][-1]["content"].split()[0]
        self.arrived[question].set()
        await asyncio.wait_for(self.released[question].wait(), timeout=20)
        return httpx.Response(
            200, json=completion_payload(prompt_tokens=100, cached_tokens=0, completion_tokens=50)
        )


def _asking(question: str) -> InferenceRequest:
    return InferenceRequest(
        messages=(Message.user(question),), purpose=Purpose.DEEP_RESEARCH_ROUND, effort="high"
    )


async def test_steps_in_flight_together_are_each_held_for(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """Deep Research runs its tasks side by side (§12.3). A call in flight has cost nothing yet,
    so a second one sized from what is *spent* would be told the first one's credits are free."""
    plan = subscription(student, Tier.MAX)
    provider = _Together("first", "second")
    service = metered(database, redis, metering, provider)
    reservation = await _held(
        database, metering, plan, action=Action.DEEP_RESEARCH, hold=Decimal(1)
    )
    requests = (_asking("first"), _asking("second"))
    needed = sum(
        request_prediction(metering, service.client, request, datetime.now(UTC))
        for request in requests
    )

    async with service.adopt(plan, reservation) as turn:
        turn.enable_steps(protected=Decimal(0))
        async with asyncio.TaskGroup() as both:
            for request in requests:
                both.create_task(turn.complete(request))
            for arrived in provider.arrived.values():
                await asyncio.wait_for(arrived.wait(), timeout=20)
            assert turn.reservation.credits >= needed
            for released in provider.released.values():
                released.set()

    row = await ledger_row(database, reservation.id)
    assert row.status is LedgerStatus.SETTLED
    assert row.held_credits == turn.reservation.credits
    assert len(turn.calls) == 2


async def test_a_call_closes_its_own_exposure_whatever_order_calls_report_in(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """The ceiling counts a call in flight at its own worst case (§32.108). A short call that
    reports before a long one must not close the long one's."""
    plan = subscription(student, Tier.MAX)
    provider = _Together("long", "short")
    service = metered(database, redis, metering, provider)
    reservation = await _held(
        database, metering, plan, action=Action.DEEP_RESEARCH, hold=Decimal(1)
    )

    async with service.adopt(plan, reservation) as turn:
        turn.enable_steps(protected=Decimal(0))
        long = asyncio.create_task(turn.complete(_asking("long " + "passage " * 4_000)))
        await asyncio.wait_for(provider.arrived["long"].wait(), timeout=20)
        [exposure_of_long] = turn.unresolved
        short = asyncio.create_task(turn.complete(_asking("short")))
        await asyncio.wait_for(provider.arrived["short"].wait(), timeout=20)

        provider.released["short"].set()
        await short
        assert list(turn.unresolved) == [exposure_of_long]

        provider.released["long"].set()
        await long
        assert not turn.unresolved


async def test_calls_recorded_together_are_each_written_once(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    plan = subscription(student, Tier.MAX)
    service = metered(database, redis, metering, _answered())
    reservation = await _held(
        database, metering, plan, action=Action.DEEP_RESEARCH, hold=Decimal(1)
    )

    async with service.adopt(plan, reservation) as turn:
        turn.enable_write_ahead()
        turn.enable_steps(protected=Decimal(0))
        await asyncio.gather(*(turn.complete(_asking(f"q{n}")) for n in range(4)))
        async with database.session() as session:
            found = await session.execute(
                select(LedgerLine.step_key).where(LedgerLine.reservation_id == reservation.id)
            )
            written = list(found.scalars().all())
        assert len(written) == 4
        assert set(written) == {call.step_key for call in turn.calls}
        assert turn.resolved == ()


async def test_a_resumed_actions_first_step_is_held_for(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """A resumed action counts its steps from one again. Named by that count alone, its first
    hold was the one the attempt before it had already landed, and extended nothing."""
    plan = subscription(student, Tier.MAX)
    service = metered(database, redis, metering, _answered())
    reservation = await _held(
        database, metering, plan, action=Action.DEEP_RESEARCH, hold=Decimal(1)
    )
    predicted = request_prediction(metering, service.client, chat(), datetime.now(UTC))

    # Left open, as a worker that died leaves it.
    first = service.open(plan, reservation)
    first.enable_steps(protected=Decimal(0))
    await first.complete(chat())
    held = first.reservation

    async with service.adopt(plan, held) as second:
        # All of what the first attempt held is spoken for, so this step needs its own.
        second.enable_write_ahead(carried=held.credits)
        second.enable_steps(protected=Decimal(0))
        await second.complete(chat())
        grown = second.reservation.credits

    assert grown >= held.credits + predicted


# --------------------------------------------------- the per-call ceiling (§32.108) ---

EMBEDDING_MODEL = "qwen/qwen3-embedding-4b"


async def _at_the_ceiling(
    database: Database, metering: CreditService, student: uuid.UUID, room: Decimal
) -> None:
    """Fill the student's 31 days with cost, leaving exactly `room` credits."""
    now = datetime.now(UTC)
    cap = ceiling_breakdown(
        metering.settings, Tier.PLUS, metering.model_price(now)
    ).usage_cap_credits
    await spent(database, student, cap - room, at=now)


async def test_a_call_the_ceiling_cannot_hold_never_reaches_the_provider(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    # Room for the turn's hold, so it opens, and not for what its call could cost at worst.
    hold = metering.turn_hold("high", datetime.now(UTC))
    await _at_the_ceiling(database, metering, student, hold)
    recorder = Recorder()
    service = metered(database, redis, metering, _answered(), recorder=recorder)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(CostCeilingReachedError):
        async with service.turn(
            subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="high"
        ) as turn:
            reservation_id = turn.reservation.id
            await turn.complete(chat())

    assert recorder.requests == []
    assert reservation_id is not None
    assert (await ledger_row(database, reservation_id)).status is LedgerStatus.RELEASED


async def test_an_embedding_clears_the_ceiling_and_closes_when_it_reports(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    service = metered(database, redis, metering, _answered())
    now = datetime.now(UTC)
    async with service.turn(
        subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="none"
    ) as turn:
        assert await turn.clear_compute(
            ComputePurpose.EMBEDDING,
            model=EMBEDDING_MODEL,
            estimated_input_tokens=100,
            at=now,
        )
        assert turn.unresolved

        turn.record_call(
            ModelCall(
                purpose=ComputePurpose.EMBEDDING,
                model_requested=EMBEDDING_MODEL,
                occurred_at=now,
                input_tokens=100,
            )
        )

        assert not turn.unresolved
        await turn.complete(chat())


async def test_an_embedding_past_the_ceiling_is_refused_and_leaves_nothing_open(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    await _at_the_ceiling(
        database, metering, student, metering.turn_hold("none", datetime.now(UTC))
    )
    service = metered(database, redis, metering, _answered())
    now = datetime.now(UTC)
    async with service.turn(
        subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="none"
    ) as turn:
        allowed = await turn.clear_compute(
            ComputePurpose.EMBEDDING,
            model=EMBEDDING_MODEL,
            estimated_input_tokens=50_000_000,
            at=now,
        )

        assert not allowed
        assert not turn.unresolved


async def test_idle_past_its_allowance_is_told_so_rather_than_about_a_monthly_ceiling(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    plan = subscription(student, Tier.IDLE)
    # Room for the hold, so the turn opens, and not for what the call could cost at worst.
    room = metering.turn_hold("high", now)
    await spent(database, student, metering._ceiling_credits(plan, now) - room, at=now)
    service = metered(database, redis, metering, _answered())

    with pytest.raises(FreeAllowanceSpentError):
        async with service.turn(
            plan, action=Action.REASONING_MESSAGE, reasoning_level="high"
        ) as turn:
            await turn.complete(chat())


async def test_a_cheaper_level_still_fits_where_a_dearer_one_does_not(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """The bound is the call's own, so reaching the ceiling is not all-or-nothing."""
    await _at_the_ceiling(database, metering, student, Decimal(60))
    recorder = Recorder()
    service = metered(database, redis, metering, _answered(), recorder=recorder)
    cheap = InferenceRequest(
        messages=(Message.user("question"),), purpose=Purpose.CHAT, effort="none"
    )

    async with service.turn(
        subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="none"
    ) as turn:
        await turn.complete(cheap)

    assert len(recorder.requests) == 1


async def test_a_connection_lost_after_sending_is_filed_at_its_bound(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """The provider may have generated and billed it, exactly as with a timeout."""

    def lost(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("connection reset")

    service = metered(database, redis, metering, lost)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(ProviderConnectionLostError):
        async with service.turn(
            subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="high"
        ) as turn:
            reservation_id = turn.reservation.id
            await turn.complete(chat())

    assert reservation_id is not None
    [line] = await ledger_lines(database, reservation_id)
    assert line.attribution is Attribution.PLATFORM
    assert line.estimated is True
    assert line.output_tokens == service.client.max_output_tokens("high")


async def test_a_turn_leaves_nothing_in_flight_when_it_closes(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    service = metered(database, redis, metering, _answered())

    async with service.turn(
        subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="high"
    ) as turn:
        await turn.complete(chat())

    async with database.session() as session:
        assert await ledger.open_costs(session, student) == {}


async def test_a_stepped_action_replaces_each_bound_with_its_cost_as_it_goes(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    plan = subscription(student, Tier.MAX)
    service = metered(database, redis, metering, _answered())
    reservation = await _held(
        database, metering, plan, action=Action.DEEP_RESEARCH, hold=Decimal(80)
    )

    async with service.adopt(plan, reservation) as turn:
        turn.enable_write_ahead()
        await turn.complete(chat())
        async with database.session() as session:
            costs = await ledger.open_costs(session, student)
        assert costs[reservation.id].exposed == Decimal(0)
        assert costs[reservation.id].recorded > Decimal(0)


@pytest.mark.parametrize(("budget_left", "attempts"), [(Decimal(1000), 2), (Decimal(0), 1)])
async def test_a_structured_call_is_cleared_for_every_attempt_it_may_make(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    budget_left: Decimal,
    attempts: int,
) -> None:
    bounds: list[Decimal] = []
    opening = metering.open_call

    async def spying(*args: Any, **kwargs: Any) -> Any:
        bounds.append(kwargs["bound"])
        return await opening(*args, **kwargs)

    async def absorbed_remaining(*_: Any) -> Decimal:
        return budget_left

    monkeypatch.setattr(metering, "open_call", spying)
    monkeypatch.setattr(metering, "absorbed_remaining", absorbed_remaining)
    service = metered(
        database,
        redis,
        metering,
        lambda _: httpx.Response(
            200, json=completion_payload(content='{"needs_grounding": false}')
        ),
    )

    async with service.turn(
        subscription(student), action=Action.REASONING_MESSAGE, reasoning_level="low"
    ) as turn:
        await turn.parse(chat(Purpose.ROUTER), Decision)

    single = request_bound(metering, service.client, chat(Purpose.ROUTER), datetime.now(UTC))
    assert bounds == [single * attempts]


# ------------------------------------------------- a reservation taken elsewhere (§7.9) ---


async def _reserved(
    database: Database, metering: CreditService, plan: Subscription, action: Action
) -> Reservation:
    """A reservation taken the way a turn's start takes it — in its own transaction,
    before any work, and handed to wherever the work will run."""
    admission = await metering.reserve(plan, action=action, now=datetime.now(UTC))
    assert admission.reservation is not None
    return admission.reservation


async def test_an_adopted_reservation_settles_against_the_work_done_under_it(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """The worker adopts the reservation the request took, and it settles exactly as one
    taken in place would — one ledger row, not two."""
    service = metered(
        database,
        redis,
        metering,
        lambda _: httpx.Response(200, json=completion_payload(completion_tokens=40)),
    )
    plan = subscription(student)
    reservation = await _reserved(database, metering, plan, Action.REASONING_MESSAGE)

    async with service.adopt(plan, reservation) as turn:
        await turn.complete(chat())

    row = await ledger_row(database, reservation.id)
    assert row.status is LedgerStatus.SETTLED
    assert row.usage_output_tokens == 40
    async with database.session() as session:
        rows = (await session.execute(select(CreditLedgerEntry))).scalars().all()
    assert len(rows) == 1


async def test_a_turn_that_did_no_work_is_released_whole(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """A turn stopped before anything ran performed nothing (§18.5): released, not settled
    at zero, so the window gets back exactly what was held."""
    service = metered(database, redis, metering)
    plan = subscription(student)
    reservation = await _reserved(database, metering, plan, Action.REASONING_MESSAGE)

    async with service.adopt(plan, reservation) as turn:
        assert not turn.performed

    assert (await ledger_row(database, reservation.id)).status is LedgerStatus.RELEASED


async def test_an_interrupted_stream_is_charged_for_what_it_performed(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """A stream cut short never reports its usage, but the prompt was read and every
    delivered token generated: it settles on the locally measured work (§18.5), filed as
    uncached input — and stopping was the student's choice, so work beyond the hold is
    charged too (§18.6)."""
    service = metered(database, redis, metering)
    plan = subscription(student)
    async with database.session() as session:
        before = await metering.usage(session, plan, datetime.now(UTC))
    reservation = await _reserved(database, metering, plan, Action.REASONING_MESSAGE)

    async with service.adopt(plan, reservation) as turn:
        turn.record_interrupted(
            Purpose.CHAT,
            input_tokens=1_500,
            output_tokens=2_000_000,
            started=datetime.now(UTC),
            reasoning_level="high",
        )
        assert turn.performed

    row = await ledger_row(database, reservation.id)
    assert row.status is LedgerStatus.SETTLED
    assert row.usage_input_tokens == 1_500
    assert row.usage_cached_input_tokens == 0
    assert row.usage_output_tokens == 2_000_000
    async with database.session() as session:
        after = await metering.usage(session, plan, datetime.now(UTC))
    spent = before.general.remaining_5h - after.general.remaining_5h
    assert row.charged_credits is not None
    assert row.charged_credits > row.held_credits
    assert row.overrun_credits == row.charged_credits - row.held_credits
    # The window moved by the charge plus the retention a turn keeps back for its post-turn
    # work (§11.3), give or take what it refilled between the two reads.
    assert row.retained_credits is not None
    assert abs(spent - (row.charged_credits + row.retained_credits)) < Decimal("0.1")


@pytest.mark.parametrize(("sent_at", "retained_at"), [("low", "low"), ("xhigh", "max")])
async def test_a_turn_keeps_back_the_retention_of_the_level_its_answer_was_sent_at(
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    student: uuid.UUID,
    sent_at: str,
    retained_at: str,
) -> None:
    """Per level (founder, 2026-12-15), and an effort that is no served level — an evaluation's
    pinned arm — at the most intensive one rather than at every post-turn call's hard bound."""
    assert reasoning_levels(metering.settings).levels[-1] == "max"
    service = metered(database, redis, metering)
    plan = subscription(student)
    reservation = await _reserved(database, metering, plan, Action.REASONING_MESSAGE)

    async with service.adopt(plan, reservation) as turn:
        turn.record_interrupted(
            Purpose.CHAT,
            input_tokens=1_500,
            output_tokens=200,
            started=datetime.now(UTC),
            reasoning_level=sent_at,
        )

    row = await ledger_row(database, reservation.id)
    expected = metering._holds.retention(metering.model_price(datetime.now(UTC)), retained_at)
    assert row.retained_credits == expected


async def test_a_stream_stopped_after_its_usage_arrived_is_charged_once(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """The Stop/Steer race (§7.9): exactly one line for one generation.

    `chat.turn._racing_batches` drives the provider through an eager pump that reads ahead
    of the turn, so the stream can already have delivered its `usage` block — the last
    chunk the provider sends — by the time the turn hears about the stop. That call was
    filed at the provider's own count, and `record_interrupted` then filed an *estimate* of
    the same tokens on top: the student paid twice for one answer, once exactly and once
    approximately.
    """
    service = metered(
        database,
        redis,
        metering,
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "Newton"}),
                chunk_payload(delta={"content": " explained"}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=900, completion_tokens=40)),
            ]
        ),
    )
    plan = subscription(student)
    reservation = await _reserved(database, metering, plan, Action.REASONING_MESSAGE)

    async with service.adopt(plan, reservation) as turn:
        async for _ in turn.stream(chat()):
            pass
        turn.record_interrupted(
            Purpose.CHAT,
            input_tokens=850,
            output_tokens=40,
            started=datetime.now(UTC),
            reasoning_level="high",
        )
        calls = turn.calls

    assert [(call.input_tokens, call.output_tokens) for call in calls] == [(900, 40)]
    assert not any(call.estimated for call in calls), "the provider's count was already in hand"
    row = await ledger_row(database, reservation.id)
    assert (row.usage_input_tokens, row.usage_output_tokens) == (900, 40)


async def test_a_stream_stopped_before_its_usage_is_still_charged_for_what_it_performed(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """The control for the test above, and the reason the guard is a set and not a refusal.

    A stop that lands while chunks are still arriving is the ordinary case, and that stream
    reported nothing: the work it performed exists only as the estimate.
    """
    service = metered(
        database,
        redis,
        metering,
        lambda _: stream_response(
            [
                chunk_payload(delta={"content": "Newton"}),
                chunk_payload(delta={"content": " explained"}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=900, completion_tokens=40)),
            ]
        ),
    )
    plan = subscription(student)
    reservation = await _reserved(database, metering, plan, Action.REASONING_MESSAGE)
    produced = asyncio.Event()

    async with service.adopt(plan, reservation) as turn:
        # Parked after the first event and never released, so the stop lands for certain:
        # the scripted response is entirely in memory, and a pump left to run would consume
        # every chunk — usage block included — before the cancel could reach it, which is
        # the race this test's sibling above covers rather than this one.
        parked = asyncio.Event()
        stream = turn.stream(chat())

        async def pump() -> None:
            async for _ in stream:
                produced.set()
                await parked.wait()

        # The stop as `chat.turn` delivers one: the pump consuming the stream is cancelled.
        pumping = asyncio.create_task(pump())
        await produced.wait()
        pumping.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pumping
        # As `chat.turn._racing_batches` does: close the stream where it was suspended, so
        # the lease is returned rather than whenever the finaliser reaches the generator.
        closer = getattr(stream, "aclose", None)
        assert closer is not None
        await closer()
        turn.record_interrupted(
            Purpose.CHAT,
            input_tokens=850,
            output_tokens=12,
            started=datetime.now(UTC),
            reasoning_level="high",
        )
        calls = turn.calls

    assert [(call.input_tokens, call.output_tokens) for call in calls] == [(850, 12)]
    assert calls[0].estimated


async def test_an_adopted_reservation_is_released_when_the_work_fails(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    service = metered(
        database, redis, metering, lambda _: httpx.Response(503, json={"error": "down"})
    )
    plan = subscription(student)
    reservation = await _reserved(database, metering, plan, Action.REASONING_MESSAGE)

    with pytest.raises(ProviderError):
        async with service.adopt(plan, reservation) as turn:
            await turn.complete(chat())

    assert (await ledger_row(database, reservation.id)).status is LedgerStatus.RELEASED
