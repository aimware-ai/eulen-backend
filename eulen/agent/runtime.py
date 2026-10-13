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
from eulen.agent.research_tools import EmbedFn
from eulen.chat.streaming import GenerationStream, NotificationStream, ThreadActivity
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

    settings: AppSettings
    queue: ArqRedis | None = None

    embed: EmbedFn | None = None
    """How a Deep Research search query becomes a vector, or `None` where none can (§12.1).

    The same single-string embedder the chat runner holds (§10.5) — a Deep Research search
    embeds its query exactly as an ordinary turn does, so without one its searches fall to
    the lexical arm alone. `None` is the same honest absence the chat runtime documents: a
    deployment with no embedding model still grounds, by keyword and by recency."""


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
    queue: ArqRedis | None,
    embed: EmbedFn | None = None,
) -> AgentRuntime:
    """Assemble Phase 10's collaborators from the settings surface and the runtimes
    Phases 4/5/7/8 already built — nothing here duplicates a provider client, an
    admission semaphore or a credit engine; every one is the same instance the rest of
    the application uses (§0.3).

    `embed` is the chat runner's own single-string embedder, passed in rather than built
    again: a second one would be a second call path to the same provider to answer the same
    question a turn already answers (§0.3, applied to the one thing this package shares with
    `chat`)."""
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
        settings=settings,
        queue=queue,
        embed=embed,
    )


__all__ = ["STATE_ATTRIBUTE", "AgentRuntime", "build_agent_runtime", "runtime_of"]
