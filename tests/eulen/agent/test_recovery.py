"""The agent-run recovery sweep (§12.3, §13.2, founder 2026-10-13).

A reserved run is dispatched by the request that opened it, and nothing sweeps a `queued` row
back into the queue the way an attachment or a scheduled task is swept. So a dispatch lost
between the commit and the enqueue — or a job the broker dropped — leaves a run holding credits
that no worker will ever pick up. The sweep at `eulen/agent/recovery.py` is the missing step:
it re-dispatches a `queued` run whose hold is still open, and closes one whose hold is gone.

These drive it with the exact `ctx` shape `eulen/worker.py` populates, over runs started through
their routes, so the row, the reservation and the queue are the ones a student's request leaves.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
from sqlalchemy import select

from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.accounts.subscriptions import Tier
from eulen.agent import jobs, recovery
from eulen.agent.models import (
    CouncilSession,
    CouncilStatus,
    DeepResearchRun,
    DeepResearchStatus,
    DeepResearchStopReason,
)
from eulen.agent.runtime import AgentRuntime
from eulen.data.scheduling import DueWork
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import (
    Provider,
    RecordingQueue,
    open_thread,
    signed_in,
)

TOKEN = "recovered"


async def _student(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Any
) -> uuid.UUID:
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.ESCAPE)
    return user_id


async def _started(api: httpx2.AsyncClient) -> uuid.UUID:
    thread_id = await open_thread(api, TOKEN)
    response = await api.post(
        f"/v1/threads/{thread_id}/deep-research",
        json={"query": "How does mitosis separate chromosomes?", "confirmed": True},
        headers=bearer(TOKEN),
    )
    assert response.status_code == 200, response.text
    return uuid.UUID(response.json()["id"])


async def _run(runtime: AgentRuntime, run_id: uuid.UUID) -> DeepResearchRun:
    async with runtime.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        session.expunge(run)
        return run


async def _release(runtime: AgentRuntime, reservation_id: uuid.UUID | None) -> None:
    """Close a run's hold the way `release_stranded` does, without touching the run row."""
    assert reservation_id is not None
    async with runtime.database.session() as session:
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == reservation_id)
            )
        ).scalar_one()
        entry.status = LedgerStatus.RELEASED


def _ctx(runtime: AgentRuntime) -> dict[str, Any]:
    return {jobs.CONTEXT_AGENT: runtime}


async def test_a_queued_run_nobody_picked_up_is_redispatched(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Any,
    agent: AgentRuntime,
    provider: Provider,
    queue: RecordingQueue,
) -> None:
    """A run whose first hand-over was lost is handed over again — with the same job id, so a run
    merely waiting at the back of the queue is not dispatched twice."""
    await _student(api, identity, subscribe)
    run_id = await _started(api)
    assert queue.jobs == [(jobs.RUN_DEEP_RESEARCH, (str(run_id),))]
    queue.jobs.clear()
    queue.queues.clear()
    queue.job_ids.clear()

    # Time passes and no worker touches it: the run is still `queued`, its hold still open.
    async with agent.database.session() as session:
        run = await session.get(DeepResearchRun, run_id)
        assert run is not None
        run.created_at = datetime.now(UTC) - timedelta(minutes=10)

    await recovery.recover_agent_runs(_ctx(agent))

    assert queue.jobs == [(jobs.RUN_DEEP_RESEARCH, (str(run_id),))]
    assert queue.job_ids == [f"{jobs.RUN_DEEP_RESEARCH}:{run_id}"]
    assert (await _run(agent, run_id)).status is DeepResearchStatus.QUEUED


async def test_a_live_run_is_left_alone(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Any,
    agent: AgentRuntime,
    provider: Provider,
    queue: RecordingQueue,
) -> None:
    """A run still inside the dispatch grace is not re-dispatched, and one whose hold is open is
    never closed — the sweep does not fight a run that is simply waiting."""
    await _student(api, identity, subscribe)
    run_id = await _started(api)
    queue.jobs.clear()
    queue.queues.clear()
    queue.job_ids.clear()

    await recovery.recover_agent_runs(_ctx(agent))

    assert queue.jobs == []
    assert (await _run(agent, run_id)).status is DeepResearchStatus.QUEUED


async def test_a_run_whose_hold_is_gone_is_closed(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Any,
    agent: AgentRuntime,
    provider: Provider,
) -> None:
    """A run whose hold the stranded sweep released has no worker that will ever finish it: it is
    marked `failed` so the student's view stops saying "running", and its checkpoint is dropped —
    there is nothing left to resume."""
    await _student(api, identity, subscribe)
    run_id = await _started(api)
    run = await _run(agent, run_id)
    await _release(agent, run.reservation_id)

    await recovery.recover_agent_runs(_ctx(agent))

    closed = await _run(agent, run_id)
    assert closed.status is DeepResearchStatus.FAILED
    assert closed.stop_reason is DeepResearchStopReason.FAILED
    assert closed.finished_at is not None
    assert closed.checkpoint is None


async def test_a_council_session_whose_hold_is_gone_is_closed(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Any,
    agent: AgentRuntime,
    provider: Provider,
) -> None:
    """The sweep's Council half, for the same reason: a session is dispatched by its route too."""
    await _student(api, identity, subscribe)
    response = await api.post(
        "/v1/council/sessions",
        json={"question": "Is dark matter a particle?"},
        headers=bearer(TOKEN),
    )
    assert response.status_code == 200, response.text
    session_id = uuid.UUID(response.json()["id"])
    async with agent.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        reservation_id = row.reservation_id
    await _release(agent, reservation_id)

    await recovery.recover_agent_runs(_ctx(agent))

    async with agent.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        assert row.status is CouncilStatus.FAILED
        assert row.finished_at is not None


async def test_the_sweep_schedules_its_own_successor(
    agent: AgentRuntime,
) -> None:
    """§24.4: a sweep that exhausts its retries must cost one skipped run, never the schedule.

    The dispatcher deletes a due row the instant it hands the job over, so by the time the job
    runs there is none — and the job writes the next one before doing any work."""
    await recovery.recover_agent_runs(_ctx(agent))

    async with agent.database.session() as session:
        pending = (
            (
                await session.execute(
                    select(DueWork).where(DueWork.kind == recovery.RECOVER_AGENT_RUNS)
                )
            )
            .scalars()
            .all()
        )
    assert len(pending) == 1
    assert pending[0].next_run_at > datetime.now(UTC)
