"""The two-phase admission: its intent durable before its debit, and its answer taken once
(`eulen.accounts.credits.reserve`, `eulen.accounts.movements`, §18.5, §4.4).

**Why this is a module of its own.** A `reserve` no longer takes a session. It commits the
reservation and its hold's movement, lands the debit in a second transaction, and reads the
answer back from what that landing wrote — because a debit taken inside a caller's
transaction is exactly the phantom this shape ends: credits gone, nothing naming them, and
an action that never ran. These tests pin each seam of that: the intent survives its
caller's rollback, a pending reservation books nothing, a process killed between the two
phases is recovered by the sweep, an admission that ends without its answer or a step whose
action has closed costs nothing, a refusal holds nothing at all, and a step that runs
twice — or is refused once and asked again — behaves the way a durable outbox should.

Everything runs against real Postgres and real Redis, because the property under test is
what the two of them agree on after each path.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text

from eulen.accounts.credits import CreditService, Refusal
from eulen.accounts.entitlements import capacities_for
from eulen.accounts.ledger import Reservation, reservation_of
from eulen.accounts.metering import (
    Action,
    BalanceMovement,
    CreditLedgerEntry,
    LedgerStatus,
    MovementKind,
    MovementState,
    Pool,
)
from eulen.accounts.movements import Landing
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.data.engine import POOL_MAX_OVERFLOW, POOL_SIZE, Database
from tests.conftest import LOCK_WAIT_TIMEOUT_SECONDS
from tests.eulen.accounts.test_call_exposures import exposures
from tests.eulen.accounts.test_credits import metering, metering_settings, plan, student

__all__ = ["metering", "metering_settings", "student"]
"""The fixtures this module requests, taken from `test_credits` rather than duplicated: an
admission is asked for through the same service, and a second definition of it would be a
second thing to keep in step with the production one."""

pytestmark = pytest.mark.usefixtures("database", "redis")


async def _entries(database: Database, user_id: uuid.UUID) -> list[CreditLedgerEntry]:
    """Every action row this student has, oldest first — the admission a refused or
    interrupted call left behind is found here rather than by an id it never returned."""
    async with database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry)
            .where(CreditLedgerEntry.user_id == user_id)
            .order_by(CreditLedgerEntry.created_at)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
        return rows


async def _entry(database: Database, reservation_id: uuid.UUID) -> CreditLedgerEntry:
    async with database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
        )
        entry = found.scalars().one()
        session.expunge(entry)
        return entry


async def _movement(database: Database, op_id: str) -> BalanceMovement:
    async with database.session() as session:
        found = await session.execute(select(BalanceMovement).where(BalanceMovement.op_id == op_id))
        movement = found.scalars().one()
        session.expunge(movement)
        return movement


async def _owed(database: Database) -> list[str]:
    """Every movement that has still to land."""
    async with database.session() as session:
        found = await session.execute(
            select(BalanceMovement.op_id).where(BalanceMovement.state == MovementState.PENDING)
        )
        return list(found.scalars().all())


async def _remaining(
    metering: CreditService, database: Database, subscription: Subscription, now: datetime
) -> Decimal:
    """The 5-hour window at `now` — one instant per test, so no refill moves a figure."""
    async with database.session() as session:
        usage = await metering.usage(session, subscription, now)
    return usage.general.remaining_5h


async def test_an_admission_outlives_the_transaction_that_asked_for_it(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The reason `reserve` has no session: the reservation is not part of the caller's
    transaction, so its failure cannot take the record of a debit away with it.

    The caller fails after the admission — the ordinary shape of a request that is refused
    later in its own work. What must remain is a `reserved` row and a debit, with the two
    agreeing, so the release path (or the sweeper, if even that never runs) has something
    to return. Under the old shape the rollback deleted the row and left the credits gone.
    """
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    before = await _remaining(metering, database, subscription, now)

    with pytest.raises(RuntimeError, match="the request failed after it was admitted"):
        async with database.session():
            await metering.reserve(
                subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(20)
            )
            raise RuntimeError("the request failed after it was admitted")

    entries = await _entries(database, student)
    assert len(entries) == 1
    assert entries[0].status is LedgerStatus.RESERVED
    assert entries[0].held_credits == Decimal(20)
    assert before - await _remaining(metering, database, subscription, now) == Decimal(20)

    async with database.session() as session:
        returned = await metering.release(
            session, subscription, reservation=reservation_of(entries[0]), at=now
        )
    assert returned == Decimal(20)
    assert await _remaining(metering, database, subscription, now) == before


