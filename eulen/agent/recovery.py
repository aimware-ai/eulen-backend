"""Recovering agent runs a dispatch never delivered, and closing the ones nothing will
(§12.3, §13.2, §24.3, founder 2026-10-13).

**A reserved run is the one kind of work nothing sweeps back into the queue.** An attachment
whose dispatch is lost is retried by upload tooling; a scheduled task has a `due_work` row the
dispatcher re-claims. A Deep Research run or a Council session is dispatched by the request that
opened it — `router._dispatch` after `deep_research.start` / `council.start` — and if that
process dies between the commit and the enqueue, or the broker drops the job, nothing ever hands
the run to a worker. The row sits `queued` holding credits, counted against the student's
concurrent actions, until the hold's lease lapses; then `release_stranded` returns the credits but
the row is still `queued`, still claiming to be a run in progress.

This sweep is that missing step, and it does the two things the durable row needs:

- **Re-dispatch a `queued` run whose hold is still open.** Its first hand-over never arrived.
  The re-dispatch carries the *same* ARQ job id (`jobs.dispatch`), so if the job was never lost
  but merely slow, ARQ drops the duplicate and the run still runs once.
- **Close a run whose hold is gone.** The hold is the run's liveness: `execute` bounds itself by
  `seconds_left`, so a run whose hold is no longer open — released by the stranded sweep after
  its lease, or settled by a delivery that finished without closing the row — has no worker that
  will ever finish it. It is marked terminal so the student's view stops saying "running".

**Idempotent, and safe beside a live worker.** Re-dispatch never runs a run twice (deterministic
job id); closing only touches a run whose hold is already closed, which a live run's never is.
Runs arriving after it are picked up by the next sweep, so a missed run is recovered within
`RECOVER_INTERVAL` rather than never.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select

from eulen.accounts import errors as accounts_errors
from eulen.accounts.ledger import reservation_for
from eulen.agent.jobs import CONTEXT_AGENT, RUN_COUNCIL, RUN_DEEP_RESEARCH, dispatch
from eulen.agent.models import (
    CouncilSession,
    CouncilStatus,
    DeepResearchRun,
    DeepResearchStatus,
    DeepResearchStopReason,
)
from eulen.agent.runtime import AgentRuntime
from eulen.chat.streaming import done, error
from eulen.data.engine import Database
from eulen.data.scheduling import DueWorkRepository

logger = logging.getLogger(__name__)

RECOVER_AGENT_RUNS: Final = "recover_agent_runs"
"""The job's name — the ARQ registry entry, `due_work.kind`, and the recurring row's
`reference`."""

RECOVER_INTERVAL: Final = timedelta(minutes=5)
"""How often the sweep runs.

A lost dispatch is rare and its cost is a hold the student cannot spend, so a few minutes is
plenty: the hold is recovered on the next sweep, and a run that arrived late is not re-dispatched
until it has had time to be picked up.
"""

DISPATCH_GRACE: Final = timedelta(minutes=2)
"""How long a `queued` run is given to be picked up before it is re-dispatched.

