"""The scheduled sweep that closes what metered work leaves open (§18.5, §24.4, §32.155).

An action a dead process stranded is released once no work could still be running under it, a
movement a killed process left owed is landed, and what a release before §32.155 still held is
handed back. The job keeps the name of the holds it once returned (`SWEEP_HOLDS`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from config.base import AppSettings
from eulen.accounts.credits import CreditService
from eulen.accounts.jobs import (
    CONTEXT_METERING,
    SWEEP_HOLDS,
    ensure_accounts_schedules,
    sweep_holds,
)
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus
from eulen.data.engine import AFTER_COMMIT, Database
from eulen.data.scheduling import DueWork
from eulen.security.jobs import CONTEXT_DATABASE
from tests.eulen.accounts.test_credits import (
    drain,
    held_before,
    metering,
    metering_settings,
    plan,
    stored_plan,
    student,
)

__all__ = ["metering", "metering_settings", "student"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("database", "redis")


async def _entry(database: Database, reservation_id: uuid.UUID) -> CreditLedgerEntry:
    async with database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
        )
        entry = found.scalars().one()
        session.expunge(entry)
        return entry


async def _age(database: Database, reservation_id: uuid.UUID, *, by: timedelta) -> None:
    """Move a row's clock back, as if its work had started `by` ago."""
    async with database.session() as session:
        await session.execute(
            update(CreditLedgerEntry)
            .where(CreditLedgerEntry.reservation_id == reservation_id)
            .values(created_at=CreditLedgerEntry.created_at - by)
        )


async def test_the_sweep_returns_older_holds_releases_stranded_actions_and_reschedules(
    metering: CreditService,
    metering_settings: AppSettings,
    database: Database,
    student: uuid.UUID,
) -> None:
    subscription = await stored_plan(database, student)  # the plan a sweep resolves
    now = datetime.now(UTC)
    window = Decimal(str(metering_settings.credits_plus_5h))
    older = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
    stranded = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
    fresh = await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
    assert older.reservation is not None
    assert stranded.reservation is not None
    assert fresh.reservation is not None
    # An action the release before §32.155 admitted: still open, and holding what it took.
    await held_before(database, older.reservation.id, held_credits=Decimal(20))
    await drain(metering, database, subscription, "20", at=now)
    # A call the stranded action had cleared, and that nobody saw the end of.
    clearance = await metering.open_call(
        subscription,
        reservation_id=stranded.reservation.id,
        bound=Decimal(5),
        absorbed=False,
        now=now,
    )
    assert clearance.exposure is not None
    await _age(
        database,
        stranded.reservation.id,
        by=timedelta(seconds=metering_settings.metering_concurrency_lease_seconds + 60),
    )

    outcome = await sweep_holds({CONTEXT_METERING: metering, CONTEXT_DATABASE: database})

    # `movements_applied=0`: the sweep's last step is the outbox's backstop, and the movement
    # the first step queued landed at its own commit.
    assert outcome == "legacy_holds_returned=1 actions_released=1 movements_applied=0"
    returned = await _entry(database, older.reservation.id)
    assert (returned.status, returned.held_credits) == (LedgerStatus.RESERVED, Decimal(0))
    async with database.session() as session:
        usage = await metering.usage(session, subscription, now)
    assert usage.general.remaining_5h == window
    assert (await _entry(database, stranded.reservation.id)).status is LedgerStatus.RELEASED
    assert (await _entry(database, fresh.reservation.id)).status is LedgerStatus.RESERVED
    # The swept action says what it may have spent and cannot measure — the call it had in
    # flight, on the row — and the action that is simply still running says nothing of the kind.
    assert (await _entry(database, stranded.reservation.id)).unaccounted_credits == Decimal(5)
    assert (await _entry(database, fresh.reservation.id)).unaccounted_credits is None
    async with database.session() as session:
        scheduled = (
            (await session.execute(select(DueWork).where(DueWork.kind == SWEEP_HOLDS)))
            .scalars()
            .all()
        )
    assert len(scheduled) == 1
    assert scheduled[0].next_run_at > now

    again = await sweep_holds({CONTEXT_METERING: metering, CONTEXT_DATABASE: database})
    assert again == "legacy_holds_returned=0 actions_released=0 movements_applied=0"

    # A worker of the release before, still running the older action, adds to the hold the
    # sweep has emptied. What it added is returned as the first hold was.
    await held_before(database, older.reservation.id, held_credits=Decimal(7))
    await drain(metering, database, subscription, "7", at=now)
    topped = await sweep_holds({CONTEXT_METERING: metering, CONTEXT_DATABASE: database})
    assert topped == "legacy_holds_returned=1 actions_released=0 movements_applied=0"
    async with database.session() as session:
        usage = await metering.usage(session, subscription, now)
    assert usage.general.remaining_5h == window


async def test_the_sweep_lands_a_movement_a_killed_process_left_owed(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """A purchase's grant whose after-commit work never ran: the row is durable, and the
    sweep is what makes it more than a log."""
    now = datetime.now(UTC)
    async with database.session() as session:
        await metering.movements.queue(
            session,
            op_id="grant:cs_killed",
            user_id=student,
            pool=None,
            amount=Decimal(70),
            from_overage=True,
            at=now,
        )
        session.info.pop(AFTER_COMMIT, None)  # the work a killed process never got to

    outcome = await sweep_holds({CONTEXT_METERING: metering, CONTEXT_DATABASE: database})

    assert outcome == "legacy_holds_returned=0 actions_released=0 movements_applied=1"
    async with database.session() as session:
        usage = await metering.usage(session, plan(student), now)
    assert usage.overage_credits == Decimal(70)


async def test_the_dispatcher_seeds_the_sweep_once(database: Database) -> None:
    now = datetime.now(UTC)
    await ensure_accounts_schedules(database, now)
    await ensure_accounts_schedules(database, now)

    async with database.session() as session:
        rows = (
            (await session.execute(select(DueWork).where(DueWork.kind == SWEEP_HOLDS)))
            .scalars()
            .all()
        )
    assert len(rows) == 1
