"""The sweep that finds the long agentic jobs nothing is working on (F1, F5 of the
agentic-boundary audit), and the scheduled task whose next occurrence must survive a DST
fall-back (F4's database half).

Postgres only: the queue and its job states are doubles, which is what lets each branch of the
sweep's decision — dispatch, skip because the job is alive, skip because the lease is live,
skip because it is too young — be staged exactly.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts.models import User
from eulen.agent import recovery, runs
from eulen.agent.jobs import RUN_COUNCIL, RUN_DEEP_RESEARCH
from eulen.agent.models import (
    CouncilSession,
    CouncilStatus,
    DeepResearchRun,
    DeepResearchStatus,
    ScheduledTask,
    ScheduleKind,
    TaskKind,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.agent.tasks import RUN_SCHEDULED_TASK, _advance, _schedule_run
from eulen.blocks import JobQueue
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork
from eulen.scheduler import Dispatcher
from tests.eulen.agent import test_council_lifecycle as council_lifecycle
from tests.eulen.agent.harness import World, build_world
from tests.eulen.agent.test_run_lifecycle import _start as start_run

REDISPATCH_AFTER = timedelta(seconds=120)
LONGEST_JOB = timedelta(hours=2)


class Queue:
    """The broker as `runs.dispatch` and the dispatcher use it: records `(job, args, queue, job
    id)` per enqueue, refuses a job id it has seen and names the ones it holds, as ARQ does."""

    def __init__(self, *, down: bool = False) -> None:
        self.down = down
        self.enqueued: list[tuple[str, tuple[object, ...], str, str]] = []

    async def enqueue_job(
        self,
        function: str,
        *args: object,
        _queue_name: str,
        _job_id: str | None = None,
        **_: object,
    ) -> object | None:
        if self.down:
            raise ConnectionError("the broker is unreachable")
        if any(entry[3] == _job_id for entry in self.enqueued):
            return None
        self.enqueued.append((function, args, _queue_name, _job_id or ""))
        return object()

    async def zrange(self, name: str, start: int, end: int) -> list[bytes]:
        return [job_id.encode() for _, _, queue_name, job_id in self.enqueued if queue_name == name]


def _queue_of(job: str) -> str:
    return f"queue-{job}"


class Alive:
    """`JobAlive` over ids a test names, plus -- when given the queue -- every job that queue
    has accepted, as the real broker's job status would report them."""

    def __init__(self, *ids: str, queue: Queue | None = None) -> None:
        self.ids = set(ids)
        self.queue = queue
        self.asked: list[str] = []

    async def __call__(self, job_id: str, queue_name: str) -> bool:
        self.asked.append(job_id)
        accepted = {entry[3] for entry in self.queue.enqueued} if self.queue else set()
        return job_id in self.ids or job_id in accepted


@pytest.fixture
async def world(database: Database, database_settings: AppSettings) -> World:
    return await build_world(database, database_settings)


async def _age(
    world: World, run_id: uuid.UUID, seconds: int = 600, model: type[Any] = DeepResearchRun
) -> None:
    async with world.database.session() as session:
        row = await session.get(model, run_id)
        assert row is not None
        row.created_at = datetime.now(UTC) - timedelta(seconds=seconds)


async def _recover(world: World, queue: Queue, alive: Alive) -> int:
    return await recovery.recover(
        world.database,
        queue=queue,
        queue_of=_queue_of,
        alive=alive,
        redispatch_after=REDISPATCH_AFTER,
        now=datetime.now(UTC),
    )


async def test_an_old_run_nobody_dispatched_is_dispatched_under_a_new_job_name(
    world: World,
) -> None:
    run_id = await start_run(world)
    await _age(world, run_id)
    queue = Queue()

    assert await _recover(world, queue, Alive()) == 1

    assert queue.enqueued == [
        (
            RUN_DEEP_RESEARCH,
            (str(run_id),),
            _queue_of(RUN_DEEP_RESEARCH),
            runs.job_id(RUN_DEEP_RESEARCH, run_id, 1),
        )
    ]
    async with world.database.session() as session:
        row = await session.get(DeepResearchRun, run_id)
        assert row is not None and row.dispatches == 1


