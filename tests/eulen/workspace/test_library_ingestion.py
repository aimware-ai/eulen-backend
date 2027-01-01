"""§16.1's Library ingestion, against real Postgres: every way a Library upload can end.

The same pipeline and the same discipline as an attachment (§7.7): the bytes that landed are
checked against the declaration, a file with nothing quotable is a different fact from one
that failed to parse, a re-run replaces rather than appends, and a finished item is never
re-ingested. The storage double and the pipeline are `tests/eulen/chat/test_ingestion.py`'s,
so the two paths are held to one fixture.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, cast

import httpx2
import pytest
from sqlalchemy import select

from eulen.accounts.credits import CreditService
from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.data.objects import StoragePrefix, content_addressed_key, sha256_digest
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.ingestion.grobid import GrobidClient
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.ocr import OcrParser
from eulen.knowledge.ingestion.parsers import DocumentParseError, PageImage, ParsedDocument
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.staging import reading_for, staged_key
from eulen.knowledge.ingestion.upload import (
    IngestErrorReason,
    UploadJob,
    UploadOutcome,
    UploadSubject,
)
from eulen.knowledge.models import CorpusChunk, CorpusChunkEmbedding, CorpusDocument
from eulen.workspace import library
from eulen.workspace.ingestion import LibraryIngestor, LibraryStore
from eulen.workspace.models import LibraryIngestStatus, LibraryItem, LibraryItemKind
from tests.conftest import until_waiting_on_a_lock
from tests.eulen.chat.test_ingestion import LINES, PDF, TEXT, FakeStorage, _pipeline
from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf, png
from tests.eulen.knowledge.ingestion.test_pipeline import CountingOcr


@pytest.fixture
async def owner(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def _item(
    database: Database,
    owner: uuid.UUID,
    data: bytes,
    *,
    mime: str | None = PDF,
    title: str = "Cell structure.pdf",
) -> tuple[uuid.UUID, str]:
    """An upload's row before it is read, and where its owner's copy of the file is sent."""
    digest = sha256_digest(data)
    identifier = uuid.uuid4()
    async with database.session() as session:
        session.add(
            LibraryItem(
                id=identifier,
                user_id=owner,
                kind=LibraryItemKind.UPLOAD,
                title=title,
                tags=[],
                mime=mime,
                bytes=len(data),
                sha256=digest,
                storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
                ingest_status=LibraryIngestStatus.PENDING,
            )
        )
    return identifier, staged_key(identifier)


def _ingestor(
    database: Database,
    storage: FakeStorage,
    *,
    embed: object = None,
    embedding_model: str | None = None,
    pipeline: Pipeline | None = None,
) -> LibraryIngestor:
    pipeline = pipeline or _pipeline()
    return LibraryIngestor(
        database=database,
        storage=storage,  # type: ignore[arg-type]
        pipeline=pipeline,
        grobid=GrobidClient(None, httpx2.AsyncClient(), timeout_seconds=1.0),
        # Nothing held here: these tests drive the pipeline alone, without a reservation,
        # so the meter is never asked to hold or charge (`UploadMetering.hold`).
        metering=UploadMetering(
            credits=cast("CreditService", None),
            database=database,
            ocr_engine=None,
            transcription_model=None,
        ),
        english_configuration="english",
        arabic_configuration="arabic",
        embedding_model=embedding_model,
        embed=embed,  # type: ignore[arg-type]
    )


async def _status(database: Database, identifier: uuid.UUID) -> tuple[str, str | None]:
    async with database.session() as session:
        item = await session.get(LibraryItem, identifier)
        assert item is not None
        return item.ingest_status.value if item.ingest_status else "", item.error_reason


async def test_a_type_mismatch_is_refused_on_the_bytes_that_landed(
    database: Database, owner: uuid.UUID
) -> None:
    document = png()
    identifier, key = await _item(database, owner, document, mime=PDF)

    result = await _ingestor(database, FakeStorage({key: document})).run(identifier)

    assert result.error_reason == IngestErrorReason.TYPE_REJECTED
    assert await _status(database, identifier) == ("failed", "type_rejected")


async def test_an_item_with_nothing_to_read_is_refused_before_downloading(
    database: Database, owner: uuid.UUID
) -> None:
    identifier, _key = await _item(database, owner, b"text", mime=None)

    result = await _ingestor(database, FakeStorage()).run(identifier)

    assert result.error_reason == IngestErrorReason.TYPE_REJECTED


async def test_a_file_with_nothing_quotable_is_no_content_not_a_parse_failure(
    database: Database, owner: uuid.UUID
) -> None:
    blank = b"   \n  "
    identifier, key = await _item(database, owner, blank, mime=TEXT, title="empty.txt")

    result = await _ingestor(database, FakeStorage({key: blank})).run(identifier)

    assert result.error_reason == IngestErrorReason.NO_CONTENT


async def test_an_item_that_does_not_exist_is_a_failure_without_a_reason(
    database: Database,
) -> None:
    result = await _ingestor(database, FakeStorage()).run(uuid.uuid4())

    assert result.status is LibraryIngestStatus.FAILED
    assert result.error_reason is None


async def test_an_item_becomes_citable_chunks_with_vectors_and_is_never_reingested(
    database: Database, owner: uuid.UUID
) -> None:
    document = born_digital_pdf(LINES)
    identifier, key = await _item(database, owner, document)
    embedded: list[tuple[str, ...]] = []

    async def embed(texts: Sequence[str]) -> Embedded:
        embedded.append(tuple(texts))
        return Embedded(vectors=tuple([0.1] * 1024 for _ in texts), calls=())

    ingestor = _ingestor(
        database, FakeStorage({key: document}), embed=embed, embedding_model="embedder"
    )

    result = await ingestor.run(identifier, language="en")

    assert result.status is LibraryIngestStatus.READY
    assert result.chunks > 0
    async with database.session() as session:
        stored = await session.get(CorpusDocument, identifier)
        assert stored is not None and stored.owner_user_id == owner
        vectors = (
            await session.execute(
                select(CorpusChunkEmbedding)
                .join(CorpusChunk, CorpusChunk.id == CorpusChunkEmbedding.chunk_id)
                .where(CorpusChunk.document_id == identifier)
            )
        ).scalars()
        assert len(list(vectors)) == result.chunks
    assert len(embedded) == 1

    # A finished item short-circuits, and abandoning it now changes nothing.
    again = await ingestor.run(identifier)
    assert again.status is LibraryIngestStatus.READY
    assert len(embedded) == 1
    kept = await ingestor.core.abandon(identifier, IngestErrorReason.UPLOAD_NOT_RECEIVED, None)
    assert kept.ready
    assert await _status(database, identifier) == ("ready", None)


async def test_a_re_run_after_a_failure_replaces_rather_than_appends(
    database: Database, owner: uuid.UUID
) -> None:
    document = born_digital_pdf(LINES)
    identifier, key = await _item(database, owner, document)
    ingestor = _ingestor(database, FakeStorage({key: document}))

    first = await ingestor.run(identifier, language="en")
    async with database.session() as session:
        item = await session.get(LibraryItem, identifier)
        assert item is not None
        item.ingest_status = LibraryIngestStatus.PENDING
    await ingestor.run(identifier, language="en")

    async with database.session() as session:
        stored = await session.get(CorpusDocument, identifier)
        assert stored is not None and stored.title == "Cell structure.pdf"
        chunks = (
            await session.execute(
                select(CorpusChunk.superseded_at).where(CorpusChunk.document_id == identifier)
            )
        ).all()
    assert sum(1 for (superseded,) in chunks if superseded is None) == first.chunks
    assert sum(1 for (superseded,) in chunks if superseded is not None) == first.chunks


@pytest.mark.parametrize("late", ["claim", "mark_failed"])
async def test_another_run_never_takes_back_an_item_becoming_ready(
    database: Database, owner: uuid.UUID, late: str
) -> None:
    """A job delivered again asks about the item while the run that read it is marking it ready.
    It waits for that, and finds the item ready: a file that was read never ends as failed."""
    identifier, _ = await _item(database, owner, born_digital_pdf(LINES))
    store = LibraryStore(database)
    acting: Awaitable[object]

    async with database.session() as session:
        item = await session.get(LibraryItem, identifier)
        assert item is not None
        item.ingest_status = LibraryIngestStatus.READY
        await session.flush()
        if late == "claim":
            acting = store.claim(identifier, None)
        else:
            acting = store.mark_failed(identifier, IngestErrorReason.INTERRUPTED, None)
        waiting = asyncio.ensure_future(acting)
        await until_waiting_on_a_lock(database)
    await waiting

    assert await _status(database, identifier) == ("ready", None)


async def test_an_item_that_was_read_keeps_no_reason_it_failed_for(
    database: Database, owner: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another delivery is failing the item as this run marks it ready. The run waits for that and
    clears its reason: a file that was read is ready, and says nothing went wrong."""
    document = born_digital_pdf(LINES)
    identifier, key = await _item(database, owner, document)
    mark_ready = LibraryStore.mark_ready
    marking: list[asyncio.Task[Any]] = []

    async def overlapped(*arguments: Any) -> Any:
        async with database.session() as session:
            item = await session.get(LibraryItem, identifier)
            assert item is not None
            item.ingest_status = LibraryIngestStatus.FAILED
            item.error_reason = IngestErrorReason.INTERRUPTED
            await session.flush()
            marking.append(asyncio.create_task(mark_ready(*arguments)))
            await until_waiting_on_a_lock(database)
        return await marking[0]

    monkeypatch.setattr(LibraryStore, "mark_ready", overlapped)

    await _ingestor(database, FakeStorage({key: document})).run(identifier)

    assert await _status(database, identifier) == ("ready", None)


