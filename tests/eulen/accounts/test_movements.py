"""The metering outbox: one economic effect, owed in Postgres, landed exactly once
(`eulen.accounts.movements`, §4.4, §18.6, §23.3).

**Two halves of one guard, and these tests pin both.** A `balance_movements` row written in
the same transaction as the write that authorised it is what makes an effect *owed*; the
marker the Lua script writes beside the amount is what says it already *landed*. A rollback
takes the cause and the effect away together. A crash after the commit leaves the row
`pending` and the sweep lands it. A crash between the script's write and the row's own flip
leaves the marker behind, and the replay reads the state back instead of moving the amount
again. Each is a failure this design exists for, so each is asserted against real Postgres
and real Redis rather than reasoned about.

The live balance is read where a student's own view reads it (`CreditService.usage`) and
the mirror from its own rows, because the property is that the two agree after every path
here. Since §32.155 nothing moves a balance any other way: an action takes nothing before its
work, and its charge is one of these.

**Two things only a landing can do are pinned here too.** A charge that takes purchased
credits below zero writes on its action how much they did not cover, because only the landing
knows the balance it met. And a movement a release before §32.155 left asking the bucket for
a hold comes to rest refused, having taken nothing.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from config.base import AppSettings
from eulen.accounts import movements
from eulen.accounts.credits import CreditService
from eulen.accounts.entitlements import capacities_for
from eulen.accounts.metering import (
    Action,
    BalanceMovement,
    CreditBucket,
    CreditLedgerEntry,
    LedgerStatus,
    MovementKind,
    MovementState,
    OverageBalance,
    Pool,
    Window,
)
from eulen.accounts.subscriptions import Tier
from eulen.data.engine import AFTER_COMMIT, Database
from tests.eulen.accounts.test_credits import metering, metering_settings, plan, student

__all__ = ["metering", "metering_settings", "student"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("database", "redis")


async def _movement(database: Database, op_id: str) -> BalanceMovement | None:
    async with database.session() as session:
        found = await session.execute(select(BalanceMovement).where(BalanceMovement.op_id == op_id))
        return found.scalars().first()


async def _overage_row(database: Database, user_id: uuid.UUID) -> OverageBalance | None:
    async with database.session() as session:
        found = await session.execute(
            select(OverageBalance).where(OverageBalance.user_id == user_id)
        )
        return found.scalars().first()


async def _overage(metering: CreditService, database: Database, user_id: uuid.UUID) -> Decimal:
    """What the purchased-credit ledger holds live, as a student's own view reads it."""
    async with database.session() as session:
        usage = await metering.usage(session, plan(user_id, Tier.IDLE), datetime.now(UTC))
    return usage.overage_credits


async def _owed(
    metering: CreditService,
    database: Database,
    user_id: uuid.UUID,
    *,
    op_id: str,
    amount: Decimal,
    at: datetime,
    pool: Pool | None = None,
    from_overage: bool = True,
    reservation_id: uuid.UUID | None = None,
) -> None:
    """Record an effect and leave it owed — the state a crash between the commit and its
    after-commit work leaves behind.

    `queue` is the real recording path; what is dropped is the callback it registers
    (`AFTER_COMMIT`), which is exactly the work a killed process never got to. The row
    commits `pending`, which is what every recovery path under test is for.
    """
    async with database.session() as session:
        await metering.movements.queue(
            session,
            op_id=op_id,
            user_id=user_id,
            pool=pool,
            amount=amount,
            from_overage=from_overage,
            at=at,
            reservation_id=reservation_id,
        )
        session.info.pop(AFTER_COMMIT, None)


async def _action(
    database: Database,
    user_id: uuid.UUID,
    *,
    from_overage: bool,
    status: LedgerStatus = LedgerStatus.RESERVED,
    held: Decimal = Decimal(0),
) -> uuid.UUID:
    """An action's row, for a movement that names the action it charges."""
    reservation = uuid.uuid4()
    async with database.session() as session:
        session.add(
            CreditLedgerEntry(
                user_id=user_id,
                reservation_id=reservation,
                action=Action.REASONING_MESSAGE,
                pool=Pool.GENERAL,
                status=status,
                held_credits=held,
                from_overage=from_overage,
            )
        )
    return reservation


async def _entry(database: Database, reservation_id: uuid.UUID) -> CreditLedgerEntry:
    async with database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
        )
        entry = found.scalars().one()
        session.expunge(entry)
        return entry


