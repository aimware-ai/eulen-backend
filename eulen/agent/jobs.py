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

import uuid
from typing import Any, Final

from eulen.agent import council, deep_research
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


async def run_deep_research(ctx: dict[str, Any], run_id: str) -> str:
    """Enqueued by `eulen/agent/router.py` after `deep_research.start` reserves
    (§12.2, §12.3)."""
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
        embed=runtime.embed,
    )
    await deep_research.execute(uuid.UUID(run_id), collaborators)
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


__all__ = [
    "CONTEXT_AGENT",
    "RUN_COUNCIL",
    "RUN_DEEP_RESEARCH",
    "run_council",
    "run_deep_research",
]
