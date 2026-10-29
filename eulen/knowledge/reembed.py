"""`python -m eulen.knowledge.reembed` — give every stored vector the configured model's (§32.14).

**Why this exists.** Two vectors of the same dimension from two models are not
interchangeable, so changing `EMBEDDING_MODEL` (B6 changed it, founder decision D1) leaves
every stored vector describing a space the turn's query no longer lives in. Neither store
breaks while that is true — a corpus chunk without the configured model's row ranks on its
lexical arm (§10.5), and a remembered fact whose `embedding_model` differs ranks on its keyword
and recency arms (§11.5, §11.6) — but both rank worse until this has run. It finds what lacks a
vector from the configured model and embeds it, in batches, and exits.

**Run and release, from the `ingest` image**, for the reason `knowledge.ingest` gives: it is
bursty, it has no latency requirement, and it runs once per model change rather than always.
Run it after a deploy that changes `EMBEDDING_MODEL`; running it again is harmless, because it
only touches what still lacks the configured model's vector.

**Eulen's cost, filed as such** (§18.9 Group C, §25.2). A model change is Eulen's decision, so
no student is charged for the re-embedding of their facts or their uploads; every call is
recorded through `CreditService.record_platform_call`, exactly as the book library's embedding
is.

**Three exit codes**, as `knowledge.ingest` has: zero is a completed run (including one with
nothing to do or no embedding model configured), one is a run in which the provider failed a
batch, two is a run that could not start.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Final

import httpx2
from sqlalchemy import and_, exists, or_, select

from config import get_settings
from config.base import AppSettings, ServiceRole
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import build_cost_ledger_stream
from eulen.accounts.ledger import ComputePurpose, ModelCall
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.inference.runtime import build_inference_client
from eulen.knowledge import corpus
from eulen.knowledge.corpus import EmbedManyFn
from eulen.knowledge.ingest import build_embedder
from eulen.knowledge.models import CorpusChunk, CorpusChunkEmbedding
from eulen.memory import service as memory_service
from eulen.memory.models import MemoryStatus, UserMemory
from eulen.observability import configure_observability

logger = logging.getLogger(__name__)

EXIT_OK: Final = 0
EXIT_PARTIAL: Final = 1
EXIT_UNRUNNABLE: Final = 2

PAGE: Final = 256
"""Rows embedded per request — the bound `knowledge.ingest.EMBEDDING_BATCH` measured."""

RecordFn = Callable[[Sequence[ModelCall]], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ReembedReport:
    """What one run embedded, and whether the provider failed it partway."""

    memories: int = 0
    chunks: int = 0
    failed: bool = False


async def reembed_memories(
    database: Database, embed: EmbedManyFn, model: str, record: RecordFn
) -> tuple[int, bool]:
    """Embed every active fact whose vector is not the configured model's. `(count, failed)`.

    A fact whose text changed while its batch was being embedded is left alone: the edit
    cleared its vector and queued its own embedding (§11.4), and this batch's vector describes
    words the fact no longer has.
    """
    done = 0
    while True:
        async with database.session() as session:
            found = await session.execute(
                select(UserMemory.id, UserMemory.user_id, UserMemory.content)
                .where(
                    UserMemory.status == MemoryStatus.ACTIVE,
                    or_(UserMemory.embedding_model.is_(None), UserMemory.embedding_model != model),
                )
                .order_by(UserMemory.id)
                .limit(PAGE)
            )
            batch = list(found.all())
        if not batch:
            return done, False
        embedded = await embed(tuple(content for _, _, content in batch))
        await record(embedded.calls)
        if embedded.vectors is None:
            return done, True
        async with database.session() as session:
            for (memory_id, user_id, content), vector in zip(batch, embedded.vectors, strict=True):
                # Locked before the words are compared, so an edit cannot commit between the
                # comparison and the write and be given the old words' vector — nor a fact
                # superseded meanwhile one nothing will ever rank.
                stored = await memory_service.locked(session, user_id, memory_id)
                if (
                    stored is not None
                    and stored.status is MemoryStatus.ACTIVE
                    and stored.content == content
                ):
                    await memory_service.apply_embedding(session, stored, vector, model=model)
                    done += 1
        if len(batch) < PAGE:
            return done, False


async def reembed_corpus(
    database: Database, embed: EmbedManyFn, model: str, record: RecordFn
) -> tuple[int, bool]:
    """Embed every current chunk that has no row for the configured model. `(count, failed)`.

    The old model's rows stay where they are, keyed beside the new ones (§32.14): retrieval
    reads only the configured model's, so they are inert, and they are what makes switching back
    free rather than another run.
    """
    done = 0
    while True:
        async with database.session() as session:
            found = await session.execute(
                select(CorpusChunk)
                .where(
                    CorpusChunk.superseded_at.is_(None),
                    ~exists().where(
                        and_(
                            CorpusChunkEmbedding.chunk_id == CorpusChunk.id,
                            CorpusChunkEmbedding.model == model,
                        )
                    ),
                )
                .order_by(CorpusChunk.id)
                .limit(PAGE)
            )
            batch = list(found.scalars().all())
            if not batch:
                return done, False
            embedded = await embed(tuple(chunk.text for chunk in batch))
            await record(embedded.calls)
            if embedded.vectors is None:
                return done, True
            for chunk, vector in zip(batch, embedded.vectors, strict=True):
                await corpus.add_embedding(session, chunk, model=model, embedding=vector)
                done += 1
        if len(batch) < PAGE:
            return done, False


async def run(settings: AppSettings) -> ReembedReport:
    """One pass over both stores, under the configured embedding model."""
    model = settings.embedding_model
    if model is None:
        logger.info("No embedding model is configured; there is nothing to re-embed")
        return ReembedReport()
    database = Database(settings)
    client = httpx2.AsyncClient()
    inference = build_inference_client(settings)
    try:
        embed = build_embedder(inference, model)
        if embed is None:
            logger.info("The inference provider is not configured; nothing was re-embedded")
            return ReembedReport()
        metering = CreditService(
            settings,
            BucketEngine(RedisConnection(settings)),
            build_cost_ledger_stream(settings, client),
            database=database,
            overage_purchasable=False,
        )

        async def record(calls: Sequence[ModelCall]) -> None:
            for call in calls:
                try:
                    await metering.record_platform_call(
                        purpose=ComputePurpose.EMBEDDING, call=call, at=call.occurred_at
                    )
                except Exception:
                    logger.warning("Re-embedding spend could not be recorded", exc_info=True)

        memories, memories_failed = await reembed_memories(database, embed, model, record)
        chunks, chunks_failed = await reembed_corpus(database, embed, model, record)
    finally:
        await inference.aclose()
        await client.aclose()
        await database.dispose()
    logger.info(
        "Re-embedding finished",
        extra={"reembedded_memories": memories, "reembedded_chunks": chunks},
    )
    return ReembedReport(memories=memories, chunks=chunks, failed=memories_failed or chunks_failed)


def main() -> int:
    """`python -m eulen.knowledge.reembed` (§30.1)."""
    settings = get_settings().model_copy(update={"service_role": ServiceRole.INGEST})
    configure_observability(settings)
    logger.info("Re-embedding starting")
    try:
        report = asyncio.run(run(settings))
    except Exception:
        logger.exception("Re-embedding could not run")
        return EXIT_UNRUNNABLE
    return EXIT_PARTIAL if report.failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
