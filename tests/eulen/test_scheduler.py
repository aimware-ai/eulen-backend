"""The due-work dispatcher, against a real database and a real Redis (§24.4).

The dispatcher is tested end to end rather than against a substitute queue. That is not
purity: the two things worth getting wrong here are both invisible to a substitute.
Idempotent enqueueing depends on ARQ's own deduplication by job id, so a fake queue that
accepted every job would agree with a broken implementation; and the failure path depends
on what a real client raises when it cannot reach its server, which a fake would have to
guess.

The failure path is therefore driven by a genuinely unreachable Redis, not by a raised
exception planted in the way — the dispatcher has to survive the real error, not a
rehearsal of it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta

import pytest
from arq import create_pool
from arq.connections import ArqRedis
from sqlalchemy import select

from config import Environment, get_settings, load_settings
from config.base import AppSettings, ServiceRole
from eulen import scheduler as scheduler_module
from eulen.blocks import JobQueue
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork, DueWorkRepository
from eulen.registry import MANIFESTS
from eulen.scheduler import (
    MAX_BACKOFF_DOUBLINGS,
    POLL_INTERVAL,
    RETRY_BASE,
    RETRY_CEILING,
    Dispatcher,
    dispatcher_identity,
    job_id,
    retry_delay,
    scheduler_settings,
    serve,
)
from eulen.worker import redis_settings
from tests.conftest import REPOSITORY_ROOT, schedule_due_work

NOW = datetime(2026, 8, 22, 12, 0, tzinfo=UTC)
PAST = NOW - timedelta(minutes=1)
FUTURE = NOW + timedelta(minutes=1)


@pytest.fixture
async def queue(redis_settings_: AppSettings, worker_id: str) -> AsyncIterator[ArqRedis]:
    """A real ARQ pool, cleaned of the queue this module writes to.

    One Redis serves every xdist worker while the queue's key is fixed, so each worker
    gets a logical database of its own: otherwise one worker's jobs land in another's
    count, and its cleanup deletes them mid-test.
    """
    settings = redis_settings(redis_settings_)
    if worker_id != "master":
        settings = dataclasses.replace(settings, database=1 + int(worker_id.removeprefix("gw")))
    pool = await create_pool(settings)
    try:
        await pool.delete(JobQueue.SCHEDULED.value)
        yield pool
    finally:
        await pool.delete(JobQueue.SCHEDULED.value)
        await pool.aclose()


@pytest.fixture
async def unreachable_queue() -> AsyncIterator[ArqRedis]:
    """An ARQ client pointed at a port nothing listens on.

    Port 1 is reserved and never served, so this fails to connect rather than reaching
    something unexpected. Constructed directly rather than through `create_pool`, which
    connects eagerly and would fail in the fixture instead of in the dispatch this test
    is about.
    """
    client = ArqRedis(host="127.0.0.1", port=1, socket_connect_timeout=1, retry_on_timeout=False)
    try:
        yield client
    finally:
        await client.aclose()


# ------------------------------------------------------------------ pure functions ---


def test_the_backoff_grows_and_then_stops() -> None:
    """§24.3's bounded exponential backoff.

    Bounded in both directions: it grows so a persistently unreachable Redis is not
    hammered, and it stops growing so a recovered system does not leave work that became
    due during the outage waiting hours for it.
    """
    assert retry_delay(0) == RETRY_BASE
    assert retry_delay(1) == RETRY_BASE * 2
    assert retry_delay(2) == RETRY_BASE * 4
    assert retry_delay(100) == RETRY_CEILING


def test_the_backoff_survives_a_row_that_has_failed_indefinitely() -> None:
    """`attempts` is a column, and `2 ** attempts` on a row that failed a few thousand
    times is an integer with hundreds of digits — which `timedelta` raises on."""
    assert retry_delay(10_000) == RETRY_CEILING
    assert 2**MAX_BACKOFF_DOUBLINGS * RETRY_BASE >= RETRY_CEILING


def test_the_poll_interval_is_far_finer_than_the_finest_schedule() -> None:
    """§14.2 sets a five-minute floor on recurring intervals, so the poll is not what
    bounds punctuality — and an idle dispatcher costs one trivial query per interval."""
    assert timedelta(seconds=1) <= POLL_INTERVAL <= timedelta(minutes=1)


def test_a_job_id_names_the_row_and_its_occurrence_token() -> None:
    """The job id names the execution, and an execution is a row *plus* its reference
    (§24.3).

    The reference alone is a schedule key — a recurring job's successor carries the same one
    every interval — and ARQ keeps a finished job's result under its id for an hour, so
    keying on the reference made every occurrence after the first a refused enqueue that
    still counted as a dispatch. A row with no reference has only its id to be named by.
    """
    identifier = uuid.uuid4()
    referenced = DueWork(id=identifier, kind="task.run", reference="task-7@2026-08-22T12:00Z")
    bare = DueWork(id=identifier, kind="task.run", reference=None)

    assert job_id(referenced) == f"task.run:{identifier}:task-7@2026-08-22T12:00Z"
    assert job_id(bare) == f"task.run:{identifier}"


def test_two_occurrences_of_one_schedule_have_different_job_ids() -> None:
    """The property the reference cannot give: two rows, one schedule key, two identities.

    The ids are supplied here rather than left to the column's default, which is applied at
    flush — these stand for two rows the dispatcher has just claimed, and a row it has not
    read from the database is not one it can dispatch.
    """
    first = DueWork(id=uuid.uuid4(), kind="sweep_stripe_events", reference="sweep_stripe_events")
    second = DueWork(id=uuid.uuid4(), kind="sweep_stripe_events", reference="sweep_stripe_events")

    assert first.reference == second.reference
    assert job_id(first) != job_id(second)


def test_a_re_armed_row_keeps_its_id_and_still_gets_a_new_job_id() -> None:
    """The direction the row's id alone fails, and the one that loses work silently.

    `eulen.agent.tasks._freeze` re-arms a dormant finite task with a fresh `due_work` row
    that deliberately carries the *same* id as the run it points at and a new uuid token in
    its reference, precisely so "a re-check is never deduplicated against a run that already
    finished". The re-check is due in thirty minutes and ARQ keeps results for an hour, so a
    job id built from the row alone would be refused as a duplicate — and because `None` is
    read as the acknowledgement a redelivery produces, the row would be settled and the task
    would never wake.
    """
    identifier = uuid.uuid4()
    dispatched = DueWork(
        id=identifier, kind="run_scheduled_task", reference="task-7@2026-08-22T12:00Z"
    )
    re_armed = DueWork(
        id=identifier, kind="run_scheduled_task", reference="task-7@2026-08-22T12:00Z:fresh"
    )

    assert dispatched.id == re_armed.id
    assert job_id(dispatched) != job_id(re_armed)


def test_this_process_labels_its_own_logs_as_the_scheduler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`SERVICE_ROLE` defaults to `api`, and the scheduler does not rely on it being set.

    The field exists so one log stream is separable by role (§30.1), which means it has
    to answer "which process emitted this" during an incident — exactly when nobody can
    go and check what the deployment's environment happened to say. The role is a fact
    about which entry point ran, so the entry point supplies it.
    """
    monkeypatch.delenv("SERVICE_ROLE", raising=False)
    get_settings.cache_clear()
    try:
        assert get_settings().service_role is ServiceRole.API
        assert scheduler_settings().service_role is ServiceRole.SCHEDULER
    finally:
        get_settings.cache_clear()