async def test_an_admission_never_waits_for_a_connection_its_callers_hold(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Every caller of `reserve` that already holds a transaction holds a connection with it, so
    a full pool of them must still each get the one more their admission needs."""
    subscription = plan(student, Tier.IDLE)

    async with AsyncExitStack() as callers:
        for _ in range(POOL_SIZE + POOL_MAX_OVERFLOW):
            caller = await callers.enter_async_context(database.session())
            await caller.execute(text("SELECT 1"))
        async with asyncio.timeout(LOCK_WAIT_TIMEOUT_SECONDS):
            admission = await metering.reserve(
                subscription,
                action=Action.ATTACHMENT_PROCESSING,
                now=datetime.now(UTC),
                hold=Decimal(20),
            )

    assert admission.reservation is not None


async def test_a_pending_reservation_books_nothing_and_is_recovered_by_the_sweep(
    metering: CreditService, database: Database, student: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process killed between the two phases, which is the only window this shape opens.

    Phase one commits the row and the movement; the process gets no further, not even to the
    closing a failure is given, so nothing was debited. The action must not be settleable or
    releasable in that state — a settlement would charge against credits that were never
    taken, and a release would return hold credits the student still has. What resolves it is
    the sweep, landing the movement the killed process left owed: one debit, one `reserved`
    row, and the figures agreeing.
    """
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    before = await _remaining(metering, database, subscription, now)

    async def killed(*_: object) -> None:
        raise RuntimeError("the process went away between the two phases")

    monkeypatch.setattr(metering.movements, "land", killed)
    monkeypatch.setattr(metering, "abandon", killed)
    with pytest.raises(RuntimeError, match="the process went away"):
        await metering.reserve(
            subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(20)
        )
    monkeypatch.undo()

    entries = await _entries(database, student)
    assert len(entries) == 1
    pending = reservation_of(entries[0])
    assert entries[0].status is LedgerStatus.PENDING
    assert await _remaining(metering, database, subscription, now) == before

    async with database.session() as session:
        assert await metering.settle(session, subscription, reservation=pending, at=now) is None
        assert await metering.release(
            session, subscription, reservation=pending, at=now
        ) == Decimal(0)
    assert (await _entry(database, entries[0].reservation_id)).status is LedgerStatus.PENDING

    assert await metering.movements.sweep(now) == 1

    recovered = await _entry(database, entries[0].reservation_id)
    assert recovered.status is LedgerStatus.RESERVED
    assert recovered.held_credits == Decimal(20)
    assert before - await _remaining(metering, database, subscription, now) == Decimal(20)
    movement = await _movement(database, f"hold:{entries[0].reservation_id}")
    assert movement.kind is MovementKind.HOLD
    assert movement.state is MovementState.APPLIED


@pytest.mark.parametrize(
    ("step", "completes"),
    [("_land_asked", False), ("_land_asked", True), ("land", True)],
    ids=["before the debit", "before the debit is recorded", "before the answer is read"],
)
async def test_an_admission_that_ends_without_its_answer_holds_nothing(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    completes: bool,
) -> None:
    """Its caller never learned the action's id, so nobody else would ever close it.

    Wherever it is interrupted: with nothing taken, with the credits gone and only the
    bucket's marker to say so, or with the hold in place.
    """
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    # Held by another action, so that credits given back twice would show.
    await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(30)
    )
    before = await _remaining(metering, database, subscription, now)
    landing = getattr(metering.movements, step)

    async def interrupted(*arguments: object) -> None:
        monkeypatch.undo()
        if completes:
            await landing(*arguments)
        raise asyncio.CancelledError

    monkeypatch.setattr(metering.movements, step, interrupted)
    with pytest.raises(asyncio.CancelledError):
        await metering.reserve(
            subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(20)
        )

    _, unanswered = await _entries(database, student)
    assert unanswered.status is LedgerStatus.RELEASED
    assert unanswered.unaccounted_credits is None

    await metering.movements.sweep(now)

    assert await _remaining(metering, database, subscription, now) == before
    assert await _owed(database) == []


