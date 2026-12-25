"""The due-work table and its claiming rule — the one scheduling mechanism (§24.4).

**No cron, and no distributed periodic-task scheduler.** Due work lives in Postgres with
a `next_run_at`, and a dispatcher claims rows with `FOR UPDATE SKIP LOCKED` (§32.8).
Per-student schedules with explicit timezones are *data*: a student creates, edits,
pauses and cancels them at runtime, and cron can express none of that, cannot be edited
by a user, and cannot carry §14.2's semantics. Platform maintenance — retraction
refresh, list refreshes, recap generation — uses this same table under the system-owned
rows convention, so the system has exactly one scheduling mechanism rather than two.

**This is the mechanism, not the agent-task feature.** §14.2's `scheduled_tasks` carries
an instruction, an `rrule`, a timezone, DST rules and a minimum interval; all of that is
Phase 10's, and it layers onto this table rather than replacing it. What is here is the
part every scheduling caller needs and none of them should re-implement: a durable row,
an atomic claim that is safe under concurrent dispatchers, a lease that survives a
dispatcher dying mid-claim, and an idempotency key.

**Why a claim needs a lease as well as a lock.** `SKIP LOCKED` holds a row for the
duration of one transaction, which is exactly as long as it takes to mark the row
claimed — after that the lock is gone and the row is once again visible to every
dispatcher. The `claimed_at`/`claim_expires_at` pair is what carries the claim beyond
that transaction, and the expiry is what stops a dispatcher that crashed between
claiming and enqueueing from stranding the work forever. Without the lease the row is
either double-dispatched or lost, and which one you get depends on how long the lock
happens to be held.

Instants are compared against a `now` the caller supplies rather than the database's own
clock. Two dispatcher replicas therefore read the clock independently, and skew between
them shifts which rows look due by whatever the skew is — milliseconds in practice.
That is not what makes concurrent claiming safe; `SKIP LOCKED` is. The clock only
decides *when* a row becomes eligible, and the same reasoning applies to the lease: a
replica running fast can reclaim an expired lease slightly early, which is the same
outcome as the lease having been marginally shorter.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import UniqueConstraint, delete, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base
from eulen.data.engine import Database

logger = logging.getLogger(__name__)

DEFAULT_LEASE: Final = timedelta(seconds=60)
"""How long a claim stands before another dispatcher may take the row.

Long enough to cover claiming and enqueueing, which is one Redis round trip, and short
enough that a dispatcher killed mid-deploy delays its work by a minute rather than until
someone notices. It is not a job timeout: once the work is enqueued the row is gone and
ARQ owns the retry (§24.3).
"""

DEFAULT_CLAIM_LIMIT: Final = 50
"""Rows one dispatcher takes per poll.

