"""Embedding Library material that did not arrive as an upload, charged to its student
(§16.1, §18.9, `eulen.workspace.indexing`).

A pinned passage and a reference import are the student's material, so their vectors are the
student's cost: admitted before they are made, charged exactly once they are stored, and
released — Eulen's — when the provider failed or nothing was left to store them on. A spent
window, or a cost ceiling with no room for the chunks' own token bound, leaves the chunks
lexically rankable.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select
from sqlalchemy.pool import QueuePool

from eulen.accounts import ledger
from eulen.accounts.credits import Admission, CreditService
from eulen.accounts.ledger import ComputePurpose, ModelCall
from eulen.accounts.metering import (
    Action,
    Attribution,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
)
from eulen.accounts.pricing.units import charge_credits
from eulen.accounts.subscriptions import Tier
from eulen.data.engine import Database
from eulen.knowledge import corpus
from eulen.knowledge.corpus import Embedded, EmbedManyFn
from eulen.knowledge.models import CorpusChunk, CorpusChunkEmbedding, DocumentKind
from eulen.workspace.indexing import LibraryIndexer
from tests.eulen.accounts.test_credits import metering, metering_settings, plan, student
from tests.eulen.chat import windows

__all__ = ["metering", "metering_settings", "student"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("database", "redis")

EMBEDDING_MODEL = "qwen/qwen3-embedding-4b"


def _embedder(*, answers: bool = True) -> tuple[list[tuple[str, ...]], EmbedManyFn]:
    calls: list[tuple[str, ...]] = []

    async def embed(texts: Sequence[str]) -> Embedded:
        calls.append(tuple(texts))
        billed = ModelCall(
            purpose=ComputePurpose.EMBEDDING,
            model_requested=EMBEDDING_MODEL,
            model_served=EMBEDDING_MODEL,
            occurred_at=datetime.now(UTC),
            input_tokens=12 * len(texts),
        )
        vectors = tuple([0.1] * 1024 for _ in texts) if answers else None
        return Embedded(vectors=vectors, calls=(billed,))

    return calls, embed


async def _passage(database: Database, owner: uuid.UUID) -> list[uuid.UUID]:
    """A saved passage, as the indexer is given one."""
    return [chunk.document_id for chunk in await _chunks(database, owner, 1)]


async def _chunks(database: Database, owner: uuid.UUID, count: int) -> list[CorpusChunk]:
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="Pinned passage",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            owner_user_id=owner,
        )
        written = [
            await corpus.add_chunk(
                session,
                document,
                body=f"Mitosis separates chromosomes, part {index}.",
                order_index=index,
                english_configuration="english",
                arabic_configuration="arabic",
            )
            for index in range(count)
        ]
        session.expunge_all()
        return written


async def _entries(database: Database) -> list[CreditLedgerEntry]:
    async with database.session() as session:
        rows = (await session.execute(select(CreditLedgerEntry))).scalars().all()
        session.expunge_all()
        return list(rows)


async def _embedded(database: Database) -> set[uuid.UUID]:
    async with database.session() as session:
        return set(await session.scalars(select(CorpusChunkEmbedding.chunk_id)))


async def test_an_indexing_is_admitted_then_charged_exactly_what_it_embedded(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    calls, embed = _embedder()
    indexer = LibraryIndexer(
        credits=metering, database=database, embedding_model=EMBEDDING_MODEL, embed=embed
    )
    chunks = await _chunks(database, student, 3)

    # Asked for twice, as a save repeated or an import run again asks: the second finds nothing
    # left to embed.
    for _ in range(2):
        await indexer.index(plan(student), [chunks[0].document_id])

    [entry] = await _entries(database)
    price = metering.meter.model_price(EMBEDDING_MODEL, datetime.now(UTC))
    assert entry.action is Action.LIBRARY_INDEXING
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == charge_credits(price.cost_usd(input_tokens=36))
    assert calls == [tuple(chunk.text for chunk in chunks)]
    assert await _embedded(database) == {chunk.id for chunk in chunks}


@pytest.mark.parametrize(
    ("erased", "status", "payer"),
    [
        (1, LedgerStatus.SETTLED, Attribution.STUDENT),
        (2, LedgerStatus.RELEASED, Attribution.PLATFORM),
    ],
    ids=["one-of-two", "both"],
)
async def test_no_connection_waits_for_the_provider_and_what_is_erased_meanwhile_is_passed_over(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    erased: int,
    status: LedgerStatus,
    payer: Attribution,
) -> None:
    """A student may erase a passage while it is being embedded. Its vector is not kept, and one
    nobody kept is not the student's to pay for."""
    chunks = await _chunks(database, student, 2)
    pool = database.engine.pool
    assert isinstance(pool, QueuePool)
    held: list[int] = []
    _, answering = _embedder()

    async def erasing(texts: Sequence[str]) -> Embedded:
        held.append(pool.checkedout())
        async with database.session() as session:
            gone = [chunk.id for chunk in chunks[:erased]]
            await session.execute(delete(CorpusChunk).where(CorpusChunk.id.in_(gone)))
        return await answering(texts)

    await LibraryIndexer(
        credits=metering, database=database, embedding_model=EMBEDDING_MODEL, embed=erasing
    ).index(plan(student), [chunks[0].document_id])

    assert held == [0]
    assert await _embedded(database) == {chunk.id for chunk in chunks[erased:]}
    [entry] = await _entries(database)
    async with database.session() as session:
        [line] = (await session.execute(select(LedgerLine))).scalars().all()
    assert (entry.status, line.attribution) == (status, payer)


