"""The corpus half of §32.14's re-embedding: give every current chunk the configured model's vector.

**Why this exists.** Two vectors of the same dimension from two models are not
interchangeable, so changing `EMBEDDING_MODEL` leaves every stored vector describing a space the
turn's query no longer lives in. A corpus chunk without the configured model's row ranks on its
lexical arm until it has one (§10.5) — not broken, but worse.

**Run by the command `python -m eulen.memory.reembed`**, which re-embeds both stores — the
student's remembered facts and this corpus — in one pass. The command lives in `memory` because
it reaches both halves, and `memory` sits above `knowledge`: `knowledge` reaching up into
`memory` for the other half was B8 (`EULEN_MODULAR_MONOLITH.md` §4.3).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Final

from sqlalchemy import and_, exists, select

from eulen.accounts.ledger import ModelCall
from eulen.data.engine import Database
from eulen.knowledge import corpus
from eulen.knowledge.corpus import EmbedManyFn
from eulen.knowledge.models import CorpusChunk, CorpusChunkEmbedding

PAGE: Final = 256
"""Rows embedded per request — the bound `knowledge.corpus.EMBEDDING_BATCH` measured."""

RecordFn = Callable[[Sequence[ModelCall]], Awaitable[None]]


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


__all__ = ["PAGE", "RecordFn", "reembed_corpus"]
