"""The due-work table and its claiming rule (§24.4, §32.8).

§30.1 sizes the scheduler role at one to two replicas and calls two "safe by
construction". Two separate properties make that true, and they are tested separately
because they fail differently:

- **Exactly-once claiming** comes from the claim being one statement whose predicate
  excludes already-claimed rows. Get it wrong and a student is charged twice for one
  scheduled run, or notified twice — visible only when two replicas poll within the same
  few milliseconds, which is to say rarely, unreproducibly, and in production.
- **Non-blocking claiming** is what `SKIP LOCKED` adds, and only that. Plain `FOR UPDATE`
  is still *correct* here: a blocked dispatcher re-evaluates the predicate when it
  unblocks and finds the rows taken. What it is not is concurrent — the second dispatcher
  waits on the first instead of taking different work, so two replicas do the throughput
  of one. That is why the two tests below are not one test: the exactly-once test passes
  with `SKIP LOCKED` removed, and would quietly stop testing the thing it is named after.

Both use real concurrency — separate sessions on separate connections — because a test
that serialised them would assert nothing about either property.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.data.scheduling import DueWork, DueWorkRepository
from tests.conftest import schedule_due_work

NOW = datetime(2026, 8, 22, 12, 0, tzinfo=UTC)
PAST = NOW - timedelta(minutes=1)
FUTURE = NOW + timedelta(minutes=1)


async def _schedule(
    database: Database, kind: str, next_run_at: datetime, **kwargs: object
) -> uuid.UUID:
    async with database.session() as session:
        work = await schedule_due_work(session, kind, next_run_at, **kwargs)  # type: ignore[arg-type]
        return work.id


async def _rows(database: Database) -> list[DueWork]:
    async with database.session() as session:
        result = await session.execute(select(DueWork).order_by(DueWork.created_at))
        return list(result.scalars().all())


async def test_a_scheduled_row_is_durable_and_starts_unclaimed(database: Database) -> None:
    await _schedule(database, "recap.weekly", FUTURE)

    (row,) = await _rows(database)
    assert row.kind == "recap.weekly"
    assert row.claimed_at is None
    assert row.attempts == 0
    assert row.created_at is not None


async def test_a_system_owned_row_has_no_owner(database: Database) -> None:
    """§24.4's convention: platform maintenance shares this table with student schedules.

    Having exactly one scheduling mechanism is the point of the convention — a second
    table for system work would be a second dispatcher, a second claiming rule, and a
    second set of bugs.
    """
    await _schedule(database, "retractions.refresh", PAST)

    (row,) = await _rows(database)
    assert row.owner_user_id is None


async def test_a_student_owned_row_records_its_owner(database: Database) -> None:
    owner = uuid.uuid4()
    await _schedule(database, "task.run", PAST, owner_user_id=owner)

    (row,) = await _rows(database)
    assert row.owner_user_id == owner


async def test_a_reference_cannot_be_scheduled_twice(database: Database) -> None:
    """§24.3's idempotency, enforced by the database rather than by the caller.

    `(task_id, scheduled_instant)` scheduled twice is a double charge and a double
    notification. A caller that checked first would still race with itself; a unique
    constraint cannot.
    """
    await _schedule(database, "task.run", PAST, reference="task-7@2026-08-22T12:00Z")

    with pytest.raises(IntegrityError):
        await _schedule(database, "task.run", FUTURE, reference="task-7@2026-08-22T12:00Z")


async def test_rows_without_a_reference_are_unconstrained(database: Database) -> None:
    """Postgres treats nulls as distinct in a unique constraint, which is exactly the
    semantics wanted: work that names no idempotency key is not claiming to have one."""
    await _schedule(database, "task.run", PAST)
    await _schedule(database, "task.run", PAST)

    assert len(await _rows(database)) == 2


async def test_only_rows_whose_instant_has_passed_are_claimed(database: Database) -> None:
    await _schedule(database, "due.now", PAST)
    await _schedule(database, "due.later", FUTURE)

    async with database.session() as session:
        claimed = await DueWorkRepository(session).claim("dispatcher-a", NOW)

    assert [work.kind for work in claimed] == ["due.now"]


async def test_a_withheld_kind_is_left_unclaimed_and_untouched(database: Database) -> None:
    """A disabled block's rows wait where they are (`EULEN_MODULAR_MONOLITH.md` §5.3): not
    claimed, not leased, not counted as an attempt — so enabling the block again resumes them as
    they were, a student's scheduled task included. Every other due row is claimed as before."""
    await _schedule(database, "task.run", PAST, owner_user_id=uuid.uuid4())
    await _schedule(database, "recap.weekly", PAST)
    await _schedule(database, "due.now", PAST)

    async with database.session() as session:
        claimed = await DueWorkRepository(session).claim(
            "dispatcher-a", NOW, withheld=frozenset({"task.run", "recap.weekly"})
        )

    assert [work.kind for work in claimed] == ["due.now"]
    waiting = [row for row in await _rows(database) if row.kind != "due.now"]
    assert len(waiting) == 2
    assert all(row.claimed_at is None and row.claimed_by is None for row in waiting)
    assert all(row.attempts == 0 for row in waiting)

    async with database.session() as session:
        resumed = await DueWorkRepository(session).claim("dispatcher-a", NOW)

    assert sorted(work.kind for work in resumed) == ["recap.weekly", "task.run"]