async def test_a_run_whose_job_is_still_in_the_queue_is_left_alone(world: World) -> None:
    run_id = await start_run(world)
    await _age(world, run_id)
    queue = Queue()
    alive = Alive(runs.job_id(RUN_DEEP_RESEARCH, run_id, 0))

    assert await _recover(world, queue, alive) == 0

    assert queue.enqueued == []


@pytest.mark.parametrize("age", [5, 100])
async def test_a_run_that_is_young_is_left_alone(world: World, age: int) -> None:
    run_id = await start_run(world)
    await _age(world, run_id, age)
    queue = Queue()

    assert await _recover(world, queue, Alive()) == 0
    assert queue.enqueued == []


async def test_a_run_an_executor_holds_is_left_alone(world: World) -> None:
    run_id = await start_run(world)
    await _age(world, run_id)
    async with world.database.session() as session:
        row = await session.get(DeepResearchRun, run_id)
        assert row is not None
        row.status = DeepResearchStatus.RUNNING
        runs.grant(row, datetime.now(UTC), 60)
    queue = Queue()
    alive = Alive()

    assert await _recover(world, queue, alive) == 0
    assert queue.enqueued == [] and alive.asked == []


async def test_a_run_whose_executor_died_is_dispatched_once_its_lease_lapses(
    world: World,
) -> None:
    run_id = await start_run(world)
    await _age(world, run_id)
    async with world.database.session() as session:
        row = await session.get(DeepResearchRun, run_id)
        assert row is not None
        row.status = DeepResearchStatus.RUNNING
        row.lease_token = uuid.uuid4()
        row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
    queue = Queue()

    assert await _recover(world, queue, Alive()) == 1


async def test_a_finished_run_is_never_dispatched(world: World) -> None:
    run_id = await start_run(world)
    await _age(world, run_id)
    async with world.database.session() as session:
        row = await session.get(DeepResearchRun, run_id)
        assert row is not None
        row.status = DeepResearchStatus.COMPLETED
    queue = Queue()

    assert await _recover(world, queue, Alive()) == 0
    assert queue.enqueued == []


async def test_concurrent_sweeps_dispatch_a_run_once(world: World) -> None:
    run_id = await start_run(world)
    await _age(world, run_id)
    queue = Queue()
    alive = Alive(queue=queue)

    counts = await asyncio.gather(*(_recover(world, queue, alive) for _ in range(4)))

    assert sum(counts) == 1
    assert len(queue.enqueued) == 1


async def test_a_broker_that_is_down_costs_a_dispatch_number_not_the_run(world: World) -> None:
    run_id = await start_run(world)
    await _age(world, run_id)

    assert await _recover(world, Queue(down=True), Alive()) == 0

    # The next sweep, with the broker back, dispatches it under a fresh name.
    queue = Queue()
    assert await _recover(world, queue, Alive()) == 1
    async with world.database.session() as session:
        row = await session.get(DeepResearchRun, run_id)
        assert row is not None and row.dispatches >= 1
        assert queue.enqueued[0][3] == runs.job_id(RUN_DEEP_RESEARCH, run_id, row.dispatches)


async def test_a_council_session_is_recovered_the_same_way(world: World) -> None:
    session_id = await council_lifecycle._start(world)
    await _age(world, session_id, model=CouncilSession)
    queue = Queue()

    assert await _recover(world, queue, Alive()) == 1

    assert queue.enqueued[0][0] == RUN_COUNCIL
    assert queue.enqueued[0][3] == runs.job_id(RUN_COUNCIL, session_id, 1)
    async with world.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None and row.status is CouncilStatus.QUEUED


