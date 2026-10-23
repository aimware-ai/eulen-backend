"""The `scheduler` process: the due-work dispatcher (§24.4, §32.8).

One loop. Claim the rows that have come due, hand each to the worker, and drop the row.
That is the whole process, and keeping it that small is deliberate — everything that
makes scheduling *interesting* (recurrence rules, per-student timezones, DST gaps and
overlaps, minimum intervals, entitlement re-evaluation at dispatch time) is §14.2's, and
belongs to the phase that has schedules. What has to be right here is the part every one
of those depends on: that two dispatchers never dispatch the same row, and that a
dispatcher dying mid-claim loses nothing.

**Two replicas are safe by construction**, which is what §30.1 assumes when it sizes this
role at one to two — no leader election, no lock key in Redis, and no running exactly one
replica and hoping. The claim being a single statement is what makes it exactly-once;
`SKIP LOCKED` is what stops the second replica queueing behind the first. Both live in
`eulen/data/scheduling.py`, and both are tested separately because they fail differently.

**Enqueueing is idempotent, keyed on the row.** ARQ deduplicates by job id, and the id here
is the row's own id rather than the caller's schedule key, so a dispatcher that enqueues and
then dies before deleting the row — the one interleaving the lease deliberately allows to be
retried — produces one job, not two. §24.3 requires at-least-once execution to be safe; this
makes the dispatch half of it exactly-once in the ordinary case and harmless in the rest.

**The two keys are different keys, and conflating them loses work.** `reference` is a
*schedule* key: a recurring job's successor carries the same one every interval, which is
what makes `kind + reference` unique in `due_work`. It is not an *execution* identity. ARQ
retains a finished job's result under its id for an hour, so keying the job on a constant
reference made every occurrence of a recurring job after the first a silent no-op — the
enqueue returned `None`, the dispatch counted as a success, and the row was deleted. A row's
id is unique per occurrence, so keying on it is what gives each execution its own identity
while still collapsing a redelivery of that same row.

The enqueue's answer is therefore read, not discarded: `None` means "this row's job is
already in the queue", which is an acknowledged duplicate and settles the row — not a
dispatch that quietly did nothing.

A failed enqueue is not a lost row. The claim is released with a bounded exponential
backoff and the reason recorded on the row, so work that cannot be dispatched retries on
a schedule and says why in the meantime, rather than disappearing or spinning.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import socket
import sys
from datetime import UTC, datetime, timedelta
from types import FrameType
from typing import Final

from arq import create_pool
from arq.connections import ArqRedis

from config import get_settings
from config.base import AppSettings, ServiceRole
from eulen.accounts.jobs import ensure_accounts_schedules
from eulen.agent.recovery import ensure_agent_schedules
from eulen.analytics.jobs import ensure_analytics_schedules
from eulen.billing.jobs import ensure_billing_schedules
from eulen.chat.conductor import ensure_chat_schedules
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork, DueWorkRepository
from eulen.knowledge.external.jobs import ensure_knowledge_schedules
from eulen.knowledge.jobs import ensure_corpus_schedules
from eulen.observability import configure_observability
from eulen.retention.jobs import ensure_retention_schedules
from eulen.security.jobs import ensure_system_schedules
from eulen.worker import JobQueue, redis_settings
from eulen.workspace.schedules import ensure_workspace_schedules

logger = logging.getLogger(__name__)

POLL_INTERVAL: Final = timedelta(seconds=5)
"""How long the dispatcher waits between polls when it finds nothing due.

§14.2 sets a five-minute floor on recurring intervals, so five seconds is two orders of
magnitude finer than the finest schedule anyone can create — the poll is not what bounds
punctuality. It is short enough that a deadline-driven task fires when a student expects
it to, and long enough that an idle dispatcher costs one trivial query every five seconds
rather than a busy loop against the database.
"""

RETRY_BASE: Final = timedelta(seconds=10)
"""First backoff after a failed dispatch (§24.3)."""

RETRY_CEILING: Final = timedelta(minutes=10)
"""Longest backoff between dispatch attempts.

Bounded, because the failures this backs off from are transient — Redis unreachable, a
deploy in progress — and an unbounded doubling would leave a recovered system waiting
hours for work that became due before the outage.
"""


MAX_BACKOFF_DOUBLINGS: Final = 10
"""How many times the backoff may double before the exponent stops growing.