async def test_a_refused_admission_voids_its_row_and_holds_nothing(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.8's hard block, in the records: nothing spent, nothing held, and the *ask* kept.

    The row is not deleted. An admission that was asked for and refused is a fact about the
    action, and its id must not be reusable — but it holds zero, because nothing was ever
    taken, which is what tells a refused admission apart from a released one.
    """
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    before = await _remaining(metering, database, subscription, now)
    limits = capacities_for(metering.settings, Tier.IDLE, Pool.GENERAL)
    hold = limits.five_hour + Decimal(1)

    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=hold
    )

    assert admission.reservation is None
    assert admission.refusal is Refusal.EXCEEDS_WINDOW
    assert admission.reset_at is None  # larger than the window itself, so never affordable
    assert admission.held_credits == hold
    assert await _remaining(metering, database, subscription, now) == before

    entries = await _entries(database, student)
    assert len(entries) == 1
    assert entries[0].status is LedgerStatus.RELEASED
    assert entries[0].held_credits == Decimal(0)
    assert entries[0].charged_credits is None  # nothing was ever settled
    movement = await _movement(database, f"hold:{entries[0].reservation_id}")
    assert movement.state is MovementState.REFUSED
    assert movement.applied_at is None


async def test_a_landing_that_has_already_happened_moves_nothing(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A replay — the sweeper racing the caller that landed it, or a redelivery — reports
    that the decision was already taken and moves nothing.

    `reserve` landed this hold itself, so every later landing of the same operation is the
    replay: `applied` is false and `spend` is `None`, because the answer belongs to the call
    that took it. The bucket balances are what proves it — a second landing would take the
    hold twice.
    """
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(20)
    )
    assert admission.reservation is not None
    op_id = f"hold:{admission.reservation.id}"
    held = await _remaining(metering, database, subscription, now)

    landed = await metering.movements.land(op_id)
    again = await metering.movements.land(op_id)

    assert landed.state is MovementState.APPLIED
    assert landed.applied is False
    assert landed.spend is None
    assert again.state is MovementState.APPLIED
    assert again.applied is False
    assert again.spend is None
    assert await _remaining(metering, database, subscription, now) == held


async def test_a_step_that_runs_twice_extends_the_hold_once(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """`step` is the step's identity, so a retried step finds the extension it already took.

    The second call is the same step asking for the same amount again — a job that was
    retried after the extension had landed. It must report the hold it already has, not
    hold a second time for work the action was already funded for.
    """
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(20)
    )
    assert admission.reservation is not None
    reservation: Reservation = admission.reservation

    first = await metering.top_up(
        subscription, reservation=reservation, amount=Decimal(30), step="wider", now=now
    )
    second = await metering.top_up(
        subscription, reservation=reservation, amount=Decimal(30), step="wider", now=now
    )

    assert first is not None and first.credits == Decimal(50)
    assert second is not None and second.credits == Decimal(50)
    assert (await _entry(database, reservation.id)).held_credits == Decimal(50)
    movement = await _movement(database, f"top:{reservation.id}:wider")
    assert movement.state is MovementState.APPLIED