def test_the_job_name_changes_with_each_dispatch_and_is_stable_within_one() -> None:
    run_id = uuid.uuid4()
    assert runs.job_id("j", run_id, 0) == runs.job_id("j", run_id, 0)
    assert runs.job_id("j", run_id, 0) != runs.job_id("j", run_id, 1)


# ------------------------------------------------------------------ DST fall-back ---


async def _recurring_task(world: World, rule: str, zone: str, created: datetime) -> uuid.UUID:
    async with world.database.session() as session:
        user = await session.get(User, world.user.id)
        assert user is not None
        task = ScheduledTask(
            user_id=user.id,
            thread_id=world.thread_id,
            kind=TaskKind.RECURRING_MONITORING,
            instruction="Check the page",
            schedule_kind=ScheduleKind.RECURRING,
            rrule=rule,
            timezone=zone,
            next_run_at=created,
            status=TaskStatus.ACTIVE,
            monitoring_target_url="https://example.edu/page",
        )
        session.add(task)
        await session.flush()
        task.created_at = created
        return task.id


async def test_a_job_that_runs_late_through_a_fall_back_never_books_an_instant_twice(
    world: World,
) -> None:
    """The audit's finding (`task_runs`' unique `(task_id, scheduled_instant)`): a five-minute
    task whose job ran in the hour that happens twice read its wall clock as earlier than it had
    already been, found the same instant ahead again and tried to book it a second time."""
    zone = ZoneInfo("America/New_York")
    created = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
    task_id = await _recurring_task(world, "FREQ=MINUTELY;INTERVAL=5", "America/New_York", created)
    # 01:55 EDT, the last occurrence of the first pass through the hour, run at 01:03 EST.
    occurred = datetime(2026, 11, 1, 1, 55, tzinfo=zone).astimezone(UTC)
    assert occurred == datetime(2026, 11, 1, 5, 55, tzinfo=UTC)
    late = datetime(2026, 11, 1, 6, 3, tzinfo=UTC)

    booked: list[datetime] = []
    cursor, now = occurred, late
    for _ in range(40):
        async with world.database.session() as session:
            await _advance(session, task_id, occurred=cursor, max_monitoring_failures=3, now=now)
        async with world.database.session() as session:
            task = await session.get(ScheduledTask, task_id)
            assert task is not None
            booked.append(task.next_run_at)
            # The booked occurrence starts, as its job would, before it is advanced from: one
            # still waiting is a successor `_advance` keeps rather than booking another beside.
            booked_run = await session.scalar(
                select(TaskRun).where(
                    TaskRun.task_id == task_id, TaskRun.scheduled_instant == task.next_run_at
                )
            )
            assert booked_run is not None
            booked_run.started_at = now
        cursor = booked[-1]
        now = max(now, cursor)

    assert booked[0] > max(late, occurred)
    assert all(later > earlier for earlier, later in pairwise(booked))
    async with world.database.session() as session:
        found = await session.execute(
            select(TaskRun.scheduled_instant).where(TaskRun.task_id == task_id)
        )
        instants = [row[0] for row in found.all()]
    assert len(instants) == len(set(instants)) == len(booked)


# ---------------------------------------------------- a task occurrence whose job is gone ---


def _dispatcher(world: World, queue: Queue) -> Dispatcher:
    return Dispatcher(world.database, queue, "a dispatcher")  # type: ignore[arg-type]


async def _handed_over(world: World, queue: Queue) -> uuid.UUID:
    """An occurrence that came due ten minutes ago: its job in the queue, its due row gone."""
    due = datetime.now(UTC) - timedelta(minutes=10)
    task_id = await _recurring_task(world, "FREQ=DAILY", "UTC", due)
    async with world.database.session() as session:
        task = await session.get(ScheduledTask, task_id)
        assert task is not None
        run = await _schedule_run(session, task, at=due)
    assert await _dispatcher(world, queue).poll_once() == 1
    return run.id