async def test_a_movement_commits_with_its_cause_and_rolls_back_with_it(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The durability property in one shape: the row and the write that authorises it are
    one transaction.

    A failure in the authorising write leaves nothing owed — no row, so no sweep and no
    redelivery has anything to land — and a success leaves the fact recorded under its
    operation's name and the credits on the balance.
    """
    now = datetime.now(UTC)

    with pytest.raises(RuntimeError):
        async with database.session() as session:
            await metering.movements.queue(
                session,
                op_id="grant:cs_rolled_back",
                user_id=student,
                pool=None,
                amount=Decimal("100"),
                from_overage=True,
                at=now,
            )
            raise RuntimeError("the write that authorised the effect failed")

    assert await _movement(database, "grant:cs_rolled_back") is None
    assert await _overage_row(database, student) is None

    async with database.session() as session:
        assert await metering.movements.queue(
            session,
            op_id="grant:cs_committed",
            user_id=student,
            pool=None,
            amount=Decimal("100"),
            from_overage=True,
            at=now,
        )
    assert await _movement(database, "grant:cs_committed") is not None
    assert await _overage(metering, database, student) == Decimal("100")


async def test_a_duplicate_queue_records_the_fact_once(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """`op_id` is the operation's name, so a redelivered event reaches the same row and
    loses the insert: one fact, one row, one effect, however many deliveries arrive."""
    now = datetime.now(UTC)

    async with database.session() as session:
        first = await metering.movements.queue(
            session,
            op_id="grant:cs_dupe",
            user_id=student,
            pool=None,
            amount=Decimal("60"),
            from_overage=True,
            at=now,
        )
    async with database.session() as session:
        second = await metering.movements.queue(
            session,
            op_id="grant:cs_dupe",
            user_id=student,
            pool=None,
            amount=Decimal("60"),
            from_overage=True,
            at=now,
        )

    assert first is True
    assert second is False
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(BalanceMovement).where(BalanceMovement.op_id == "grant:cs_dupe")
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert await _overage(metering, database, student) == Decimal("60")


async def test_the_sweep_lands_what_a_killed_process_left_owed(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The backstop: a commit whose after-commit work never ran leaves the effect owed,
    and the sweep lands it — once. A crash costs a student nothing they paid for."""
    now = datetime.now(UTC)
    await _owed(metering, database, student, op_id="grant:cs_crashed", amount=Decimal("70"), at=now)
    crashed = await _movement(database, "grant:cs_crashed")
    assert crashed is not None and crashed.state is MovementState.PENDING

    assert await metering.movements.sweep(now) == 1
    assert await _overage(metering, database, student) == Decimal("70")
    landed = await _movement(database, "grant:cs_crashed")
    assert landed is not None and landed.state is MovementState.APPLIED

    assert await metering.movements.sweep(now) == 0
    assert await _overage(metering, database, student) == Decimal("70")


async def test_a_movement_that_cannot_land_keeps_nothing_behind_it_waiting(
    metering: CreditService, database: Database, student: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep reads oldest first, so if it read one page alone, a page of movements that fail
    every time would be the only one it ever read."""
    monkeypatch.setattr(movements, "SWEEP_BATCH", 1)
    now = datetime.now(UTC)
    # It names no ledger, as no movement recorded now can, so nothing can land it.
    await _owed(metering, database, student, op_id="grant:cs_stuck", amount=Decimal("10"), at=now)
    async with database.session() as session:
        await session.execute(
            update(BalanceMovement)
            .where(BalanceMovement.op_id == "grant:cs_stuck")
            .values(from_overage=None)
        )
    await _owed(metering, database, student, op_id="grant:cs_behind", amount=Decimal("70"), at=now)

    assert await metering.movements.sweep(now) == 1

    assert await _overage(metering, database, student) == Decimal("70")
    stuck = await _movement(database, "grant:cs_stuck")
    assert stuck is not None and stuck.state is MovementState.PENDING


async def test_a_replay_after_a_crash_between_the_two_writes_lands_nothing_twice(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The other crash window: the script wrote the amount and its marker, and this
    module's own commit to `applied` never happened.

    The replay's only job is to see what the first attempt left behind — the marker says
    the amount landed, so it is not moved again, and the mirror is brought level with the
    state that landed rather than with a second application of it.
    """
    now = datetime.now(UTC)
    await _owed(metering, database, student, op_id="grant:cs_replay", amount=Decimal("40"), at=now)
    assert await metering.movements.sweep(now) == 1
    assert await _overage(metering, database, student) == Decimal("40")

    # As that crash leaves things: the row back to `pending`, and a mirror that has
    # drifted away from the live balance in the meantime.
    async with database.session() as session:
        await session.execute(
            update(BalanceMovement)
            .where(BalanceMovement.op_id == "grant:cs_replay")
            .values(state=MovementState.PENDING, applied_at=None)
            .execution_options(synchronize_session=False)
        )
        stored = (
            (await session.execute(select(OverageBalance).where(OverageBalance.user_id == student)))
            .scalars()
            .one()
        )
        stored.balance = Decimal("0")

    assert await metering.movements.apply("grant:cs_replay")

    replayed = await _movement(database, "grant:cs_replay")
    assert replayed is not None and replayed.state is MovementState.APPLIED
    assert await _overage(metering, database, student) == Decimal("40")
    level = await _overage_row(database, student)
    assert level is not None and level.balance == Decimal("40")


async def test_concurrent_applies_of_one_movement_serialise_and_land_once(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Two things reaching for one movement at once — a sweep and a redelivered event —
    must not land it twice. The row's lock is what decides who applies and who observes."""
    now = datetime.now(UTC)
    await _owed(metering, database, student, op_id="grant:cs_race", amount=Decimal("50"), at=now)

    results = await asyncio.gather(
        metering.movements.apply("grant:cs_race"),
        metering.movements.apply("grant:cs_race"),
    )

    assert sorted(results) == [False, True]
    assert await _overage(metering, database, student) == Decimal("50")
    once = await _overage_row(database, student)
    assert once is not None and once.balance == Decimal("50")


async def test_a_zero_amount_movement_still_writes_the_mirror_back(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A settle whose work cost its student nothing moves nothing — and still brings the
    mirror level with the live balance. Zero is a real amount with a real job (§4.4)."""
    now = datetime.now(UTC)
    async with database.session() as session:
        assert await metering.movements.queue(
            session,
            op_id="grant:cs_drift",
            user_id=student,
            pool=None,
            amount=Decimal("100"),
            from_overage=True,
            at=now,
        )
    # A mirror that has fallen behind the live balance, as a lost write-back leaves it.
    async with database.session() as session:
        stored = (
            (await session.execute(select(OverageBalance).where(OverageBalance.user_id == student)))
            .scalars()
            .one()
        )
        stored.balance = Decimal("0")
    assert await _overage(metering, database, student) == Decimal("100")

    async with database.session() as session:
        assert await metering.movements.queue(
            session,
            op_id=f"settle:{uuid.uuid4()}",
            user_id=student,
            pool=Pool.GENERAL,
            amount=Decimal("0"),
            from_overage=True,
            at=now,
        )

    assert await _overage(metering, database, student) == Decimal("100")
    levelled = await _overage_row(database, student)
    assert levelled is not None and levelled.balance == Decimal("100")


async def test_an_overage_effect_names_no_pool(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Purchased credits are one balance per account and not per pool (§18.7), so a grant,
    a refund or a dispute moves them with no pool of its own — and the row says so."""
    now = datetime.now(UTC)
    async with database.session() as session:
        assert await metering.movements.queue(
            session,
            op_id="grant:cs_no_pool",
            user_id=student,
            pool=None,
            amount=Decimal("25"),
            from_overage=True,
            at=now,
        )

    movement = await _movement(database, "grant:cs_no_pool")
    assert movement is not None
    assert movement.pool is None
    assert movement.from_overage is True
    assert movement.state is MovementState.APPLIED
    assert await _overage(metering, database, student) == Decimal("25")


async def test_a_window_effect_names_its_pool_and_lands_on_both_windows(
    metering: CreditService, metering_settings: AppSettings, database: Database, student: uuid.UUID
) -> None:
    """One signed amount moves both windows of the pool it names (`buckets._ADJUST`), and
    the row records which pool that was — the audit trail an overage effect deliberately
    does not have.

    The instants are all one fixed `base`, so nothing refills between the movement and its
    read and the arithmetic is exact rather than approximate.
    """
    base = datetime.now(UTC).replace(microsecond=0)
    limits = capacities_for(metering_settings, Tier.IDLE, Pool.GENERAL)
    await _owed(
        metering,
        database,
        student,
        op_id="late:rs_window:0123456789ab",
        amount=Decimal("-30"),
        at=base,
        pool=Pool.GENERAL,
        from_overage=False,
    )

    assert await metering.movements.sweep(base) == 1

    movement = await _movement(database, "late:rs_window:0123456789ab")
    assert movement is not None
    assert movement.pool is Pool.GENERAL
    assert movement.from_overage is False

    async with database.session() as session:
        rows = (
            (await session.execute(select(CreditBucket).where(CreditBucket.user_id == student)))
            .scalars()
            .all()
        )
    assert {row.window for row in rows} == set(Window)
    for row in rows:
        assert row.balance == limits.capacity(row.window) - Decimal("30")


async def test_an_effect_lands_in_the_plan_it_was_recorded_under(
    metering: CreditService, metering_settings: AppSettings, database: Database, student: uuid.UUID
) -> None:
    """An effect is applied against the capacities it was authorised under — never against a
    plan read back when it lands.

    The account here is charged on Plus and has no billing row, which `resolve` answers as
    Idle. Read off the account at apply time, a charge would seed the windows at Idle's far
    larger capacities and a return would be capped at them, so the durable record would be
    denominated in a plan the student was never on. Read off the row, a return is capped at
    the Plus window it belongs to, and the write-back carries the same capacities onto the
    mirror.
    """
    base = datetime.now(UTC).replace(microsecond=0)
    plus = plan(student, Tier.PLUS)
    limits = capacities_for(metering_settings, Tier.PLUS, Pool.GENERAL)

    for op_id, amount in (("late:rs_plan:0123456789ab", "-30"), ("legacy:hold:rs_plan", "50")):
        async with database.session() as session:
            assert await metering.movements.queue(
                session,
                op_id=op_id,
                user_id=student,
                pool=Pool.GENERAL,
                amount=Decimal(amount),
                from_overage=False,
                at=base,
                capacities=limits,
            )

    async with database.session() as session:
        usage = await metering.usage(session, plus, base)
    assert usage.general.remaining_5h == limits.five_hour
    assert usage.general.remaining_5d == limits.five_day

    async with database.session() as session:
        rows = (
            (await session.execute(select(CreditBucket).where(CreditBucket.user_id == student)))
            .scalars()
            .all()
        )
    assert {row.capacity for row in rows} == {limits.five_hour, limits.five_day}
    assert {row.balance for row in rows} == {limits.five_hour, limits.five_day}


# ------------------------------------- what purchased credits did not cover (§32.155) ---


async def test_a_charge_that_takes_purchased_credits_below_zero_says_so_on_its_action(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.7, §32.155: an action that started on purchased credits is charged in full, and the
    landing writes on its row the part they did not cover — no more than the charge, and no
    more than how far below zero it left them. Later charges add to it; one the credits cover
    adds nothing."""
    now = datetime.now(UTC)
    action = await _action(database, student, from_overage=True)

    async def charge(op_id: str, amount: str) -> None:
        async with database.session() as session:
            assert await metering.movements.queue(
                session,
                op_id=op_id,
                user_id=student,
                pool=Pool.GENERAL,
                amount=Decimal(amount),
                from_overage=True,
                at=now,
                reservation_id=action,
            )

    async def grant(op_id: str, amount: str) -> None:
        async with database.session() as session:
            assert await metering.movements.queue(
                session,
                op_id=op_id,
                user_id=student,
                pool=None,
                amount=Decimal(amount),
                from_overage=True,
                at=now,
            )

    await grant("grant:cs_ten", "10")
    await charge(f"settle:{action}", "-25")
    assert await _overage(metering, database, student) == Decimal(-15)
    assert (await _entry(database, action)).uncovered_credits == Decimal(15)

    await charge(f"late:{action}:0123456789ab", "-5")
    assert await _overage(metering, database, student) == Decimal(-20)
    assert (await _entry(database, action)).uncovered_credits == Decimal(20)

    await grant("grant:cs_hundred", "100")
    await charge(f"late:{action}:ba9876543210", "-30")
    assert await _overage(metering, database, student) == Decimal(50)
    assert (await _entry(database, action)).uncovered_credits == Decimal(20)

    # A charge that crosses zero is uncovered only by the part below it.
    await charge(f"late:{action}:crossing", "-58")
    assert await _overage(metering, database, student) == Decimal(-8)
    assert (await _entry(database, action)).uncovered_credits == Decimal(28)


async def test_only_a_charge_on_purchased_credits_for_an_action_records_what_was_uncovered(
    metering: CreditService, metering_settings: AppSettings, database: Database, student: uuid.UUID
) -> None:
    """A clawback names no action, so it takes the balance below zero and writes nothing else
    (§19.4). A charge on the windows takes them below zero by design, and that is no money of
    Eulen that the ceiling does not already count from its lines."""
    now = datetime.now(UTC).replace(microsecond=0)
    limits = capacities_for(metering_settings, Tier.IDLE, Pool.GENERAL)
    action = await _action(database, student, from_overage=False)

    async with database.session() as session:
        assert await metering.movements.queue(
            session,
            op_id="refund:pi_clawback:cs_spent",
            user_id=student,
            pool=None,
            amount=Decimal(-40),
            from_overage=True,
            at=now,
        )
        assert await metering.movements.queue(
            session,
            op_id=f"settle:{action}",
            user_id=student,
            pool=Pool.GENERAL,
            amount=-(limits.five_hour + 7),
            from_overage=False,
            at=now,
            capacities=limits,
            reservation_id=action,
        )

    # Read at the instant of the charge: a later one has refilled part of what it took.
    async with database.session() as session:
        usage = await metering.usage(session, plan(student, Tier.IDLE), now)
    assert usage.overage_credits == Decimal(-40)
    assert usage.general.remaining_5h == Decimal(-7)
    assert (await _entry(database, action)).uncovered_credits is None
    for op_id in ("refund:pi_clawback:cs_spent", f"settle:{action}"):
        landed = await _movement(database, op_id)
        assert landed is not None and landed.state is MovementState.APPLIED


async def test_a_replayed_charge_records_what_was_uncovered_once(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """The crash between the two writes, for a charge: the amount and its marker landed, and
    the transaction that would have marked the row applied and written the uncovered part
    never committed. The replay moves nothing and writes the part from the balance the first
    attempt left."""
    now = datetime.now(UTC)
    action = await _action(database, student, from_overage=True)
    await _owed(
        metering,
        database,
        student,
        op_id=f"settle:{action}",
        amount=Decimal(-25),
        at=now,
        pool=Pool.GENERAL,
        reservation_id=action,
    )
    assert await metering.movements.sweep(now) == 1
    assert (await _entry(database, action)).uncovered_credits == Decimal(25)

    # As that crash leaves things: the row still owed, and nothing written on the action.
    async with database.session() as session:
        await session.execute(
            update(BalanceMovement)
            .where(BalanceMovement.op_id == f"settle:{action}")
            .values(state=MovementState.PENDING, applied_at=None)
        )
        await session.execute(
            update(CreditLedgerEntry)
            .where(CreditLedgerEntry.reservation_id == action)
            .values(uncovered_credits=None)
        )

    assert await metering.movements.apply(f"settle:{action}")
    assert not await metering.movements.apply(f"settle:{action}")

    assert await _overage(metering, database, student) == Decimal(-25)
    assert (await _entry(database, action)).uncovered_credits == Decimal(25)


# ---------------------------------- what a release before §32.155 left asking (§30.4) ---


async def test_a_hold_an_older_release_left_asking_comes_to_rest_having_taken_nothing(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Before §32.155 an admission asked the bucket for its hold through a movement, and a
    stepped action for more the same way. One still owed when this release deployed is never
    answered: nothing asks any more, so it is refused, an admission that was waiting on it is
    released, and no balance moves. An action that was already running keeps running."""
    now = datetime.now(UTC)
    waiting = await _action(
        database, student, from_overage=False, status=LedgerStatus.PENDING, held=Decimal(20)
    )
    running = await _action(database, student, from_overage=False)
    async with database.session() as session:
        for op_id, kind, reservation in (
            (f"hold:{waiting}", MovementKind.HOLD, waiting),
            (f"top:{running}:wider", MovementKind.TOP_UP, running),
        ):
            session.add(
                BalanceMovement(
                    op_id=op_id,
                    kind=kind,
                    reservation_id=reservation,
                    user_id=student,
                    pool=Pool.GENERAL,
                    amount=Decimal(-20),
                    state=MovementState.PENDING,
                    effective_at=now,
                )
            )

    first = await metering.movements.sweep(now)
    second = await metering.movements.sweep(now)

    assert (first, second) == (2, 0)
    for op_id in (f"hold:{waiting}", f"top:{running}:wider"):
        rested = await _movement(database, op_id)
        assert rested is not None
        assert rested.state is MovementState.REFUSED
        assert rested.applied_at is None
    released = await _entry(database, waiting)
    assert (released.status, released.held_credits) == (LedgerStatus.RELEASED, Decimal(0))
    assert released.settled_at is not None
    assert (await _entry(database, running)).status is LedgerStatus.RESERVED
    async with database.session() as session:
        buckets = (
            (await session.execute(select(CreditBucket).where(CreditBucket.user_id == student)))
            .scalars()
            .all()
        )
    assert buckets == []
