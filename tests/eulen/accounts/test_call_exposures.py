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
from sqlalchemy import func, select

from eulen.accounts import ledger
from eulen.accounts.cost_ceiling import CEILING_PERIOD
from eulen.accounts.credits import CreditService, Recorded, VendorUse
from eulen.accounts.ledger import ModelCall, OpenCost, Purpose, Reservation
from eulen.accounts.metering import (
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
from tests.eulen.accounts.test_cost_ceiling import cap, spent
from tests.eulen.accounts.test_credits import CHAT_MODEL, metering, metering_settings, plan, student

__all__ = ["metering", "metering_settings", "student"]


async def opened(
    metering: CreditService, subscription: Subscription, now: datetime, hold: str = "1"
) -> Reservation:
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(hold)
    )
    assert admission.reservation is not None
    return admission.reservation


async def stored_plan(database: Database, user: uuid.UUID) -> Subscription:
    """The student's plan as a retrieval rung finds it: stored, because it looks it up by id."""
    async with database.session() as session:
        session.add(plan(user))
    return plan(user)


async def committed(database: Database, user: uuid.UUID, now: datetime) -> Decimal:
    """What the gate reads: real cost so far plus everything unfinished is committed to."""
    async with database.session() as session:
        costs = await ledger.open_costs(session, user)
        return await ledger.cost_since(session, user, since=now - CEILING_PERIOD) + sum(
            (cost.committed for cost in costs.values()), Decimal(0)
        )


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

    await metering.conclude_vendor_call(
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


async def test_room_is_kept_under_the_ceiling_for_what_no_check_precedes(
    metering: CreditService, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = plan(student)
    bare = cap(metering, subscription.tier, now)
    settings = metering.settings.model_copy(update={"embedding_model": "qwen/qwen3-embedding-4b"})
    keeping = object.__new__(CreditService)
    keeping._settings = settings
    keeping._meter = metering.meter

    kept = bare - keeping._ceiling_credits(subscription, now)

    # Three actions, three embeddings each, of 32,768 tokens at the 1.25 tolerance, at most 2.2e-8
    # dollars a token: under eight credits, and over nothing.
    assert Decimal(0) < kept < Decimal(8)


# --------------------------------------------------------------- what a commitment is ---


@pytest.mark.parametrize(
    ("cost", "expected"),
    [
        # A turn: a small prediction held, and a large call in flight.
        (OpenCost(held=Decimal(34), exposed=Decimal(120)), Decimal(120)),
        # An upload: held at its bound, nothing in flight.
        (OpenCost(held=Decimal(400)), Decimal(400)),
        # What has been recorded is on the ledger, so it is not committed as well.
        (OpenCost(held=Decimal(50), recorded=Decimal(40)), Decimal(10)),
        (OpenCost(held=Decimal(50), recorded=Decimal(90)), Decimal(0)),
        # Purchased credits hold the student's own money; a call Eulen pays for still counts.
        (OpenCost(held=Decimal(500), from_overage=True), Decimal(0)),
        (OpenCost(held=Decimal(500), exposed=Decimal(20), from_overage=True), Decimal(20)),
    ],
)
def test_an_open_action_commits_the_larger_of_its_hold_and_its_calls(
    cost: OpenCost, expected: Decimal
) -> None:
    assert cost.committed == expected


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


async def test_a_prediction_admits_a_turn_the_worst_case_of_its_call_then_refuses(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The ceiling is no longer reached by a guess: a turn starts on what it is predicted to
    cost, and only a call that really cannot fit is stopped."""
    now = datetime.now(UTC)
    subscription = plan(student)
    await spent(database, student, cap(metering, Tier.PLUS, now) - Decimal(60), at=now)

    admission = await metering.reserve(
        subscription, action=Action.REASONING_MESSAGE, now=now, reasoning_level="high"
    )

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

    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(2)
    )

    assert admission.reservation is None


async def test_what_purchased_credits_pay_needs_no_room(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = plan(student)
    await spent(database, student, cap(metering, Tier.PLUS, now), at=now)
    reservation = uuid.uuid4()
    async with database.session() as session:
        session.add(_row(student, reservation, from_overage=True))

    clearance = await metering.open_call(
        subscription, reservation_id=reservation, bound=Decimal(500), absorbed=False, now=now
    )
    absorbed = await metering.open_call(
        subscription, reservation_id=reservation, bound=Decimal(500), absorbed=True, now=now
    )

    assert (clearance.allowed, clearance.exposure) == (True, None)
    assert absorbed.allowed is False, "a correction on a paid-for action is still Eulen's money"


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


async def test_closing_an_action_closes_what_it_still_has_open(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    now = datetime.now(UTC)
    subscription = plan(student)
    reservation = await opened(metering, subscription, now, hold="10")
    assert await clear(metering, subscription, reservation, Decimal(100), now) is not None

    async with database.session() as session:
        await metering.settle(
            session,
            subscription,
            reservation=reservation,
            calls=[Recorded(call=output_call(1_000, now))],
            at=now,
        )

    assert await exposures(database, student) == 0
    assert await committed(database, student, now) == Decimal("1.2")


@pytest.mark.parametrize("closing", ["settle", "release"])
async def test_a_call_that_never_reported_stays_on_the_record(
    metering: CreditService, database: Database, student: uuid.UUID, closing: str
) -> None:
    """Cancelled mid-flight, or a worker gone: the provider may have billed it, so what it
    could have cost counts against the ceiling after the action has closed."""
    now = datetime.now(UTC)
    subscription = plan(student)
    reservation = await opened(metering, subscription, now)
    exposure = await clear(metering, subscription, reservation, Decimal(100), now)
    assert exposure is not None

    async with database.session() as session:
        if closing == "settle":
            await metering.settle(
                session,
                subscription,
                reservation=reservation,
                calls=[Recorded(call=output_call(1_000, now))],
                at=now,
                unresolved=[exposure],
            )
        else:
            await metering.release(
                session, subscription, reservation=reservation, at=now, unresolved=[exposure]
            )

    assert await exposures(database, student) == 0
    expected = Decimal(100) + (Decimal("1.2") if closing == "settle" else Decimal(0))
    assert await committed(database, student, now) == expected


async def test_a_swept_hold_records_its_largest_possible_cost(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A hold is a prediction, so what a dead process can have spent is its call in flight."""
    long_ago = datetime.now(UTC) - timedelta(hours=3)
    subscription = plan(student)
    reservation = await opened(metering, subscription, long_ago)
    assert await clear(metering, subscription, reservation, Decimal(100), long_ago) is not None
    async with database.session() as session:
        row = await ledger.entry_for(session, reservation.id, lock=True)
        assert row is not None
        row.created_at = long_ago

    assert await metering.release_stranded(datetime.now(UTC)) == 1

    async with database.session() as session:
        row = await ledger.entry_for(session, reservation.id)
        assert row is not None
        assert row.unaccounted_credits == Decimal(100)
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


async def test_a_top_up_counts_from_the_moment_it_is_granted_until_it_lands(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hold grows when its movement lands, after the admission lock is gone. Between the two
    a second admission must already see the money as spoken for."""
    now = datetime.now(UTC)
    subscription = plan(student)
    reservation = await opened(metering, subscription, now, hold="10")
    landing = metering.movements.land
    seen: list[Decimal] = []

    async def watching(op_id: str):  # type: ignore[no-untyped-def]
        seen.append(await committed(database, student, now))
        return await landing(op_id)

    monkeypatch.setattr(metering.movements, "land", watching)

    assert await metering.top_up(
        subscription, reservation=reservation, amount=Decimal(40), step="s", now=now
    )

    assert seen == [Decimal(40)]
    assert await exposures(database, student) == 0
    assert await committed(database, student, now) == Decimal(50)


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


async def test_an_overrun_purchased_credits_could_not_cover_counts(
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
                overrun_credits=Decimal(7),
            )
        )

    assert await committed(database, student, now) == Decimal(7)


async def test_a_settled_turn_with_an_open_retention_is_still_counted_for_idle(
    database: Database, student: uuid.UUID
) -> None:
    """`settle` writes `retention_charged_credits = 0`, so a test for null never matched."""
    reservation = uuid.uuid4()
    async with database.session() as session:
        session.add(
            _row(
                student,
                reservation,
                status=LedgerStatus.SETTLED,
                settled_at=datetime.now(UTC),
                retained_credits=Decimal(5),
                retention_charged_credits=Decimal(0),
            )
        )
        running = await ledger.running_bound(
            session, student, message_bound=Decimal(1000), retention_bound=Decimal(471)
        )

    assert running == Decimal(471)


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
                await metering.conclude_vendor_call(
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
    overrun_credits: Decimal | None = None,
    retained_credits: Decimal | None = None,
    retention_charged_credits: Decimal | None = None,
) -> CreditLedgerEntry:
    from eulen.accounts.metering import ACTION_POOL

    return CreditLedgerEntry(
        user_id=user,
        reservation_id=reservation,
        action=Action.REASONING_MESSAGE,
        pool=ACTION_POOL[Action.REASONING_MESSAGE],
        status=status,
        held_credits=Decimal(0),
        from_overage=from_overage,
        settled_at=settled_at,
        overrun_credits=overrun_credits,
        retained_credits=retained_credits,
        retention_charged_credits=retention_charged_credits,
    )
