"""§16.1's Library ingestion, against real Postgres: every way a Library upload can end.

The same pipeline and the same discipline as an attachment (§7.7): the bytes that landed are
checked against the declaration, a file with nothing quotable is a different fact from one
that failed to parse, a re-run replaces rather than appends, and a finished item is never
re-ingested. The storage double and the pipeline are `tests/eulen/chat/test_ingestion.py`'s,
so the two paths are held to one fixture.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import cast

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
from eulen.knowledge.models import CorpusChunk, CorpusChunkEmbedding, CorpusDocument
from eulen.workspace.ingestion import LibraryIngestErrorReason, LibraryIngestor
from eulen.workspace.models import LibraryIngestStatus, LibraryItem, LibraryItemKind
from tests.eulen.chat.test_ingestion import LINES, PDF, TEXT, FakeStorage, _pipeline
from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf, png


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
    stored: bool = True,
) -> tuple[uuid.UUID, str]:
    digest = sha256_digest(data)
    key = content_addressed_key(StoragePrefix.ATTACHMENT, digest)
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
                storage_key=key if stored else None,
                ingest_status=LibraryIngestStatus.PENDING,
            )
        )
    return identifier, key


def _ingestor(
    database: Database,
    storage: FakeStorage,
    *,
    embed: object = None,
    embedding_model: str | None = None,
) -> LibraryIngestor:
    pipeline = _pipeline()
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

    assert result.error_reason == LibraryIngestErrorReason.TYPE_REJECTED
    assert await _status(database, identifier) == ("failed", "type_rejected")


async def test_an_item_with_nothing_to_read_is_refused_before_downloading(
    database: Database, owner: uuid.UUID
) -> None:
    identifier, _key = await _item(database, owner, b"text", mime=None, stored=False)

    result = await _ingestor(database, FakeStorage()).run(identifier)

    assert result.error_reason == LibraryIngestErrorReason.TYPE_REJECTED


async def test_a_file_with_nothing_quotable_is_no_content_not_a_parse_failure(
    database: Database, owner: uuid.UUID
) -> None:
    blank = b"   \n  "
    identifier, key = await _item(database, owner, blank, mime=TEXT, title="empty.txt")

    result = await _ingestor(database, FakeStorage({key: blank})).run(identifier)

    assert result.error_reason == LibraryIngestErrorReason.NO_CONTENT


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
    kept = await ingestor.abandon(identifier, LibraryIngestErrorReason.UPLOAD_NOT_RECEIVED)
    assert kept.status is LibraryIngestStatus.READY
    assert await _status(database, identifier) == ("ready", None)


async def test_a_re_run_after_a_failure_replaces_rather_than_appends(
    database: Database, owner: uuid.UUID
) -> None:
    document = born_digital_pdf(LINES)
    identifier, key = await _item(database, owner, document, title="  ")
    ingestor = _ingestor(database, FakeStorage({key: document}))

    first = await ingestor.run(identifier, language="en")
    async with database.session() as session:
        item = await session.get(LibraryItem, identifier)
        assert item is not None
        item.ingest_status = LibraryIngestStatus.PENDING
    await ingestor.run(identifier, language="en")

    async with database.session() as session:
        stored = await session.get(CorpusDocument, identifier)
        assert stored is not None and stored.title == "Untitled upload"
        chunks = (
            await session.execute(
                select(CorpusChunk.superseded_at).where(CorpusChunk.document_id == identifier)
            )
        ).all()
    assert sum(1 for (superseded,) in chunks if superseded is None) == first.chunks
    assert sum(1 for (superseded,) in chunks if superseded is not None) == first.chunks


@pytest.mark.parametrize(
    ("data", "mime", "reason"),
    [
        (b"%PDF-1.7\n" + b"\x00garbage" * 50, PDF, LibraryIngestErrorReason.NOT_SANITISABLE),
        (png(), "image/png", LibraryIngestErrorReason.ROUTE_UNAVAILABLE),
        (b"hello there, no records", "application/x-bibtex", LibraryIngestErrorReason.PARSE_FAILED),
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
