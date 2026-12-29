"""The per-call half of the 31-day ceiling (§32.108), against a real ledger.

**What these prove.** A call is cleared at the most it can cost before it leaves. Whatever order
calls start and finish in, whatever fails, and however many run at once, what a student has cost
plus everything still committed never passes what their plan's ceiling leaves for usage.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select, update

from config.base import AppSettings
from eulen.accounts import ledger
from eulen.accounts.cost_ceiling import CEILING_PERIOD
from eulen.accounts.credits import CreditService, Recorded, Refusal, VendorUse
from eulen.accounts.ledger import ModelCall, Purpose, Reservation
from eulen.accounts.metering import (
    ACTION_POOL,
    AbsorbedCause,
    Action,
    Attribution,
    CallExposure,
    CreditLedgerEntry,
    LedgerStatus,
)
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.data.engine import Database
from tests.conftest import until_waiting_on_a_lock
from tests.eulen.accounts.test_cost_ceiling import cap, spent
from tests.eulen.accounts.test_credits import (
    CHAT_MODEL,
    grant,
    metering,
    metering_settings,
    plan,
    stored_plan,
    student,
)

__all__ = ["metering", "metering_settings", "student"]


async def opened(metering: CreditService, subscription: Subscription, now: datetime) -> Reservation:
    admission = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
    assert admission.reservation is not None
    return admission.reservation


async def committed(database: Database, user: uuid.UUID, now: datetime) -> Decimal:
    """What the gate reads: real cost so far plus what the calls in flight can still cost."""
    async with database.session() as session:
        return await ledger.cost_since(
            session, user, since=now - CEILING_PERIOD
        ) + await ledger.exposed(session, user)


async def exposures(database: Database, user: uuid.UUID) -> int:
    async with database.session() as session:
        found = await session.scalar(
            select(func.count()).select_from(CallExposure).where(CallExposure.user_id == user)
        )
        return int(found or 0)


async def clear(
    metering: CreditService,
    subscription: Subscription,
    reservation: Reservation,
    bound: Decimal,
    now: datetime,
    *,
    absorbed: bool = False,
) -> uuid.UUID | None:
    clearance = await metering.open_call(
        subscription,
        reservation_id=reservation.id,
        bound=bound,
        absorbed=absorbed,
        now=now,
    )
    return clearance.exposure if clearance.allowed else None


def output_call(tokens: int, at: datetime) -> ModelCall:
    return ModelCall(
        purpose=Purpose.CHAT, model_requested=CHAT_MODEL, occurred_at=at, output_tokens=tokens
    )


# ------------------------------------------------------------ a vendor call in an action ---


async def test_a_vendor_call_past_the_ceiling_is_refused_and_one_that_fits_is_counted(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = await stored_plan(database, student)
    reservation = await opened(metering, subscription, now)
    await spent(database, student, cap(metering, subscription.tier, now) - Decimal(1), at=now)
    before = await committed(database, student, now)

    fits = await metering.open_vendor_call(
        user_id=student,
        reservation_id=reservation.id,
        vendor=Vendor.OPENALEX,
        units=1,
        now=now,
    )
    assert fits.allowed
    assert fits.exposure is not None
    assert await committed(database, student, now) >= before

    past = await metering.open_vendor_call(
        user_id=student,
        reservation_id=reservation.id,
        vendor=Vendor.OPENALEX,
        units=500,
        now=now,
    )
    assert not past.allowed
    assert await exposures(database, student) == 1


@pytest.mark.parametrize("billed", [True, False])
async def test_a_vendor_call_that_reported_nothing_counts_only_if_it_may_have_been_billed(
    metering: CreditService, database: Database, student: uuid.UUID, *, billed: bool
) -> None:
    now = datetime.now(UTC)
    subscription = await stored_plan(database, student)
    reservation = await opened(metering, subscription, now)
    clearance = await metering.open_vendor_call(
        user_id=student,
        reservation_id=reservation.id,
        vendor=Vendor.OPENALEX,
        units=1,
        now=now,
    )
    assert clearance.exposure is not None

    await metering.conclude_call(
        reservation_id=reservation.id, exposure=clearance.exposure, billed=billed
    )

    assert await exposures(database, student) == 0
    async with database.session() as session:
        cost = await ledger.cost_since(session, student, since=now - CEILING_PERIOD)
    assert cost == (metering.vendor_credits(Vendor.OPENALEX, 1, now) if billed else Decimal(0))


async def test_a_charged_vendor_call_replaces_its_clearance(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = await stored_plan(database, student)
    reservation = await opened(metering, subscription, now)
    clearance = await metering.open_vendor_call(
        user_id=student,
        reservation_id=reservation.id,
        vendor=Vendor.OPENALEX,
        units=1,
        now=now,
    )
    assert clearance.exposure is not None

    await metering.record_use(
        reservation_id=reservation.id,
        vendor=VendorUse(
            vendor=Vendor.OPENALEX,
            units=1,
            purpose=Purpose.CHAT,
            occurred_at=now,
            step_key=uuid.uuid4().hex,
        ),
        resolved=(clearance.exposure,),
    )

    assert await exposures(database, student) == 0


async def test_an_embedding_past_the_ceiling_is_refused_and_one_that_fits_is_counted(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = await stored_plan(database, student)
    reservation = await opened(metering, subscription, now)
    await spent(database, student, cap(metering, subscription.tier, now) - Decimal(1), at=now)

    fits = await metering.open_compute_call(
        user_id=student,
        reservation_id=reservation.id,
        model=CHAT_MODEL,
        estimated_input_tokens=100,
        now=now,
    )
    assert fits.allowed
    assert fits.exposure is not None

    past = await metering.open_compute_call(
        user_id=student,
        reservation_id=reservation.id,
        model=CHAT_MODEL,
        estimated_input_tokens=10_000_000,
        now=now,
    )
    assert not past.allowed
    assert await exposures(database, student) == 1


# ------------------------------------------------------------------------- the gate ---


async def test_a_call_that_fits_is_cleared_and_recorded(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = plan(student)
    reservation = await opened(metering, subscription, now)

    assert await clear(metering, subscription, reservation, Decimal(100), now) is not None

    assert await exposures(database, student) == 1
    assert await committed(database, student, now) == Decimal(100)


async def test_a_call_that_does_not_fit_is_refused_and_leaves_nothing(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = plan(student)
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(50), at=now)
    reservation = await opened(metering, subscription, now)

    refused = await metering.open_call(
        subscription,
        reservation_id=reservation.id,
        bound=Decimal(60),
        absorbed=False,
        now=now,
    )

    assert refused.allowed is False
    assert await exposures(database, student) == 0


async def test_a_turn_starts_while_anything_is_left_and_only_a_call_that_cannot_fit_is_stopped(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The ceiling is not reached by a guess made before a prompt exists: a turn starts
    while anything is left under it, and each call is held to its own worst case."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(60), at=now)

    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)

    assert admission.reservation is not None
    assert await clear(metering, subscription, admission.reservation, Decimal(20), now) is not None
    assert await clear(metering, subscription, admission.reservation, Decimal(45), now) is None


async def test_concurrent_calls_cannot_share_the_same_room(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Ten calls at once, room for four: the admission lock is what makes this exact."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(420), at=now)
    reservation = await opened(metering, subscription, now)

    cleared = await asyncio.gather(
        *(clear(metering, subscription, reservation, Decimal(100), now) for _ in range(10))
    )

    assert sum(1 for item in cleared if item is not None) == 4
    assert await committed(database, student, now) <= cap(metering, Tier.PLUS, now)


async def test_a_call_in_flight_stops_an_admission_it_would_not_leave_room_for(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = plan(student)
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(101), at=now)
    reservation = await opened(metering, subscription, now)
    assert await clear(metering, subscription, reservation, Decimal(100), now) is not None

    needing_room = await metering.reserve(
        subscription, action=Action.DEEP_RESEARCH, now=now, room=Decimal(2)
    )
    needing_none = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now
    )

    assert needing_room.reservation is None
    assert needing_room.refusal is Refusal.COST_CEILING
    assert needing_none.reservation is not None  # one credit is left, and each call is cleared


async def test_what_purchased_credits_cover_needs_no_room(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A call the student's purchased credits cover leaves though the ceiling is reached, and
    is written all the same: the next call sees what those credits are already owed."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await grant(metering, database, student, "500")
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)
    reservation = uuid.uuid4()
    async with database.session() as session:
        session.add(_row(student, reservation, from_overage=True))

    clearance = await metering.open_call(
        subscription, reservation_id=reservation, bound=Decimal(500), absorbed=False, now=now
    )
    beyond = await metering.open_call(
        subscription, reservation_id=reservation, bound=Decimal(1), absorbed=False, now=now
    )
    absorbed = await metering.open_call(
        subscription, reservation_id=reservation, bound=Decimal(500), absorbed=True, now=now
    )

    assert clearance.allowed
    assert clearance.exposure is not None
    assert beyond.allowed is False, "the credits are owed to the call already cleared"
    assert absorbed.allowed is False, "a correction on a paid-for action is still Eulen's money"
    assert await committed(database, student, now) == cap(metering, Tier.PLUS, now)


async def test_work_recorded_as_unreported_keeps_what_it_could_have_cost(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Work that was cleared and wrote nothing of what it was billed: its clearance closes,
    and its bound stays on the action's record, where the ceiling goes on counting it."""
    now = datetime.now(UTC)
    subscription = plan(student)
    reservation = await opened(metering, subscription, now)
    name = uuid.uuid4()
    clearance = await metering.open_call(
        subscription,
        reservation_id=reservation.id,
        bound=Decimal(40),
        absorbed=False,
        now=now,
        exposure=name,
    )
    assert clearance.allowed
    before = await committed(database, student, now)

    await metering.record_work(reservation.id, at=now, unresolved=(name,))

    assert await exposures(database, student) == 0
    async with database.session() as session:
        entry = await ledger.entry_for(session, reservation.id)
    assert entry is not None
    assert entry.unaccounted_credits == Decimal(40)
    assert await committed(database, student, now) == before


