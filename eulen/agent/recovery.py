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

**It also delivers a Council answer the previous release completed without delivering**
(`council.deliver_undelivered`; migration 0088 is expand-only), once, under the session's row
lock.

The sweep does not end a run. A run whose hold was closed meanwhile is failed, and one whose
lifetime has run out is failed honestly, by the executor the new job starts (`execute`), which
is the one place that knows how to settle or release it.

**Every job schedules its successor before it does any work** (§24.4): a sweep that fails costs
one skipped run, never the schedule.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from arq.jobs import Job, JobStatus
from sqlalchemy import or_, select

from eulen.agent import council, runs
from eulen.agent.jobs import CONTEXT_AGENT, RUN_COUNCIL, RUN_DEEP_RESEARCH
from eulen.agent.models import CouncilSession, CouncilStatus, DeepResearchRun, DeepResearchStatus
from eulen.agent.runtime import AgentRuntime
from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository, ensure_system_schedule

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
    count = await recover(
        runtime.database,
        queue=runtime.queue,
        queue_of=runtime.queue_of,
        alive=arq_job_alive(runtime.queue),
        redispatch_after=timedelta(seconds=runtime.settings.agent_run_redispatch_seconds),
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
    "sweep_agent_runs",
]