The ceiling already clamps the *result*, so this is not about the delay -- it is about
the arithmetic. `attempts` is a column on a row that can fail indefinitely, and
`2 ** attempts` on a row that has failed a few thousand times is an integer with
hundreds of digits, which `timedelta` raises on rather than clamping. Ten doublings
reaches the ceiling with room to spare.
"""


def retry_delay(attempts: int) -> timedelta:
    """Bounded exponential backoff for a row that failed to dispatch (§24.3)."""
    doublings: int = 2 ** min(attempts, MAX_BACKOFF_DOUBLINGS)
    return min(RETRY_BASE * doublings, RETRY_CEILING)


def job_id(work: DueWork) -> str:
    """The deterministic ARQ job id for one due row: its id *and* its reference.

    **Neither half alone is enough, and each fails in a different direction.**

    The `reference` alone is a schedule key — a recurring job's successor carries the same
    one every interval, by design, so `due_work`'s uniqueness collapses competing schedules
    for one slot onto one row. Keying the job on it gave every occurrence the same ARQ
    identity, and because ARQ keeps a finished job's result under that id for an hour, the
    second occurrence was refused with `None` while the dispatcher reported a successful
    dispatch.

    The row's id alone fails the other way, and less visibly. `due_work`'s id is not always
    per occurrence: a dormant finite task is *re-armed* (`eulen.agent.tasks._freeze`) by a
    fresh row that deliberately keeps the run's own id and carries a new token in its
    reference, so the re-check is not deduplicated against the run that just finished — the
    docstring there states that contract. With the id alone, the re-check arrives under the
    id of the dispatch whose result ARQ is still keeping (`KEEP_RESULT_SECONDS` an hour,
    against a re-check at `scheduled_task_dormant_recheck_minutes`), the enqueue answers
    `None`, and the acknowledgement path settles the row: a dormant task would never re-arm.

    Together they name the execution: a new row gets a new id whatever its reference, and a
    re-arm of one row gets a new reference whatever its id, while a redelivery of the same
    row — same id, same reference — still collapses onto one job. Without a reference there
    is nothing to disambiguate beyond the id, which is the existing redelivery case.
    """
    if work.reference is None:
        return f"{work.kind}:{work.id}"
    return f"{work.kind}:{work.id}:{work.reference}"


class Dispatcher:
    """Claims due work and hands it to the worker."""

    def __init__(self, database: Database, queue: ArqRedis, identity: str) -> None:
        self._database = database
        self._queue = queue
        self._identity = identity
        self._stopping = asyncio.Event()

    async def poll_once(self, now: datetime | None = None) -> int:
        """Claim, dispatch and settle one batch. Returns how many rows were dispatched.

        The claim commits before any enqueue happens, in its own transaction. That
        ordering is the point of the lease: holding the claiming transaction open across
        a Redis round trip would make the database wait on Redis, and would mean a
        dispatcher that hangs on Redis also holds rows locked against its replica.
        """
        instant = now if now is not None else datetime.now(UTC)

        async with self._database.session() as session:
            claimed = list(await DueWorkRepository(session).claim(self._identity, instant))

        dispatched = 0
        for work in claimed:
            if await self._dispatch(work, instant):
                dispatched += 1
        return dispatched

    async def _dispatch(self, work: DueWork, now: datetime) -> bool:
        """Enqueue one row's job, then drop the row. Returns whether it was dispatched.

        **The row's `reference` is enqueued with the job**, because this is the last
        moment it exists: `complete` deletes the row below, so a job that needs its
        reference — a cursor one pass hands the next, say — would have nowhere to read it
        from. `eulen/worker.py::dispatched` accepts it for the jobs that do not read it.

        **`None` back from `enqueue_job` is an acknowledgement, not a failure.** It means a
        job with this row's id is already queued: this row was dispatched moments ago and
        the `complete` below is what the earlier dispatch did not live to do. The work is
        in the queue either way, so the row is settled — releasing it instead would keep
        re-dispatching a row whose job is already running.
        """
        try:
            enqueued = await self._queue.enqueue_job(
                work.kind,
                str(work.id),
                _due_work_reference=work.reference,
                _queue_name=JobQueue.SCHEDULED.value,
                _job_id=job_id(work),
            )
        except Exception as error:
            delay = retry_delay(work.attempts)
            logger.warning(
                "Due work could not be dispatched",
                extra={
                    "due_work_id": str(work.id),
                    "due_work_kind": work.kind,
                    "retry_in_seconds": delay.total_seconds(),
                },
                exc_info=True,
            )
            async with self._database.session() as session:
                await DueWorkRepository(session).release(work.id, now + delay, error=repr(error))
            return False

        if enqueued is None:
            logger.info(
                "Due work was already enqueued; settling the row",
                extra={"due_work_id": str(work.id), "due_work_kind": work.kind},
            )

        async with self._database.session() as session:
            await DueWorkRepository(session).complete(work.id)

        logger.info(
            "Due work dispatched",
            extra={"due_work_id": str(work.id), "due_work_kind": work.kind},
        )
        return True

    def stop(self) -> None:
        """Ask the loop to finish the batch it is on and return."""
        self._stopping.set()

    async def run(self) -> None:
        """Poll until stopped.

        The wait is interruptible: shutdown does not sit through the remainder of a poll
        interval, which is the difference between a deploy that rolls in seconds and one
        that waits on every process's timer.
        """
        logger.info("Scheduler started", extra={"dispatcher": self._identity})
        while not self._stopping.is_set():
            try:
                await self.poll_once()
            except Exception:
                # A failure here is the database being unreachable, not one row being
                # undispatchable -- that is handled per row. Logging and continuing is
                # correct: the next poll retries, and a scheduler that exits on a
                # transient database error is a scheduler that needs a supervisor to do
                # what its own loop could.
                logger.exception("Scheduler poll failed")
            # The timeout is the ordinary outcome -- it means the interval elapsed with
            # nothing asking the loop to stop -- so it is suppressed rather than handled.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=POLL_INTERVAL.total_seconds())
        logger.info("Scheduler stopped", extra={"dispatcher": self._identity})


def dispatcher_identity() -> str:
    """A name for this dispatcher, recorded on every row it claims.

    The hostname is what distinguishes one Railway replica from another, and "which
    replica stopped releasing rows" is otherwise an unanswerable question at exactly the
    moment it matters.
    """
    return socket.gethostname()


async def serve(settings: AppSettings) -> None:
    """Run the dispatcher until the process is asked to stop.

    Recurring platform maintenance is seeded before the loop starts (§24.4). It is
    idempotent, so two replicas racing at boot insert one row between them, and it is a
    self-heal as much as a bootstrap: a recurring row lost to a job that exhausted its
    retries comes back on the next restart rather than staying gone.
    """
    database = Database(settings)
    seeded_at = datetime.now(UTC)
    await ensure_system_schedules(database, seeded_at)
    # §19.2's webhook sweeper. Seeded here rather than by the worker that runs it,
    # because the schedule has to exist before anything is due — a sweeper that only
    # scheduled its own successor would never have a first run.
    await ensure_billing_schedules(database, seeded_at)
    # §32.40's retraction sweep. Seeded due immediately, because until the first sweep runs
    # `source_records` holds no retractions and the exclusion excludes nothing — a fresh
    # deployment that waited a day would spend that day able to ground answers in withdrawn
    # papers.
    await ensure_knowledge_schedules(database, seeded_at)
    # The superseded-chunk retention sweep, seeded due in a day rather than immediately: a
    # fresh deployment has nothing superseded, and nothing is wrong while it has not run.
    await ensure_corpus_schedules(database, seeded_at)
    # The export recovery sweep, due in one interval: a fresh deployment has nothing to recover.
    await ensure_workspace_schedules(database, seeded_at)
    # §23.3's outbox drain, §25.3's metrics and §4.5's usage rollups, all due immediately:
    # an outbox holding pending rows should drain on the first poll after a deploy rather
    # than half a minute later, and a fresh deployment's first health snapshot is the one
    # that proves the pipeline works at all.
    await ensure_analytics_schedules(database, seeded_at)
    # §17.3's weekly recap sweep, due at the coming Monday rather than immediately: a
    # fresh deployment has no week of history to summarise.
    await ensure_retention_schedules(database, seeded_at)
    # §7.9's stalled-turn sweep, due immediately: a restart after an incident repairs the
    # threads the incident left stuck before anyone has to notice them.
    await ensure_chat_schedules(database, seeded_at)
    # §18.5's hold sweep, due immediately: returns expired turn retentions and releases the
    # holds a dead process stranded, so a restart after an incident gives students back the
    # credits the incident locked.
    await ensure_accounts_schedules(database, seeded_at)
    # The agent-run recovery sweep, due immediately for the same reason: a restart after an
    # incident finds the Deep Research runs and Council sessions the incident orphaned before
    # their students have to notice them.
    await ensure_agent_schedules(database, seeded_at)
    queue = await create_pool(redis_settings(settings))
    dispatcher = Dispatcher(database, queue, dispatcher_identity())

    def request_stop(_signal: int, _frame: FrameType | None) -> None:
        dispatcher.stop()

    # `signal.signal` rather than the loop's own handler registration, which is not
    # available on every platform this is developed on. SIGTERM is what Railway sends to
    # end a deploy; SIGINT is what a developer sends.
    for received in (signal.SIGTERM, signal.SIGINT):
        signal.signal(received, request_stop)

    try:
        await dispatcher.run()
    finally:
        await queue.aclose()
        await database.dispose()


def scheduler_settings() -> AppSettings:
    """Settings for this process, with the service role fixed rather than configured.

    `SERVICE_ROLE` defaults to `api` and is threaded into every log line so that one log
    stream is separable by role (§30.1). Leaving the scheduler's role to an environment
    variable would mean a deployment that forgot to set it produced a scheduler whose
    every log line claims to be the API — and the whole point of the field is to answer
    "which process emitted this" during an incident, which is exactly when nobody can
    check what the environment was.

    The role is not really configuration: it is a fact about which entry point ran, and
    this module is that entry point.
    """
    return get_settings().model_copy(update={"service_role": ServiceRole.SCHEDULER})


def main() -> int:
    """`python -m eulen.scheduler` (§30.1)."""
    settings = scheduler_settings()
    configure_observability(settings)
    asyncio.run(serve(settings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
