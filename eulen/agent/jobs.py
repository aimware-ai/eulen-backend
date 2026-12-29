"""Phase 10's worker jobs: Deep Research, Council, and the scheduled-task dispatch
(§24.1's long-running class, §24.3).

**Deep Research and Council run on the `long_running_agent` pool** (§24.1: "Deep Research,
Council, agent tasks, attachment ingestion, exports, reference-manager import. Minutes."),
beside the `long_running` class that holds ingestion. `run_scheduled_task` runs on the
`scheduled` queue, dispatched by `eulen/scheduler.py`'s generic due-work mechanism rather than
enqueued by application code — see `eulen/agent/tasks.py`'s own docstring for how its id is
recovered.

Every job here is idempotent, as §24.3 requires, and **resumable**: `deep_research.execute` and
`council.execute` take a lease on the run and continue it from its checkpoint, so a redelivered
job is a no-op for a run that is finished, is left to the executor that holds it for one that
is being worked, and continues one an earlier attempt left part-way. The attempt number decides
what a failure means: before the last attempt it hands the run back and the job is retried (and
resumes); on the last it fails the run and releases its action, charging nothing.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from arq.worker import Retry

from eulen.agent import council, deep_research
from eulen.agent.runs import Outcome
from eulen.agent.runtime import AgentRuntime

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


def _final_attempt(ctx: dict[str, Any], runtime: AgentRuntime) -> bool:
    """Whether this is the last attempt the queue will make at the job (`ctx["job_try"]`)."""
    return int(ctx.get("job_try", 1)) >= runtime.max_tries


def _result(outcome: Outcome) -> str:
    """The job's result — or a retry when the run is held by an executor that has not yet let
    go of it: the lease is what stops two workers doing one run, and waiting out its expiry is
    how a crashed executor's run is taken over."""
    if outcome.retry_after is not None:
        raise Retry(defer=outcome.retry_after)
    return outcome.status


async def run_deep_research(ctx: dict[str, Any], run_id: str) -> str:
    """Enqueued by `eulen/agent/router.py` after `deep_research.start` reserves (§12.2,
    §12.3), by a scheduled task that launches a run, and by the recovery sweep for a run
    nothing is working."""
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
        activity=runtime.activity,
        settings=runtime.settings,
        notifier=runtime.notifier,
        embed=runtime.embed,
    )
    outcome = await deep_research.execute(
        uuid.UUID(run_id), collaborators, final_attempt=_final_attempt(ctx, runtime)
    )
    return _result(outcome)


async def run_council(ctx: dict[str, Any], session_id: str) -> str:
    """Enqueued by `eulen/agent/router.py` after `council.start` reserves (§13.2), and by the
    recovery sweep for a session nothing is working."""
    runtime = _runtime(ctx)
    collaborators = council.RunCollaborators(
        database=runtime.database,
        client=runtime.client,
        structured=runtime.structured,
        admission=runtime.admission,
        credit_service=runtime.credits,
        stream=runtime.stream,
        activity=runtime.activity,
        notifier=runtime.notifier,
        settings=runtime.settings,
    )
    outcome = await council.execute(
        uuid.UUID(session_id), collaborators, final_attempt=_final_attempt(ctx, runtime)
    )
    return _result(outcome)


__all__ = [
    "CONTEXT_AGENT",
    "RUN_COUNCIL",
    "RUN_DEEP_RESEARCH",
    "run_council",
    "run_deep_research",
]