async def test_a_claim_records_who_holds_it_and_until_when(database: Database) -> None:
    await _schedule(database, "due.now", PAST)

    async with database.session() as session:
        (work,) = await DueWorkRepository(session).claim(
            "dispatcher-a", NOW, lease=timedelta(seconds=90)
        )

    assert work.claimed_by == "dispatcher-a"
    assert work.claimed_at == NOW
    assert work.claim_expires_at == NOW + timedelta(seconds=90)


async def test_a_claimed_row_is_not_claimed_again_while_the_lease_holds(
    database: Database,
) -> None:
    """The claim has to outlive the transaction that took it.

    `SKIP LOCKED` holds the row only until that transaction commits; after it, the row is
    once again visible to every dispatcher. Without the lease the same work is dispatched
    on the very next poll.
    """
    await _schedule(database, "due.now", PAST)

    async with database.session() as session:
        assert len(await DueWorkRepository(session).claim("dispatcher-a", NOW)) == 1
    async with database.session() as session:
        assert await DueWorkRepository(session).claim("dispatcher-b", NOW) == []


async def test_an_expired_lease_makes_the_row_available_again(database: Database) -> None:
    """A dispatcher that died between claiming and enqueueing must not strand the work.

    This is the other half of the lease: without an expiry the row is claimed forever by
    a process that no longer exists, which loses the work silently rather than delaying it.
    """
    await _schedule(database, "due.now", PAST)

    async with database.session() as session:
        await DueWorkRepository(session).claim("dispatcher-a", NOW, lease=timedelta(seconds=30))

    async with database.session() as session:
        reclaimed = await DueWorkRepository(session).claim(
            "dispatcher-b", NOW + timedelta(seconds=31)
        )

    assert [work.claimed_by for work in reclaimed] == ["dispatcher-b"]


async def test_a_claim_is_bounded(database: Database) -> None:
    """An unbounded claim lets one replica take a whole backlog and then lose all of it
    if it dies — the failure the lease survives, at the worst possible scale."""
    for index in range(5):
        await _schedule(database, f"due.{index}", PAST)

    async with database.session() as session:
        claimed = await DueWorkRepository(session).claim("dispatcher-a", NOW, limit=2)

    assert len(claimed) == 2


async def test_the_oldest_due_work_is_claimed_first(database: Database) -> None:
    """Otherwise a backlog under a claim limit starves its own oldest entries."""
    await _schedule(database, "due.newer", NOW - timedelta(seconds=10))
    await _schedule(database, "due.older", NOW - timedelta(minutes=30))

    async with database.session() as session:
        claimed = await DueWorkRepository(session).claim("dispatcher-a", NOW, limit=1)

    assert [work.kind for work in claimed] == ["due.older"]


