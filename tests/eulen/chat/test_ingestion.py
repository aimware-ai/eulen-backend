"""The interactive attachment path, end to end against real Postgres (§7.7, §18.5, §24.3).

**Three of Phase 9's verification items land here.**

1. *"Magic-byte mismatch is rejected before parsing"* — at the point it actually matters, on
   the bytes that landed rather than on the declaration the API saw. A presigned upload means
   the API never held them, so this is the first and only place both claims meet the thing
   they describe.
2. *"A failed operation never leaves a student charged"* (§18.5, §29.2) — the reservation is
   opened by the request and closed by the job, so the release is this module's to prove.
3. *"Born-digital documents consume no OCR budget"* — carried through to the attachment row,
   which records which engine actually read it.

**The corpus document takes the attachment's own id**, which is what makes §10.6's per-turn
scope resolve without a lookup table: `knowledge/library.py` treats an attachment id as the
document it was ingested into, and this is the phase that creates the mapping. Asserted
directly, because it is an invariant no schema constraint holds.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from sqlalchemy import delete, select
from sqlalchemy.pool import QueuePool

from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.outbox import OutboundEvent
from eulen.accounts.events.tinybird import build_cost_ledger_stream
from eulen.accounts.ledger import Reservation, reservation_for
from eulen.accounts.metering import (
    Action,
    Attribution,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
)
from eulen.accounts.models import User
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.ingestion import AttachmentIngestor, AttachmentStore
from eulen.data.engine import Database
from eulen.data.objects import StoragePrefix, content_addressed_key, sha256_digest
from eulen.data.redis import RedisConnection
from eulen.knowledge import corpus
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.external.models import SourceRecord
from eulen.knowledge.ingestion import upload
from eulen.knowledge.ingestion.azure_ocr import AZURE_DOCUMENT_INTELLIGENCE_ENGINE
from eulen.knowledge.ingestion.grobid import GrobidClient
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.ocr import OcrParser
from eulen.knowledge.ingestion.parsers import DocumentParseError, PageImage, ParsedDocument
from eulen.knowledge.ingestion.pipeline import (
    ExtractionCancelledError,
    ExtractionInterruptedError,
    Pipeline,
)
from eulen.knowledge.ingestion.plain import CitationParser, SpreadsheetParser, TextParser
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.staging import reading_for, staged_key
from eulen.knowledge.ingestion.structural import DoclingParser
from eulen.knowledge.ingestion.upload import (
    IngestErrorReason,
    ObjectNotUploadedError,
    UploadIngestor,
    UploadJob,
    UploadSubject,
)
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusChunkEmbedding,
    CorpusDocument,
    DocumentKind,
)
from tests.conftest import CATALOGUED_CHAT_MODEL, until_waiting_on_a_lock
from tests.eulen.knowledge.ingestion.conftest import (
    born_digital_pdf,
    docx,
    imageless_pdf,
    png,
    require_docling_models,
)
from tests.eulen.knowledge.ingestion.test_pipeline import CountingOcr

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TEXT = "text/plain"

LINES = [
    "Cell Structure and Function",
    "The mitochondrion is the site of oxidative phosphorylation in eukaryotic",
    "cells. Chloroplasts capture light energy and convert it into chemical",
    "energy stored as carbohydrate, which the cell later respires.",
]


class FakeStorage:
    """An in-memory object store, standing in for §4.3's bucket.

    A double for *storage*, not for the pipeline: what this module measures is what the job
    does with what it finds, and a real R2 bucket would answer the same questions across a
    network for no additional confidence. `tests/eulen/data/test_objects.py` exercises the
    real client.
    """

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects = dict(objects or {})
        self.written: list[str] = []

    def is_configured(self) -> bool:
        return True

    async def exists(self, key: str) -> bool:
        return key in self.objects

    async def get(self, key: str) -> bytes:
        return self.objects[key]

    async def put(self, prefix: Any, data: bytes, *, content_type: str) -> str:
        return self.put_here(prefix, data, content_type=content_type)

    def put_here(self, prefix: Any, data: bytes, *, content_type: str) -> str:
        key = f"{prefix.value}{sha256_digest(data)}"
        self.objects[key] = data
        self.written.append(key)
        return key

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)


def _pipeline() -> Pipeline:
    # The parser every upload read in this module goes through. Docling resolves its weights
    # from Hugging Face the first time a PDF reaches it, so the machine's copy of them is an
    # asset this module has to ask for before the pipeline is built.
    require_docling_models()
    structural = DoclingParser()
    return Pipeline(
        parsers={
            IngestionRoute.PAGED: structural,
            IngestionRoute.STRUCTURAL: structural,
            IngestionRoute.SPREADSHEET: SpreadsheetParser(),
            IngestionRoute.TEXT: TextParser(),
            IngestionRoute.CITATION: CitationParser(),
        }
    )


@pytest.fixture
async def student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email="ingest@example.edu.jo", email_verified_at=datetime.now(UTC))
        session.add(user)
        await session.flush()
        return user.id


def _metering(settings: Any, redis: RedisConnection, database: Database) -> CreditService:
    import httpx2

    return CreditService(
        settings,
        BucketEngine(redis),
        build_cost_ledger_stream(settings, httpx2.AsyncClient()),
        database=database,
        overage_purchasable=False,
    )


@pytest.fixture
def metering(database_settings: Any, redis: RedisConnection, database: Database) -> CreditService:
    """The real metering service, so a release goes through the real bucket engine."""
    return _metering(database_settings, redis, database)


def _ingestor(
    database: Database,
    storage: FakeStorage,
    metering: CreditService,
    *,
    pipeline: Pipeline | None = None,
) -> AttachmentIngestor:
    import httpx2

    resolved = pipeline if pipeline is not None else _pipeline()
    return AttachmentIngestor(
        database=database,
        storage=storage,  # type: ignore[arg-type]
        pipeline=resolved,
        grobid=GrobidClient(None, httpx2.AsyncClient(), timeout_seconds=1.0),
        metering=UploadMetering(
            credits=metering,
            database=database,
            ocr_engine=resolved.ocr_engine_name,
            transcription_model=None,
        ),
        english_configuration="english",
        arabic_configuration="arabic",
    )


async def _attachment(
    database: Database,
    student: uuid.UUID,
    data: bytes,
    *,
    mime: str = PDF,
    filename: str = "lecture-07-slides.pdf",
    digest: str | None = None,
) -> tuple[uuid.UUID, str]:
    """An `attachments` row in the state `POST /v1/attachments` leaves it in, and where the
    student's own copy of the file is sent."""
    resolved = digest if digest is not None else sha256_digest(data)
    identifier = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Attachment(
                id=identifier,
                owner_user_id=student,
                filename=filename,
                storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, resolved),
                mime=mime,
                bytes=len(data),
                sha256=resolved,
                ingest_status=IngestStatus.PENDING,
            )
        )
    return identifier, staged_key(identifier)


# ------------------------------------------------------------------- the happy path ---