def test_a_dispatcher_names_itself() -> None:
    """Recorded on every row it claims. "Which replica stopped releasing rows" is
    otherwise unanswerable at exactly the moment it matters."""
    assert dispatcher_identity()


# ------------------------------------------------------------ against real services ---


async def test_due_work_is_enqueued_and_the_row_dropped(
    database: Database, queue: ArqRedis
) -> None:
    """The whole loop: claim, hand to the worker, drop the row.

    The row is deleted rather than marked done because once the job is enqueued, ARQ owns
    its execution and its result (§24.2). A second lifecycle kept in Postgres would be a
    second answer to "did this run" that could disagree with the first.
    """
    async with database.session() as session:
        await schedule_due_work(session, "memory.consolidate", PAST)

    dispatched = await Dispatcher(database, queue, "dispatcher-a").poll_once(NOW)

    assert dispatched == 1
    assert await queue.zcard(JobQueue.SCHEDULED.value) == 1
    async with database.session() as session:
        assert (await session.execute(select(DueWork))).scalars().all() == []


async def test_a_jobs_reference_travels_with_it_because_the_row_does_not(
    database: Database, queue: ArqRedis
) -> None:
    """The row is dropped at dispatch (`complete`), so a reference a job needs after the
    fact — the usage rollup's cursor between passes — can only reach it in the call."""
    reference = f"task-{uuid.uuid4()}"
    async with database.session() as session:
        await schedule_due_work(session, "task.run", PAST, reference=reference)

    await Dispatcher(database, queue, "dispatcher-a").poll_once(NOW)

    [definition] = await queue.queued_jobs(queue_name=JobQueue.SCHEDULED.value)
    assert definition.kwargs is not None
    assert definition.kwargs["_due_work_reference"] == reference


