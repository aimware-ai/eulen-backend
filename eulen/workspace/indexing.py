"""Embedding a student's Library material that did not arrive as an upload — a pinned
passage, a reference-manager import — charged to the student who added it (§16.1, §18.9).

**The student's material, so the student's cost.** An embedding is what makes a passage
semantically retrievable, and the student asked for the passage to be in their Library; the
same rule that charges an upload's embeddings charges these (`Action.LIBRARY_INDEXING`).

**Saved first, embedded after.** The caller commits what it writes and then has it embedded, so
no transaction is open while the provider works, and nothing is charged for a write that
failed. What lacks a vector is read from the database, not handed over: a run stopped before it
stored any leaves them to the next that meets the same items. The action is admitted with room
under the cost ceiling for the chunks' own token count bounded by `eulen.accounts.pricing.bounds`,
and it is settled only once a vector has been stored: where the provider failed, or everything
was erased meanwhile, it is released, with what it had cost recorded as Eulen's.

**A spent window degrades, never refuses** (§11.6, §32.44). Adding a passage to the Library
costs nothing; only its vector does. A refused admission, one nobody could answer, or a
provider that fails leaves the chunks lexically rankable — the same degradation an upload's
embedding has.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select

from eulen.accounts.credits import CreditService, Recorded
from eulen.accounts.metering import Action
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.units import charge_credits
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.inference.runtime import embedding_attempts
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

    async def index(self, subscription: Subscription, items: Sequence[uuid.UUID]) -> None:
        """Attach vectors to the passages of `items` that have none, as one charged action."""
        if self.embed is None or self.embedding_model is None:
            return
        async with self.database.session() as session:
            found = await session.scalars(
                select(CorpusChunk)
                .where(CorpusChunk.document_id.in_(items), corpus.unembedded(self.embedding_model))
                .order_by(CorpusChunk.document_id, CorpusChunk.order_index)
            )
            chunks = found.all()
        if not chunks:
            return
        now = datetime.now(UTC)
        if await self.credits.fuse.closed(self.credits.model_account(self.embedding_model), now):
            # The provider's account is over its daily ceiling (`eulen.accounts.fuse`): the
            # chunks stay lexically rankable, as they do for a window with nothing left.
            return
        price = self.credits.meter.model_price(self.embedding_model, now)
        # Every attempt may be recorded (§32.110), so every attempt is counted.
        tokens = sum(chunk.token_count or 0 for chunk in chunks) * embedding_attempts(
            self.credits.settings
        )
        needed = charge_credits(price.cost_usd(input_tokens=input_bound(tokens)))
        try:
            admission = await self.credits.reserve(
                subscription, action=Action.LIBRARY_INDEXING, now=now, room=needed
            )
        except BROKER_UNAVAILABLE:
            logger.warning("Library indexing could not be admitted; indexed lexically only")
            return
        if admission.reservation is None:
            logger.info("Library indexing was not admitted; indexed lexically only")
            return
        calls: tuple[Recorded, ...] = ()
        cleared: tuple[uuid.UUID, ...] = ()
        stored = False
        try:
            # Cleared against the cost ceiling as every embedding is (§32.108): written as work
            # in flight, so whatever asks next sees it.
            clearance = await self.credits.open_compute_call(
                user_id=subscription.user_id,
                reservation_id=admission.reservation.id,
                model=self.embedding_model,
                estimated_input_tokens=tokens,
                now=now,
            )
            if clearance.allowed:
                cleared = () if clearance.exposure is None else (clearance.exposure,)
                embedded = await self.embed(tuple(chunk.text for chunk in chunks))
                calls = tuple(Recorded(call=call) for call in embedded.calls)
                if embedded.vectors is not None:
                    stored = await self._store(self.embedding_model, chunks, embedded.vectors)
            else:
                logger.info("No clearance for Library indexing; indexed lexically only")
        finally:
            # A call that was cleared and reported nothing may have been billed all the same:
            # its bound stays on the action's record.
            close = self.credits.settle if stored else self.credits.release
            async with self.database.session() as session:
                await close(
                    session,
                    subscription,
                    reservation=admission.reservation,
                    calls=calls,
                    at=datetime.now(UTC),
                    resolved=cleared if calls else (),
                    unresolved=() if calls else cleared,
                )

    async def _store(
        self, model: str, chunks: Sequence[CorpusChunk], vectors: Sequence[list[float]]
    ) -> bool:
        """Keep the vectors of the chunks that still lack one, and say whether any did.

        One replaced, erased or embedded while the provider worked is passed over, and one at which
        that is happening at this moment is not waited for (`knowledge.reembed`)."""
        by_id = {chunk.id: vector for chunk, vector in zip(chunks, vectors, strict=True)}
        async with self.database.session() as session:
            found = await session.scalars(
                select(CorpusChunk)
                .where(CorpusChunk.id.in_(by_id), corpus.unembedded(model))
                .with_for_update(key_share=True, skip_locked=True)
            )
            lacking = found.all()
            for chunk in lacking:
                await corpus.add_embedding(session, chunk, model=model, embedding=by_id[chunk.id])
        return bool(lacking)


__all__ = ["LibraryIndexer"]