async def test_a_clearance_asked_for_again_keeps_what_the_first_could_have_cost(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A clearance named beforehand and still standing when the same work is asked for again
    belonged to a run that ended without saying what it had bought. Its bound goes onto the
    action's record as a call nobody saw the end of, whether or not the new one leaves."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(100), at=now)
    reservation = await opened(metering, subscription, now)
    name = uuid.uuid4()

    async def asked(bound: str) -> bool:
        clearance = await metering.open_call(
            subscription,
            reservation_id=reservation.id,
            bound=Decimal(bound),
            absorbed=False,
            now=now,
            exposure=name,
        )
        return clearance.allowed

    async def unknown() -> Decimal:
        async with database.session() as session:
            entry = await ledger.entry_for(session, reservation.id)
            assert entry is not None
            return entry.unaccounted_credits or Decimal(0)

    assert await asked("40")
    assert await asked("25")
    assert await exposures(database, student) == 1
    assert await unknown() == Decimal(40)
    assert await committed(database, student, now) == cap(metering, Tier.PLUS, now) - Decimal(35)

    # 40 and 25 are on the record now, and 36 more does not fit beside them.
    assert not await asked("36")
    assert await exposures(database, student) == 0
    assert await unknown() == Decimal(65)


async def test_a_clearance_asked_for_again_on_purchased_credits_becomes_eulens(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """While the first clearance stands it is owed to the student's purchased credits, so a
    second that those credits cannot cover beside it does not leave. Once nobody will report
    the first, what it could have cost is Eulen's to count, on the action's record."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await grant(metering, database, student, "100")
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)
    reservation = uuid.uuid4()
    async with database.session() as session:
        session.add(_row(student, reservation, from_overage=True))
    name = uuid.uuid4()

    async def asked() -> bool:
        clearance = await metering.open_call(
            subscription,
            reservation_id=reservation,
            bound=Decimal(60),
            absorbed=False,
            now=now,
            exposure=name,
        )
        return clearance.allowed

    assert await asked(), "the credits cover it, though the ceiling is reached"
    assert not await asked(), "60 standing and 60 more are owed to 100"

    assert await exposures(database, student) == 0
    async with database.session() as session:
        entry = await ledger.entry_for(session, reservation)
    assert entry is not None
    assert entry.unaccounted_credits == Decimal(60)
    assert await committed(database, student, now) == cap(metering, Tier.PLUS, now) + Decimal(60)


async def test_the_sweep_leaves_a_call_asked_for_again_while_it_waited_for_the_action(
    database: Database, student: uuid.UUID
) -> None:
    """The sweep finds an old call while a writer that holds the action's row is asking for
    the same name again. It waits for the action's row before it touches the call, and then
    leaves it: under the old name stands a new call, which is somebody's."""
    now = datetime.now(UTC)
    reservation, name = uuid.uuid4(), uuid.uuid4()

    def call(amount: str, opened_at: datetime) -> CallExposure:
        return CallExposure(
            id=name,
            user_id=student,
            reservation_id=reservation,
            credits=Decimal(amount),
            created_at=opened_at,
        )

    async with database.session() as session:
        session.add(_row(student, reservation, status=LedgerStatus.SETTLED, settled_at=now))
        session.add(call("25", now - timedelta(hours=3)))

    async def sweep() -> int:
        async with database.session() as session:
            return await ledger.expire_exposures(session, opened_before=now - timedelta(hours=2))

    async with database.session() as writer:
        await ledger.entry_for(writer, reservation, lock=True)
        await writer.execute(delete(CallExposure).where(CallExposure.id == name))
        writer.add(call("40", now))
        await writer.flush()
        sweeping = asyncio.create_task(sweep())
        await until_waiting_on_a_lock(database)

    assert await sweeping == 0
    assert await exposures(database, student) == 1
    async with database.session() as session:
        entry = await ledger.entry_for(session, reservation)
    assert entry is not None
    assert not entry.unaccounted_credits
    assert await committed(database, student, now) == Decimal(40)


async def test_a_row_taken_is_read_as_it_stands_not_as_the_session_first_saw_it(
    database: Database, student: uuid.UUID
) -> None:
    """A session that read an action and then takes its row decides on what the row holds
    now: another process may have closed the action in between."""
    now = datetime.now(UTC)
    reservation = uuid.uuid4()
    async with database.session() as session:
        session.add(_row(student, reservation))

    async with database.session() as session:
        seen = await ledger.entry_for(session, reservation)
        assert seen is not None
        assert seen.status is LedgerStatus.RESERVED
        async with database.apart() as other:
            await other.execute(
                update(CreditLedgerEntry)
                .where(CreditLedgerEntry.reservation_id == reservation)
                .values(status=LedgerStatus.RELEASED, settled_at=now)
            )
        taken = await ledger.entry_for(session, reservation, lock=True)

        assert taken is seen
        assert taken.status is LedgerStatus.RELEASED


# ---------------------------------------------------------- what closes an exposure ---


async def test_a_reported_call_replaces_its_bound_with_its_cost(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = plan(student)
    reservation = await opened(metering, subscription, now)
    exposure = await clear(metering, subscription, reservation, Decimal(100), now)
    assert exposure is not None

    await metering.record_calls(
        reservation.id,
        [Recorded(call=output_call(1_000, now))],
        resolved=[exposure],
    )

    assert await exposures(database, student) == 0
    assert await committed(database, student, now) == Decimal("1.2")


async def close(
    metering: CreditService,
    database: Database,
    subscription: Subscription,
    reservation: Reservation,
    now: datetime,
    closing: str,
    *,
    resolved: tuple[uuid.UUID, ...] = (),
    unresolved: tuple[uuid.UUID, ...] = (),
) -> None:
    """`settle` or `release` an action whose one recorded call cost 1.2 credits."""
    async with database.session() as session:
        await getattr(metering, closing)(
            session,
            subscription,
            reservation=reservation,
            calls=[Recorded(call=output_call(1_000, now))],
            at=now,
            resolved=resolved,
            unresolved=unresolved,
        )


@pytest.mark.parametrize("closing", ["settle", "release"])
async def test_closing_an_action_replaces_the_bound_of_a_call_that_reported(
    metering: CreditService, database: Database, student: uuid.UUID, closing: str
) -> None:
    now = datetime.now(UTC)
    subscription = plan(student)
    reservation = await opened(metering, subscription, now)
    exposure = await clear(metering, subscription, reservation, Decimal(100), now)
    assert exposure is not None

    await close(metering, database, subscription, reservation, now, closing, resolved=(exposure,))

    assert await exposures(database, student) == 0
    assert await committed(database, student, now) == Decimal("1.2")


@pytest.mark.parametrize("closing", ["settle", "release"])
async def test_a_call_a_dead_attempt_left_counts_until_the_sweep_records_it(
    metering: CreditService,
    metering_settings: AppSettings,
    database: Database,
    student: uuid.UUID,
    closing: str,
) -> None:
    """A resumed run closes the action and knows nothing of the call its first worker died in.
    The provider may have billed it, so it is never dropped, and never counted twice."""
    now = datetime.now(UTC)
    subscription = plan(student)
    reservation = await opened(metering, subscription, now)
    assert await clear(metering, subscription, reservation, Decimal(100), now) is not None

    await close(metering, database, subscription, reservation, now, closing)

    assert await exposures(database, student) == 1
    assert await committed(database, student, now) == Decimal("101.2")

    lease = timedelta(seconds=metering_settings.metering_concurrency_lease_seconds + 60)
    for _ in range(2):
        await metering.release_stranded(datetime.now(UTC) + lease)
        assert await exposures(database, student) == 0
        assert await committed(database, student, now) == Decimal("101.2")


async def test_a_late_report_closes_its_own_call_and_leaves_what_others_may_have_cost(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A search still in flight when its turn failed reports afterwards. What an earlier call may
    have been billed is no better known for it."""
    now = datetime.now(UTC)
    subscription = plan(student)
    reservation = await opened(metering, subscription, now)
    unknown = await clear(metering, subscription, reservation, Decimal(30), now)
    late = await clear(metering, subscription, reservation, Decimal(100), now)
    assert unknown is not None
    assert late is not None
    await metering.conclude_call(reservation_id=reservation.id, exposure=unknown, billed=True)
    async with database.session() as session:
        await metering.release(session, subscription, reservation=reservation, at=now)

    report = Recorded(call=output_call(1_000, now))
    for _ in range(2):  # delivered twice
        await metering.record_calls(reservation.id, [report], resolved=[late])
        assert await exposures(database, student) == 0
        assert await committed(database, student, now) == Decimal("31.2")


@pytest.mark.parametrize("closing", ["settle", "release"])
async def test_a_call_that_never_reported_stays_on_the_record(
    metering: CreditService, database: Database, student: uuid.UUID, closing: str
) -> None:
    """Cancelled mid-flight, or a worker gone: the provider may have billed it, so what it
    could have cost counts against the ceiling after the action has closed, beside what an
    earlier call had left there while it was open."""
    now = datetime.now(UTC)
    subscription = plan(student)
    reservation = await opened(metering, subscription, now)
    earlier = await clear(metering, subscription, reservation, Decimal(30), now)
    assert earlier is not None
    await metering.conclude_call(reservation_id=reservation.id, exposure=earlier, billed=True)
    exposure = await clear(metering, subscription, reservation, Decimal(100), now)
    assert exposure is not None

    await close(metering, database, subscription, reservation, now, closing, unresolved=(exposure,))

    assert await exposures(database, student) == 0
    assert await committed(database, student, now) == Decimal("131.2")


async def test_a_swept_action_records_its_largest_possible_cost(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """What a dead process can have spent is its call in flight, and any before it that may
    have been billed."""
    long_ago = datetime.now(UTC) - timedelta(hours=3)
    subscription = plan(student)
    reservation = await opened(metering, subscription, long_ago)
    earlier = await clear(metering, subscription, reservation, Decimal(30), long_ago)
    assert earlier is not None
    await metering.conclude_call(reservation_id=reservation.id, exposure=earlier, billed=True)
    assert await clear(metering, subscription, reservation, Decimal(100), long_ago) is not None
    async with database.session() as session:
        row = await ledger.entry_for(session, reservation.id, lock=True)
        assert row is not None
        row.created_at = long_ago

    assert await metering.release_stranded(datetime.now(UTC)) == 1

    async with database.session() as session:
        row = await ledger.entry_for(session, reservation.id)
        assert row is not None
        assert row.unaccounted_credits == Decimal(130)
    assert await exposures(database, student) == 0


async def test_a_dead_post_turn_call_leaves_its_bound_on_the_settled_turn(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    reservation = uuid.uuid4()
    async with database.session() as session:
        session.add(_row(student, reservation, status=LedgerStatus.SETTLED, settled_at=now))
        session.add(
            CallExposure(
                user_id=student,
                reservation_id=reservation,
                credits=Decimal(25),
                created_at=now - timedelta(hours=3),
            )
        )

    await metering.release_stranded(now)

    assert await exposures(database, student) == 0
    assert await committed(database, student, now) == Decimal(25)


# ----------------------------------------------------- the costs that had no line ---


async def test_what_eulen_paid_on_a_purchased_credit_action_counts(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    await spent(
        database,
        student,
        Decimal(30),
        at=now,
        attribution=Attribution.PLATFORM,
        from_overage=True,
    )

    assert await committed(database, student, now) == Decimal(30)


async def test_what_a_charge_took_purchased_credits_below_zero_by_counts(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    async with database.session() as session:
        session.add(
            _row(
                student,
                uuid.uuid4(),
                status=LedgerStatus.SETTLED,
                settled_at=now,
                from_overage=True,
                uncovered_credits=Decimal(7),
            )
        )

    assert await committed(database, student, now) == Decimal(7)


# ------------------------------------------------------------------ the invariant ---


@pytest.mark.parametrize("seed", [20261108, 7, 42])
async def test_no_sequence_of_calls_can_cross_the_ceiling(
    metering: CreditService, database: Database, student: uuid.UUID, seed: int
) -> None:
    """Random starts, finishes, failures and abandonments, of model calls and billed searches
    alike; the sum is checked after each one.

    Every call costs at most its bound, as the bound's definition promises (`request_bound`),
    and some cost exactly that. Eulen-absorbed outcomes count the same as charged ones.
    """
    now = datetime.now(UTC)
    generator = random.Random(seed)
    subscription = await stored_plan(database, student)
    limit = cap(metering, Tier.PLUS, now)
    await spent(database, student, limit - Decimal(1500), at=now)
    actions = [await opened(metering, subscription, now) for _ in range(3)]
    flying: list[tuple[Reservation, uuid.UUID, Decimal]] = []
    searches: list[tuple[Reservation, uuid.UUID, int]] = []
    refused = 0
    cleared_searches = 0

    for _ in range(300):
        roll = generator.random()
        if searches and roll < 0.15:
            reservation, exposure, units = searches.pop(generator.randrange(len(searches)))
            outcome = generator.choice(("charged", "may have been billed", "refused"))
            if outcome == "charged":
                await metering.record_use(
                    reservation_id=reservation.id,
                    vendor=VendorUse(
                        vendor=Vendor.OPENALEX,
                        units=units,
                        purpose=Purpose.CHAT,
                        occurred_at=now,
                        step_key=uuid.uuid4().hex,
                    ),
                    resolved=(exposure,),
                )
            else:
                await metering.conclude_call(
                    reservation_id=reservation.id,
                    exposure=exposure,
                    billed=outcome == "may have been billed",
                )
        elif roll < 0.3:
            reservation = generator.choice(actions)
            units = generator.randint(1, 40)
            clearance = await metering.open_vendor_call(
                user_id=student,
                reservation_id=reservation.id,
                vendor=Vendor.OPENALEX,
                units=units,
                now=now,
            )
            if clearance.exposure is None:
                refused += 1
            else:
                searches.append((reservation, clearance.exposure, units))
                cleared_searches += 1
        elif flying and roll < 0.65:
            reservation, exposure, bound = flying.pop(generator.randrange(len(flying)))
            tokens = int(bound / Decimal("0.0012") * Decimal(str(generator.choice([0, 0.3, 1]))))
            await metering.record_calls(
                reservation.id,
                [
                    Recorded(call=output_call(tokens, now))
                    if generator.random() < 0.5
                    else Recorded(
                        call=output_call(tokens, now),
                        attribution=Attribution.PLATFORM,
                        cause=AbsorbedCause.FAILED_ACTION,
                    )
                ],
                resolved=[exposure],
            )
        else:
            reservation = generator.choice(actions)
            bound = Decimal(generator.randint(1, 140))
            cleared = await clear(metering, subscription, reservation, bound, now)
            if cleared is None:
                refused += 1
            else:
                flying.append((reservation, cleared, bound))
        assert await committed(database, student, now) <= limit

    assert refused > 0, "the sequence never reached the ceiling, so it proved nothing"
    assert cleared_searches > 0, "no search was ever cleared, so it proved nothing about them"


def _row(
    user: uuid.UUID,
    reservation: uuid.UUID,
    *,
    status: LedgerStatus = LedgerStatus.RESERVED,
    from_overage: bool = False,
    settled_at: datetime | None = None,
    uncovered_credits: Decimal | None = None,
) -> CreditLedgerEntry:
    return CreditLedgerEntry(
        user_id=user,
        reservation_id=reservation,
        action=Action.REASONING_MESSAGE,
        pool=ACTION_POOL[Action.REASONING_MESSAGE],
        status=status,
        from_overage=from_overage,
        settled_at=settled_at,
        uncovered_credits=uncovered_credits,
    )