Longer than any ordinary worker's poll, so a run nobody has touched is genuinely lost rather than
merely at the back of the queue. Re-dispatching sooner would be harmless — ARQ deduplicates the
job id — but this keeps the sweep from doing work for runs that are simply waiting.
"""

SWEEP_LIMIT: Final = 200
"""The most rows the sweep examines in one pass — a bound, not a target. A backlog is recovered
over successive sweeps rather than in one unbounded query against tables that grow with the
product."""


async def recover_agent_runs(ctx: dict[str, Any]) -> str:
    """Re-dispatch a `queued` run it can, and close a run whose hold is gone (§12.3).

    Schedules its own successor before doing any work (§24.4), so a sweep that exhausts its
    retries costs one skipped pass rather than the schedule.
    """
    runtime = ctx[CONTEXT_AGENT]
    assert isinstance(runtime, AgentRuntime)
    now = datetime.now(UTC)
    async with runtime.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            RECOVER_AGENT_RUNS, now + RECOVER_INTERVAL, reference=RECOVER_AGENT_RUNS
        )
    closed = await _close_orphans(runtime, now)
    redispatched = await _redispatch_stalled(runtime, now)
    if closed or redispatched:
        logger.info(
            "Agent runs recovered",
            extra={"runs_closed": closed, "runs_redispatched": redispatched},
        )
    return f"closed={closed} redispatched={redispatched}"


async def ensure_agent_schedules(database: Database, now: datetime) -> None:
    """Make sure the recovery sweep has a pending row (§24.4).

    Due immediately, so a restart after an incident repairs what the incident left stranded at
    once rather than a poll interval later.
    """
    async with database.session() as session:
        inserted = await DueWorkRepository(session).ensure_scheduled(
            RECOVER_AGENT_RUNS, now, reference=RECOVER_AGENT_RUNS
        )
    if inserted:
        logger.info("System schedule created", extra={"due_work_kind": RECOVER_AGENT_RUNS})


async def _reservation_open(database: Database, reservation_id: uuid.UUID | None) -> bool:
    """Whether a run's hold is still open — the run's own liveness, read from the ledger."""
    if reservation_id is None:
        return False
    async with database.session() as session:
        return await reservation_for(session, reservation_id) is not None


async def _close_orphans(runtime: AgentRuntime, now: datetime) -> int:
    """Mark terminal every in-flight run whose hold is already closed.

    The hold is the run's liveness (`execute` bounds itself by `seconds_left`), so no worker will
    ever finish a run whose hold is gone — it is a row the student's view still reads as running
    for nothing. Marked `failed`, with the checkpoint dropped: there is no work left to resume and
    nothing was delivered, and the credits were returned when the hold was released.
    """
    closed = 0
    async with runtime.database.session() as session:
        research = (
            await session.execute(
                select(DeepResearchRun.id, DeepResearchRun.reservation_id, DeepResearchRun.user_id)
                .where(
                    DeepResearchRun.status.in_(
                        (DeepResearchStatus.QUEUED, DeepResearchStatus.RUNNING)
                    )
                )
                .limit(SWEEP_LIMIT)
            )
        ).all()
    for run_id, reservation_id, user_id in research:
        if await _reservation_open(runtime.database, reservation_id):
            continue
        if await _fail_research(runtime.database, run_id, now):
            await runtime.notifications.publish(str(user_id), done(message_id=str(run_id)))
            closed += 1

    async with runtime.database.session() as session:
        council = (
            await session.execute(
                select(CouncilSession.id, CouncilSession.reservation_id, CouncilSession.user_id)
                .where(CouncilSession.status.in_((CouncilStatus.QUEUED, CouncilStatus.RUNNING)))
                .limit(SWEEP_LIMIT)
            )
        ).all()
    for session_id, reservation_id, _user_id in council:
        if await _reservation_open(runtime.database, reservation_id):
            continue
        if await _fail_council(runtime.database, session_id, now):
            await runtime.stream.publish(
                str(session_id),
                error(accounts_errors.ErrorCode.PROVIDER_UNAVAILABLE.value),
            )
            closed += 1
    return closed


async def _redispatch_stalled(runtime: AgentRuntime, now: datetime) -> int:
    """Re-dispatch a `queued` run whose hold is open and that nobody has picked up.

    Its first dispatch was lost between the commit and the enqueue. The re-dispatch carries the
    same job id as the first (`jobs.dispatch`), so a run merely waiting at the back of the queue
    is not dispatched twice.
    """
    if runtime.queue is None or not runtime.agent_queue_name:
        logger.warning("No agent queue is reachable; queued runs cannot be recovered by this sweep")
        return 0
    cutoff = now - DISPATCH_GRACE
    redispatched = 0
    async with runtime.database.session() as session:
        research = (
            await session.execute(
                select(DeepResearchRun.id, DeepResearchRun.reservation_id)
                .where(
                    DeepResearchRun.status == DeepResearchStatus.QUEUED,
                    DeepResearchRun.created_at <= cutoff,
                )
                .limit(SWEEP_LIMIT)
            )
        ).all()
    for run_id, reservation_id in research:
        if not await _reservation_open(runtime.database, reservation_id):
            continue
        if await dispatch(
            runtime.queue,
            RUN_DEEP_RESEARCH,
            run_id,
            queue_name=runtime.agent_queue_name,
        ):
            redispatched += 1

    async with runtime.database.session() as session:
        council = (
            await session.execute(
                select(CouncilSession.id, CouncilSession.reservation_id)
                .where(
                    CouncilSession.status == CouncilStatus.QUEUED,
                    CouncilSession.created_at <= cutoff,
                )
                .limit(SWEEP_LIMIT)
            )
        ).all()
    for session_id, reservation_id in council:
        if not await _reservation_open(runtime.database, reservation_id):
            continue
        if await dispatch(
            runtime.queue,
            RUN_COUNCIL,
            session_id,
            queue_name=runtime.agent_queue_name,
        ):
            redispatched += 1
    return redispatched


async def _fail_research(database: Database, run_id: uuid.UUID, now: datetime) -> bool:
    """Move one orphaned run to `failed`, if it is still in flight. Returns whether it moved."""
    async with database.session() as session:
        run = await session.get(DeepResearchRun, run_id, with_for_update=True)
        if run is None or run.status not in (
            DeepResearchStatus.QUEUED,
            DeepResearchStatus.RUNNING,
        ):
            return False
        run.status = DeepResearchStatus.FAILED
        run.stop_reason = DeepResearchStopReason.FAILED
        run.finished_at = now
        run.checkpoint = None
        await session.flush()
        return True


async def _fail_council(database: Database, session_id: uuid.UUID, now: datetime) -> bool:
    """Move one orphaned session to `failed`, if it is still in flight. Returns whether it moved."""
    async with database.session() as session:
        found = await session.get(CouncilSession, session_id, with_for_update=True)
        if found is None or found.status not in (CouncilStatus.QUEUED, CouncilStatus.RUNNING):
            return False
        found.status = CouncilStatus.FAILED
        found.finished_at = now
        await session.flush()
        return True


__all__ = [
    "DISPATCH_GRACE",
    "RECOVER_AGENT_RUNS",
    "RECOVER_INTERVAL",
    "ensure_agent_schedules",
    "recover_agent_runs",
]