async def _recover_occurrences(world: World, queue: Queue) -> int:
    return await recovery.recover_occurrences(
        world.database,
        queue=queue,
        queue_of=lambda _: JobQueue.SCHEDULED.value,
        redispatch_after=REDISPATCH_AFTER,
        longest_job=LONGEST_JOB,
        now=datetime.now(UTC),
    )


@pytest.mark.parametrize("began", [None, datetime(2026, 12, 1, 8, tzinfo=UTC)])
async def test_an_occurrence_whose_job_is_gone_goes_back_to_the_dispatcher(
    world: World, began: datetime | None
) -> None:
    queue = Queue()
    run_id = await _handed_over(world, queue)
    async with world.database.session() as session:
        run = await session.get(TaskRun, run_id)
        assert run is not None
        run.started_at = began
    [(_, _, _, first)] = queue.enqueued

    assert await _recover_occurrences(world, queue) == 0  # its job is still in the queue
    queue.enqueued.clear()
    assert await _recover_occurrences(world, queue) == 1
    assert await _recover_occurrences(world, queue) == 0  # it is due again

    assert await _dispatcher(world, queue).poll_once() == 1
    [(job, args, _, second)] = queue.enqueued
    assert (job, args) == (RUN_SCHEDULED_TASK, (str(run_id),))
    assert second != first  # a queue that remembers the first as finished would refuse it
    async with world.database.session() as session:
        run = await session.get(TaskRun, run_id)
        # Its start is kept: it is how the new job knows the occurrence was given up on.
        assert run is not None and run.started_at == began


async def test_an_occurrence_a_worker_may_still_be_on_is_left_to_it(world: World) -> None:
    """A queue that lost its jobs did not stop them: sent back, this one would be told as failed
    and then give its result."""
    queue = Queue()
    run_id = await _handed_over(world, queue)
    async with world.database.session() as session:
        run = await session.get(TaskRun, run_id)
        assert run is not None
        run.started_at = datetime.now(UTC) - LONGEST_JOB + timedelta(minutes=1)
    queue.enqueued.clear()

    assert await _recover_occurrences(world, queue) == 0


async def test_an_occurrence_concluded_while_the_queue_is_read_is_left_alone(
    world: World,
) -> None:
    class ConcludedMeanwhile(Queue):
        async def zrange(self, name: str, start: int, end: int) -> list[bytes]:
            async with world.database.session() as session:
                run = await session.get(TaskRun, run_id)
                assert run is not None
                run.status = TaskRunStatus.SUCCEEDED
            return []

    queue = ConcludedMeanwhile()
    run_id = await _handed_over(world, queue)

    assert await _recover_occurrences(world, queue) == 0
    async with world.database.session() as session:
        assert await session.get(DueWork, run_id) is None


# ------------------------------------------------------- the sweep as the worker runs it ---


async def test_a_run_that_ends_between_being_found_and_being_locked_is_not_dispatched(
    world: World,
) -> None:
    """The queue is asked outside any lock, so the run is read again under it: one that an
    executor finished meanwhile is left alone."""
    run_id = await start_run(world)
    await _age(world, run_id)

    class FinishedMeanwhile(Alive):
        async def __call__(self, job_id: str, queue_name: str) -> bool:
            async with world.database.session() as session:
                row = await session.get(DeepResearchRun, run_id)
                assert row is not None
                row.status = DeepResearchStatus.COMPLETED
            return await super().__call__(job_id, queue_name)

    queue = Queue()

    assert await _recover(world, queue, FinishedMeanwhile()) == 0
    assert queue.enqueued == []


async def _arq(redis_url: str) -> Any:
    from arq import create_pool
    from arq.connections import RedisSettings

    return await create_pool(RedisSettings.from_dsn(redis_url))


