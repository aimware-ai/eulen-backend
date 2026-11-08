"""Embedding Library material that did not arrive as an upload, charged to its student
(§16.1, §18.9, `eulen.workspace.indexing`).

A pinned passage and a reference import are the student's material, so their vectors are the
student's cost: held at the chunks' own token bound before they are made, charged exactly
once the caller's write has committed, and released — Eulen's — when the write or the
provider failed. A window that cannot hold them leaves the chunks lexically rankable.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from eulen.accounts.credits import CreditService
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
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.models import CorpusChunk, CorpusChunkEmbedding, DocumentKind
from eulen.workspace.indexing import LibraryIndexer
from tests.eulen.accounts.test_credits import metering, metering_settings, plan, student

__all__ = ["metering", "metering_settings", "student"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("database", "redis")

EMBEDDING_MODEL = "qwen/qwen3-embedding-4b"


def _embedder(*, answers: bool = True) -> tuple[list[tuple[str, ...]], object]:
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


async def test_an_indexing_is_held_then_charged_exactly_what_it_embedded(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    calls, embed = _embedder()
    indexer = LibraryIndexer(
        credits=metering,
        database=database,
        embedding_model=EMBEDDING_MODEL,
        embed=embed,  # type: ignore[arg-type]
    )
    chunks = await _chunks(database, student, 3)

    async with indexer.charging(plan(student)) as indexing, database.session() as session:
        for chunk in chunks:
            session.add(chunk)
        await indexing.embed(session, chunks)

    [entry] = await _entries(database)
    price = metering.meter.model_price(EMBEDDING_MODEL, datetime.now(UTC))
    assert entry.action is Action.LIBRARY_INDEXING
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == charge_credits(price.cost_usd(input_tokens=36))
    assert entry.held_credits >= entry.charged_credits
    assert len(calls) == 1
    async with database.session() as session:
        vectors = (await session.execute(select(CorpusChunkEmbedding))).scalars().all()
    assert len(vectors) == 3


async def test_a_write_that_failed_is_released_and_eulens(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    """Vectors nobody kept are not the student's to pay for."""
    _, embed = _embedder()
    indexer = LibraryIndexer(
        credits=metering,
        database=database,
        embedding_model=EMBEDDING_MODEL,
        embed=embed,  # type: ignore[arg-type]
    )
    chunks = await _chunks(database, student, 1)

    with pytest.raises(RuntimeError, match="the write failed"):
        async with indexer.charging(plan(student)) as indexing:
            async with database.session() as session:
                session.add(chunks[0])
                await indexing.embed(session, chunks)
            raise RuntimeError("the write failed")

    [entry] = await _entries(database)
    assert entry.status is LedgerStatus.RELEASED
    async with database.session() as session:
        [line] = (await session.execute(select(LedgerLine))).scalars().all()
    assert line.attribution is Attribution.PLATFORM


async def test_a_provider_that_answered_no_vectors_releases_the_action(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    _, embed = _embedder(answers=False)
    indexer = LibraryIndexer(
        credits=metering,
        database=database,
        embedding_model=EMBEDDING_MODEL,
        embed=embed,  # type: ignore[arg-type]
    )
    chunks = await _chunks(database, student, 2)

    async with indexer.charging(plan(student)) as indexing, database.session() as session:
        for chunk in chunks:
            session.add(chunk)
        await indexing.embed(session, chunks)

    [entry] = await _entries(database)
    assert entry.status is LedgerStatus.RELEASED


async def test_a_window_that_cannot_hold_it_leaves_the_chunks_lexical(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    calls, embed = _embedder()
    indexer = LibraryIndexer(
        credits=metering,
        database=database,
        embedding_model=EMBEDDING_MODEL,
        embed=embed,  # type: ignore[arg-type]
    )
    subscription = plan(student, Tier.IDLE)
    await metering.reserve(
        subscription,
        action=Action.ATTACHMENT_PROCESSING,
        now=datetime.now(UTC),
        hold=Decimal(str(metering.settings.credits_idle_5h)),  # the whole five-hour window
    )
    chunks = await _chunks(database, student, 1)

    async with indexer.charging(subscription) as indexing, database.session() as session:
        session.add(chunks[0])
        await indexing.embed(session, chunks)

    assert calls == []
    assert indexing.refused
    # The refusal keeps its row: an admission asked for and refused is a fact about the
    # action, recorded before the answer was known, and it holds nothing. What it must not
    # do is look like the action that funded nothing — the attachment's hold is intact.
    entries = {entry.action: entry for entry in await _entries(database)}
    assert set(entries) == {Action.ATTACHMENT_PROCESSING, Action.LIBRARY_INDEXING}
    assert entries[Action.LIBRARY_INDEXING].status is LedgerStatus.RELEASED
    assert entries[Action.LIBRARY_INDEXING].held_credits == Decimal(0)


async def test_no_embedder_is_nothing_to_charge(
    metering: CreditService, database: Database, student: uuid.UUID
) -> None:
    indexer = LibraryIndexer(credits=metering, database=database, embedding_model=None, embed=None)
    chunks = await _chunks(database, student, 1)

    async with indexer.charging(plan(student)) as indexing, database.session() as session:
        await indexing.embed(session, chunks)

    assert await _entries(database) == []