async def test_concurrent_dispatchers_never_claim_the_same_row(database: Database) -> None:
    """Exactly-once claiming under real contention.

    Four dispatchers on four separate connections claim from twelve eligible rows at the
    same instant. Every row must be claimed exactly once — not at most once, which a
    dispatcher that claimed nothing would also satisfy, and not at least once, which
    double dispatch would.

    This property does not depend on `SKIP LOCKED`; see the test below for the one that
    does.
    """
    total = 12
    for index in range(total):
        await _schedule(database, f"due.{index}", PAST)

    async def claim(name: str) -> list[uuid.UUID]:
        async with database.session() as session:
            claimed = await DueWorkRepository(session).claim(name, NOW, limit=total)
            return [work.id for work in claimed]

    batches = await asyncio.gather(*(claim(f"dispatcher-{name}") for name in "abcd"))

    claimed_ids = [work_id for batch in batches for work_id in batch]
    assert len(claimed_ids) == total, "a row was claimed twice or not at all"
    assert len(set(claimed_ids)) == total

    async with database.session() as session:
        unclaimed = await session.execute(
            select(func.count()).select_from(DueWork).where(DueWork.claimed_at.is_(None))
        )
    assert unclaimed.scalar_one() == 0


async def test_completing_a_row_removes_it(database: Database) -> None:
    """A due-work row is a scheduling record. Once the job is enqueued, ARQ owns its
    execution and its result (§24.2); a second lifecycle kept here would be a second
    answer to "did this run" that could disagree with the first."""
    work_id = await _schedule(database, "due.now", PAST)

    async with database.session() as session:
        await DueWorkRepository(session).claim("dispatcher-a", NOW)
        await DueWorkRepository(session).complete(work_id)

    assert await _rows(database) == []


async def test_completing_an_absent_row_is_harmless(database: Database) -> None:
    """At-least-once delivery means a dispatcher can be asked to settle a row another
    replica already settled (§24.3)."""
    async with database.session() as session:
        await DueWorkRepository(session).complete(uuid.uuid4())


async def test_releasing_a_row_clears_the_claim_and_counts_the_attempt(
    database: Database,
) -> None:
    """The dispatch failure path. Clearing the claim rather than waiting for the lease to
    lapse means the retry happens when the backoff says so, not a minute later."""
    work_id = await _schedule(database, "due.now", PAST)
    async with database.session() as session:
        await DueWorkRepository(session).claim("dispatcher-a", NOW)

    async with database.session() as session:
        await DueWorkRepository(session).release(
            work_id, NOW + timedelta(seconds=10), error="ConnectionError()"
        )

    (row,) = await _rows(database)
    assert row.claimed_at is None
    assert row.claimed_by is None
    assert row.claim_expires_at is None
    assert row.next_run_at == NOW + timedelta(seconds=10)
    assert row.attempts == 1
    assert row.last_error == "ConnectionError()"


async def test_a_released_row_is_claimable_again_once_it_is_due(database: Database) -> None:
    work_id = await _schedule(database, "due.now", PAST)
    async with database.session() as session:
        await DueWorkRepository(session).claim("dispatcher-a", NOW)
    async with database.session() as session:
        await DueWorkRepository(session).release(work_id, NOW + timedelta(seconds=10))

    async with database.session() as session:
        assert await DueWorkRepository(session).claim("dispatcher-b", NOW) == []
    async with database.session() as session:
        again = await DueWorkRepository(session).claim("dispatcher-b", NOW + timedelta(seconds=11))

    assert [work.id for work in again] == [work_id]


async def test_release_without_an_error_leaves_the_previous_one_intact(
    database: Database,
) -> None:
    """A row that failed, then was rescheduled for an unrelated reason, has not stopped
    having failed. Overwriting `last_error` with nothing would erase the only durable
    record of why (§24.3)."""
    work_id = await _schedule(database, "due.now", PAST)
    async with database.session() as session:
        await DueWorkRepository(session).claim("dispatcher-a", NOW)
        await DueWorkRepository(session).release(work_id, NOW, error="ConnectionError()")
    async with database.session() as session:
        await DueWorkRepository(session).claim("dispatcher-a", NOW)
        await DueWorkRepository(session).release(work_id, NOW + timedelta(seconds=5))

    (row,) = await _rows(database)
    assert row.last_error == "ConnectionError()"
    assert row.attempts == 2