async def test_a_disabled_blocks_due_work_waits_rather_than_being_dispatched(
    database: Database, queue: ArqRedis
) -> None:
    """§5.3: no worker registers a disabled block's job, and a dispatched row is deleted — so
    dispatching it would fail the job and lose the schedule. The row stays, unclaimed, and the
    rest of the batch is dispatched as before."""
    async with database.session() as session:
        await schedule_due_work(session, "run_scheduled_task", PAST)
        await schedule_due_work(session, "memory.consolidate", PAST)

    dispatcher = Dispatcher(
        database, queue, "dispatcher-a", withheld=frozenset({"run_scheduled_task"})
    )

    assert await dispatcher.poll_once(NOW) == 1
    [definition] = await queue.queued_jobs(queue_name=JobQueue.SCHEDULED.value)
    assert definition.function == "memory.consolidate"
    async with database.session() as session:
        [waiting] = (await session.execute(select(DueWork))).scalars().all()
    assert waiting.kind == "run_scheduled_task"
    assert waiting.claimed_at is None


async def test_work_that_is_not_yet_due_is_left_alone(database: Database, queue: ArqRedis) -> None:
    async with database.session() as session:
        await schedule_due_work(session, "memory.consolidate", FUTURE)

    assert await Dispatcher(database, queue, "dispatcher-a").poll_once(NOW) == 0
    assert await queue.zcard(JobQueue.SCHEDULED.value) == 0


async def test_every_occurrence_of_a_recurring_schedule_is_enqueued(
    database: Database, queue: ArqRedis
) -> None:
    """A recurring job runs again, which is the whole point of a recurring job.

    The sweeper schedules its successor with the *same* `(kind, reference)` — that is what
    makes the row unique in `due_work` — and the predecessor's row is gone by then, so the
    second occurrence is a new row with a new id. It must therefore be a new job id too:
    with the reference as the id, the enqueue was refused, the dispatch still counted, and
    the recurring job silently stopped happening for `keep_result` after its first run.
    """
    reference = "sweep_stripe_events"
    async with database.session() as session:
        await schedule_due_work(session, "sweep_stripe_events", PAST, reference=reference)

    assert await Dispatcher(database, queue, "dispatcher-a").poll_once(NOW) == 1

    # The successor, exactly as a sweeper schedules it: same kind, same reference, new row.
    async with database.session() as session:
        await schedule_due_work(session, "sweep_stripe_events", PAST, reference=reference)

    assert await Dispatcher(database, queue, "dispatcher-a").poll_once(NOW) == 1
    assert await queue.zcard(JobQueue.SCHEDULED.value) == 2