async def test_the_queues_own_job_states_say_whether_a_dispatch_is_alive(redis_url: str) -> None:
    pool = await _arq(redis_url)
    queue_name, job_id = f"queue-{uuid.uuid4().hex}", f"job-{uuid.uuid4().hex}"
    alive = recovery.arq_job_alive(pool)
    try:
        assert await alive(job_id, queue_name) is False
        assert await pool.enqueue_job(
            RUN_DEEP_RESEARCH, "run", _queue_name=queue_name, _job_id=job_id
        )
        assert await alive(job_id, queue_name) is True
    finally:
        await pool.delete(f"arq:job:{job_id}", queue_name)
        await pool.aclose()


def _runtime(world: World, queue: Any) -> Any:
    from eulen.agent.runtime import AgentRuntime

    return AgentRuntime(
        database=world.database,
        client=world.client,  # type: ignore[arg-type]
        structured=world.structured,  # type: ignore[arg-type]
        admission=world.admission,  # type: ignore[arg-type]
        credits=world.credits,
        knowledge=world.knowledge,
        stream=world.stream,  # type: ignore[arg-type]
        notifications=world.notifications,  # type: ignore[arg-type]
        notifier=world.notifier,  # type: ignore[arg-type]
        activity=world.activity,  # type: ignore[arg-type]
        settings=world.settings,
        queue=queue,
        queue_of=_queue_of if queue is not None else None,
    )


async def _sweeps(world: World) -> list[DueWork]:
    async with world.database.session() as session:
        found = await session.execute(
            select(DueWork).where(DueWork.kind == recovery.SWEEP_AGENT_RUNS)
        )
        return list(found.scalars().all())


async def test_the_sweep_schedules_its_successor_even_with_no_queue_to_dispatch_to(
    world: World,
) -> None:
    from eulen.agent.jobs import CONTEXT_AGENT

    run_id = await start_run(world)
    await _age(world, run_id)

    assert await recovery.sweep_agent_runs({CONTEXT_AGENT: _runtime(world, None)}) == "no_queue"

    [successor] = await _sweeps(world)
    assert successor.reference == recovery.SWEEP_AGENT_RUNS


async def test_the_sweep_dispatches_an_orphan_into_the_real_queue(
    world: World, redis_url: str
) -> None:
    from eulen.agent.jobs import CONTEXT_AGENT

    run_id = await start_run(world)
    await _age(world, run_id)
    pool = await _arq(redis_url)
    job_id = runs.job_id(RUN_DEEP_RESEARCH, run_id, 1)
    try:
        outcome = await recovery.sweep_agent_runs({CONTEXT_AGENT: _runtime(world, pool)})

        assert outcome == "redispatched=1"
        assert await recovery.arq_job_alive(pool)(job_id, _queue_of(RUN_DEEP_RESEARCH))
        assert len(await _sweeps(world)) == 1
    finally:
        await pool.delete(f"arq:job:{job_id}", _queue_of(RUN_DEEP_RESEARCH))
        await pool.aclose()


async def test_the_sweeps_schedule_is_created_once_however_often_it_is_ensured(
    world: World,
) -> None:
    now = datetime.now(UTC)
    await recovery.ensure_agent_schedules(world.database, now)
    await recovery.ensure_agent_schedules(world.database, now)

    assert len(await _sweeps(world)) == 1


# ------------------------------------------- an answer the previous release completed ---


async def _completed_by_the_previous_release(
    world: World, *, asked_in: uuid.UUID | None
) -> uuid.UUID:
    """A session the previous release's worker completed after migration 0088 ran: its synthesis
    stored, its notice raised as that release raised it, and no message — that release knew
    nothing of delivering one."""
    from eulen.agent.models import CouncilStage, CouncilTake
    from eulen.services.models import Notification, NotificationCategory

    session_id = await council_lifecycle._start(world)
    async with world.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        row.status = CouncilStatus.COMPLETED
        row.finished_at = datetime.now(UTC)
        row.thread_id = asked_in
        session.add(
            CouncilTake(
                session_id=session_id,
                stage=CouncilStage.SYNTHESIS,
                position=0,
                content="The considered answer.",
            )
        )
        session.add(
            Notification(
                user_id=world.user.id,
                category=NotificationCategory.COUNCIL_READY,
                payload={"council_session_id": str(session_id)},
            )
        )
    return session_id


