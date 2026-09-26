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

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import httpx2
import pytest
from pydantic import BaseModel
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine, Capacities
from eulen.accounts.credits import CreditService
from eulen.accounts.entitlements import capacities_for
from eulen.accounts.errors import ApiError, ErrorCode
from eulen.accounts.ledger import Purpose, Reservation
from eulen.accounts.metering import (
    Action,
    CreditLedgerEntry,
    LedgerStatus,
    Pool,
    Window,
)
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.analytics.activity import Activity
from eulen.analytics.tinybird import CostEvent, CostLedgerStream
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.inference.client import (
    InferenceRequest,
    ProviderError,
    WireContractViolationError,
)
from eulen.inference.metered import MeteredInference
from eulen.inference.reasoning import ReasoningEffort
from eulen.inference.structured import StructuredOutput
from eulen.inference.wire import Message
from tests.eulen.inference.conftest import (
    Handler,
    Recorder,
    build_client,
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)
from tests.eulen.inference.test_admission import controller

pytestmark = pytest.mark.usefixtures("database", "redis")


@pytest.fixture
def metering(api_settings: AppSettings, redis: RedisConnection) -> CreditService:
    """The metering service with an unconfigured analytics sink.

    Unconfigured deliberately, exactly as `tests/eulen/accounts/test_credits.py` builds
    it: §25.2's Tinybird append must never be able to fail a student's turn, so the settle
    path is exercised as it behaves when the sink is absent — which is also how a fresh
    deployment runs.
    """
    stream = CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused")
    return CreditService(api_settings, BucketEngine(redis), stream, overage_purchasable=True)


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


def subscription(user_id: uuid.UUID, tier: Tier = Tier.MACH) -> Subscription:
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
) -> MeteredInference:
    client = build_client(handler, recorder=recorder)
    return MeteredInference(
        database=database,
        metering=metering,
        admission=controller(redis, capacity=4),
        client=client,
        structured=StructuredOutput(client),
    )


def chat(purpose: Purpose = Purpose.CHAT) -> InferenceRequest:
    return InferenceRequest(
        messages=(Message.user("question"),),
        purpose=purpose,
        effort=ReasoningEffort.HIGH,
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

    async with service.turn(plan, action=Action.HIGH_REASONING_MESSAGE) as turn:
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

    This is what makes `w_aux` a measurement rather than an assumption (§32.68): a turn
    that ran the router and then generated produces **one** `credit_ledger` row carrying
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

    async with service.turn(plan, action=Action.MEDIUM_REASONING_MESSAGE) as turn:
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

    async with service.turn(plan, action=Action.LOW_REASONING_MESSAGE) as turn:
        async for _ in turn.stream(chat()):
            pass
        reservation_id = turn.reservation.id

    row = await ledger_row(database, reservation_id)
    assert row.status is LedgerStatus.SETTLED
    assert row.usage_input_tokens == 700
    assert row.usage_output_tokens == 300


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
        async with service.turn(plan, action=Action.HIGH_REASONING_MESSAGE) as turn:
            reservation_id = turn.reservation.id
            await turn.complete(chat())

    assert reservation_id is not None
    row = await ledger_row(database, reservation_id)
    assert row.status is LedgerStatus.RELEASED
    assert row.settled_credits == Decimal(0)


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
        async with service.turn(plan, action=Action.LOW_REASONING_MESSAGE) as turn:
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
        async with service.turn(plan, action=Action.HIGH_REASONING_MESSAGE) as turn:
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
        async with service.turn(plan, action=Action.LOW_REASONING_MESSAGE):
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

    async with service.turn(plan, action=Action.LOW_REASONING_MESSAGE) as turn:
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

    The rejected `json_schema` attempt validated to nothing, so its tokens are held apart
    from the turn's: the ledger row carries only the accepted call, and the discarded one
    reaches the cost stream with no student attached.
    """

    def respond(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("response_format", {}).get("type") == "json_schema":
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

    async with service.turn(plan, action=Action.LOW_REASONING_MESSAGE) as turn:
        result = await turn.parse(chat(Purpose.ROUTER), Decision)
        platform = turn.platform_calls
        reservation_id = turn.reservation.id

    assert result.fallback_used is True
    assert [call.input_tokens for _, call in platform] == [500]

    row = await ledger_row(database, reservation_id)
    assert row.usage_input_tokens == 80, "the student pays for the accepted call only"
    assert row.usage_output_tokens == 5


async def test_a_structured_call_that_fails_releases_the_turn(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    service = metered(
        database, redis, metering, lambda _: httpx.Response(503, json={"error": "down"})
    )
    plan = subscription(student)
    reservation_id: uuid.UUID | None = None

    with pytest.raises(ProviderError):
        async with service.turn(plan, action=Action.LOW_REASONING_MESSAGE) as turn:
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
        async with service.turn(plan, action=Action.LOW_REASONING_MESSAGE) as turn:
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
        CreditService(api_settings, BucketEngine(redis), capturing, overage_purchasable=False),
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


# ------------------------------------------------- a reservation taken elsewhere (§7.9) ---


async def _reserved(
    database: Database, metering: CreditService, plan: Subscription, action: Action
) -> Reservation:
    """A reservation taken the way a turn's start takes it — in its own transaction,
    before any work, and handed to wherever the work will run."""
    async with database.session() as session:
        admission = await metering.reserve(session, plan, action=action, now=datetime.now(UTC))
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
    reservation = await _reserved(database, metering, plan, Action.LOW_REASONING_MESSAGE)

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
    reservation = await _reserved(database, metering, plan, Action.LOW_REASONING_MESSAGE)

    async with service.adopt(plan, reservation) as turn:
        assert not turn.performed

    assert (await ledger_row(database, reservation.id)).status is LedgerStatus.RELEASED


async def test_an_interrupted_stream_is_charged_for_what_it_performed(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    """A stream cut short never reports its usage, but the prompt was read and every
    delivered token generated: it settles on the locally measured work (§18.5), filed as
    uncached input — and never above the reservation, whatever the estimate says (§18.6)."""
    service = metered(database, redis, metering)
    plan = subscription(student)
    async with database.session() as session:
        before = await metering.usage(session, plan, datetime.now(UTC))
    reservation = await _reserved(database, metering, plan, Action.LOW_REASONING_MESSAGE)

    async with service.adopt(plan, reservation) as turn:
        turn.record_interrupted(Purpose.CHAT, input_tokens=1_500, output_tokens=2_000_000)
        assert turn.performed

    row = await ledger_row(database, reservation.id)
    assert row.status is LedgerStatus.SETTLED
    assert row.usage_input_tokens == 1_500
    assert row.usage_cached_input_tokens == 0
    assert row.usage_output_tokens == 2_000_000
    async with database.session() as session:
        after = await metering.usage(session, plan, datetime.now(UTC))
    spent = before.general.remaining_5h - after.general.remaining_5h
    assert Decimal(0) < spent <= row.estimated_credits


async def test_an_adopted_reservation_is_released_when_the_work_fails(
    database: Database, redis: RedisConnection, metering: CreditService, student: uuid.UUID
) -> None:
    service = metered(
        database, redis, metering, lambda _: httpx.Response(503, json={"error": "down"})
    )
    plan = subscription(student)
    reservation = await _reserved(database, metering, plan, Action.LOW_REASONING_MESSAGE)

    with pytest.raises(ProviderError):
        async with service.adopt(plan, reservation) as turn:
            await turn.complete(chat())

    assert (await ledger_row(database, reservation.id)).status is LedgerStatus.RELEASED
