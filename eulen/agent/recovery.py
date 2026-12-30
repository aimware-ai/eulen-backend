"""Finding the long agentic jobs nothing is working on (§12.3, §24.3, §24.4).

A Deep Research run or a Council session is a row that says "running" and a job in the queue
that is meant to be working it. Most of the ways that pair can come apart are repaired by the
queue itself — a worker that is stopped has its job redelivered, a job that raises is retried —
and this sweep exists for the rest:

- **A run nobody ever dispatched.** A scheduled task that launches a Deep Research run commits
  the run and then enqueues it, and a broker that is down at that moment, or a worker that dies
  between the two, leaves a queued run and no job. (Before this sweep a task-launched run was
  not enqueued at all.)
- **A job the queue gave up on.** A job that crashed its worker until the queue stopped retrying
  it, or whose result outlived the run, is gone while its run is not finished.

For each run that is not finished, has had no executor holding it for `agent_run_redispatch_
seconds`, and has no job of its latest dispatch still queued, running or waiting to retry, the
sweep dispatches it again under a **new job name** (`runs.job_id`, the dispatch number bumped
under the row lock): the old name may be remembered by the queue as finished, and would refuse
the new job. A run whose job is still in the queue is left alone however long it has waited —
under load a run legitimately queues for a long time, and enqueueing a second job per sweep
would only grow the backlog; the lease is what keeps a duplicate from doing the work twice if
one ever does slip through.

**A task occurrence whose job is gone goes back to the dispatcher** (`recover_occurrences`,
§14.2). It has no lease and no dispatch number, only a due row, which the dispatcher drops once
the job is in the queue: a job lost from there, or given up on, leaves nothing to run the
occurrence, and its task stops without a word. A queue that lost the job may have a worker still
on it, so one that has begun is waited for as long as any job may run.

**It also delivers a Council answer the previous release completed without delivering**
(`council.deliver_undelivered`; migration 0088 is expand-only), once, under the session's row
lock.

The sweep does not end a run. A run whose action was closed meanwhile is failed, and one whose
lifetime has run out is failed honestly, by the executor the new job starts (`execute`), which
is the one place that knows how to settle or release it; and an occurrence that had begun is
concluded by its new job, never run again (`tasks.run_scheduled_task`).

**Every job schedules its successor before it does any work** (§24.4): a sweep that fails costs
one skipped run, never the schedule.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from arq.jobs import Job, JobStatus
from sqlalchemy import and_, or_, select

from eulen.accounts.credits import admitted_work_ceiling
from eulen.agent import council, runs, tasks
from eulen.agent.jobs import CONTEXT_AGENT, RUN_COUNCIL, RUN_DEEP_RESEARCH
from eulen.agent.models import (
    CouncilSession,
    CouncilStatus,
    DeepResearchRun,
    DeepResearchStatus,
    ScheduledTask,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.agent.runtime import AgentRuntime
from eulen.data.engine import Database
from eulen.data.scheduling import DueWork, DueWorkRepository, ensure_system_schedule

logger = logging.getLogger(__name__)

SWEEP_AGENT_RUNS: Final = "sweep_agent_runs"
"""The job's name — the ARQ registry, `due_work.kind`, and the recurring row's `reference`."""

SWEEP_INTERVAL: Final = timedelta(seconds=60)
"""How often the sweep runs."""

_LIVE: Final = frozenset({JobStatus.queued, JobStatus.deferred, JobStatus.in_progress})
"""The states of a job that is still going to run."""

JobAlive = Callable[[str, str], Awaitable[bool]]
"""Whether the queue still has `(job_id, queue_name)` to run."""


def arq_job_alive(queue: Any) -> JobAlive:
    """`JobAlive` over an ARQ pool."""

    async def alive(job_id: str, queue_name: str) -> bool:
        status = await Job(job_id, queue, _queue_name=queue_name).status()
        return status in _LIVE

    return alive


async def recover(
    database: Database,
    *,
    queue: Any,
    queue_of: Callable[[str], str],
    alive: JobAlive,
    redispatch_after: timedelta,
    now: datetime,
) -> int:
    """Dispatch again every orphaned run, and return how many were."""
    redispatched = 0
    targets: list[tuple[Any, Any, Any, str]] = [
        (DeepResearchRun, DeepResearchStatus.RUNNING, DeepResearchStatus.QUEUED, RUN_DEEP_RESEARCH),
        (CouncilSession, CouncilStatus.RUNNING, CouncilStatus.QUEUED, RUN_COUNCIL),
    ]
    for model, running, queued, job in targets:
        cutoff = now - redispatch_after
        queue_name = queue_of(job)
        async with database.session() as session:
            candidates = await session.execute(
                select(model.id, model.dispatches).where(
                    model.status.in_((queued, running)),
                    # No executor holds it, and it has not been created recently.
                    or_(model.lease_expires_at.is_(None), model.lease_expires_at < now),
                    model.created_at < cutoff,
                )
            )
            found = [(row[0], int(row[1])) for row in candidates.all()]

        for run_id, number in found:
            # Asked of the queue outside any lock: a round trip to Redis is not made while a
            # row is held.
            if await alive(runs.job_id(job, run_id, number), queue_name):
                continue
            async with database.session() as session:
                row = await session.get(model, run_id, with_for_update=True)
                if (
                    row is None
                    or row.status not in (queued, running)
                    or runs.lease_is_live(row, now)
                    or row.dispatches != number
                ):
                    continue
                row.dispatches = number + 1
            if await runs.dispatch(queue, queue_of, job, run_id, number + 1):
                redispatched += 1
                logger.warning(
                    "An orphaned agent run was dispatched again",
                    extra={"agent_job": job, "agent_run_id": str(run_id), "dispatch": number + 1},
                )
    return redispatched


async def recover_occurrences(
    database: Database,
    *,
    queue: Any,
    queue_of: Callable[[str], str],
    redispatch_after: timedelta,
    longest_job: timedelta,
    now: datetime,
) -> int:
    """Give every task occurrence whose job is gone a new due row, and return how many were.

    An occurrence is its active task's next one until it is concluded. Its due row is dropped
    only once its job is in the queue, and the job's name stays there until the job ends: with
    neither, nothing will work on it again. A worker may still be on one that began less than
    `longest_job` ago, whose student would be told that it failed and then given its result. The
    rows are read before the queue, or one handed over in between would look lost.
    """
    async with database.session() as session:
        found = await session.execute(
            select(TaskRun.id, ScheduledTask.user_id)
            .join(
                ScheduledTask,
                and_(
                    ScheduledTask.id == TaskRun.task_id,
                    ScheduledTask.next_run_at == TaskRun.scheduled_instant,
                ),
            )
            .where(
                ScheduledTask.status == TaskStatus.ACTIVE,
                ScheduledTask.next_run_at < now - redispatch_after,
                TaskRun.status == TaskRunStatus.RUNNING,
                or_(TaskRun.started_at.is_(None), TaskRun.started_at < now - longest_job),
                ~select(DueWork.id).where(DueWork.id == TaskRun.id).exists(),
            )
        )
        handed_over = found.tuples().all()
    if not handed_over:
        return 0
    job = tasks.RUN_SCHEDULED_TASK
    queued = [name.decode() for name in await queue.zrange(queue_of(job), 0, -1)]
    recovered = 0
    for run_id, owner in handed_over:
        # The dispatcher's name for it (`eulen.scheduler.job_id`), whatever its reference.
        if any(name.startswith(f"{job}:{run_id}:") for name in queued):
            continue
        async with database.session() as session:
            run = await session.get(TaskRun, run_id, with_for_update=True)
            if (
                run is None
                or run.status is not TaskRunStatus.RUNNING
                or await session.get(DueWork, run_id) is not None
            ):
                continue
            await tasks.rearm(session, run, owner=owner, at=now)
        recovered += 1
        logger.warning(
            "A task occurrence whose job was lost was sent back to the dispatcher",
            extra={"task_run_id": str(run_id)},
        )
    return recovered


async def sweep_agent_runs(ctx: dict[str, Any]) -> str:
    """Dispatch the runs nothing is working again, then schedule the next sweep."""
    runtime = ctx[CONTEXT_AGENT]
    assert isinstance(runtime, AgentRuntime)
    now = datetime.now(UTC)
    async with runtime.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_AGENT_RUNS, now + SWEEP_INTERVAL, reference=SWEEP_AGENT_RUNS
        )
    if runtime.queue is None or runtime.queue_of is None:
        logger.warning("No job queue is reachable; orphaned agent runs cannot be dispatched")
        await _deliver_undelivered(runtime)
        return "no_queue"
    redispatch_after = timedelta(seconds=runtime.settings.agent_run_redispatch_seconds)
    count = await recover(
        runtime.database,
        queue=runtime.queue,
        queue_of=runtime.queue_of,
        alive=arq_job_alive(runtime.queue),
        redispatch_after=redispatch_after,
        now=now,
    )
    count += await recover_occurrences(
        runtime.database,
        queue=runtime.queue,
        queue_of=runtime.queue_of,
        redispatch_after=redispatch_after,
        longest_job=admitted_work_ceiling(runtime.settings),
        now=now,
    )
    await _deliver_undelivered(runtime)
    return f"redispatched={count}"


async def _deliver_undelivered(runtime: AgentRuntime) -> None:
    """Deliver the Council answers the previous release completed (`council.deliver_undelivered`)
    — after the runs are recovered and needing no queue, and never able to fail the sweep."""
    try:
        await council.deliver_undelivered(runtime.database, runtime)
    except Exception:
        logger.warning("Undelivered Council answers could not be looked for", exc_info=True)


async def ensure_agent_schedules(database: Database, now: datetime) -> None:
    """Make sure the sweep has a pending row (§24.4), due immediately."""
    await ensure_system_schedule(database, SWEEP_AGENT_RUNS, now)


__all__ = [
    "SWEEP_AGENT_RUNS",
    "SWEEP_INTERVAL",
    "arq_job_alive",
    "ensure_agent_schedules",
    "recover",
    "recover_occurrences",
    "sweep_agent_runs",
]