@pytest.mark.parametrize("in_its_thread", [True, False])
async def test_an_answer_the_previous_release_completed_reaches_chat_exactly_once(
    world: World, in_its_thread: bool
) -> None:
    """The deploy window (migration 0088 is expand-only): the sweep delivers the stored synthesis
    into the session's thread — or a thread of the student's own where it has none — names it on
    the session and on its notice, and tells the thread; a second sweep finds nothing to do."""
    from eulen.agent.jobs import CONTEXT_AGENT
    from eulen.chat.models import Message, MessageRole, Thread
    from eulen.chat.streaming import EventKind
    from eulen.services.models import Notification

    session_id = await _completed_by_the_previous_release(
        world, asked_in=world.thread_id if in_its_thread else None
    )
    runtime = _runtime(world, None)

    await recovery.sweep_agent_runs({CONTEXT_AGENT: runtime})
    await recovery.sweep_agent_runs({CONTEXT_AGENT: runtime})

    async with world.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None and row.message_id is not None and row.thread_id is not None
        answers = (
            (await session.execute(select(Message).where(Message.role == MessageRole.ASSISTANT)))
            .scalars()
            .all()
        )
        thread = await session.get(Thread, row.thread_id)
        [notice] = (await session.execute(select(Notification))).scalars().all()
    [answer] = answers
    assert answer.id == row.message_id and answer.thread_id == row.thread_id
    assert answer.content == "The considered answer."
    assert answer.author_user_id == world.user.id
    assert row.status is CouncilStatus.COMPLETED
    if in_its_thread:
        assert row.thread_id == world.thread_id
    else:
        assert thread is not None and thread.user_id == world.user.id
        assert thread.title == council_lifecycle.QUESTION
    assert notice.payload == {
        "council_session_id": str(session_id),
        "message_id": str(answer.id),
    }
    announced = [
        event.data
        for key, event in world.activity.published
        if event.kind is EventKind.COUNCIL_PROGRESS and key == str(row.thread_id)
    ]
    assert announced == [
        {"session_id": str(session_id), "status": "completed", "message_id": str(answer.id)}
    ]


async def test_an_answer_that_cannot_be_delivered_never_stops_the_others_or_the_sweep(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One session whose delivery fails is logged and left for the next sweep: the next session
    is still delivered, and the sweep still schedules its successor and recovers its runs."""
    from eulen.agent.jobs import CONTEXT_AGENT
    from eulen.chat import service as chat_service

    first = await _completed_by_the_previous_release(world, asked_in=world.thread_id)
    second = await _completed_by_the_previous_release(world, asked_in=world.thread_id)
    deliver = chat_service.deliver
    refused: list[uuid.UUID] = []

    async def failing_for_the_first(session: Any, thread_id: uuid.UUID, **kwargs: Any) -> Any:
        if not refused:
            refused.append(thread_id)
            raise ConnectionError("the database went away mid-delivery")
        return await deliver(session, thread_id, **kwargs)

    monkeypatch.setattr(chat_service, "deliver", failing_for_the_first)

    assert await recovery.sweep_agent_runs({CONTEXT_AGENT: _runtime(world, None)}) == "no_queue"

    async with world.database.session() as session:
        rows = [await session.get(CouncilSession, found) for found in (first, second)]
    delivered = [row.message_id is not None for row in rows if row is not None]
    assert sorted(delivered) == [False, True]
    assert len(await _sweeps(world)) == 1
    # The one left behind is delivered by the next sweep.
    await recovery.sweep_agent_runs({CONTEXT_AGENT: _runtime(world, None)})
    async with world.database.session() as session:
        rows = [await session.get(CouncilSession, found) for found in (first, second)]
    assert all(row is not None and row.message_id is not None for row in rows)