A bound, not a target. An unbounded claim lets one replica take every due row in a
backlog and then lose all of them if it dies, which is the failure the lease exists to
survive but at the worst possible scale.
"""


class DueWork(Base):
    """One unit of work that becomes due at an instant.

    Deliberately not a user-scoped table in §4.2's sense: `owner_user_id` is nullable,
    and a null owner is §24.4's system-owned row — the convention that lets platform
    maintenance share this table with student schedules instead of getting a second
    mechanism. The column is named `owner_user_id` rather than `user_id` precisely so
    that this is visible: §4.2's convention is that a `user_id` column is non-null and
    indexed, and a table that cannot honour that must not appear to.
    """

    __tablename__ = "due_work"
    __table_args__ = (
        UniqueConstraint("kind", "reference"),
        # `reference` is nullable and Postgres treats nulls as distinct in a unique
        # constraint, so this constrains exactly what §24.3 asks it to: work that
        # carries an idempotency key cannot be scheduled twice, and work that carries
        # none is unconstrained. No partial index is needed to get that behaviour.
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    kind: Mapped[str] = mapped_column(nullable=False)
    """The name of the ARQ function to enqueue when this row comes due.

    A name rather than a foreign key to a registry table: the set of jobs is code, not
    data, and a schedule row that referenced a registry row would need that registry
    kept in step with every deploy.
    """

    reference: Mapped[str | None] = mapped_column(default=None)
    """The owning phase's idempotency key, or null.

    §24.3 assumes at-least-once execution and requires every job to be idempotent, each
    keyed on something meaningful to it — a `generation_id`, an `event_id`, or
    §14.2's `(task_id, scheduled_instant)`. This column holds whichever of those the
    caller scheduling the work chose, and the unique constraint above makes a duplicate
    schedule a database error rather than a duplicate charge or a duplicate
    notification.
    """

    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None, index=True)
    """The student whose work this is, or null for a system-owned row (§24.4).

    Indexed because §14.5 re-evaluates entitlement at dispatch time rather than caching
    it, and because a student's standing tasks are listed and cancelled by owner.
    """

    next_run_at: Mapped[datetime] = mapped_column(index=True, nullable=False)
    """When this work becomes due, in UTC. Indexed: it is the dispatcher's whole
    predicate, evaluated on every poll against a table that grows with the product."""

    attempts: Mapped[int] = mapped_column(server_default=text("0"), nullable=False)
    """How many times dispatching this row has failed.

    Incremented by `release`, not by `claim`: a claim that leads to a successful
    enqueue is not an attempt at anything that failed, and counting it as one would make
    a healthy recurring row look like a failing one.
    """

    last_error: Mapped[str | None] = mapped_column(default=None)
    """The most recent dispatch failure, kept so a row that stops running says why.

    §24.3 requires a job that exhausts its retries to write a durable failure record and
    never to fail silently; this is that record for the dispatch half.
    """

    claimed_at: Mapped[datetime | None] = mapped_column(default=None)
    """When a dispatcher took this row, or null if none holds it."""

    claimed_by: Mapped[str | None] = mapped_column(default=None)
    """Which dispatcher holds the claim. Diagnostic: with two replicas, "which one
    stopped releasing rows" is otherwise unanswerable."""

    claim_expires_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the claim lapses and the row may be taken again."""


class DueWorkRepository:
    """Reads and writes `due_work` within a caller-supplied session.

    Takes a session rather than a `Database` so that scheduling a row participates in
    the caller's transaction. That is not a convenience: §23.3 requires an outbox event
    to be written in the same transaction as the change that caused it, and the same
    requirement applies to scheduling — work scheduled in a transaction that later rolls
    back must not survive.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def ensure_scheduled(
        self,
        kind: str,
        next_run_at: datetime,
        *,
        reference: str,
        owner_user_id: uuid.UUID | None = None,
    ) -> bool:
        """Insert a row only if `(kind, reference)` is not already scheduled.

        What recurring platform maintenance needs (§24.4). A recurring system-owned row
        has exactly one occurrence pending at a time, so the caller that wants the *next*
        one — the job itself, scheduling its successor before it does any work — must not
        care whether a concurrent worker already did. `ON CONFLICT DO NOTHING` against
        the unique `(kind, reference)` constraint is what makes that true under the
        at-least-once execution §24.3 assumes, rather than under an assumption that it
        will not happen.

        `reference` is required: without an idempotency key there is nothing for the
        conflict to be *on*, and the call would silently degrade into an unconditional
        insert.

        **A row a dispatcher has claimed is not pending, and is taken over.** The dispatcher
        enqueues a claimed row's job and only then deletes the row, in its own transaction,
        so the job can start — and schedule its successor under the same reference — while
        its predecessor's row still stands. Doing nothing on that conflict, and then losing
        the row to the delete, ended the recurrence: nothing was scheduled any more. So a
        conflict with a *claimed* row turns that row into the successor — a new id, the new
        instant, the claim cleared — and the dispatcher's delete and release, which name the
        old id, find nothing. At worst, when the claimed row's own job never ran, that work
        runs once more at the new instant: an extra run of idempotent work (§24.3), never a
        lost one. A conflict with an unclaimed row is a successor already pending, and does
        nothing.

        Returns whether a row was inserted or taken over. Does not commit.
        """
        statement = pg_insert(DueWork).values(
            id=uuid.uuid4(),
            kind=kind,
            reference=reference,
            owner_user_id=owner_user_id,
            next_run_at=next_run_at,
        )
        inserted = await self._session.scalar(
            statement.on_conflict_do_update(
                index_elements=["kind", "reference"],
                set_={
                    "id": statement.excluded.id,
                    "owner_user_id": statement.excluded.owner_user_id,
                    "next_run_at": statement.excluded.next_run_at,
                    "attempts": 0,
                    "last_error": None,
                    "claimed_at": None,
                    "claimed_by": None,
                    "claim_expires_at": None,
                },
                where=DueWork.claimed_at.is_not(None),
            ).returning(DueWork.id)
        )
        return inserted is not None

    async def claim(
        self,
        dispatcher: str,
        now: datetime,
        *,
        limit: int = DEFAULT_CLAIM_LIMIT,
        lease: timedelta = DEFAULT_LEASE,
        withheld: Collection[str] = (),
    ) -> Sequence[DueWork]:
        """Take up to `limit` due rows for `dispatcher`, skipping rows others hold and rows of
        a `withheld` kind — a disabled block's jobs, left untouched until it is enabled again.

        Two separate properties, from two separate parts of this statement:

        - **No row is claimed twice**, because this is one statement and its predicate
          excludes rows that are already claimed. There is no window between selecting a
          row and marking it claimed for a second dispatcher to select the same row.
        - **No dispatcher waits on another**, because of `SKIP LOCKED` and only that.
          Plain `FOR UPDATE` would still be correct -- a blocked dispatcher re-evaluates
          the predicate when it unblocks and finds the rows taken -- but it would queue
          the second replica behind the first, so two replicas would do the throughput of
          one. That is what §30.1 assumes it is getting when it sizes this role at two.

        A row is due when its instant has passed and either nobody holds it or whoever
        did has let the lease lapse.
        """
        due = (
            select(DueWork.id)
            .where(DueWork.next_run_at <= now)
            .where(
                or_(
                    DueWork.claimed_at.is_(None),
                    DueWork.claim_expires_at <= now,
                )
            )
            .where(DueWork.kind.not_in(tuple(withheld)))
            .order_by(DueWork.next_run_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        claimed = (
            update(DueWork)
            .where(DueWork.id.in_(due.scalar_subquery()))
            .values(
                claimed_at=now,
                claimed_by=dispatcher,
                claim_expires_at=now + lease,
            )
            .returning(DueWork)
        )
        result = await self._session.execute(
            claimed,
            execution_options={"synchronize_session": False},
        )
        return result.scalars().all()

    async def complete(self, work_id: uuid.UUID) -> None:
        """Drop a row whose work has been handed to the worker.

        The row is deleted rather than marked done. A due-work row is a *scheduling*
        record: once the job is enqueued, ARQ owns its execution, its retries and its
        result (§24.2), and a second lifecycle kept here would be a second answer to
        "did this run" that could disagree with the first. What ran, when, and with what
        outcome is §14.2's `task_runs`, which belongs to the phase that has runs.

        Recurrence re-inserts; it does not resurrect. A recurring schedule computes its
        next instant from its own rule and schedules the next row, which is why this
        table needs no notion of a rule.
        """
        # One statement by id, and only while claimed, so a row that has meanwhile become its
        # own successor is left standing: taken over under a new id (`ensure_scheduled`), or
        # written again under the same one (`eulen.agent.tasks.rearm`).
        await self._session.execute(
            delete(DueWork).where(DueWork.id == work_id, DueWork.claimed_at.is_not(None)),
            execution_options={"synchronize_session": False},
        )

    async def release(
        self,
        work_id: uuid.UUID,
        next_run_at: datetime,
        *,
        error: str | None = None,
    ) -> None:
        """Return a claimed row to the pool, due again at `next_run_at`.

        The dispatch failure path. Clearing the claim rather than waiting for the lease
        to lapse means a retry happens when the backoff says so instead of a minute
        later, and recording `error` is what stops a row that has quietly stopped
        dispatching from looking identical to one that has nothing to do. A row nobody holds
        is not this dispatcher's to move (`complete`).
        """
        values: dict[str, object] = {
            "next_run_at": next_run_at,
            "claimed_at": None,
            "claimed_by": None,
            "claim_expires_at": None,
            "attempts": DueWork.attempts + 1,
        }
        if error is not None:
            values["last_error"] = error
        await self._session.execute(
            update(DueWork)
            .where(DueWork.id == work_id, DueWork.claimed_at.is_not(None))
            .values(**values),
            execution_options={"synchronize_session": False},
        )


async def ensure_system_schedule(database: Database, kind: str, next_run_at: datetime) -> None:
    """Make sure the recurring system-owned row for `kind` is pending (§24.4).

    What every package's startup bootstrap does for each of its recurring jobs: the row is keyed
    on the kind itself, inserted in its own transaction, and logged only when this call created or
    took it over — so a restart that finds the row already pending stays quiet.
    """
    async with database.session() as session:
        inserted = await DueWorkRepository(session).ensure_scheduled(
            kind, next_run_at, reference=kind
        )
    if inserted:
        logger.info("System schedule created", extra={"due_work_kind": kind})
