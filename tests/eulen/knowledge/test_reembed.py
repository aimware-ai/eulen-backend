"""`knowledge.reembed`: after an embedding-model change, every stored vector becomes the
configured model's, and nothing a student owns is charged for it (§32.14, §18.9 Group C)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from eulen.accounts.ledger import ModelCall, Purpose
from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.knowledge import corpus, reembed
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.models import CorpusChunkEmbedding, DocumentKind
from eulen.memory import service as memory_service
from eulen.memory.models import EMBEDDING_DIMENSIONS, MemoryCategory, UserMemory

pytestmark = pytest.mark.usefixtures("database")

OLD = "old/embedding-model"
NEW = "new/embedding-model"


def _call() -> ModelCall:
    return ModelCall(
        purpose=Purpose.EMBEDDING,
        model_requested=NEW,
        occurred_at=datetime.now(UTC),
        input_tokens=3,
    )


class _Embedder:
    """Answers every batch, or none of them, and remembers what it was asked."""

    def __init__(self, *, answers: bool = True) -> None:
        self.answers = answers
        self.asked: list[tuple[str, ...]] = []

    async def __call__(self, texts: Sequence[str]) -> Embedded:
        self.asked.append(tuple(texts))
        if not self.answers:
            return Embedded(vectors=None, calls=(_call(),))
        return Embedded(
            vectors=tuple([0.25] * EMBEDDING_DIMENSIONS for _ in texts), calls=(_call(),)
        )


async def _student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def test_every_fact_not_embedded_by_the_configured_model_gets_its_vector(
    database: Database,
) -> None:
    student = await _student(database)
    async with database.session() as session:
        stale = await memory_service.add(
            session,
            student,
            content="embedded by the model that was",
            category=MemoryCategory.PREFERENCE,
            source_turn_id=None,
            embedding=[0.5] * EMBEDDING_DIMENSIONS,
            embedding_model=OLD,
        )
        unknown = await memory_service.add(
            session,
            student,
            content="embedded before anything recorded whose",
            category=MemoryCategory.PREFERENCE,
            source_turn_id=None,
        )
        current = await memory_service.add(
            session,
            student,
            content="already the configured model's",
            category=MemoryCategory.PREFERENCE,
            source_turn_id=None,
            embedding=[0.5] * EMBEDDING_DIMENSIONS,
            embedding_model=NEW,
        )
    recorded: list[ModelCall] = []

    async def record(calls: Sequence[ModelCall]) -> None:
        recorded.extend(calls)

    embedder = _Embedder()
    done, failed = await reembed.reembed_memories(database, embedder, NEW, record)

    assert (done, failed) == (2, False)
    assert len(recorded) == 1
    assert sorted(embedder.asked[0]) == sorted([stale.content, unknown.content])
    async with database.session() as session:
        found = await session.execute(select(UserMemory.id, UserMemory.embedding_model))
        models: dict[uuid.UUID, str | None] = {row[0]: row[1] for row in found.all()}
    assert models == {stale.id: NEW, unknown.id: NEW, current.id: NEW}


async def test_a_provider_failure_leaves_facts_rankable_and_says_so(database: Database) -> None:
    student = await _student(database)
    async with database.session() as session:
        await memory_service.add(
            session,
            student,
            content="waiting for a vector",
            category=MemoryCategory.PREFERENCE,
            source_turn_id=None,
        )

    async def record(calls: Sequence[ModelCall]) -> None:
        return None

    done, failed = await reembed.reembed_memories(database, _Embedder(answers=False), NEW, record)

    assert (done, failed) == (0, True)


async def test_every_current_chunk_gets_a_row_for_the_configured_model(
    database: Database,
) -> None:
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="A textbook",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        first = await corpus.add_chunk(
            session,
            document,
            body="Entropy never decreases in an isolated system.",
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        second = await corpus.add_chunk(
            session,
            document,
            body="The Rankine cycle models a steam power plant.",
            order_index=1,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        await corpus.add_embedding(
            session, first, model=OLD, embedding=[0.5] * EMBEDDING_DIMENSIONS
        )
        await corpus.add_embedding(
            session, second, model=NEW, embedding=[0.5] * EMBEDDING_DIMENSIONS
        )

    async def record(calls: Sequence[ModelCall]) -> None:
        return None

    embedder = _Embedder()
    done, failed = await reembed.reembed_corpus(database, embedder, NEW, record)

    assert (done, failed) == (1, False)
    assert embedder.asked == [(first.text,)]
    async with database.session() as session:
        found = await session.execute(
            select(CorpusChunkEmbedding.chunk_id, CorpusChunkEmbedding.model)
        )
        rows = found.all()
    assert sorted((str(chunk), model) for chunk, model in rows) == sorted(
        [(str(first.id), OLD), (str(first.id), NEW), (str(second.id), NEW)]
    )


async def test_a_deployment_with_no_embedding_model_has_nothing_to_do() -> None:
    from config import Environment, load_settings

    settings = load_settings(Environment.TEST).model_copy(update={"embedding_model": None})

    assert await reembed.run(settings) == reembed.ReembedReport()