async def test_only_the_run_an_item_is_read_for_takes_it_or_fails_it(
    database: Database, owner: uuid.UUID
) -> None:
    """The item was sent again: the run it was first sent under has nothing of its own left."""
    identifier, _ = await _item(database, owner, born_digital_pdf(LINES))
    store, first, second = LibraryStore(database), uuid.uuid4(), uuid.uuid4()
    async with database.session() as session:
        item = await session.get(LibraryItem, identifier)
        assert item is not None
        item.ingest_engine = reading_for(second)

    assert await store.claim(identifier, first) == UploadOutcome(ready=False)
    assert await store.mark_failed(identifier, IngestErrorReason.INTERRUPTED, first) is None
    assert await _status(database, identifier) == ("pending", None)

    assert isinstance(await store.claim(identifier, second), UploadSubject)
    assert await store.mark_failed(identifier, IngestErrorReason.INTERRUPTED, second) is True


@pytest.mark.parametrize(
    ("status", "reason", "left"),
    [
        (
            LibraryIngestStatus.FAILED,
            IngestErrorReason.INSUFFICIENT_CREDITS,
            IngestErrorReason.INSUFFICIENT_CREDITS,
        ),
        (LibraryIngestStatus.PENDING, None, IngestErrorReason.INTERRUPTED),
        (LibraryIngestStatus.PROCESSING, None, IngestErrorReason.INTERRUPTED),
    ],
)
async def test_a_job_whose_action_is_closed_never_replaces_the_reason_an_item_failed_for(
    database: Database,
    owner: uuid.UUID,
    status: LibraryIngestStatus,
    reason: str | None,
    left: str,
) -> None:
    """A finished job can be delivered again. The student is still told what stopped their file;
    only an item that nothing has ended yet ends as interrupted."""
    document = born_digital_pdf(LINES)
    identifier, key = await _item(database, owner, document)
    ingestor = _ingestor(database, FakeStorage({key: document})).core
    closed = uuid.uuid4()
    async with database.session() as session:
        item = await session.get(LibraryItem, identifier)
        assert item is not None
        item.ingest_engine = reading_for(closed)
        item.ingest_status, item.error_reason = status, reason

    async def requeue(waited: int, delay: float) -> None:
        raise AssertionError("nothing is left to wait for")

    ended = await UploadJob(ingestor=ingestor, database=database).run(
        identifier, closed, language="en", waited=0, final_attempt=True, requeue=requeue
    )

    assert ended == "failed"
    assert await _status(database, identifier) == ("failed", left)