async def test_an_upload_becomes_citable_chunks(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document)
    storage = FakeStorage({key: document})

    result = await _ingestor(database, storage, metering).run(identifier, language="en")

    assert result.status is IngestStatus.READY
    assert result.chunks > 0
    assert result.ocr_pages == 0
    # Kept under its content address once it was seen to be what it was declared to be.
    kept = content_addressed_key(StoragePrefix.ATTACHMENT, sha256_digest(document))
    assert storage.objects[kept] == document

    async with database.session() as session:
        stored = await session.get(Attachment, identifier)
        corpus_document = await session.get(CorpusDocument, identifier)
        chunks = list(
            (
                await session.execute(
                    select(CorpusChunk).where(CorpusChunk.document_id == identifier)
                )
            ).scalars()
        )

    assert stored is not None and stored.ingest_status is IngestStatus.READY
    assert stored.ingest_engine == "docling"
    assert stored.page_count == 1
    assert stored.ingested_at is not None

    assert corpus_document is not None
    assert corpus_document.kind is DocumentKind.USER_UPLOAD
    assert corpus_document.owner_user_id == student
    assert corpus_document.content_sha256 == sha256_digest(document)

    assert chunks
    assert all(chunk.page == 1 and chunk.bbox is not None for chunk in chunks)
    assert all(chunk.search_vector is not None for chunk in chunks)


async def test_an_upload_keeps_the_dois_its_opening_pages_print_and_tells_nobody(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only a PDF's, and on the student's own document alone (§32.167)."""

    async def refused(*_: object, **__: object) -> None:
        raise AssertionError("reading a student's file must ask nobody")

    monkeypatch.setattr(httpx2.AsyncClient, "send", refused)
    caplog.set_level(logging.DEBUG)
    kept = {}
    for name, mime, data in (
        ("paper.pdf", PDF, born_digital_pdf([*LINES, "https://doi.org/10.5555/the.paper"])),
        ("notes.txt", TEXT, b"I read https://doi.org/10.5555/the.paper today, and it was good."),
    ):
        identifier, key = await _attachment(database, student, data, mime=mime, filename=name)
        await _ingestor(database, FakeStorage({key: data}), metering).run(identifier)
        async with database.session() as session:
            kept[name] = (await session.get_one(CorpusDocument, identifier)).stated_dois

    assert kept == {"paper.pdf": ["10.5555/the.paper"], "notes.txt": []}
    assert not [each for each in caplog.records if "the.paper" in str(vars(each))]
    async with database.session() as session:
        assert (await session.scalars(select(SourceRecord))).all() == []
        events = (await session.scalars(select(OutboundEvent))).all()
    assert not [each for each in events if "the.paper" in str(vars(each))]


async def test_the_corpus_document_takes_the_attachments_own_id(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """What makes §10.6's per-turn scope resolve without a lookup table.

    `knowledge/library.py` treats an attachment id as the document it was ingested into —
    "the resolution is the identity function today because Phase 9's ingestion is what creates
    the mapping". This is that phase, honouring it.
    """
    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document)

    await _ingestor(database, FakeStorage({key: document}), metering).run(identifier, language="en")

    async with database.session() as session:
        assert await session.get(CorpusDocument, identifier) is not None


async def test_a_students_own_upload_is_immediately_reachable(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§10.3.1's licence gate governs *textbooks*.

    A student's own file needs clearance from nobody, and leaving the column null would make
    an upload invisible to the student who uploaded it — the same reasoning
    `external/materialise.py` records for an open-access abstract.
    """
    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document)

    await _ingestor(database, FakeStorage({key: document}), metering).run(identifier, language="en")

    async with database.session() as session:
        stored = await session.get(CorpusDocument, identifier)

    assert stored is not None
    assert stored.licence_cleared_at is not None


async def test_the_document_is_titled_by_the_students_own_filename(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """A citation to an upload has to be recognisable to the person who uploaded it.

    A title lifted from the first line of the parse would name the file something they never
    called it.
    """
    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document, filename="week-3-genetics.pdf")

    await _ingestor(database, FakeStorage({key: document}), metering).run(identifier)

    async with database.session() as session:
        stored = await session.get(CorpusDocument, identifier)

    assert stored is not None
    assert stored.title == "week-3-genetics.pdf"


