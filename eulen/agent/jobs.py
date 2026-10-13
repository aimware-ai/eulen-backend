"""Phase 10's worker jobs: Deep Research, Council, and the scheduled-task dispatch
(§24.1's long-running class, §24.3).

**Deep Research and Council run on the `long_running` queue** (§24.1: "Deep Research,
Council, agent tasks, attachment ingestion, exports, reference-manager import.
Minutes."), alongside attachment ingestion. `run_scheduled_task` runs on the
`scheduled` queue, dispatched by `eulen/scheduler.py`'s generic due-work mechanism
rather than enqueued by application code — see `eulen/agent/tasks.py`'s own docstring
for how its id is recovered.

Every job here is idempotent, as §24.3 requires: `deep_research.execute` and
`council.execute` both check the row's own status before doing anything and return
immediately for one that is not `queued`/`running`, so a redelivered job is a no-op
rather than a second run.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Final

from arq.connections import ArqRedis

from eulen.agent import council, deep_research
from eulen.agent.runtime import AgentRuntime
from eulen.data.redis import BROKER_UNAVAILABLE

logger = logging.getLogger(__name__)

CONTEXT_AGENT: Final = "agent"
"""Key under which the worker parks this package's collaborators, following
`eulen/chat/jobs.py`'s own convention."""

RUN_DEEP_RESEARCH: Final = "run_deep_research"
RUN_COUNCIL: Final = "run_council"


def _runtime(ctx: dict[str, Any]) -> AgentRuntime:
    runtime = ctx[CONTEXT_AGENT]
    if not isinstance(runtime, AgentRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError("The worker context carries no agent runtime.")
    return runtime


async def run_deep_research(ctx: dict[str, Any], run_id: str) -> str:
    """Enqueued by `eulen/agent/router.py` after `deep_research.start` reserves
    (§12.2, §12.3).

    The run is told whether ARQ still has an attempt left, so a mid-run failure with retries
    remaining leaves it resumable from its checkpoint instead of failing it (§12.3, founder
    2026-10-13). A call with no working context — a test driving the coroutine directly — has
    no `job_try`, and is treated as the last attempt, which is what a single call is.
    """
    from eulen.worker import MAX_TRIES  # local: `eulen.worker` imports this module

    attempt = int(ctx.get("job_try", MAX_TRIES))
    runtime = _runtime(ctx)
    collaborators = deep_research.RunCollaborators(
        database=runtime.database,
        client=runtime.client,
        structured=runtime.structured,
        admission=runtime.admission,
        credit_service=runtime.credits,
        knowledge=runtime.knowledge,
        stream=runtime.stream,
        notifications=runtime.notifications,
        settings=runtime.settings,
    )
    await deep_research.execute(uuid.UUID(run_id), collaborators, resumable=attempt < MAX_TRIES)
    return "done"


async def run_council(ctx: dict[str, Any], session_id: str) -> str:
    """Enqueued by `eulen/agent/router.py` after `council.start` reserves (§13.2)."""
    runtime = _runtime(ctx)
    collaborators = council.RunCollaborators(
        database=runtime.database,
        client=runtime.client,
        structured=runtime.structured,
        admission=runtime.admission,
        credit_service=runtime.credits,
        stream=runtime.stream,
        notifications=runtime.notifications,
        notifier=runtime.notifier,
        settings=runtime.settings,
    )
    await council.execute(uuid.UUID(session_id), collaborators)
    return "done"


async def dispatch(
    queue: ArqRedis | None, job: str, target_id: uuid.UUID, *, queue_name: str
) -> bool:
    """Hand one reserved run to the long-running agent queue, and say whether it arrived.

    **A queued run is holding a reservation, and nothing sweeps a queued row back into the
    queue.** A run no worker will ever pick up is therefore a student charged for work that
    never happens, so a failed dispatch closes the run and releases the reservation rather
    than being logged and left pending — which is the caller's decision, informed by this
    return value.

    Shared by the API route (§12.2, §13.2) and the scheduled-task job a parallel-research
    occurrence runs (§14.1 item 3), so the two dispatch a run the same way and a change to
    how a reserved run is handed over is one change. The queue name is passed in rather than
    derived here: `eulen.worker` imports this module, so naming the queue from the worker's
    own registry would be a cycle, and the caller already knows which queue its run belongs
    on.
    """
    if queue is None:
        logger.warning("No job queue is reachable; the run cannot be dispatched")
        return False
    try:
        # **A deterministic job id, so a re-dispatch never runs a run twice.** ARQ deduplicates
        # by it, so the recovery sweep re-dispatching a `queued` run whose first hand-over may or
        # may not have arrived produces one job, not two — the id is the same either way, and a
        # second enqueue while the first is still queued or running is dropped. Derived from the
        # run's own id, which is what makes "the same run" the same id across processes.
        await queue.enqueue_job(
            job, str(target_id), _queue_name=queue_name, _job_id=f"{job}:{target_id}"
        )
    except BROKER_UNAVAILABLE:
        logger.warning(
            "A reserved run could not be enqueued",
            exc_info=True,
            extra={"agent_job": job, "agent_run_id": str(target_id)},
        )
        return False
    return True


__all__ = [
    "CONTEXT_AGENT",
    "RUN_COUNCIL",
    "RUN_DEEP_RESEARCH",
    "dispatch",
    "run_council",
    "run_deep_research",
]
