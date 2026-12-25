"""`memory.reembed`: after an embedding-model change, every stored vector becomes the
configured model's, and nothing a student owns is charged for it (§32.14, §18.9 Group C)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest
from sqlalchemy import QueuePool, delete, select

from eulen.accounts.ledger import CallPurpose, ComputePurpose, ModelCall
from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.knowledge import corpus
from eulen.knowledge import reembed as corpus_reembed
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.models import CorpusChunk, CorpusChunkEmbedding, DocumentKind
from eulen.memory import reembed
from eulen.memory import service as memory_service
from eulen.memory.models import EMBEDDING_DIMENSIONS, MemoryCategory, MemoryStatus, UserMemory
from tests.conftest import until_waiting_on_a_lock

pytestmark = pytest.mark.usefixtures("database")

OLD = "old/embedding-model"
NEW = "new/embedding-model"


def _call() -> ModelCall:
    return ModelCall(
        purpose=ComputePurpose.EMBEDDING,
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


async def test_a_fact_superseded_during_the_call_is_not_given_the_vector(
    database: Database,
) -> None:
    """The pass reads its page, then calls the provider outside any transaction. A fact the
    judge retires meanwhile is never ranked again, so the vector is not written onto it — the
    same rule `chat.jobs.embed_memory` keeps for the vector a fact was written with."""
    student = await _student(database)
    async with database.session() as session:
        memory = await memory_service.add(
            session,
            student,
            content="preparing for the March exam",
            category=MemoryCategory.PREFERENCE,
            source_turn_id=uuid.uuid4(),
        )
    answering = _Embedder()

    async def retiring(texts: Sequence[str]) -> Embedded:
        async with database.session() as session:
            current = await memory_service.locked(session, student, memory.id)
            assert current is not None
            await memory_service.supersede(session, current)
        return await answering(texts)

    async def record(calls: Sequence[ModelCall]) -> None:
        return None

    done, failed = await reembed.reembed_memories(database, retiring, NEW, record)

    assert (done, failed) == (0, False)
    async with database.session() as session:
        stored = await session.get(UserMemory, memory.id)
        assert stored is not None
        assert (stored.status, stored.embedding_model) == (MemoryStatus.SUPERSEDED, None)


async def test_the_pass_holds_one_fact_at_a_time(database: Database) -> None:
    """The judge and the store's review lock several facts, in the order their answers name them.
    A pass still holding the facts it had finished would meet them the other way round."""
    student = await _student(database)
    async with database.session() as session:
        facts = [
            await memory_service.add(
                session,
                student,
                content=content,
                category=MemoryCategory.PREFERENCE,
                source_turn_id=None,
            )
            for content in ("prefers examples", "prefers mornings")
        ]
        first, second = sorted(fact.id for fact in facts)  # the order the pass takes them in

    async def record(calls: Sequence[ModelCall]) -> None:
        return None

    async with database.session() as judging:
        assert await memory_service.locked(judging, student, second) is not None
        passing = asyncio.create_task(reembed.reembed_memories(database, _Embedder(), NEW, record))
        await until_waiting_on_a_lock(database)
        assert await memory_service.locked(judging, student, first) is not None

    assert await passing == (2, False)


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
    done, failed = await corpus_reembed.reembed_corpus(database, embedder, NEW, record)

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


async def test_a_chunk_erased_during_the_call_does_not_stop_the_corpus_pass(
    database: Database,
) -> None:
    """The provider is called with no connection held, so a student may erase a document while its
    chunks are being embedded. Theirs are passed over; every other chunk still gets its vector."""
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="A textbook",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        erased, kept = [
            await corpus.add_chunk(
                session,
                document,
                body=body,
                order_index=index,
                english_configuration="english",
                arabic_configuration="arabic",
            )
            for index, body in enumerate(("Entropy never decreases.", "The Rankine cycle."))
        ]
    pool = database.engine.pool
    assert isinstance(pool, QueuePool)
    held: list[int] = []
    answering = _Embedder()

    async def erasing(texts: Sequence[str]) -> Embedded:
        held.append(pool.checkedout())
        async with database.session() as session:
            await session.execute(delete(CorpusChunk).where(CorpusChunk.id == erased.id))
        return await answering(texts)

    async def record(calls: Sequence[ModelCall]) -> None:
        return None

    assert await corpus_reembed.reembed_corpus(database, erasing, NEW, record) == (1, False)
    assert held == [0]
    async with database.session() as session:
        stored = await session.scalars(select(CorpusChunkEmbedding.chunk_id))
        assert stored.all() == [kept.id]


async def test_a_deployment_with_no_embedding_model_has_nothing_to_do() -> None:
    from config import Environment, load_settings

    settings = load_settings(Environment.TEST).model_copy(update={"embedding_model": None})

    assert await reembed.run(settings) == reembed.ReembedReport()


class _Shared:
    """The suite's database, handed to `run` without letting `run` dispose of it."""

    def __init__(self, database: Database) -> None:
        self._database = database

    def session(self) -> Any:
        return self._database.session()

    async def dispose(self) -> None:
        return None


class _Metering:
    """Records platform calls, refusing the first so a lost record is seen to be survivable."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.calls: list[ModelCall] = []
        _Metering.last = self

    last: ClassVar[_Metering]

    async def record_platform_call(self, *, purpose: CallPurpose, call: ModelCall, at: Any) -> None:
        assert purpose is ComputePurpose.EMBEDDING
        if not self.calls:
            self.calls.append(call)
            raise RuntimeError("the cost stream is unavailable")
        self.calls.append(call)


class _Inference:
    closed = False

    async def aclose(self) -> None:
        _Inference.closed = True


def _wire_run(monkeypatch: pytest.MonkeyPatch, database: Database, embedder: Any) -> None:
    monkeypatch.setattr(reembed, "Database", lambda _settings: _Shared(database))
    monkeypatch.setattr(reembed, "build_gateway_client", lambda _settings: _Inference())
    monkeypatch.setattr(reembed, "build_embedder", lambda _inference, _model: embedder)
    monkeypatch.setattr(reembed, "CreditService", _Metering)
    monkeypatch.setattr(reembed, "BucketEngine", lambda _redis: None)
    monkeypatch.setattr(reembed, "RedisConnection", lambda _settings: None)
    monkeypatch.setattr(reembed, "build_cost_ledger_stream", lambda _settings, _client: None)


async def test_a_run_reembeds_both_stores_and_charges_eulen(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One pass under the configured model, every call recorded as platform spend, and a spend
    record that could not be written does not stop the pass."""
    from config import Environment, load_settings

    student = await _student(database)
    async with database.session() as session:
        await memory_service.add(
            session,
            student,
            content="a fact from the model that was",
            category=MemoryCategory.PREFERENCE,
            source_turn_id=None,
            embedding=[0.5] * EMBEDDING_DIMENSIONS,
            embedding_model=OLD,
        )
    _wire_run(monkeypatch, database, _Embedder())
    settings = load_settings(Environment.TEST).model_copy(update={"embedding_model": NEW})

    report = await reembed.run(settings)

    assert report.memories >= 1
    assert report.failed is False
    assert len(_Metering.last.calls) >= 1
    assert _Inference.closed


async def test_a_run_without_a_provider_does_nothing(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from config import Environment, load_settings

    _wire_run(monkeypatch, database, None)
    settings = load_settings(Environment.TEST).model_copy(update={"embedding_model": NEW})

    assert await reembed.run(settings) == reembed.ReembedReport()
