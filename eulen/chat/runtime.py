"""The per-process conversation collaborators, assembled once (§7.5, §8, §11).

Built in the application's lifespan and read off `app.state`, for the same reasons the
accounts and inference runtimes are: the turn runner holds a database and a Redis-backed
stream, and rebuilding either per request would open a connection on the busiest path in
the product.

**The queue is optional and its absence degrades rather than fails** (§24.2, §11.3).
Post-turn work — memory extraction, titling — is enqueued after the answer has streamed,
so an unreachable broker costs a thread its name or a fact its extraction, never a student
their turn. That is §11.3's "never blocking the response" taken at its word: if the
response cannot be blocked by this work, it cannot be failed by it either.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Final

from arq import ArqRedis
from fastapi import Request

from config.base import AppSettings
from eulen.chat.compaction import SummaryCache
from eulen.chat.streaming import GenerationStream, NotificationStream
from eulen.chat.turn import EmbedFn, TurnRunner
from eulen.data.engine import Database
from eulen.data.redis import Cache, RedisConnection
from eulen.inference.client import InferenceError
from eulen.inference.metered import MeteredInference
from eulen.inference.runtime import InferenceRuntime

logger = logging.getLogger(__name__)

STATE_ATTRIBUTE: Final = "chat"
"""Where the runtime lives on `app.state`."""


@dataclass(frozen=True, slots=True)
class ChatRuntime:
    """Everything a conversation route needs, built once per process."""

    database: Database
    runner: TurnRunner
    metered: MeteredInference
    """The metered inference path, for the post-turn jobs' auxiliary calls (§18.3)."""

    stream: GenerationStream
    notifications: NotificationStream
    summaries: SummaryCache
    embed: EmbedFn | None = None
    """How a fact or a query becomes a vector, or `None` where no model is configured.

    `None` is a real state, not a gap: §11.5's ranking keeps its keyword and recency arms
    without it, which is the degradation §11.6 asks for rather than a disabled layer.
    """

    queue: ArqRedis | None = None
    """Where post-turn jobs are dispatched, or `None` where no broker is reachable."""


def runtime_of(request: Request) -> ChatRuntime:
    """The runtime this application was built with."""
    runtime = getattr(request.app.state, STATE_ATTRIBUTE, None)
    if not isinstance(runtime, ChatRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError(
            "The chat runtime is not registered on this application; "
            "`create_app` builds it in the lifespan."
        )
    return runtime


def build_chat_runtime(
    settings: AppSettings,
    database: Database,
    redis: RedisConnection,
    inference: InferenceRuntime,
    queue: ArqRedis | None,
) -> ChatRuntime:
    """Assemble §7's conversation layer, §8's assembler and §11's memory reads.

    **The context budget is the full 256K ceiling** (§8.1). **[DECIDED — founder,
    2026-08-25]** §33.1 item 3 names a lower practical budget as the safe default until the
    load test measures the real operating point, and the decision was to operate at the
    ceiling instead; it is configuration, so the load test can move it without a release.

    **The embedding function is `None` where no model is configured** (§32.44). §11.5's
    ranking keeps its keyword and recency arms without it, which is §11.6's degradation
    rather than a disabled layer — a deployment with no embedding model still has memory.
    """
    return ChatRuntime(
        database=database,
        runner=TurnRunner(
            database=database,
            metered=inference.metered,
            stream=GenerationStream(redis),
            context_budget=settings.context_budget_tokens,
            attachment_byte_budget=settings.inference_attachment_byte_budget,
            embed=build_embedder(settings, inference),
        ),
        metered=inference.metered,
        stream=GenerationStream(redis),
        notifications=NotificationStream(redis),
        summaries=SummaryCache(Cache(redis)),
        embed=build_embedder(settings, inference),
        queue=queue,
    )


def build_embedder(settings: AppSettings, inference: InferenceRuntime) -> EmbedFn | None:
    """How a string becomes a vector, or `None` where nothing can make one (§11.2).

    Returns `None` rather than a function that raises, so the absence is a value the
    ranking can branch on instead of an exception every caller has to catch. A provider
    that is configured but unreachable is a different case and lands as `None` per call —
    §11.6 degrades on both.
    """
    model = settings.embedding_model
    if model is None or not inference.metered.client.is_configured:
        return None

    async def embed(text: str) -> list[float] | None:
        try:
            vectors = await inference.metered.client.embed((text,), model=model)
        except InferenceError:
            logger.warning("Embedding unavailable; ranking without the vector arm")
            return None
        return list(vectors[0]) if vectors else None

    return embed