async def test_a_redelivered_row_produces_one_job(database: Database, queue: ArqRedis) -> None:
    """§24.3's at-least-once assumption, made harmless for the dispatch half.

    The interleaving this survives is real and is one the lease deliberately allows: a
    dispatcher enqueues, dies before deleting the row, and the lease lapses so another
    dispatcher takes the same row. ARQ deduplicates on the job id, and the id is derived
    from the row, so the second dispatch collapses onto the first — and the `None` that
    collapse answers is read as the acknowledgement it is, so the row is settled rather
    than released and dispatched again.
    """
    reference = f"task-{uuid.uuid4()}"
    async with database.session() as session:
        identifier = (await schedule_due_work(session, "task.run", PAST, reference=reference)).id

    await Dispatcher(database, queue, "dispatcher-a").poll_once(NOW)

    # The same row, restored exactly as an expired lease would present it: same id.
    async with database.session() as session:
        session.add(DueWork(id=identifier, kind="task.run", reference=reference, next_run_at=PAST))

    assert await Dispatcher(database, queue, "dispatcher-b").poll_once(NOW) == 1
    assert await queue.zcard(JobQueue.SCHEDULED.value) == 1
    async with database.session() as session:
        assert (await session.execute(select(DueWork))).scalars().all() == []


async def test_a_lost_reply_is_retried_after_its_backoff_and_still_produces_one_job(
    database: Database, queue: ArqRedis
) -> None:
    """A reply that never arrived is not a second execution (§24.3).

    The interleaving: the enqueue reaches Redis, the dispatcher dies before `complete`, and
    the row is released with a backoff — so the retry carries the same id and the same
    reference against a *different* `next_run_at`. Keying the job on anything that moves
    with the retry, the due instant included, would enqueue the work a second time; keyed on
    the row and its occurrence token it collapses onto the job already in the queue, and the
    `None` that collapse answers is what settles the row.
    """
    reference = f"task-{uuid.uuid4()}"
    async with database.session() as session:
        identifier = (await schedule_due_work(session, "task.run", PAST, reference=reference)).id

    # The enqueue exactly as `_dispatch` makes it, then the process gone before `complete`.
    await queue.enqueue_job(
        "task.run",
        str(identifier),
        _due_work_reference=reference,
        _queue_name=JobQueue.SCHEDULED.value,
        _job_id=job_id(DueWork(id=identifier, kind="task.run", reference=reference)),
    )
    async with database.session() as session:
        await DueWorkRepository(session).release(identifier, NOW + RETRY_BASE, error="reply lost")

    # Not due until the backoff elapses, and then dispatched exactly once.
    assert await Dispatcher(database, queue, "dispatcher-a").poll_once(NOW) == 0

    assert await Dispatcher(database, queue, "dispatcher-b").poll_once(NOW + RETRY_BASE) == 1
    assert await queue.zcard(JobQueue.SCHEDULED.value) == 1
    async with database.session() as session:
        assert (await session.execute(select(DueWork))).scalars().all() == []


async def test_a_re_armed_occurrence_is_enqueued_while_the_first_job_still_holds_the_id(
    database: Database, queue: ArqRedis
) -> None:
    """The re-arm must not be mistaken for the redelivery it resembles.

    `eulen.agent.tasks._freeze` keeps the run's id and mints a fresh token into the
    reference, which is the opposite arrangement from a redelivery: same id, different
    reference. The `None` an enqueue answers is read as an acknowledgement and settles the
    row, so an id-only job id would make the re-check look like a duplicate of the job that
    just ran — here the job still queued, in production its result kept for the hour ARQ
    holds results, against a re-check due in thirty minutes.
    """
    reference = f"task-{uuid.uuid4()}"
    async with database.session() as session:
        identifier = (
            await schedule_due_work(session, "run_scheduled_task", PAST, reference=reference)
        ).id

    assert await Dispatcher(database, queue, "dispatcher-a").poll_once(NOW) == 1

    # The re-arm exactly as `_freeze` writes it: the same run id, a fresh reference token.
    async with database.session() as session:
        session.add(
            DueWork(
                id=identifier,
                kind="run_scheduled_task",
                reference=f"{reference}:{uuid.uuid4().hex}",
                next_run_at=PAST,
            )
        )

    assert await Dispatcher(database, queue, "dispatcher-b").poll_once(NOW) == 1
    assert await queue.zcard(JobQueue.SCHEDULED.value) == 2


