"""Admission: one transaction of its own, under the student's lock, that takes nothing
(`eulen.accounts.credits.reserve`, §18.5, §29.2, §32.155).

**Why this is a module of its own.** A `reserve` takes no session. It reads the balances,
asks the cost gate and writes the action's row in one transaction on a connection apart from
its caller's, under a lock keyed on the student alone. These tests pin each seam of that: the
row survives its caller's rollback, an admission waits neither for a connection nor for a row
its caller holds, one that ends without its answer is closed as it ends, a refusal writes
nothing, and admissions asked for at once cannot start more than may run at once.

**§29.2's token-bucket concurrency test, as §32.155 leaves it.** A window may now go below
zero by design: every action that started is charged what it cost. What is bounded is how far,
and by what: the admission lock and the concurrency limit, which let only so many actions
start on the same balance (`test_charges_of_actions_that_started_together_all_land`). That
each charge lands once however often it is delivered is the bucket's own test
(`test_buckets`).

Everything runs against real Postgres and real Redis, because the property under test is
what the two of them agree on after each path.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text

from config.base import AppSettings
from eulen.accounts.credits import Admission, CreditService, Recorded, Refusal
from eulen.accounts.ledger import Reservation, lock_account, reservation_of
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import POOL_MAX_OVERFLOW, POOL_SIZE, Database
from tests.conftest import LOCK_WAIT_TIMEOUT_SECONDS
from tests.eulen.accounts.test_call_exposures import exposures
from tests.eulen.accounts.test_credits import (
    call,
    credits_of,
    drain,
    metering,
    metering_settings,
    movements_of,
    plan,
    student,
)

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
    """The reason `reserve` has no session: the action's row is not part of the caller's
    transaction, so the caller's failure cannot take away the record that an action started.

    The caller fails after the admission — the ordinary shape of a request that is refused
    later in its own work. What must remain is the open row, so that whatever the action had
    already bought has something to be written against, and the release path (or the sweep,
    if even that never runs) something to close. Nothing was taken, so nothing is returned.
    """
    subscription = plan(student)
    now = datetime.now(UTC)
    before = await _remaining(metering, database, subscription, now)

    with pytest.raises(RuntimeError, match="the request failed after it was admitted"):
        async with database.session():
            await metering.reserve(subscription, action=Action.ATTACHMENT_PROCESSING, now=now)
            raise RuntimeError("the request failed after it was admitted")

    [entry] = await _entries(database, student)
    assert entry.status is LedgerStatus.RESERVED
    assert await _remaining(metering, database, subscription, now) == before

    async with database.session() as session:
        await metering.release(session, subscription, reservation=reservation_of(entry), at=now)
    [closed] = await _entries(database, student)
    assert closed.status is LedgerStatus.RELEASED
    assert await _remaining(metering, database, subscription, now) == before
    assert await movements_of(database, student) == {}


async def test_an_admission_never_waits_for_a_connection_its_callers_hold(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Every caller of `reserve` that already holds a transaction holds a connection with it, so
    a full pool of them must still each get the one more their admission needs."""
    subscription = plan(student)

    async with AsyncExitStack() as callers:
        for _ in range(POOL_SIZE + POOL_MAX_OVERFLOW):
            caller = await callers.enter_async_context(database.session())
            await caller.execute(text("SELECT 1"))
        async with asyncio.timeout(LOCK_WAIT_TIMEOUT_SECONDS):
            admission = await metering.reserve(
                subscription, action=Action.ATTACHMENT_PROCESSING, now=datetime.now(UTC)
            )

    assert admission.reservation is not None