def _while_embedding(act: Callable[[], Awaitable[object]]) -> object:
    """An embedder during whose call something else happens: reading a file takes minutes."""

    async def embed(texts: Sequence[str]) -> Embedded:
        await act()
        return Embedded(vectors=tuple([0.1] * 1024 for _ in texts), calls=())

    return embed


async def test_an_item_removed_while_it_is_read_stays_out_of_reach_until_it_is_restored(
    database: Database, owner: uuid.UUID
) -> None:
    """Its text is written, so that restoring the item gives it back whole — but written where a
    search and an answer cannot reach it, as the text of every removed item is (§16.1)."""
    document = born_digital_pdf(LINES)
    identifier, key = await _item(database, owner, document)

    async def remove() -> None:
        async with database.session() as session:
            await library.remove_item(session, owner, identifier)

    ingestor = _ingestor(
        database,
        FakeStorage({key: document}),
        embed=_while_embedding(remove),
        embedding_model="embedder",
    )

    assert (await ingestor.run(identifier)).status is LibraryIngestStatus.READY

    async with database.session() as session:
        written = await session.get(CorpusDocument, identifier)
        assert written is not None and written.deleted_at is not None
        await library.restore_item(session, owner, identifier)
        assert written.deleted_at is None


async def test_an_item_erased_while_it_is_read_leaves_nothing_behind(
    database: Database, owner: uuid.UUID
) -> None:
    """A takedown that lands in the middle of an ingestion is still a takedown: neither the text
    nor the file comes back with the ingestion's last write."""
    document = born_digital_pdf(LINES)
    identifier, key = await _item(database, owner, document)
    storage = FakeStorage({key: document})

    async def erase() -> None:
        async with database.session() as session:
            released = await library.erase_item(session, owner, identifier)
        for name in released:
            await storage.delete(name)

    ingestor = _ingestor(
        database, storage, embed=_while_embedding(erase), embedding_model="embedder"
    )

    result = await ingestor.run(identifier)

    assert (result.status, result.error_reason) == (LibraryIngestStatus.FAILED, None)
    assert storage.objects == {}
    async with database.session() as session:
        assert await session.get(CorpusDocument, identifier) is None