async def test_a_provider_that_answered_no_vectors_releases_the_action(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    _, embed = _embedder(answers=False)
    indexer = LibraryIndexer(
        credits=metering, database=database, embedding_model=EMBEDDING_MODEL, embed=embed
    )

    await indexer.index(plan(student), await _passage(database, student))

    [entry] = await _entries(database)
    assert entry.status is LedgerStatus.RELEASED


async def test_an_embedding_nobody_saw_the_end_of_keeps_what_it_could_have_cost(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """§32.108: the embedding is cleared against the cost ceiling before it is bought, and
    counts as work in flight until it reports. One that is stopped before it does may have
    been billed, so its bound stays on the action's record."""

    async def stopped(_texts: Sequence[str]) -> Embedded:
        raise RuntimeError("the connection broke")

    indexer = LibraryIndexer(
        credits=metering, database=database, embedding_model=EMBEDDING_MODEL, embed=stopped
    )

    with pytest.raises(RuntimeError):
        await indexer.index(plan(student), await _passage(database, student))

    [entry] = await _entries(database)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.unaccounted_credits
    async with database.session() as session:
        assert await ledger.exposed(session, student) == 0


async def test_a_spent_window_leaves_the_chunks_lexical(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    calls, embed = _embedder()
    indexer = LibraryIndexer(
        credits=metering, database=database, embedding_model=EMBEDDING_MODEL, embed=embed
    )
    subscription = plan(student, Tier.PLUS)
    await windows.overdraw(database, metering, student, plan=subscription)

    await indexer.index(subscription, await _passage(database, student))

    assert calls == []
    # An action that was refused never began, so there is no row for one.
    assert await _entries(database) == []


async def test_an_admission_that_cannot_be_asked_for_leaves_the_chunks_lexical(
    metering: CreditService,
    database: Database,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They are saved by now: raised, the outage would tell the student that they are not."""
    calls, embed = _embedder()
    indexer = LibraryIndexer(
        credits=metering, database=database, embedding_model=EMBEDDING_MODEL, embed=embed
    )

    async def unreachable(*_: object, **__: object) -> Admission:
        raise ConnectionError

    monkeypatch.setattr(metering, "reserve", unreachable)

    await indexer.index(plan(student), await _passage(database, student))

    assert calls == []


async def test_no_embedder_is_nothing_to_charge(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    indexer = LibraryIndexer(credits=metering, database=database, embedding_model=None, embed=None)

    await indexer.index(plan(student), await _passage(database, student))

    assert await _entries(database) == []
