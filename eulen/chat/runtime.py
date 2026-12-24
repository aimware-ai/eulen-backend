"""The per-process conversation collaborators, assembled once (§7.5, §8, §11).

Built in the application's lifespan and read off `app.state`, for the same reasons the
accounts and inference runtimes are: the turn runner holds a database and a Redis-backed
stream, and rebuilding either per request would open a connection on the busiest path in
the product.

**Every turn is dispatched through the queue** (§7.9). A turn runs on the interactive
worker, not in the request that asked for it, so a dropped connection or an API deploy no
longer ends an answer mid-sentence and a queued turn can start with nobody connected. A
process with no reachable broker therefore cannot start a turn, and says so as §20.5's
honest `provider_unavailable` before anything is charged. Post-turn work — memory
extraction, titling — still degrades rather than fails: an unreachable broker costs a
thread its name or a fact its extraction, never a student their turn (§11.3).
"""

from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from arq import ArqRedis
from fastapi import Request

from config.base import AppSettings
from eulen.accounts.ledger import ComputePurpose
from eulen.accounts.pricing.bounds import EMBEDDING_SEGMENT_CHARACTERS, EMBEDDING_SEGMENT_TOKENS
from eulen.chat.compaction import SummaryCache
from eulen.chat.streaming import (
    GenerationStream,
    NotificationStream,
    StreamHub,
    ThreadActivity,
)
from eulen.chat.turn import EmbedFn, TurnRunner
from eulen.chat.workspace_reads import WorkspaceReads
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.redis import Cache, RedisConnection
from eulen.inference.client import InferenceError, failed_embedding_calls
from eulen.inference.metered import MeteredInference
from eulen.inference.runtime import InferenceRuntime
from eulen.inference.tokens import count_text
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.ingestion.runtime import IngestionRuntime
from eulen.knowledge.models import EMBEDDING_DIMENSIONS
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.memory.service import Lexing

logger = logging.getLogger(__name__)

STATE_ATTRIBUTE: Final = "chat"
"""Where the runtime lives on `app.state`."""


class IngestionNotBuiltError(RuntimeError):
    """The ingestion layer was asked for in a process that built none (WP-R)."""

    def __init__(self) -> None:
        super().__init__(
            "This process built no ingestion runtime: only the API and a worker serving an "
            "ingestion job build one (eulen/worker.py's on_startup)."
        )


@dataclass(frozen=True, slots=True)
class ChatRuntime:
    """Everything a conversation route needs, built once per process."""

    database: Database
    runner: TurnRunner
    metered: MeteredInference
    """The metered inference path, for the post-turn jobs' auxiliary calls (§18.3)."""

    stream: GenerationStream
    notifications: NotificationStream
    activity: ThreadActivity
    """Each thread's running turn and queue, for every participant watching it (§7.9)."""

    hub: StreamHub
    """The one reader this process follows every stream through (§7.5, §7.9)."""

    redis: RedisConnection
    """For a running turn's Stop flag and heartbeat (§7.9) — small keys with a TTL, not a
    stream, so they are read directly rather than through the hub."""

    settings: AppSettings
    storage: ObjectStorage
    """§4.3's private bucket, for the attachment routes (§7.6, §26.2).

    Held on the conversation runtime because `attachments` is a `chat` table and the presigned
    URL is issued only after this package's ownership check — the storage layer signs whatever
    key it is given and knows nothing about who is asking (§32.21).
    """

    ingestion: IngestionRuntime | None
    """§10.3's ingestion layer, for the accepted-type registry — read through
    `require_ingestion`, never directly.

    Read by `GET /v1/capabilities/attachments` to publish only the types this deployment's
    engines can actually process (§7.6, §32.44) — the same object the worker's ingestion job
    runs the pipeline from, so what is offered and what can be ingested cannot disagree.

    **`None` in a worker that serves no ingestion job** (WP-R, founder 2026-10-30). Building it
    probes the structural parser by importing it, which in a worker image is about eleven
    seconds and 280 MiB of model libraries; only the API and the long-running worker use it,
    and only they build it (`eulen/worker.py`'s `on_startup`).
    """

    knowledge: KnowledgeRuntime
    """§10's retrieval layer, for the routes that need to describe it and for the runner.

    Held here as well as inside `TurnRunner` because the two use it for different things:
    the runner walks the hierarchy, and a route reads the registry to answer what a
    deployment can consult. Sharing one instance is what keeps those two answers the same.
    """

    embed: EmbedFn | None = None
    """How a fact or a query becomes a vector, or `None` where no model is configured.

    `None` is a real state, not a gap: §11.5's ranking keeps its keyword and recency arms
    without it, which is the degradation §11.6 asks for rather than a disabled layer.
    """

    queue: ArqRedis | None = None
    """Where turns and post-turn jobs are dispatched, or `None` where no broker is
    configured — in which case no turn can start (see this module's docstring)."""

    queue_of: Callable[[str], str] | None = None
    """Which queue a job is registered on — `eulen.worker.queue_for`, injected.

    This package's jobs run inside the worker that registers them, so importing the
    registry here would be a cycle. The process that builds this runtime already has it,
    and hands over the resolver itself rather than a copy of any answer, so a dispatch
    from here can never name a queue the registry does not."""

    def require_ingestion(self) -> IngestionRuntime:
        """The ingestion layer, or `IngestionNotBuiltError` where this process built none.

        Loud by design: a route or job reaching it in a role that does not build it is a
        composition defect, and answering it with no accepted types would be a wrong answer
        rather than a degraded one.
        """
        if self.ingestion is None:
            raise IngestionNotBuiltError
        return self.ingestion

    async def dispatch_embedding(self, memory_id: uuid.UUID, *, panel: bool = True) -> None:
        """Queue a fact's embedding: an action of its own for one the student wrote in the panel,
        the turn's for one the memory judge learned (§11.4, §18.9).

        After the fact's write commits, so the job always finds the row. With no broker —
        or no embedding model — the fact simply stays rankable on its other two arms
        (§11.6): a write is never refused over its vector.

        It lives here rather than in `memory` because `embed_memory` is this block's job on
        this block's queue, and a lower layer reaching up for this runtime was the edge
        `EULEN_MODULAR_MONOLITH.md` B7 removes. The panel asks for the dispatch through a
        callable handed to it at startup, and the call arrives here.
        """
        if self.embed is None or self.queue is None or self.queue_of is None:
            return
        try:
            await self.queue.enqueue_job(
                "embed_memory",
                str(memory_id),
                panel=panel,
                _queue_name=self.queue_of("embed_memory"),
            )
        except Exception:
            logger.warning(
                "A fact's embedding could not be enqueued; it ranks without one", exc_info=True
            )


