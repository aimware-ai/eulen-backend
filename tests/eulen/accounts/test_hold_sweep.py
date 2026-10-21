"""The scheduled sweep that closes what metered work leaves open (§11.3, §18.5, §24.4).

A settled turn's retention is returned once its post-turn work has had its window, and a hold
a dead process stranded is released once no work could still be running under it — both are
credits a student could otherwise never spend again.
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
from eulen.accounts.subscriptions import Tier
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork
from eulen.security.jobs import CONTEXT_DATABASE
from tests.eulen.accounts.test_credits import metering, metering_settings, plan, student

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
    """Move a row's clock back, as if its work had started — or settled — `by` ago."""
    async with database.session() as session:
        await session.execute(
            update(CreditLedgerEntry)
            .where(CreditLedgerEntry.reservation_id == reservation_id)
            .values(
                created_at=CreditLedgerEntry.created_at - by,
                settled_at=CreditLedgerEntry.settled_at - by,
            )
        )


async def test_the_sweep_returns_retentions_releases_stranded_holds_and_reschedules(
    metering: CreditService,
    metering_settings: AppSettings,
    database: Database,
    student: uuid.UUID,
) -> None:
    subscription = plan(student, Tier.IDLE)  # the plan a sweep resolves for this student
    now = datetime.now(UTC)
    async with database.session() as session:
        turn = await metering.reserve(
            session, subscription, action=Action.MEDIUM_REASONING_MESSAGE, now=now
        )
        assert turn.reservation is not None
        await metering.settle(
            session, subscription, reservation=turn.reservation, at=now, retain=True
        )
        stranded = await metering.reserve(
            session,
            subscription,
            action=Action.ATTACHMENT_PROCESSING,
            now=now,
            hold=Decimal(5),
        )
        assert stranded.reservation is not None
        fresh = await metering.reserve(
            session,
            subscription,
            action=Action.ATTACHMENT_PROCESSING,
            now=now,
            hold=Decimal(5),
        )
        assert fresh.reservation is not None
    await _age(
        database,
        turn.reservation.id,
        by=timedelta(seconds=metering_settings.auxiliary_retention_seconds + 60),
    )
    await _age(
        database,
        stranded.reservation.id,
        by=timedelta(seconds=metering_settings.metering_concurrency_lease_seconds + 60),
    )

    outcome = await sweep_holds({CONTEXT_METERING: metering, CONTEXT_DATABASE: database})

    # `movements_applied=0`: the sweep's third closure is the outbox's backstop, and every
    # movement these two closures queued landed at its own commit. What it recovers is a
    # row whose apply never ran — pinned in `test_movements.py`, not here.
    assert outcome == "retentions_closed=1 holds_released=1 movements_applied=0"
    assert (await _entry(database, turn.reservation.id)).retention_closed_at is not None
    assert (await _entry(database, stranded.reservation.id)).status is LedgerStatus.RELEASED
    assert (await _entry(database, fresh.reservation.id)).status is LedgerStatus.RESERVED
    # The swept action says what it may have spent and cannot measure — the held amount, on the
    # row — and the action that is simply still running says nothing of the kind.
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
    assert again == "retentions_closed=0 holds_released=0 movements_applied=0"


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
