"""Embedding a student's Library material that did not arrive as an upload — a pinned
passage, a reference-manager import — charged to the student who added it (§16.1, §18.9).

**The student's material, so the student's cost.** An embedding is what makes a passage
semantically retrievable, and the student asked for the passage to be in their Library; the
same rule that charges an upload's embeddings charges these (`Action.LIBRARY_INDEXING`).

**Saved first, embedded after.** The caller commits what it writes and then has it embedded, so
no transaction is open while the provider works, and nothing is held or charged for a write that
failed. The hold is the chunks' own token count bounded by `eulen.accounts.pricing.bounds`, and
it is settled only once a vector has been stored: where the provider failed, or everything was
erased meanwhile, it is released in full with what it had cost recorded as Eulen's.

**A window that cannot hold it degrades, never refuses** (§11.6, §32.44). Adding a passage to
the Library costs nothing; only its vector does. A refused hold, a hold nobody could answer, or a
provider that fails leaves the chunks lexically rankable — the same degradation an upload's
embedding has.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

from eulen.accounts.credits import CreditService, Recorded
from eulen.accounts.metering import Action
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.units import charge_credits, hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.knowledge import corpus
from eulen.knowledge.corpus import EmbedManyFn
from eulen.knowledge.models import CorpusChunk

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LibraryIndexer:
    """What a process needs to embed Library material and charge for it, built once."""

    credits: CreditService
    database: Database
    embedding_model: str | None
    embed: EmbedManyFn | None

    async def index(self, subscription: Subscription, chunks: Sequence[CorpusChunk]) -> None:
        """Attach vectors to `chunks`, which the caller has committed, as one charged action."""
        if self.embed is None or self.embedding_model is None or not chunks:
            return
        now = datetime.now(UTC)
        if await self.credits.fuse.closed(self.credits.model_account(self.embedding_model), now):
            # The provider's account is over its daily ceiling (`eulen.accounts.fuse`): the
            # chunks stay lexically rankable, as they do for a window that cannot hold them.
            return
        price = self.credits.meter.model_price(self.embedding_model, now)
        tokens = input_bound(sum(chunk.token_count or 0 for chunk in chunks))
        needed = max(
            Decimal(1), hold_credits(usd_of(charge_credits(price.cost_usd(input_tokens=tokens))))
        )
        try:
            admission = await self.credits.reserve(
                subscription, action=Action.LIBRARY_INDEXING, now=now, hold=needed
            )
        except BROKER_UNAVAILABLE:
            logger.warning("No hold could be taken for Library indexing; indexed lexically only")
            return
        if admission.reservation is None:
            logger.info("The window cannot hold this Library indexing; indexed lexically only")
            return
        calls: tuple[Recorded, ...] = ()
        stored = False
        try:
            embedded = await self.embed(tuple(chunk.text for chunk in chunks))
            calls = tuple(Recorded(call=call) for call in embedded.calls)
            if embedded.vectors is not None:
                stored = await self._store(self.embedding_model, chunks, embedded.vectors)
        finally:
            at = datetime.now(UTC)
            async with self.database.session() as session:
                if stored:
                    await self.credits.settle(
                        session, subscription, reservation=admission.reservation, calls=calls, at=at
                    )
                else:
                    await self.credits.release(
                        session, subscription, reservation=admission.reservation, calls=calls, at=at
                    )

    async def _store(
        self, model: str, chunks: Sequence[CorpusChunk], vectors: Sequence[list[float]]
    ) -> bool:
        """Keep the vectors of the chunks that are still current, and say whether any was.

        One replaced or erased while the provider worked is passed over, and one being erased at
        this moment is not waited for (`knowledge.reembed`)."""
        by_id = {chunk.id: vector for chunk, vector in zip(chunks, vectors, strict=True)}
        async with self.database.session() as session:
            found = await session.scalars(
                select(CorpusChunk)
                .where(CorpusChunk.id.in_(by_id), CorpusChunk.superseded_at.is_(None))
                .with_for_update(read=True, key_share=True, skip_locked=True)
            )
            current = found.all()
            for chunk in current:
                await corpus.add_embedding(session, chunk, model=model, embedding=by_id[chunk.id])
        return bool(current)


__all__ = ["LibraryIndexer"]
