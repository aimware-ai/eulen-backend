"""The per-process agentic-capability collaborators, assembled once (§12–§16.5).

Follows `eulen/chat/runtime.py`'s own shape: one dataclass built in the application's
lifespan and read off `app.state`, so a route never rebuilds a database pool, an
inference client or an admission semaphore per request.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from arq import ArqRedis
from fastapi import Request

from config.base import AppSettings
from eulen.accounts.credits import CreditService
from eulen.chat.streaming import (
    GenerationStream,
    NotificationStream,
    StreamHub,
    ThreadActivity,
)
from eulen.data.engine import Database
from eulen.inference.admission import AdmissionController
from eulen.inference.client import InferenceClient
from eulen.inference.runtime import InferenceRuntime
from eulen.inference.structured import StructuredOutput
from eulen.knowledge.external.firecrawl import FirecrawlClient
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.retention.notifications import Notifier

STATE_ATTRIBUTE: Final = "agent"
"""Where the runtime lives on `app.state`."""


@dataclass(frozen=True, slots=True)
class AgentRuntime:
    """Everything Phase 10's routes and jobs need, built once per process."""

    database: Database
    client: InferenceClient
    structured: StructuredOutput
    admission: AdmissionController
    credits: CreditService
    knowledge: KnowledgeRuntime
    firecrawl: FirecrawlClient
    stream: GenerationStream
    """Per-run reattachment, keyed by a Deep Research run's or Council session's own
    id — the same mechanism `eulen/chat/streaming.py::GenerationStream` already gives
    a generation, reused rather than duplicated (§7.5's third justification: "agent
    tasks produce results with no client attached at all")."""

    notifications: NotificationStream
    """§7.5's per-user channel, for a run's own terminal event — a Deep Research run the
    student is watching finishing, say. Distinct from `notifier` below: this puts an event
    on a stream, and that records a durable §17.4 notification."""

    notifier: Notifier
    """§17.4's two-channel deliverer (Phase 12).

    A Council session becoming ready and an agent task producing a result are two of
    §17.4's six categories, so both are **durable rows** rather than stream events that a
    closed laptop deletes — §17.4 requires a student who was offline to see them on
    return."""

    activity: ThreadActivity
    """Each thread's running turn and queue (§7.9) — republished after a departure
    withdraws what the departing participants had waiting, so every watcher sees it go."""

    hub: StreamHub
    """The process's one stream reader (§7.5, §7.9), shared with `chat`: what lets
    `GET /v1/deep-research/{id}/events` and its Council counterpart follow a run's or a
    session's own stream (`stream` above) the moment it is written, rather than leaving the
    progress a run publishes (`research_progress`) on a key nothing reads."""

    settings: AppSettings
    queue: ArqRedis | None = None

    agent_queue_name: str = ""
    """The queue a reserved run or session is dispatched onto, named by the process that built
    this runtime (`queue_for(RUN_DEEP_RESEARCH)`).

    Held here so the recovery sweep (`eulen.agent.recovery`) can re-dispatch a run whose first
    dispatch was lost without importing `eulen.worker`, which imports the recovery job's own
    registry and would be a cycle. Empty where a runtime was built without a queue — a unit
    test — and a sweep that finds no queue reports rather than dispatches."""


def runtime_of(request: Request) -> AgentRuntime:
    """The runtime this application was built with."""
    runtime = getattr(request.app.state, STATE_ATTRIBUTE, None)
    if not isinstance(runtime, AgentRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError(
            "The agent runtime is not registered on this application; "
            "`create_app` builds it in the lifespan."
        )
    return runtime


def build_agent_runtime(
    settings: AppSettings,
    database: Database,
    inference: InferenceRuntime,
    knowledge: KnowledgeRuntime,
    stream: GenerationStream,
    notifications: NotificationStream,
    notifier: Notifier,
    activity: ThreadActivity,
    hub: StreamHub,
    queue: ArqRedis | None,
    agent_queue_name: str = "",
) -> AgentRuntime:
    """Assemble Phase 10's collaborators from the settings surface and the runtimes
    Phases 4/5/7/8 already built — nothing here duplicates a provider client, an
    admission semaphore or a credit engine; every one is the same instance the rest of
    the application uses (§0.3)."""
    return AgentRuntime(
        database=database,
        client=inference.metered.client,
        structured=inference.metered.structured,
        admission=inference.metered.admission,
        credits=inference.metered.credits,
        knowledge=knowledge,
        firecrawl=knowledge.firecrawl,
        stream=stream,
        notifications=notifications,
        notifier=notifier,
        activity=activity,
        hub=hub,
        settings=settings,
        queue=queue,
        agent_queue_name=agent_queue_name,
    )


__all__ = ["STATE_ATTRIBUTE", "AgentRuntime", "build_agent_runtime", "runtime_of"]
