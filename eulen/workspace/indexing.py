"""Embedding a student's Library material that did not arrive as an upload — a pinned
passage, a reference-manager import — charged to the student who added it (§16.1, §18.9).

**The student's material, so the student's cost.** An embedding is what makes a passage
semantically retrievable, and the student asked for the passage to be in their Library; the
same rule that charges an upload's embeddings charges these (`Action.LIBRARY_INDEXING`).

**Held before it is spent, charged exactly after it has landed.** The hold is taken the first
time chunks are embedded, at their own token count bounded by `eulen.accounts.pricing.bounds`, and
topped up by any later batch. The action closes only when the caller's own work has
committed: a pin or an import whose write failed is a failure on Eulen's side, released in
full with what it had cost recorded as Eulen's, never a charge for vectors nobody kept.

**A window that cannot hold it degrades, never refuses** (§11.6, §32.44). Adding a passage to
the Library costs nothing; only its vector does. A refused hold, or a provider that fails,
leaves the chunks lexically rankable — the same degradation an upload's embedding has.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.credits import CreditService, Recorded
from eulen.accounts.ledger import ModelCall, Reservation
from eulen.accounts.metering import Action
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.units import charge_credits, hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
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

    @asynccontextmanager
    async def charging(self, subscription: Subscription) -> AsyncIterator[Indexing]:
        """One charged indexing action, closed when the caller's block is.

        Settled on a clean exit where every batch was embedded; released otherwise — an
        exception inside the block, or a provider that returned no vectors — because either
        is a failure the student did not cause.
        """
        indexing = Indexing(indexer=self, subscription=subscription)
        try:
            yield indexing
        except BaseException:
            await indexing.close(succeeded=False)
            raise
        await indexing.close(succeeded=not indexing.degraded)


@dataclass(slots=True)
class Indexing:
    """One open indexing action: its hold, and every embedding call it has made."""

    indexer: LibraryIndexer
    subscription: Subscription
    reservation: Reservation | None = None
    calls: list[ModelCall] = field(default_factory=list)
    degraded: bool = False
    """Whether a batch was left lexical-only after it had been held for."""

    refused: bool = False
    """Whether the student's window refused the hold; nothing further is embedded."""

    _holds: int = field(default=0, repr=False)
    """How many batches past the first have been held for, and the identity of the next
    batch's top-up (`top:{reservation}:batch:{n}`)."""

    async def embed(self, session: AsyncSession, chunks: Sequence[CorpusChunk]) -> None:
        """Attach vectors to `chunks` in `session`, holding for them first."""
        indexer = self.indexer
        if indexer.embed is None or indexer.embedding_model is None or not chunks or self.refused:
            return
        now = datetime.now(UTC)
        if await indexer.credits.fuse.closed(
            indexer.credits.model_account(indexer.embedding_model), now
        ):
            # The provider's account is over its daily ceiling (`eulen.accounts.fuse`): the
            # chunks stay lexically rankable, as they do for a window that cannot hold them.
            self.refused = True
            return
        price = indexer.credits.meter.model_price(indexer.embedding_model, now)
        tokens = input_bound(sum(chunk.token_count or 0 for chunk in chunks))
        needed = max(
            Decimal(1), hold_credits(usd_of(charge_credits(price.cost_usd(input_tokens=tokens))))
        )
        if not await self._hold(needed, now):
            self.refused = True
            logger.info("The window cannot hold this Library indexing; indexed lexically only")
            return
        embedded = await indexer.embed(tuple(chunk.text for chunk in chunks))
        self.calls.extend(embedded.calls)
        if embedded.vectors is None:
            self.degraded = True
            return
        for chunk, vector in zip(chunks, embedded.vectors, strict=False):
            await corpus.add_embedding(
                session, chunk, model=indexer.embedding_model, embedding=vector
            )

    async def _hold(self, amount: Decimal, now: datetime) -> bool:
        indexer = self.indexer
        if self.reservation is None:
            admission = await indexer.credits.reserve(
                self.subscription,
                action=Action.LIBRARY_INDEXING,
                now=now,
                hold=amount,
            )
            self.reservation = admission.reservation
            return admission.reservation is not None
        extended = await indexer.credits.top_up(
            self.subscription,
            reservation=self.reservation,
            amount=amount,
            # The batch this hold pays for, counted here because nothing about two batches of
            # one indexing differs except their order — and a batch that runs again finds the
            # extension it already took rather than holding for its chunks twice.
            step=f"batch:{self._holds}",
            now=now,
        )
        if extended is None:
            return False
        self.reservation = extended
        self._holds += 1
        return True

    async def close(self, *, succeeded: bool) -> None:
        """Charge what was embedded, or release the hold and record it as Eulen's."""
        if self.reservation is None:
            return
        indexer = self.indexer
        calls = tuple(Recorded(call=call) for call in self.calls)
        now = datetime.now(UTC)
        async with indexer.database.session() as session:
            if succeeded:
                await indexer.credits.settle(
                    session, self.subscription, reservation=self.reservation, calls=calls, at=now
                )
            else:
                await indexer.credits.release(
                    session, self.subscription, reservation=self.reservation, calls=calls, at=now
                )
        self.reservation = None


__all__ = ["Indexing", "LibraryIndexer"]