@pytest.mark.parametrize(
    ("data", "mime", "reason"),
    [
        (b"%PDF-1.7\n" + b"\x00garbage" * 50, PDF, IngestErrorReason.NOT_SANITISABLE),
        (png(), "image/png", IngestErrorReason.ROUTE_UNAVAILABLE),
        (b"hello there, no records", "application/x-bibtex", IngestErrorReason.PARSE_FAILED),
    ],
    ids=["not-sanitisable", "no-route-configured", "unparseable"],
)
async def test_each_way_the_pipeline_refuses_is_its_own_reason(
    database: Database, owner: uuid.UUID, data: bytes, mime: str, reason: str
) -> None:
    identifier, key = await _item(database, owner, data, mime=mime)

    result = await _ingestor(database, FakeStorage({key: data})).run(identifier)

    assert result.error_reason == reason
    assert await _status(database, identifier) == ("failed", reason)


async def test_a_picture_whose_text_could_not_be_read_fails_in_the_library(
    database: Database, owner: uuid.UUID
) -> None:
    """A Library is for searching, and nothing shows the model its pictures (§7.7)."""

    class Broken(CountingOcr):
        def recognise(
            self, images: Sequence[PageImage], *, language: str | None = None
        ) -> ParsedDocument:
            raise DocumentParseError(self.name, "HttpResponseError (503)")

    engine = Broken()
    picture = png(1200, 900)
    identifier, key = await _item(database, owner, picture, mime="image/png")
    pipeline = Pipeline(parsers={IngestionRoute.IMAGE: OcrParser(engine)}, ocr_engine=engine)

    await _ingestor(database, FakeStorage({key: picture}), pipeline=pipeline).run(identifier)

    assert await _status(database, identifier) == ("failed", IngestErrorReason.PARSE_FAILED)