def runtime_of(request: Request) -> ChatRuntime:
    """The runtime this application was built with."""
    runtime = getattr(request.app.state, STATE_ATTRIBUTE, None)
    if not isinstance(runtime, ChatRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError(
            "The chat runtime is not registered on this application; "
            "`create_app` builds it in the lifespan."
        )
    return runtime


def vision_storage(storage: ObjectStorage) -> ObjectStorage | None:
    """Where a turn reads an image attachment's pixels from, or `None` where no bucket is
    configured: an image then reaches the model as its text alone, rather than its turn failing
    on a store that cannot be asked (`ObjectStorageNotConfiguredError`)."""
    return storage if storage.is_configured() else None


def build_chat_runtime(
    settings: AppSettings,
    database: Database,
    redis: RedisConnection,
    inference: InferenceRuntime,
    knowledge: KnowledgeRuntime,
    ingestion: IngestionRuntime | None,
    storage: ObjectStorage,
    queue: ArqRedis | None,
    queue_of: Callable[[str], str] | None,
    *,
    workspace: WorkspaceReads | None = None,
) -> ChatRuntime:
    """Assemble §7's conversation layer, §8's assembler and §11's memory reads.

    **The context budget is the full 256K ceiling** (§8.1). **[DECIDED — founder,
    2026-08-25]** §33.1 item 3 names a lower practical budget as the safe default until the
    load test measures the real operating point, and the decision was to operate at the
    ceiling instead; it is configuration, so the load test can move it without a release.

    **The embedding function is `None` where no model is configured** (§32.44). §11.5's
    ranking keeps its keyword and recency arms without it, and §10.5's retrieval keeps its
    lexical arm — which is §11.6's degradation rather than a disabled layer. A deployment
    with no embedding model still has memory and still has grounding.

    **One `GenerationStream` and one embedder, shared.** Two of each would be two
    connections and two provider calls per turn to answer one question; the runner and the
    routes mirror to the same Redis stream because a client reattaching after a reconnect
    must find the chunks the runner wrote.
    """
    embed = build_embedder(settings, inference)
    stream = GenerationStream(redis)
    # §8.6's summary cache: the runner is what computes and reads a compaction.
    summaries = SummaryCache(Cache(redis))
    return ChatRuntime(
        database=database,
        runner=TurnRunner(
            database=database,
            metered=inference.metered,
            stream=stream,
            knowledge=knowledge,
            context_budget=settings.context_budget_tokens,
            memory_lexing=memory_lexing(settings),
            embed=embed,
            embedding_model=settings.embedding_model if embed is not None else None,
            diagram_max_characters=settings.diagram_max_characters,
            attachment_byte_budget=settings.inference_attachment_byte_budget,
            summaries=summaries,
            storage=vision_storage(storage),
            workspace=workspace,
        ),
        metered=inference.metered,
        stream=stream,
        notifications=NotificationStream(redis),
        activity=ThreadActivity(redis),
        hub=StreamHub(redis),
        redis=redis,
        settings=settings,
        storage=storage,
        ingestion=ingestion,
        knowledge=knowledge,
        embed=embed,
        queue=queue,
        queue_of=queue_of,
    )


def memory_lexing(settings: AppSettings) -> Lexing:
    """The text-search configurations memory's keyword arm lexes with: the corpus's (§10.5)."""
    return Lexing(
        english=settings.retrieval_text_search_config_en,
        arabic=settings.retrieval_text_search_config_ar,
    )


def embedding_segments(text: str) -> tuple[str, ...]:
    """`text`, cut only where it must be so the embedder can read every word of it.

    Halved at a word boundary in the middle of the text, and again if a half is still too long.
    """
    if len(text) <= EMBEDDING_SEGMENT_CHARACTERS and count_text(text) <= EMBEDDING_SEGMENT_TOKENS:
        return (text,)
    middle = len(text) // 2
    boundary = max(text.rfind(" ", middle // 2, middle), text.rfind("\n", middle // 2, middle))
    cut = boundary if boundary > 0 else middle
    return (*embedding_segments(text[:cut]), *embedding_segments(text[cut:]))


def pooled_vector(vectors: Sequence[Sequence[float]], weights: Sequence[int]) -> list[float]:
    """One unit vector standing for several: their mean, each weighted by how much text it read."""
    summed = [
        sum(vector[index] * weight for vector, weight in zip(vectors, weights, strict=True))
        for index in range(len(vectors[0]))
    ]
    length = math.sqrt(sum(value * value for value in summed))
    return [value / length for value in summed] if length > 0 else summed


def build_embedder(settings: AppSettings, inference: InferenceRuntime) -> EmbedFn | None:
    """How a string becomes a vector, or `None` where nothing can make one (§11.2).

    Returns `None` rather than a function that raises, so the absence is a value the
    ranking can branch on instead of an exception every caller has to catch. A provider
    that is configured but unreachable is a different case and lands as no vector per call —
    §11.6 degrades on both.

    **The call it made comes back with the vector**, because the provider billed it and the
    caller knows whose it was: a turn's query, a Deep Research search, a remembered fact
    are each charged to the student action that caused them (§18.9).

    **A text longer than the embedder's context is read whole.** Each piece is embedded on its
    own and the vectors pooled, so a long paste ranks on everything in it rather than on its
    opening or on nothing.
    """
    model = settings.embedding_model
    if model is None or not inference.gateway.is_configured:
        return None

    async def one(segment: str) -> Any:
        return await inference.gateway.embed(
            (segment,), model=model, dimensions=EMBEDDING_DIMENSIONS
        )

    async def embed(text: str) -> Embedded:
        segments = embedding_segments(text)
        started = datetime.now(UTC)
        answers = await asyncio.gather(
            *(one(segment) for segment in segments), return_exceptions=True
        )
        answered = [answer for answer in answers if not isinstance(answer, BaseException)]
        for failure in answers:
            if isinstance(failure, BaseException) and not isinstance(failure, InferenceError):
                raise failure
        # A piece that failed may still have been billed for its input (§32.110), so it is on
        # the record at its upper bound beside every piece that answered.
        calls = tuple(
            call
            for segment, answer in zip(segments, answers, strict=True)
            for call in (
                failed_embedding_calls(
                    answer,
                    model=model,
                    estimated_input_tokens=count_text(segment),
                    purpose=ComputePurpose.EMBEDDING,
                    occurred_at=started,
                )
                if isinstance(answer, BaseException)
                else answer.as_model_calls(ComputePurpose.EMBEDDING, occurred_at=started)
            )
        )
        if len(answered) < len(segments):
            logger.warning("Embedding unavailable; ranking without the vector arm")
            return Embedded(vectors=None, calls=calls)
        if len(segments) == 1:
            return Embedded(vectors=answered[0].vectors or None, calls=calls)
        if not all(answer.vectors for answer in answered):
            return Embedded(vectors=None, calls=calls)
        pooled = pooled_vector(
            [answer.vectors[0] for answer in answered],
            [count_text(segment) for segment in segments],
        )
        return Embedded(vectors=(pooled,), calls=calls)

    return embed
