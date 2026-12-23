"""The per-process agentic-capability collaborators, assembled once (§12–§16.5).

Follows `eulen/chat/runtime.py`'s own shape: one dataclass built in the application's
lifespan and read off `app.state`, so a route never rebuilds a database pool, an
inference client or an admission semaphore per request.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from arq import ArqRedis
from fastapi import Request

from config.base import AppSettings
from eulen.accounts.credits import CreditService
from eulen.agent.presence import PresenceService
from eulen.agent.research_tools import EmbedFn
from eulen.agent.study_groups import GroupCardSets
from eulen.chat.streaming import (
    GenerationStream,
    NotificationStream,
    StreamHub,
    ThreadActivity,
)
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.inference.admission import AdmissionController
from eulen.inference.client import InferenceClient
from eulen.inference.runtime import InferenceRuntime
from eulen.inference.structured import StructuredOutput
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.services.notifications import Notifier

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
    §17.4's categories, so both are **durable rows** rather than stream events that a
    closed laptop deletes — §17.4 requires a student who was offline to see them on
    return."""

    activity: ThreadActivity
    """Each thread's running turn and queue (§7.9) — republished after a departure
    withdraws what the departing participants had waiting, so every watcher sees it go."""

    settings: AppSettings
    queue: ArqRedis | None = None
    queue_of: Callable[[str], str] | None = None
    """Which queue a job is dispatched onto (`eulen.worker.queue_of`), injected rather than
    imported because the worker imports this package."""

    hub: StreamHub | None = None
    """What a route follows a run's stream through (`GET /v1/deep-research/{id}/stream`).
    Absent in a worker, which publishes to streams and never follows one."""

    max_tries: int = 5
    """How many attempts a job gets before it is abandoned (`eulen.worker.MAX_TRIES`): what a
    run's executor needs to know to recognise its last attempt, on which a failure ends the
    run instead of being retried."""

    embed: EmbedFn | None = None
    """How a Deep Research search query becomes a vector (`chat.runtime.build_embedder`) -- the
    same capability a chat turn's retrieval ranks with, so a run's searches have the vector arm
    a turn's do (§10.5). Absent where no embedding model is configured, and then a search ranks
    lexically, as a turn does (§11.6). Held by the worker, which executes runs; the API process
    only reserves and dispatches them."""

    presence: PresenceService | None = None
    """§16.6's presence: who is online, away, busy or offline, and the streams that tell the people
    who may see it. Absent in a worker, which neither holds a session nor follows a stream."""

    storage: ObjectStorage | None = None
    """Object storage, for serving profile pictures to the people who may see them (§16.6). Absent
    where the application was assembled without it, and the picture route then says so."""

    card_sets: GroupCardSets | None = None
    """How a study group reaches the card sets shared with it (§16.5.2): `workspace`'s, handed over
    by the composition root. Absent in a worker, which serves no group."""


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
    *,
    queue_of: Callable[[str], str] | None = None,
    hub: StreamHub | None = None,
    max_tries: int = 5,
    embed: EmbedFn | None = None,
    presence: PresenceService | None = None,
    storage: ObjectStorage | None = None,
    card_sets: GroupCardSets | None = None,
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
        stream=stream,
        notifications=notifications,
        notifier=notifier,
        activity=activity,
        settings=settings,
        queue=queue,
        queue_of=queue_of,
        hub=hub,
        max_tries=max_tries,
        embed=embed,
        presence=presence,
        storage=storage,
        card_sets=card_sets,
    )


__all__ = ["STATE_ATTRIBUTE", "AgentRuntime", "build_agent_runtime", "runtime_of"]