async def test_a_failed_dispatch_releases_the_row_with_a_reason(
    database: Database, unreachable_queue: ArqRedis
) -> None:
    """Work that cannot be dispatched is neither lost nor spun on (§24.3).

    The claim is released so the retry happens when the backoff says so rather than when
    the lease lapses, and the reason is recorded so a row that has quietly stopped
    dispatching does not look identical to one with nothing to do.
    """
    async with database.session() as session:
        await schedule_due_work(session, "memory.consolidate", PAST)

    dispatched = await Dispatcher(database, unreachable_queue, "dispatcher-a").poll_once(NOW)

    assert dispatched == 0
    async with database.session() as session:
        (row,) = (await session.execute(select(DueWork))).scalars().all()

    assert row.attempts == 1
    assert row.last_error is not None
    assert row.claimed_at is None
    assert row.next_run_at == NOW + retry_delay(0)


async def test_a_released_row_is_retried_on_the_next_poll(
    database: Database, unreachable_queue: ArqRedis, queue: ArqRedis
) -> None:
    """The point of releasing rather than dropping: the work still happens, later."""
    async with database.session() as session:
        await schedule_due_work(session, "memory.consolidate", PAST)

    await Dispatcher(database, unreachable_queue, "dispatcher-a").poll_once(NOW)
    later = NOW + retry_delay(0) + timedelta(seconds=1)

    assert await Dispatcher(database, queue, "dispatcher-a").poll_once(later) == 1


async def test_the_loop_stops_before_it_starts_when_already_asked(
    database: Database, queue: ArqRedis
) -> None:
    """A stop that arrives before the first poll is honoured, not deferred to after it."""
    dispatcher = Dispatcher(database, queue, "dispatcher-a")
    dispatcher.stop()

    await dispatcher.run()


async def test_the_loop_polls_and_then_stops_without_waiting_out_the_interval(
    database: Database, queue: ArqRedis
) -> None:
    """Shutdown does not sit through the remainder of a poll interval.

    That is the difference between a deploy that rolls in seconds and one that waits on
    every process's timer — and the assertion is the timeout, which is far below
    `POLL_INTERVAL`: if the wait were not interruptible, stopping would take the rest of
    the interval and this would fail.
    """
    async with database.session() as session:
        await schedule_due_work(session, "memory.consolidate", PAST)

    dispatcher = Dispatcher(database, queue, "dispatcher-a")
    running = asyncio.create_task(dispatcher.run())

    while await queue.zcard(JobQueue.SCHEDULED.value) == 0:
        await asyncio.sleep(0.05)
    dispatcher.stop()

    await asyncio.wait_for(running, timeout=POLL_INTERVAL.total_seconds() / 2)


async def test_the_loop_survives_a_poll_that_fails_outright(
    queue: ArqRedis, caplog: pytest.LogCaptureFixture
) -> None:
    """An unreachable *database* is not a row that failed to dispatch.

    Per-row failures are handled per row; this is the other kind — the poll itself
    raising — and the loop must log it and come back rather than exit. A scheduler that
    exits on a transient database error is a scheduler that needs a supervisor to do what
    its own loop could.
    """
    unreachable = Database(
        load_settings(Environment.TEST).model_copy(
            update={"database_url": "postgresql://eulen:secret@127.0.0.1:1/eulen"}
        )
    )
    dispatcher = Dispatcher(unreachable, queue, "dispatcher-a")

    with caplog.at_level(logging.ERROR):
        running = asyncio.create_task(dispatcher.run())
        await _until(lambda: any("Scheduler poll failed" in r.message for r in caplog.records))
        assert not running.done(), "the loop exited on a transient database failure"
        dispatcher.stop()
        await asyncio.wait_for(running, timeout=POLL_INTERVAL.total_seconds())

    await unreachable.dispose()