async def test_an_admission_never_waits_for_the_students_row_its_caller_holds(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Council and Deep Research hold the student's row in their own transaction while they ask
    to start. An admission that took that row would wait for a commit that is waiting for the
    admission, so it takes a lock nobody else holds (`eulen.data.locks.lock_admission`)."""
    subscription = plan(student)

    async with database.session() as caller:
        assert await lock_account(caller, student)
        async with asyncio.timeout(LOCK_WAIT_TIMEOUT_SECONDS):
            admission = await metering.reserve(
                subscription, action=Action.REASONING_MESSAGE, now=datetime.now(UTC)
            )

    assert admission.reservation is not None


@pytest.mark.parametrize("written", [False, True], ids=["before its row", "after its row"])
async def test_an_admission_that_ends_without_its_answer_is_closed_as_it_ends(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    written: bool,
) -> None:
    """Its caller never learned the action's id, so nobody else would ever close it — and one
    nobody closes counts as running until its lease, keeping the student from starting another.

    Wherever it is interrupted: before its transaction, where there is nothing to close, or
    after it committed, where the row is released at once and nothing it could have cost is
    recorded, because it never made a call.
    """
    subscription = plan(student)
    now = datetime.now(UTC)
    admit = metering._admit

    async def interrupted(*arguments: Any, **named: Any) -> Admission:
        if written:
            await admit(*arguments, **named)
        raise asyncio.CancelledError

    monkeypatch.setattr(metering, "_admit", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
    monkeypatch.undo()

    entries = await _entries(database, student)
    assert [entry.status for entry in entries] == ([LedgerStatus.RELEASED] if written else [])
    assert all(entry.unaccounted_credits is None for entry in entries)
    assert await exposures(database, student) == 0
    assert await movements_of(database, student) == {}


async def test_a_refused_admission_writes_nothing(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§18.8's hard block, in the records: no row, no movement, and the balance as it was."""
    subscription = plan(student)
    now = datetime.now(UTC)
    await drain(metering, database, subscription, "124", at=now)
    spent = await movements_of(database, student)

    admission = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)

    assert admission.reservation is None
    assert admission.refusal is Refusal.WINDOW_EXHAUSTED
    assert await _entries(database, student) == []
    assert (await movements_of(database, student)).keys() == spent.keys()
    assert await _remaining(metering, database, subscription, now) == Decimal(0)


async def test_admissions_asked_for_at_once_start_no_more_than_may_run_at_once(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§18.5: each admission counts the ones before it as running, because the row is written
    under the student's admission lock in the transaction that counted. Ten at once, room
    for three."""
    subscription = plan(student)
    now = datetime.now(UTC)

    admissions = await asyncio.gather(
        *(
            metering.reserve(subscription, action=Action.LIBRARY_INDEXING, now=now)
            for _ in range(10)
        )
    )

    started = [admission for admission in admissions if admission.reservation is not None]
    assert len(started) == api_settings.metering_max_concurrent_actions
    assert {admission.refusal for admission in admissions if admission.reservation is None} == {
        Refusal.TOO_MANY_ACTIONS
    }
    assert len(await _entries(database, student)) == len(started)


async def test_charges_of_actions_that_started_together_all_land(
    metering: CreditService, database: Database, student: uuid.UUID, api_settings: AppSettings
) -> None:
    """§29.2, §32.155: a window with one credit left starts as many messages as may run at
    once and no more, each is charged in full when it ends, and the window is then below zero
    by exactly what they cost less that credit. That is the furthest a balance with something
    left can be taken, and the next message waits for the refill."""
    subscription = plan(student)
    now = datetime.now(UTC)
    limit = api_settings.metering_max_concurrent_actions
    answer = call(0, 10_000, at=now)
    await drain(metering, database, subscription, "123", at=now)

    admissions = await asyncio.gather(
        *(
            metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)
            for _ in range(10)
        )
    )
    started = [
        admission.reservation for admission in admissions if admission.reservation is not None
    ]
    assert len(started) == limit

    async def finish(reservation: Reservation) -> None:
        async with database.session() as session:
            await metering.settle(
                session,
                subscription,
                reservation=reservation,
                calls=(Recorded(call=call(0, 10_000, at=now)),),
                at=now,
            )

    await asyncio.gather(*(finish(reservation) for reservation in started))
    blocked = await metering.reserve(subscription, action=Action.REASONING_MESSAGE, now=now)

    charged = credits_of(metering, answer) * limit
    assert await _remaining(metering, database, subscription, now) == Decimal(1) - charged
    assert blocked.refusal is Refusal.WINDOW_EXHAUSTED
    settled = [name for name in await movements_of(database, student) if name.startswith("settle:")]
    assert sorted(settled) == sorted(f"settle:{reservation.id}" for reservation in started)