async def test_the_document_takes_the_name_its_file_was_given_while_it_was_read(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """A program that sends the same bytes again names its file anew (§16.7), at any moment."""
    notes = b"One cell becomes two, and then each half grows again."
    identifier, key = await _attachment(
        database, student, notes, mime="text/plain", filename="first.txt"
    )

    class Renaming(FakeStorage):
        async def get(self, key: str) -> bytes:
            async with database.session() as session:
                row = await session.get_one(Attachment, identifier)
                assert row.ingest_status is IngestStatus.PROCESSING
                row.filename = f"{'n' * 240}.txt"
            return await super().get(key)

    pipeline = Pipeline(parsers={IngestionRoute.TEXT: TextParser()})
    ingestor = _ingestor(database, Renaming({key: notes}), metering, pipeline=pipeline)
    assert (await ingestor.run(identifier)).status is IngestStatus.READY

    async with database.session() as session:
        assert (await session.get_one(CorpusDocument, identifier)).title == "n" * 200


async def test_an_unpaginated_upload_carries_no_page_or_rectangle(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """A DOCX has no page 3, and `corpus_chunks`' check constraint holds the pair together."""
    document = docx(["Chloroplasts capture light energy and convert it into carbohydrate."])
    identifier, key = await _attachment(
        database, student, document, mime=DOCX, filename="notes.docx"
    )

    await _ingestor(database, FakeStorage({key: document}), metering).run(identifier)

    async with database.session() as session:
        chunks = list(
            (
                await session.execute(
                    select(CorpusChunk).where(CorpusChunk.document_id == identifier)
                )
            ).scalars()
        )

    assert chunks
    assert all(chunk.page is None and chunk.bbox is None for chunk in chunks)


async def test_an_upload_records_each_of_its_pages_and_an_unpaginated_one_none(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§32.92: a row per page of a paginated source, written with its chunks; a Word file has no
    pages and no rows, which is not the same as a document nobody recorded."""
    from eulen.knowledge.ingestion import pages

    paged = born_digital_pdf(LINES, pages=2)
    paged_id, paged_key = await _attachment(database, student, paged)
    word = docx(["Chloroplasts capture light energy and convert it into carbohydrate."])
    word_id, word_key = await _attachment(database, student, word, mime=DOCX, filename="notes.docx")
    storage = FakeStorage({paged_key: paged, word_key: word})

    await _ingestor(database, storage, metering).run(paged_id, language="en")
    await _ingestor(database, storage, metering).run(word_id)

    async with database.session() as session:
        recorded = await pages.read(session, paged_id)
        unpaginated = await pages.read(session, word_id)
    assert [(row.page, row.from_ocr, row.quality_flags) for row in recorded] == [
        (1, False, []),
        (2, False, []),
    ]
    assert all(row.character_count > 0 for row in recorded)
    assert unpaginated == []


async def test_a_born_digital_upload_stores_no_page_images(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """A student's own file *is* served back to them, so `@anaralabs/lector` renders the
    highlight from the object they already own — and rendering every page would be paying for
    an image nothing draws (§4.3)."""
    document = born_digital_pdf(LINES, pages=3)
    identifier, key = await _attachment(database, student, document)
    storage = FakeStorage({key: document})

    await _ingestor(database, storage, metering).run(identifier, language="en")

    assert [written for written in storage.written if written.startswith("page/")] == []


# ------------------------------------------------------------------- the re-check ---


async def test_a_type_mismatch_is_refused_on_the_bytes_that_landed(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§7.6's magic-byte re-validation, at the only point it can happen.

    A presigned upload means the API never saw the bytes; the row says `application/pdf` and
    a PNG arrived.
    """
    document = png()
    identifier, key = await _attachment(database, student, document, mime=PDF)

    result = await _ingestor(database, FakeStorage({key: document}), metering).run(identifier)

    assert result.status is IngestStatus.FAILED
    assert result.error_reason == IngestErrorReason.TYPE_REJECTED

    async with database.session() as session:
        assert await session.get(CorpusDocument, identifier) is None


async def test_bytes_that_are_not_the_ones_declared_never_reach_the_shared_copy(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """The client's digest is a claim about the bytes, checked against the bytes.

    An object under its content address belongs to everyone who uploaded that file (§32.22). A
    student who declares its digest and sends something else must neither replace it nor leave
    those bytes waiting, where a later upload of the real file would be told it had arrived.
    """
    document = born_digital_pdf(LINES)
    shared = content_addressed_key(StoragePrefix.ATTACHMENT, sha256_digest(document))
    identifier, sent = await _attachment(database, student, document)
    storage = FakeStorage({shared: document, sent: document[:-1] + b"!"})

    result = await _ingestor(database, storage, metering).run(identifier)

    assert result.status is IngestStatus.FAILED
    assert result.error_reason == IngestErrorReason.DIGEST_MISMATCH
    assert storage.objects == {shared: document}


async def test_a_file_with_nothing_in_it_is_reported_as_having_no_content(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """A real document with nothing quotable is a different fact from a parse that failed."""
    identifier, key = await _attachment(
        database, student, b"   \n  ", mime=TEXT, filename="empty.txt"
    )

    result = await _ingestor(database, FakeStorage({key: b"   \n  "}), metering).run(identifier)

    assert result.status is IngestStatus.FAILED
    assert result.error_reason == IngestErrorReason.NO_CONTENT


async def test_a_picture_with_no_words_in_it_is_ready_to_be_shown(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """The model is shown an attached image as its pixels (§7.7), so a diagram or a photograph
    with nothing to quote is still a picture to ask about, not an empty file."""

    class Wordless(CountingOcr):
        def recognise(
            self, images: Sequence[PageImage], *, language: str | None = None
        ) -> ParsedDocument:
            read = super().recognise(images, language=language)
            return replace(read, pages=tuple(replace(page, blocks=()) for page in read.pages))

    engine = Wordless()
    picture = png(1200, 900)
    identifier, key = await _attachment(
        database, student, picture, mime="image/png", filename="heart.png"
    )
    pipeline = Pipeline(parsers={IngestionRoute.IMAGE: OcrParser(engine)}, ocr_engine=engine)

    result = await _ingestor(
        database, FakeStorage({key: picture}), metering, pipeline=pipeline
    ).run(identifier)

    assert engine.calls == 1
    assert (result.status, result.chunks) == (IngestStatus.READY, 0)


PAGE_CREDITS = Decimal(10)
"""What one page costs a student."""


class _BrokenOcr(CountingOcr):
    """The billed engine, reading `reads` images and then failing every one it is given."""

    def __init__(self, *, reads: int = 0) -> None:
        super().__init__()
        self.reads = reads

    @property
    def name(self) -> str:
        return AZURE_DOCUMENT_INTELLIGENCE_ENGINE

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        read = super().recognise(images, language=language)
        if self.calls > self.reads:
            raise DocumentParseError(self.name, "HttpResponseError (503)", estimated_units=1)
        return replace(read, engine=self.name)


def _image_pipeline(engine: CountingOcr) -> Pipeline:
    return Pipeline(parsers={IngestionRoute.IMAGE: OcrParser(engine)}, ocr_engine=engine)


async def test_a_picture_whose_text_could_not_be_read_is_ready_to_be_shown(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """The model reads the pixels (§7.7), so no failure of text recognition keeps a picture from
    it. Nothing was read, so the student is charged nothing; what the failed attempt may have
    cost stays on the ledger as Eulen's (§32.110)."""
    picture = png(1200, 900)
    identifier, key = await _attachment(
        database, student, picture, mime="image/png", filename="heart.png"
    )
    storage = FakeStorage({key: picture})
    ingestor = _ingestor(database, storage, metering, pipeline=_image_pipeline(_BrokenOcr()))
    _, reservation = await _admitted(database, metering, student)

    state = await UploadJob(ingestor=ingestor.core, database=database).run(
        identifier,
        reservation.id,
        language="en",
        waited=0,
        final_attempt=False,
        requeue=_never_requeued,
    )

    assert state == "ready"
    async with database.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None
        assert (row.ingest_status, row.error_reason) == (IngestStatus.READY, None)
        assert (row.ingest_engine, row.page_count) == ("", 1)
        assert row.storage_key in storage.objects
    entry = await _ledger_entry(database, reservation.id)
    assert entry.charged_credits == Decimal(0)
    assert await _read_pages(database, reservation.id) == {Attribution.PLATFORM: 1}


async def test_a_picture_shown_without_the_text_an_earlier_run_lost_is_charged_nothing(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first run read the page and died before writing it; the next finds the service down. The
    student has no text for the page that was bought, so it is not theirs to pay for."""
    picture = png(1200, 900)
    identifier, key = await _attachment(
        database, student, picture, mime="image/png", filename="heart.png"
    )
    ingestor = _ingestor(
        database,
        FakeStorage({key: picture}),
        metering,
        pipeline=_image_pipeline(_BrokenOcr(reads=1)),
    )
    _, reservation = await _admitted(database, metering, student)
    job = UploadJob(ingestor=ingestor.core, database=database)

    async def lost(*_: Any, **__: Any) -> bool:
        raise OSError("the database went away")

    with monkeypatch.context() as patched:
        patched.setattr(UploadIngestor, "_write", lost)
        with pytest.raises(OSError, match="went away"):
            await job.run(
                identifier,
                reservation.id,
                language="en",
                waited=0,
                final_attempt=False,
                requeue=_never_requeued,
            )
    assert await _read_pages(database, reservation.id) == {Attribution.STUDENT: 1}

    state = await job.run(
        identifier,
        reservation.id,
        language="en",
        waited=0,
        final_attempt=False,
        requeue=_never_requeued,
    )

    assert state == "ready"
    entry = await _ledger_entry(database, reservation.id)
    assert entry.charged_credits == Decimal(0)
    assert await _read_pages(database, reservation.id) == {Attribution.PLATFORM: 2}


async def test_a_picture_is_shown_while_the_text_service_is_past_its_daily_ceiling(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The spend fuse stops the reading (§18.9), and a picture does not need it."""
    engine = _BrokenOcr(reads=1)
    picture = png(1200, 900)
    identifier, key = await _attachment(
        database, student, picture, mime="image/png", filename="heart.png"
    )
    ingestor = _ingestor(
        database, FakeStorage({key: picture}), metering, pipeline=_image_pipeline(engine)
    )
    subscription, reservation = await _admitted(database, metering, student)

    async def closed(*_: Any) -> bool:
        return True

    monkeypatch.setattr(metering.fuse, "closed", closed)
    result = await ingestor.run(identifier, subscription=subscription, reservation=reservation)

    assert (result.status, result.chunks) == (IngestStatus.READY, 0)
    assert engine.calls == 0


class _Overlapping(AttachmentStore):
    """The store as a run that had claimed the upload before another finished it sees it."""

    def __init__(self, database: Database, subject: UploadSubject) -> None:
        super().__init__(database)
        self.subject = subject

    async def claim(self, subject_id: uuid.UUID, action: uuid.UUID | None) -> UploadSubject:
        return self.subject


async def _run(ingestor: UploadIngestor, identifier: uuid.UUID, reservation: Reservation) -> str:
    return await UploadJob(ingestor=ingestor, database=ingestor.database).run(
        identifier,
        reservation.id,
        language="en",
        waited=0,
        final_attempt=True,
        requeue=_never_requeued,
    )


async def _picture_state(
    database: Database, identifier: uuid.UUID
) -> tuple[IngestStatus, str | None, str | None, int]:
    """The row's status and engine, the document's engine, and how many chunks stand."""
    async with database.session() as session:
        row = await session.get(Attachment, identifier)
        document = await session.get(CorpusDocument, identifier)
        assert row is not None and document is not None
        chunks = await session.execute(
            select(CorpusChunk.id).where(
                CorpusChunk.document_id == identifier, CorpusChunk.superseded_at.is_(None)
            )
        )
        return row.ingest_status, row.ingest_engine, document.parse_engine, len(chunks.all())


@pytest.mark.parametrize("marked", [True, False], ids=["ready", "written-not-yet-ready"])
async def test_a_reading_that_failed_never_replaces_one_that_did_not(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
    marked: bool,
) -> None:
    """Two runs of one upload overlap; the first reads the picture and the second cannot. What was
    read stands, wherever the first had got to, and only the page that was read is paid for."""
    picture = png(1200, 900)
    identifier, key = await _attachment(
        database, student, picture, mime="image/png", filename="heart.png"
    )
    storage = FakeStorage({key: picture})
    reads = _ingestor(
        database, storage, metering, pipeline=_image_pipeline(_BrokenOcr(reads=1))
    ).core
    fails = _ingestor(database, storage, metering, pipeline=_image_pipeline(_BrokenOcr())).core
    subject = await fails.store.claim(identifier, None)
    assert isinstance(subject, UploadSubject)
    subscription, first = await _admitted(database, metering, student)
    _, second = await _admitted(database, metering, student)

    if marked:
        assert await _run(reads, identifier, first) == "ready"
    else:

        async def lost(*_: Any) -> None:
            raise OSError("the database went away")

        with monkeypatch.context() as patched:
            patched.setattr(AttachmentStore, "mark_ready", lost)
            with pytest.raises(OSError, match="went away"):
                await reads.run(
                    identifier,
                    subscription=subscription,
                    reservation=first,
                )
    storage.objects[key] = picture
    late = replace(fails, store=_Overlapping(database, subject))
    assert await _run(late, identifier, second) == "ready"

    engine = AZURE_DOCUMENT_INTELLIGENCE_ENGINE
    assert await _picture_state(database, identifier) == (IngestStatus.READY, engine, engine, 1)
    entry = await _ledger_entry(database, second.id)
    assert entry.charged_credits == Decimal(0)
    assert Attribution.STUDENT not in await _read_pages(database, second.id)

    # A run that wrote its blank before the other wrote its text says so last, and changes nothing.
    blank = late.pipeline.unread_picture(picture, declared_mime="image/png")
    await fails.store.mark_ready(identifier, blank, None)
    assert (await _picture_state(database, identifier))[1] == engine


async def _unread(
    database: Database, metering: CreditService, student: uuid.UUID
) -> tuple[uuid.UUID, FakeStorage]:
    """A picture shown without its text."""
    picture = png(1200, 900)
    identifier, key = await _attachment(
        database, student, picture, mime="image/png", filename="heart.png"
    )
    storage = FakeStorage({key: picture})
    broken = _ingestor(database, storage, metering, pipeline=_image_pipeline(_BrokenOcr())).core
    _, reservation = await _admitted(database, metering, student)
    assert await _run(broken, identifier, reservation) == "ready"
    assert key not in storage.objects
    return identifier, storage


async def _sent_again(
    database: Database, metering: CreditService, student: uuid.UUID, identifier: uuid.UUID
) -> tuple[Subscription, Reservation]:
    """What `attachment_router` does when an unread picture is sent again."""
    subscription, reservation = await _admitted(database, metering, student)
    async with database.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None
        row.read_again(reservation.id)
    return subscription, reservation


@pytest.mark.parametrize("closed", [False, True], ids=["still-open", "closed"])
async def test_only_the_run_a_picture_was_sent_again_for_reads_it_and_is_paid(
    database: Database, student: uuid.UUID, metering: CreditService, closed: bool
) -> None:
    """The first run's worker died once the picture was ready, and the student sent it again. The
    first job, delivered again meanwhile, reads nothing, charges nothing, and does not let another
    reading start by ending one that is not its own."""
    picture = png(1200, 900)
    identifier, key = await _attachment(
        database, student, picture, mime="image/png", filename="heart.png"
    )
    storage = FakeStorage({key: picture})
    failing = _ingestor(database, storage, metering, pipeline=_image_pipeline(_BrokenOcr())).core
    subscription, first = await _admitted(database, metering, student)
    await failing.run(identifier, subscription=subscription, reservation=first)
    if closed:
        await failing.metering.close(subscription, first, succeeded=False)
    _, second = await _sent_again(database, metering, student, identifier)
    async with database.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None
        reading = row.ingest_engine
    engine = _BrokenOcr(reads=9)
    ingestor = _ingestor(database, storage, metering, pipeline=_image_pipeline(engine)).core

    assert await _run(ingestor, identifier, first) == "ready"

    assert engine.calls == 0
    assert (await _picture_state(database, identifier))[:2] == (IngestStatus.READY, reading)
    assert (await _ledger_entry(database, first.id)).charged_credits == Decimal(0)

    assert await _run(ingestor, identifier, second) == "ready"
    assert await _run(ingestor, identifier, first) == "ready"

    name = AZURE_DOCUMENT_INTELLIGENCE_ENGINE
    assert await _picture_state(database, identifier) == (IngestStatus.READY, name, name, 1)
    assert engine.calls == 1
    assert (await _ledger_entry(database, first.id)).charged_credits == Decimal(0)
    assert (await _ledger_entry(database, second.id)).charged_credits == PAGE_CREDITS


async def test_a_late_answer_that_a_picture_could_not_be_read_does_not_end_another_reading(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    identifier, storage = await _unread(database, metering, student)
    ingestor = _ingestor(database, storage, metering, pipeline=_image_pipeline(_BrokenOcr())).core
    _, second = await _sent_again(database, metering, student, identifier)
    before = await _picture_state(database, identifier)
    blank = ingestor.pipeline.unread_picture(png(1200, 900), declared_mime="image/png")

    await ingestor.store.mark_ready(identifier, blank, uuid.uuid4())
    assert await _picture_state(database, identifier) == before

    await ingestor.store.mark_ready(identifier, blank, second.id)
    assert (await _picture_state(database, identifier))[1] == ""


@pytest.mark.parametrize("lost", ["mark_ready", "close"])
async def test_a_second_reading_tried_again_is_charged_once(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
    lost: str,
) -> None:
    """Its worker died after its text was written, before it was marked ready or before it was
    charged. The same job, delivered again, charges the page the student has the text of."""
    identifier, storage = await _unread(database, metering, student)
    engine = _BrokenOcr(reads=9)
    ingestor = _ingestor(database, storage, metering, pipeline=_image_pipeline(engine)).core
    subscription, second = await _sent_again(database, metering, student, identifier)

    async def broken(*_: Any, **__: Any) -> None:
        raise OSError("the database went away")

    with monkeypatch.context() as patched:
        if lost == "mark_ready":
            patched.setattr(AttachmentStore, "mark_ready", broken)
            with pytest.raises(OSError, match="went away"):
                await ingestor.run(identifier, subscription=subscription, reservation=second)
        else:
            await ingestor.run(identifier, subscription=subscription, reservation=second)

    assert await _run(ingestor, identifier, second) == "ready"
    assert await _run(ingestor, identifier, second) == "ready"

    name = AZURE_DOCUMENT_INTELLIGENCE_ENGINE
    assert await _picture_state(database, identifier) == (IngestStatus.READY, name, name, 1)
    assert (await _ledger_entry(database, second.id)).charged_credits == PAGE_CREDITS


async def test_a_picture_sent_again_is_read_from_the_copy_already_stored(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """Once the service is back, its text joins the picture under the same id, paid for once."""
    identifier, storage = await _unread(database, metering, student)
    engine = _BrokenOcr(reads=1)
    ingestor = _ingestor(database, storage, metering, pipeline=_image_pipeline(engine)).core
    _, reservation = await _sent_again(database, metering, student, identifier)

    assert await _run(ingestor, identifier, reservation) == "ready"

    name = AZURE_DOCUMENT_INTELLIGENCE_ENGINE
    assert await _picture_state(database, identifier) == (IngestStatus.READY, name, name, 1)
    assert await _read_pages(database, reservation.id) == {Attribution.STUDENT: 1}
    _, again = await _admitted(database, metering, student)
    assert await _run(ingestor, identifier, again) == "ready"
    assert engine.calls == 1
    assert (await _ledger_entry(database, again.id)).charged_credits == Decimal(0)


@pytest.mark.parametrize("defect", [False, True], ids=["service-down", "defect"])
async def test_a_picture_sent_again_that_still_cannot_be_read_stays_as_it_was(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
    defect: bool,
) -> None:
    """Shown throughout, charged nothing, and readable again the next time it is sent."""
    identifier, storage = await _unread(database, metering, student)
    ingestor = _ingestor(database, storage, metering, pipeline=_image_pipeline(_BrokenOcr())).core
    _, reservation = await _sent_again(database, metering, student, identifier)

    if defect:

        async def broken(*_: Any, **__: Any) -> None:
            raise OSError("the database went away")

        monkeypatch.setattr(UploadIngestor, "_write", broken)
        with pytest.raises(OSError, match="went away"):
            await _run(ingestor, identifier, reservation)
    else:
        assert await _run(ingestor, identifier, reservation) == "ready"

    assert await _picture_state(database, identifier) == (IngestStatus.READY, "", "", 0)
    assert (await _ledger_entry(database, reservation.id)).charged_credits == Decimal(0)


async def test_a_second_reading_whose_worker_died_is_let_go_by_the_sweep(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    identifier, _ = await _unread(database, metering, student)
    await _sent_again(database, metering, student, identifier)
    now = datetime.now(UTC)

    async with database.session() as session:
        ended = await AttachmentStore(database).end_stalled(
            session, cutoff=now + timedelta(hours=1), now=now
        )

    assert ended == 0
    assert (await _picture_state(database, identifier))[:2] == (IngestStatus.READY, "")


@pytest.mark.parametrize("read", [True, False], ids=["read", "unread"])
async def test_an_upload_finished_before_its_account_was_shut_out_is_charged_only_if_read(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
    read: bool,
) -> None:
    """The run that finished it died before closing its action, and the next may not start. A
    page an earlier run bought is the student's where it gave them its text, and not otherwise."""
    picture = png(1200, 900)
    identifier, key = await _attachment(
        database, student, picture, mime="image/png", filename="heart.png"
    )
    storage = FakeStorage({key: picture})
    subscription, reservation = await _admitted(database, metering, student)
    engine = _BrokenOcr(reads=1)
    ingestor = _ingestor(database, storage, metering, pipeline=_image_pipeline(engine)).core
    if not read:

        async def lost(*_: Any, **__: Any) -> bool:
            raise OSError("the database went away")

        with monkeypatch.context() as patched:
            patched.setattr(UploadIngestor, "_write", lost)
            with pytest.raises(OSError, match="went away"):
                await ingestor.run(identifier, subscription=subscription, reservation=reservation)
    await ingestor.run(identifier, subscription=subscription, reservation=reservation)

    async def shut_out(*_: Any) -> bool:
        return False

    monkeypatch.setattr(upload, "admitted", shut_out)
    assert await _run(ingestor, identifier, reservation) == "ready"

    entry = await _ledger_entry(database, reservation.id)
    assert (entry.charged_credits != Decimal(0)) is read


@pytest.mark.parametrize("shut_out", [False, True], ids=["admitted", "shut-out"])
async def test_a_job_whose_upload_is_read_for_another_action_leaves_it_and_closes_its_own(
    database: Database, student: uuid.UUID, metering: CreditService, shut_out: bool
) -> None:
    """The upload was sent again after the job had begun, or after a release that recorded no
    action. The job neither reads the file nor ends the reading, and is paid nothing for it."""
    picture = png(1200, 900)
    identifier, key = await _attachment(
        database, student, picture, mime="image/png", filename="heart.png"
    )
    engine = _BrokenOcr(reads=9)
    storage = FakeStorage({key: picture})
    ingestor = _ingestor(database, storage, metering, pipeline=_image_pipeline(engine)).core
    _, first = await _admitted(database, metering, student)
    _, second = await _admitted(database, metering, student)
    async with database.session() as session:
        row = await session.get(Attachment, identifier)
        user = await session.get(User, student)
        assert row is not None and user is not None
        row.ingest_engine = reading_for(second.id)
        if shut_out:
            user.suspended_at = datetime.now(UTC)

    assert await _run(ingestor, identifier, first) == "failed"

    async with database.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None
        assert (row.ingest_status, row.error_reason) == (IngestStatus.PENDING, None)
    assert engine.calls == 0
    assert key in storage.objects
    assert (await _ledger_entry(database, first.id)).status is LedgerStatus.RELEASED
    assert (await _ledger_entry(database, second.id)).status is LedgerStatus.RESERVED


@pytest.mark.parametrize(
    ("status", "reason", "left"),
    [
        (
            IngestStatus.FAILED,
            IngestErrorReason.INSUFFICIENT_CREDITS,
            IngestErrorReason.INSUFFICIENT_CREDITS,
        ),
        (IngestStatus.PENDING, None, IngestErrorReason.INTERRUPTED),
        (IngestStatus.PROCESSING, None, IngestErrorReason.INTERRUPTED),
    ],
)
async def test_a_job_whose_action_is_closed_never_replaces_the_reason_an_upload_failed_for(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    status: IngestStatus,
    reason: str | None,
    left: str,
) -> None:
    """A finished job can be delivered again. The student is still told what stopped their file;
    only an upload that nothing has ended yet ends as interrupted."""
    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document)
    ingestor = _ingestor(database, FakeStorage({key: document}), metering).core
    subscription, reservation = await _admitted(database, metering, student)
    async with database.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None
        row.ingest_engine = reading_for(reservation.id)
        row.ingest_status, row.error_reason = status, reason
    await ingestor.metering.close(subscription, reservation, succeeded=False)

    assert await _run(ingestor, identifier, reservation) == "failed"

    async with database.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None
        assert (row.ingest_status, row.error_reason) == (IngestStatus.FAILED, left)


async def test_a_job_delivered_again_never_takes_back_an_attachment_becoming_ready(
    database: Database, student: uuid.UUID
) -> None:
    """It asks about the attachment while the run that read it is marking it ready. It waits for
    that, and finds it ready."""
    identifier, _ = await _attachment(database, student, born_digital_pdf(LINES))

    async with database.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None
        row.ingest_status, row.ingest_engine = IngestStatus.READY, "docling"
        await session.flush()
        claiming = asyncio.create_task(AttachmentStore(database).claim(identifier, uuid.uuid4()))
        await until_waiting_on_a_lock(database)

    assert await claiming == upload.UploadOutcome(ready=True, engine="docling")
    async with database.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None and row.ingest_status is IngestStatus.READY


async def test_a_picture_there_is_no_room_to_read_is_still_shown(
    database: Database, student: uuid.UUID, database_settings: Any, redis: RedisConnection
) -> None:
    """The cost ceiling keeps its text from being bought (§32.108). Showing it needs none."""
    served = database_settings.model_copy(update={"inference_model": CATALOGUED_CHAT_MODEL})
    metering = _metering(served, redis, database)
    engine = _BrokenOcr(reads=1)
    picture = png(1200, 900)
    identifier, key = await _attachment(
        database, student, picture, mime="image/png", filename="heart.png"
    )
    ingestor = _ingestor(
        database, FakeStorage({key: picture}), metering, pipeline=_image_pipeline(engine)
    ).core
    subscription, reservation = await _admitted(database, metering, student)
    clearance = await metering.open_call(
        subscription,
        reservation_id=reservation.id,
        bound=Decimal(745),  # Idle's whole cost ceiling is 750, and a page is 10
        absorbed=False,
        now=datetime.now(UTC),
        exposure=uuid.uuid4(),
    )
    assert clearance.allowed

    assert await _run(ingestor, identifier, reservation) == "ready"

    assert engine.calls == 0
    assert await _read_pages(database, reservation.id) == {}


async def test_a_picture_that_cannot_be_decoded_still_fails(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """There are no pixels to show, so it is not called ready."""
    broken = png(1200, 900)[:60]
    identifier, key = await _attachment(
        database, student, broken, mime="image/png", filename="heart.png"
    )

    result = await _ingestor(
        database, FakeStorage({key: broken}), metering, pipeline=_image_pipeline(_BrokenOcr())
    ).run(identifier)

    assert result.status is IngestStatus.FAILED
    assert result.error_reason == IngestErrorReason.PARSE_FAILED


async def test_a_scan_whose_pages_could_not_be_read_still_fails(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """Nothing carries a scanned PDF's pixels to the model, so it may not be called read."""
    document = imageless_pdf(1)
    identifier, key = await _attachment(database, student, document)

    result = await _ingestor(
        database,
        FakeStorage({key: document}),
        metering,
        pipeline=_billed_pipeline(_BrokenOcr()),
    ).run(identifier)

    assert result.status is IngestStatus.FAILED
    assert result.error_reason == IngestErrorReason.PARSE_FAILED


async def _never_requeued(waited: int, delay: float) -> None:
    raise AssertionError("the upload had arrived")


async def test_an_absent_object_raises_so_the_job_looks_again(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """A student uploading a 200 MB recording over a slow link is the ordinary case.

    Raising rather than recording a failure is what lets the job schedule another look
    (`upload_wait_delay`); the terminal state is written only once the grace period is spent.
    """
    document = born_digital_pdf(LINES)
    identifier, _ = await _attachment(database, student, document)

    with pytest.raises(ObjectNotUploadedError):
        await _ingestor(database, FakeStorage(), metering).run(identifier)

    async with database.session() as session:
        stored = await session.get(Attachment, identifier)

    assert stored is not None
    assert stored.ingest_status is IngestStatus.PROCESSING


async def test_an_attachment_that_does_not_exist_is_not_an_error(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    result = await _ingestor(database, FakeStorage(), metering).run(uuid.uuid4())

    assert result.status is IngestStatus.FAILED


# ---------------------------------------------------------------------- idempotency ---


async def test_a_second_run_over_a_ready_attachment_changes_nothing(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§24.3 assumes at-least-once execution, so a retry of a completed job must be a no-op
    rather than a second corpus document."""
    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document)
    ingestor = _ingestor(database, FakeStorage({key: document}), metering)

    first = await ingestor.run(identifier, language="en")
    second = await ingestor.run(identifier, language="en")

    assert first.status is second.status is IngestStatus.READY
    assert second.chunks == 0  # nothing was written the second time

    async with database.session() as session:
        chunks = list(
            (
                await session.execute(
                    select(CorpusChunk.id).where(CorpusChunk.document_id == identifier)
                )
            ).scalars()
        )

    assert len(chunks) == first.chunks


async def test_a_re_run_after_a_failure_replaces_rather_than_appends(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """Appending would leave the previous run's chunks citable beside this run's, and a
    citation resolving to a paragraph the document no longer contains is exactly what §10.12
    exists to prevent."""
    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document)
    storage = FakeStorage({key: document})
    ingestor = _ingestor(database, storage, metering)

    first = await ingestor.run(identifier, language="en")

    async with database.session() as session:
        stored = await session.get(Attachment, identifier)
        assert stored is not None
        stored.ingest_status = IngestStatus.PENDING

    await ingestor.run(identifier, language="en")

    async with database.session() as session:
        chunks = (
            await session.execute(
                select(CorpusChunk.id, CorpusChunk.superseded_at).where(
                    CorpusChunk.document_id == identifier
                )
            )
        ).all()

    # The re-run's chunks are the current ones; the first run's are retired rather than
    # deleted (`knowledge/lifecycle.py`), so "replaces rather than appends" is now a
    # statement about the *current* set. An attachment reaches this path only before it is
    # `ready`, so nothing could have cited either set — what this pins is that the lifecycle
    # is uniform across every replacement path, not that a citation was rescued.
    current = [chunk_id for chunk_id, superseded_at in chunks if superseded_at is None]
    retired = [chunk_id for chunk_id, superseded_at in chunks if superseded_at is not None]
    assert len(current) == first.chunks
    assert len(retired) == first.chunks


# ------------------------------------------------------------------------ metering ---


async def test_a_scan_takes_nothing_before_it_is_read_and_is_charged_exactly_what_was_read(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§18.5, §18.9: nothing is taken for an upload before or while it is read, and once it
    is read it is charged the pages read at the catalogued rate."""
    document = imageless_pdf(2)
    identifier, key = await _attachment(database, student, document)
    storage = FakeStorage({key: document})
    ingestor = _ingestor(database, storage, metering, pipeline=_billed_pipeline())
    subscription, reservation = await _admitted(database, metering, student)

    result = await ingestor.run(
        identifier, language="en", subscription=subscription, reservation=reservation
    )
    read = await _ledger_entry(database, reservation.id)
    await ingestor.metering.close(subscription, reservation, succeeded=True)

    page = metering.vendor_credits(Vendor.AZURE_DOCUMENT_INTELLIGENCE, 1, datetime.now(UTC))
    entry = await _ledger_entry(database, reservation.id)
    assert result.status is IngestStatus.READY
    assert result.ocr_pages == 2
    assert read.status is LedgerStatus.RESERVED
    assert read.charged_credits is None
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == 2 * page
    assert len([written for written in storage.written if written.startswith("page/")]) == 2


async def test_pages_of_an_upload_erased_while_it_is_read_are_left_to_the_sweep(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """Someone else reading the same file may have stored the same pages a moment ago, and named
    them nowhere yet. The file itself is named from the moment it is sent, so it goes at once. The
    copy it was sent as is the bucket's to remove, within a day."""
    document = imageless_pdf(2)
    identifier, key = await _attachment(database, student, document)

    class ErasedMeanwhile(FakeStorage):
        async def put(self, prefix: Any, data: bytes, *, content_type: str) -> str:
            async with database.session() as session:
                await session.execute(delete(Attachment).where(Attachment.id == identifier))
            return await super().put(prefix, data, content_type=content_type)

    storage = ErasedMeanwhile({key: document})
    ingestor = _ingestor(database, storage, metering, pipeline=_billed_pipeline())
    subscription, reservation = await _admitted(database, metering, student)

    result = await ingestor.run(
        identifier, language="en", subscription=subscription, reservation=reservation
    )

    assert result.status is not IngestStatus.READY
    stored = content_addressed_key(StoragePrefix.ATTACHMENT, sha256_digest(document))
    assert stored in storage.written
    assert stored not in storage.objects
    kept = {name for name in storage.objects if name != key}
    assert kept == {name for name in storage.written if name.startswith("page/")}
    assert kept


async def test_a_file_read_twice_is_paid_for_once(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that dies after the file was read leaves what it bought on the ledger, and the next
    one buys the same reading again. The student needed it once: the second is Eulen's (§18.9)."""
    document = imageless_pdf(2)
    identifier, key = await _attachment(database, student, document)
    storage = FakeStorage({key: document})
    ingestor = _ingestor(database, storage, metering, pipeline=_billed_pipeline())
    subscription, reservation = await _admitted(database, metering, student)

    async def refused(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the database went away")

    with monkeypatch.context() as broken:
        broken.setattr(corpus, "add_document", refused)
        with pytest.raises(RuntimeError):
            await ingestor.run(
                identifier, language="en", subscription=subscription, reservation=reservation
            )

    # Another worker's: nothing of the first run is left but what it wrote.
    resumed = _ingestor(database, storage, metering, pipeline=_billed_pipeline())
    await resumed.run(identifier, language="en", subscription=subscription, reservation=reservation)
    await resumed.metering.close(subscription, reservation, succeeded=True)

    page = metering.vendor_credits(Vendor.AZURE_DOCUMENT_INTELLIGENCE, 1, datetime.now(UTC))
    assert (await _ledger_entry(database, reservation.id)).charged_credits == 2 * page
    assert await _read_pages(database, reservation.id) == {
        Attribution.STUDENT: 2,
        Attribution.PLATFORM: 2,
    }


async def test_a_stopped_read_still_records_the_pages_it_was_billed_for(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deploy cancels the job, not the thread that is reading the file: the pages it had been
    billed for are written before the job goes, or nothing would ever say they were bought."""
    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document)
    ingestor = _ingestor(
        database, FakeStorage({key: document}), metering, pipeline=_billed_pipeline()
    )
    subscription, reservation = await _admitted(database, metering, student)
    reading = threading.Event()

    def extract(*args: Any, cancel: threading.Event, **kwargs: Any) -> None:
        reading.set()
        assert cancel.wait(timeout=10)
        raise ExtractionCancelledError(AZURE_DOCUMENT_INTELLIGENCE_ENGINE, billed_units=3)

    monkeypatch.setattr(Pipeline, "extract", extract)
    job = asyncio.create_task(
        ingestor.run(identifier, subscription=subscription, reservation=reservation)
    )
    assert await asyncio.to_thread(reading.wait, 60)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job

    assert await _read_pages(database, reservation.id) == {Attribution.STUDENT: 3}


async def test_a_read_with_no_process_left_is_tried_again_with_its_pages_recorded(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = imageless_pdf(2)
    identifier, key = await _attachment(database, student, document)
    ingestor = _ingestor(
        database, FakeStorage({key: document}), metering, pipeline=_billed_pipeline()
    )
    subscription, reservation = await _admitted(database, metering, student)

    def extract(*args: Any, **kwargs: Any) -> None:
        interrupted = ExtractionInterruptedError(AZURE_DOCUMENT_INTELLIGENCE_ENGINE)
        interrupted.billed_units = 3
        raise interrupted

    monkeypatch.setattr(Pipeline, "extract", extract)
    with pytest.raises(ExtractionInterruptedError):
        await ingestor.run(identifier, subscription=subscription, reservation=reservation)

    assert await _read_pages(database, reservation.id) == {Attribution.STUDENT: 3}
    async with database.session() as session:
        stored = await session.get(Attachment, identifier)
    assert stored is not None and stored.ingest_status is IngestStatus.PROCESSING


async def test_a_job_stopped_before_its_file_is_read_lets_go_of_it_too(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document)
    ingestor = _ingestor(
        database, FakeStorage({key: document}), metering, pipeline=_billed_pipeline()
    )
    subscription, reservation = await _admitted(database, metering, student)
    measuring, let_go = threading.Event(), threading.Event()

    def billing_bound(*args: Any, cancel: threading.Event, **kwargs: Any) -> None:
        measuring.set()
        if cancel.wait(timeout=10):
            let_go.set()

    monkeypatch.setattr(Pipeline, "billing_bound", billing_bound)
    job = asyncio.create_task(
        ingestor.run(identifier, subscription=subscription, reservation=reservation)
    )
    assert await asyncio.to_thread(measuring.wait, 10)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job

    assert await asyncio.to_thread(let_go.wait, 10)


async def test_a_file_the_cost_ceiling_has_no_room_for_is_refused_before_anything_is_billed(
    database: Database, student: uuid.UUID, database_settings: Any, redis: RedisConnection
) -> None:
    """A reading the student's cost ceiling has no room for stops the upload before a single
    page reaches the billed engine (§32.108) — work that does not fit is not bought."""
    # A ceiling exists beside a served model, as every deployment has one.
    served = database_settings.model_copy(update={"inference_model": CATALOGUED_CHAT_MODEL})
    metering = _metering(served, redis, database)
    document = imageless_pdf(160)  # 1,600 credits of pages; Idle's whole cost ceiling is 750
    identifier, key = await _attachment(database, student, document)
    pipeline = _billed_pipeline()
    ingestor = _ingestor(database, FakeStorage({key: document}), metering, pipeline=pipeline)
    subscription, reservation = await _admitted(database, metering, student)

    result = await ingestor.run(
        identifier, language="en", subscription=subscription, reservation=reservation
    )
    await ingestor.metering.close(subscription, reservation, succeeded=False)

    assert result.status is IngestStatus.FAILED
    assert result.error_reason == IngestErrorReason.INSUFFICIENT_CREDITS
    assert result.ocr_pages == 0
    entry = await _ledger_entry(database, reservation.id)
    assert entry.status is LedgerStatus.RELEASED


async def test_a_failed_ingestion_never_leaves_a_student_charged(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§18.5's one guarantee, and §29.2 lists it as a test that is not optional: the pages a
    failed run had already been billed become Eulen's, and the student is charged nothing."""
    document = imageless_pdf(2)
    identifier, key = await _attachment(database, student, document)
    ingestor = _ingestor(
        database, FakeStorage({key: document}), metering, pipeline=_billed_pipeline()
    )
    subscription, reservation = await _admitted(database, metering, student)
    await ingestor.run(
        identifier, language="en", subscription=subscription, reservation=reservation
    )

    await ingestor.metering.close(subscription, reservation, succeeded=False)
    await ingestor.metering.close(subscription, reservation, succeeded=False)

    entry = await _ledger_entry(database, reservation.id)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.charged_credits == Decimal(0)
    assert entry.absorbed_usd is not None and entry.absorbed_usd > 0
    async with database.session() as session:
        lines = (
            (
                await session.execute(
                    select(LedgerLine).where(LedgerLine.reservation_id == reservation.id)
                )
            )
            .scalars()
            .all()
        )
    assert {line.attribution for line in lines} == {Attribution.PLATFORM}


async def test_a_closed_reservation_reads_back_as_nothing_to_close(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """What lets a retried job tell "already settled" from "never existed" without either
    being an error."""
    ingestor = _ingestor(database, FakeStorage(), metering)
    subscription, reservation = await _admitted(database, metering, student)
    await ingestor.metering.close(subscription, reservation, succeeded=True)

    async with database.session() as session:
        assert await reservation_for(session, reservation.id) is None


async def _admitted(
    database: Database, metering: CreditService, student: uuid.UUID
) -> tuple[Subscription, Reservation]:
    """The admission `POST /v1/attachments` makes before the bytes exist."""
    async with database.session() as session:
        subscription = await resolve_subscription(session, student)
        admission = await metering.reserve(
            subscription, action=Action.ATTACHMENT_PROCESSING, now=datetime.now(UTC)
        )
        session.expunge_all()
    assert admission.reservation is not None
    return subscription, admission.reservation


async def _ledger_entry(database: Database, reservation_id: uuid.UUID) -> CreditLedgerEntry:
    async with database.session() as session:
        entry = (
            (
                await session.execute(
                    select(CreditLedgerEntry).where(
                        CreditLedgerEntry.reservation_id == reservation_id
                    )
                )
            )
            .scalars()
            .one()
        )
    return entry


async def _read_pages(database: Database, reservation_id: uuid.UUID) -> dict[Attribution, int]:
    """How many billed pages an upload's ledger holds, by who pays for them."""
    async with database.session() as session:
        lines = (
            await session.execute(
                select(LedgerLine).where(LedgerLine.reservation_id == reservation_id)
            )
        ).scalars()
        pages: dict[Attribution, int] = {}
        for line in lines:
            assert isinstance(line.attribution, Attribution)
            pages[line.attribution] = pages.get(line.attribution, 0) + (line.units or 0)
    return pages


def test_the_error_reasons_are_stable_codes_rather_than_prose() -> None:
    """The copy a student reads is authored and bilingual (§22.1); a library's exception text
    is exactly where a credential leaks into durable storage (§21.1)."""
    codes: Sequence[str] = [
        IngestErrorReason.DIGEST_MISMATCH,
        IngestErrorReason.TYPE_REJECTED,
        IngestErrorReason.NOT_SANITISABLE,
        IngestErrorReason.PARSE_FAILED,
        IngestErrorReason.ROUTE_UNAVAILABLE,
        IngestErrorReason.NO_CONTENT,
        IngestErrorReason.UPLOAD_NOT_RECEIVED,
    ]

    assert all(code == code.lower() and " " not in code for code in codes)
    assert len(set(codes)) == len(codes)


# ------------------------------------------------ billed OCR, page images, vectors ---


def _billed_pipeline(engine: CountingOcr | None = None) -> Pipeline:
    """The attachment pipeline with a scan-reading engine that bills per page (§18.9)."""

    class BilledOcr(CountingOcr):
        @property
        def name(self) -> str:
            return AZURE_DOCUMENT_INTELLIGENCE_ENGINE

    require_docling_models()
    structural = DoclingParser()
    return Pipeline(
        parsers={
            IngestionRoute.PAGED: structural,
            IngestionRoute.STRUCTURAL: structural,
            IngestionRoute.SPREADSHEET: SpreadsheetParser(),
            IngestionRoute.TEXT: TextParser(),
            IngestionRoute.CITATION: CitationParser(),
        },
        ocr_engine=engine or BilledOcr(),
    )


@pytest.mark.parametrize("answers", [True, False], ids=["vectors", "unavailable"])
async def test_an_upload_is_embedded_when_an_embedder_answers(
    database: Database, student: uuid.UUID, metering: CreditService, answers: bool
) -> None:
    """§10.4: vectors attach to the chunks just written; an embedder that answers nothing
    leaves them lexically rankable rather than failing the upload (§11.6). It answers over a
    network, so no database connection waits for it."""
    pool = database.engine.pool
    assert isinstance(pool, QueuePool)
    held: list[int] = []

    async def embed(texts: Sequence[str]) -> Embedded:
        held.append(pool.checkedout())
        return Embedded(vectors=tuple([0.1] * 1024 for _ in texts) if answers else None, calls=())

    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document)
    ingestor = replace(
        _ingestor(database, FakeStorage({key: document}), metering),
        embedding_model="text-embedder",
        embed=embed,
    )

    result = await ingestor.run(identifier, language="en")

    assert result.status is IngestStatus.READY
    assert held == [0]
    async with database.session() as session:
        vectors = (await session.execute(select(CorpusChunkEmbedding))).scalars().all()
    assert len(vectors) == (result.chunks if answers else 0)