async def test_serve_runs_the_dispatcher_until_it_is_signalled(
    database_settings: AppSettings, redis_url: str
) -> None:
    """`serve` is what the `scheduler` process actually runs, signal handling included.

    SIGTERM is what Railway sends to end a deploy and SIGINT is what a developer sends;
    both must stop the loop rather than kill the process mid-claim, or a deploy strands
    every row that happened to be claimed. The handlers are restored afterwards because
    installing them is process-wide and the test runner has its own.
    """
    settings = database_settings.model_copy(update={"redis_url": redis_url})
    original = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}

    try:
        running = asyncio.create_task(serve(settings))
        await _until(lambda: signal.getsignal(signal.SIGINT) is not original[signal.SIGINT])

        signal.raise_signal(signal.SIGINT)

        await asyncio.wait_for(running, timeout=POLL_INTERVAL.total_seconds() * 2)
    finally:
        for number, handler in original.items():
            signal.signal(number, handler)


async def test_serve_withholds_exactly_a_disabled_blocks_jobs(
    database_settings: AppSettings, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What `serve` hands the dispatcher: none withheld while every block is enabled, and every job
    of a disabled block when one is — the block a deployment can disable today is analytics."""
    settings = database_settings.model_copy(update={"redis_url": redis_url})
    withheld: list[frozenset[str]] = []

    class Recording(Dispatcher):
        async def run(self) -> None:
            withheld.append(self._withheld)

    original = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    monkeypatch.setattr(scheduler_module, "Dispatcher", Recording)
    analytics = next(manifest for manifest in MANIFESTS if manifest.name == "analytics")
    try:
        await serve(settings)
        monkeypatch.setattr(
            scheduler_module,
            "MANIFESTS",
            tuple(
                dataclasses.replace(manifest, enabled=lambda _settings: False)
                if manifest is analytics
                else manifest
                for manifest in MANIFESTS
            ),
        )
        await serve(settings)
    finally:
        for number, handler in original.items():
            signal.signal(number, handler)

    assert withheld == [frozenset(), {entry.job.__qualname__ for entry in analytics.jobs}]


async def _until(condition: Callable[[], object], timeout: float = 15.0) -> None:
    """Wait for `condition`, failing loudly rather than hanging if it never holds."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition never held")
        await asyncio.sleep(0.02)


def test_the_scheduler_process_starts(database_settings: AppSettings, redis_url: str) -> None:
    """`python -m eulen.scheduler` — the `Procfile` entry — actually runs.

    The reason this exists is the reason the `worker` entry stays commented: a `Procfile`
    line pointing at something that cannot start is a crash loop, and on Railway it is a
    crash loop in a service that bills for it. Asserting that `worker` cannot start
    (`tests/eulen/test_worker.py`) and *assuming* that `scheduler` can would be half a
    check. This is the other half, and it exercises what no in-process test can: module
    import as `__main__`, observability configured from the environment, and the loop
    reached.

    Run as a real subprocess, so its coverage is not counted here — the value is that the
    deployment manifest is verified rather than believed.
    """
    environment = {
        **os.environ,
        "EULEN_ENV": Environment.LOCAL.value,
        "DATABASE_URL": database_settings.database_url or "",
        "REDIS_URL": redis_url,
        "PYTHONUNBUFFERED": "1",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "eulen.scheduler"],
        cwd=REPOSITORY_ROOT,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert process.stdout is not None

    try:
        started = _await_line(process, "Scheduler started")
    finally:
        process.terminate()
        process.wait(timeout=30)

    assert started is not None, "the scheduler process did not reach its loop"
    assert json.loads(started)["service_role"] == ServiceRole.SCHEDULER.value, (
        "the scheduler labelled its own log lines as the API, so one log stream is not "
        "separable by role (§30.1)"
    )


def _await_line(process: subprocess.Popen[str], marker: str, timeout: float = 60.0) -> str | None:
    """Return the process's first output line containing `marker`, or `None` on timeout."""
    assert process.stdout is not None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError("process exited early: " + process.stdout.read())
        line = str(process.stdout.readline())
        if marker in line:
            return line
    return None