@pytest.mark.parametrize("closes", ["before the step asks", "before the step lands"])
async def test_a_step_takes_nothing_for_an_action_that_closed_first(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    closes: str,
) -> None:
    """Work an action leaves running can ask for more after the action has settled, and nothing
    settles it a second time."""
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    # Held by another action, so that credits given back twice would show.
    await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(30)
    )
    before = await _remaining(metering, database, subscription, now)
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(20)
    )
    assert admission.reservation is not None
    reservation: Reservation = admission.reservation
    landing = metering.movements.land

    async def settle() -> None:
        async with database.session() as session:
            await metering.settle(session, subscription, reservation=reservation, at=now)

    async def settled_first(op_id: str) -> Landing:
        monkeypatch.undo()
        await settle()
        return await landing(op_id)

    if closes == "before the step asks":
        await settle()
    else:
        monkeypatch.setattr(metering.movements, "land", settled_first)
    extended = await metering.top_up(
        subscription, reservation=reservation, amount=Decimal(15), step="read", now=now
    )

    assert extended is None
    assert await _remaining(metering, database, subscription, now) == before
    assert await _owed(database) == []
    assert await exposures(database, student) == 0
    assert (await _entry(database, reservation.id)).held_credits == Decimal(20)


async def test_a_step_interrupted_after_its_debit_is_given_back_once_its_action_closes(
    metering: CreditService, database: Database, student: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bucket was debited and the row still says owed, so the credits are only found by
    landing the step again — after the action that would have settled them has gone."""
    subscription = plan(student, Tier.IDLE)
    now = datetime.now(UTC)
    # Held by another action, so that credits given back twice would show.
    await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(30)
    )
    before = await _remaining(metering, database, subscription, now)
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=Decimal(20)
    )
    assert admission.reservation is not None
    landing = metering.movements._land_asked

    async def interrupted(*arguments: Any) -> None:
        await landing(*arguments)
        raise RuntimeError("the connection went away before the commit")

    monkeypatch.setattr(metering.movements, "_land_asked", interrupted)
    with pytest.raises(RuntimeError, match="the connection went away"):
        await metering.top_up(
            subscription,
            reservation=admission.reservation,
            amount=Decimal(15),
            step="read",
            now=now,
        )
    monkeypatch.undo()
    assert await exposures(database, student) == 0  # the step makes no call
    async with database.session() as session:
        await metering.settle(session, subscription, reservation=admission.reservation, at=now)
    assert await _remaining(metering, database, subscription, now) == before - Decimal(15)

    assert await metering.movements.sweep(now) == 1

    assert await _remaining(metering, database, subscription, now) == before
    assert await _owed(database) == []
    assert await metering.movements.sweep(now) == 0


async def test_a_refused_top_up_is_asked_again_once_the_window_refills(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A refusal took nothing, so it is not the step's last word.

    A job that was refused and then retried must be able to hold for its work once the
    window has refilled — otherwise one temporary refusal degrades the action for good. The
    retry reaches the same movement, finds it refused, and asks again at the instant it is
    actually asking; the operation's marker holds no refusal to answer it with.
    """
    subscription = plan(student, Tier.PLUS)
    now = datetime.now(UTC)
    limits = capacities_for(metering.settings, Tier.PLUS, Pool.GENERAL)
    admission = await metering.reserve(
        subscription, action=Action.ATTACHMENT_PROCESSING, now=now, hold=limits.five_hour - 3
    )
    assert admission.reservation is not None
    reservation: Reservation = admission.reservation

    # More than the three credits left, and less than a refilled five-hour window holds.
    step = Decimal(50)
    refused = await metering.top_up(
        subscription, reservation=reservation, amount=step, step="bound:50", now=now
    )
    assert refused is None

    later = now + timedelta(hours=5)
    allowed = await metering.top_up(
        subscription, reservation=reservation, amount=step, step="bound:50", now=later
    )

    assert allowed is not None
    assert allowed.credits == limits.five_hour - 3 + step
    assert (await _entry(database, reservation.id)).held_credits == allowed.credits
    movement = await _movement(database, f"top:{reservation.id}:bound:50")
    assert movement.state is MovementState.APPLIED
