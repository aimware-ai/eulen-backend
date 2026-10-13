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
    TaskStatus,
)
from eulen.agent.tasks import _advance
from eulen.data.engine import Database
from tests.eulen.agent import test_council_lifecycle as council_lifecycle
from tests.eulen.agent.harness import World, build_world
from tests.eulen.agent.test_run_lifecycle import _start as start_run

REDISPATCH_AFTER = timedelta(seconds=120)


class Queue:
    """The broker as `runs.dispatch` uses it: records `(job, args, queue, job id)` per enqueue
    and refuses a job id it has seen, as ARQ does."""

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