async def test_a_dispatcher_does_not_wait_on_another_dispatchers_in_flight_rows(
    database: Database,
) -> None:
    """What `SKIP LOCKED` actually buys, isolated from correctness.

    One dispatcher holds an uncommitted claim on half the backlog. A second must take the
    other half immediately rather than queueing behind the first — that is the whole
    difference between two replicas doing twice the work and two replicas doing the work
    of one.

    The timeout is the assertion. With `SKIP LOCKED` the second claim returns in
    milliseconds; without it, the second claim blocks until the first transaction ends,
    which here is never, so the wait elapses and the test fails rather than hanging.
    """
    for index in range(6):
        await _schedule(database, f"due.{index}", PAST)

    holder = AsyncSession(database.engine)
    try:
        held = await DueWorkRepository(holder).claim("dispatcher-a", NOW, limit=3)
        assert len(held) == 3  # claimed, and deliberately not committed

        async with database.session() as session:
            rest = await asyncio.wait_for(
                DueWorkRepository(session).claim("dispatcher-b", NOW, limit=3),
                timeout=10,
            )

        assert len(rest) == 3
        assert {work.id for work in rest}.isdisjoint({work.id for work in held})
    finally:
        await holder.rollback()
        await holder.close()


# ------------------------------------- a successor scheduled while its row is in flight ---


async def test_a_successor_scheduled_over_a_pending_row_changes_nothing(
    database: Database,
) -> None:
    """One occurrence pending at a time: the second caller wanting it finds it there."""
    await _schedule(database, "sweep", FUTURE, reference="sweep")

    async with database.session() as session:
        assert (
            await DueWorkRepository(session).ensure_scheduled(
                "sweep", FUTURE + timedelta(hours=1), reference="sweep"
            )
            is False
        )

    [row] = await _rows(database)
    assert row.next_run_at == FUTURE


async def test_a_successor_scheduled_while_its_predecessor_is_claimed_survives_the_drop(
    database: Database,
) -> None:
    """The dispatcher enqueues a claimed row's job and drops the row afterwards, so the job
    can schedule its successor first. Doing nothing on that conflict and then losing the row
    to the drop ended the recurrence; the claimed row is taken over as the successor instead,
    under a new id the dispatcher's drop and release do not name."""
    predecessor = await _schedule(database, "sweep", PAST, reference="sweep")
    async with database.session() as session:
        [claimed] = await DueWorkRepository(session).claim("dispatcher-a", NOW)
    assert claimed.id == predecessor

    async with database.session() as session:
        assert (
            await DueWorkRepository(session).ensure_scheduled("sweep", FUTURE, reference="sweep")
            is True
        )
    async with database.session() as session:
        await DueWorkRepository(session).complete(predecessor)
        await DueWorkRepository(session).release(predecessor, NOW, error="late")

    [successor] = await _rows(database)
    assert successor.id != predecessor
    assert successor.next_run_at == FUTURE
    assert (successor.claimed_at, successor.claimed_by, successor.claim_expires_at) == (
        None,
        None,
        None,
    )
    assert (successor.attempts, successor.last_error) == (0, None)


async def test_a_row_written_again_under_its_own_id_survives_the_drop(database: Database) -> None:
    """A standing task's occurrence is left for later under the id its run has
    (`eulen.agent.tasks.rearm`), and the job that does so can finish before the dispatcher
    settles the row it was dispatched from."""
    occurrence = await _schedule(database, "run_scheduled_task", PAST, reference="task-7")
    async with database.session() as session:
        await DueWorkRepository(session).claim("dispatcher-a", NOW)
    async with database.session() as session:
        await session.execute(delete(DueWork).where(DueWork.id == occurrence))
        session.add(
            DueWork(
                id=occurrence,
                kind="run_scheduled_task",
                reference="task-7:again",
                next_run_at=FUTURE,
            )
        )

    async with database.session() as session:
        await DueWorkRepository(session).complete(occurrence)
        await DueWorkRepository(session).release(occurrence, NOW, error="late")

    [row] = await _rows(database)
    assert (row.id, row.next_run_at, row.attempts, row.last_error) == (occurrence, FUTURE, 0, None)
