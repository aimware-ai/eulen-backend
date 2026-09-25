"""The interactive attachment path, end to end against real Postgres (§7.7, §18.5, §24.3).

**Three of Phase 9's verification items land here.**

1. *"Magic-byte mismatch is rejected before parsing"* — at the point it actually matters, on
   the bytes that landed rather than on the declaration the API saw. A presigned upload means
   the API never held them, so this is the first and only place both claims meet the thing
   they describe.
2. *"A failed operation never leaves a student charged"* (§18.5, §29.2) — the reservation is
   opened by the request and closed by the job, so the refund is this module's to prove.
3. *"Born-digital documents consume no OCR budget"* — carried through to the attachment row,
   which records which engine actually read it.

**The corpus document takes the attachment's own id**, which is what makes §10.6's per-turn
scope resolve without a lookup table: `knowledge/library.py` treats an attachment id as the
document it was ingested into, and this is the phase that creates the mapping. Asserted
directly, because it is an invariant no schema constraint holds.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import reservation_for
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus
from eulen.accounts.models import User
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.analytics.tinybird import build_cost_ledger_stream
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.ingestion import (
    AttachmentIngestor,
    IngestErrorReason,
    ObjectNotUploadedError,
)
from eulen.data.engine import Database
from eulen.data.objects import StoragePrefix, content_addressed_key, sha256_digest
from eulen.data.redis import RedisConnection
from eulen.knowledge.ingestion.grobid import GrobidClient
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.plain import CitationParser, SpreadsheetParser, TextParser
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.structural import DoclingParser
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf, docx, png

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
        key = f"{prefix.value}{sha256_digest(data)}"
        self.objects[key] = data
        self.written.append(key)
        return key


def _pipeline() -> Pipeline:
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


@pytest.fixture
def metering(database_settings: Any, redis: RedisConnection) -> CreditService:
    """The real metering service, so a release goes through the real bucket engine."""
    import httpx2

    return CreditService(
        database_settings,
        BucketEngine(redis),
        build_cost_ledger_stream(database_settings, httpx2.AsyncClient()),
        overage_purchasable=False,
    )


def _ingestor(
    database: Database, storage: FakeStorage, metering: CreditService
) -> AttachmentIngestor:
    import httpx2

    return AttachmentIngestor(
        database=database,
        storage=storage,  # type: ignore[arg-type]
        pipeline=_pipeline(),
        grobid=GrobidClient(None, httpx2.AsyncClient(), timeout_seconds=1.0),
        credits=metering,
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
    """An `attachments` row in the state `POST /v1/attachments` leaves it in."""
    resolved = digest if digest is not None else sha256_digest(data)
    key = content_addressed_key(StoragePrefix.ATTACHMENT, resolved)
    identifier = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Attachment(
                id=identifier,
                owner_user_id=student,
                filename=filename,
                storage_key=key,
                mime=mime,
                bytes=len(data),
                sha256=resolved,
                ingest_status=IngestStatus.PENDING,
            )
        )
    return identifier, key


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


async def test_a_digest_that_does_not_match_the_object_is_refused(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """The client's digest is a claim about the bytes, checked against the bytes.

    A corpus document whose address is false about its contents is exactly what content
    addressing exists to make impossible.
    """
    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document, digest="0" * 64)

    result = await _ingestor(database, FakeStorage({key: document}), metering).run(identifier)

    assert result.status is IngestStatus.FAILED
    assert result.error_reason == IngestErrorReason.DIGEST_MISMATCH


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


async def test_an_absent_object_raises_so_the_job_retries(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """A student uploading a 200 MB recording over a slow link is the ordinary case.

    Raising rather than recording a failure is what lets ARQ's bounded exponential backoff do
    its job; the terminal state is written only when the retries are exhausted.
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


async def test_a_successful_ingestion_closes_the_reservation_at_full_weight(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """Attachment processing is not token-priced — the cost is OCR or transcription compute,
    which §18.9 puts in Group C — so there is nothing to reconcile a settlement against."""
    reservation_id = await _reserve(database, metering, student)
    ingestor = _ingestor(database, FakeStorage(), metering)

    async with database.session() as session:
        subscription = await resolve_subscription(session, student)
        reservation = await reservation_for(session, reservation_id)
    assert reservation is not None

    await ingestor.release_reservation(subscription, reservation, succeeded=True)

    entry = await _ledger_entry(database, reservation_id)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.settled_credits == reservation.credits


async def test_a_failed_ingestion_never_leaves_a_student_charged(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§18.5's one guarantee, and §29.2 lists it as a test that is not optional."""
    reservation_id = await _reserve(database, metering, student)
    ingestor = _ingestor(database, FakeStorage(), metering)

    async with database.session() as session:
        subscription = await resolve_subscription(session, student)
        reservation = await reservation_for(session, reservation_id)
    assert reservation is not None

    await ingestor.release_reservation(subscription, reservation, succeeded=False)

    entry = await _ledger_entry(database, reservation_id)
    assert entry.status is LedgerStatus.RELEASED
    assert entry.settled_credits == Decimal(0)


async def test_a_release_delivered_twice_refunds_once(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§24.3 assumes at-least-once execution, and this is the path where a double refund would
    be a double credit."""
    reservation_id = await _reserve(database, metering, student)
    ingestor = _ingestor(database, FakeStorage(), metering)

    async with database.session() as session:
        subscription = await resolve_subscription(session, student)
        reservation = await reservation_for(session, reservation_id)
    assert reservation is not None

    await ingestor.release_reservation(subscription, reservation, succeeded=False)
    await ingestor.release_reservation(subscription, reservation, succeeded=False)

    entry = await _ledger_entry(database, reservation_id)
    assert entry.settled_credits == Decimal(0)


async def test_a_closed_reservation_reads_back_as_nothing_to_close(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """What lets a retried job tell "already settled" from "never existed" without either
    being an error."""
    reservation_id = await _reserve(database, metering, student)
    ingestor = _ingestor(database, FakeStorage(), metering)

    async with database.session() as session:
        subscription = await resolve_subscription(session, student)
        reservation = await reservation_for(session, reservation_id)
    assert reservation is not None
    await ingestor.release_reservation(subscription, reservation, succeeded=True)

    async with database.session() as session:
        assert await reservation_for(session, reservation_id) is None


async def _reserve(database: Database, metering: CreditService, student: uuid.UUID) -> uuid.UUID:
    async with database.session() as session:
        subscription = await resolve_subscription(session, student)
        admission = await metering.reserve(
            session,
            subscription,
            action=Action.ATTACHMENT_PROCESSING,
            now=datetime.now(UTC),
        )
    assert admission.reservation is not None
    return admission.reservation.id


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


def _billed_pipeline() -> Pipeline:
    """The attachment pipeline with a scan-reading engine that bills per page (§18.9)."""
    from eulen.knowledge.ingestion.azure_ocr import AZURE_DOCUMENT_INTELLIGENCE_ENGINE
    from tests.eulen.knowledge.ingestion.test_pipeline import CountingOcr

    class BilledOcr(CountingOcr):
        @property
        def name(self) -> str:
            return AZURE_DOCUMENT_INTELLIGENCE_ENGINE

    structural = DoclingParser()
    return Pipeline(
        parsers={
            IngestionRoute.PAGED: structural,
            IngestionRoute.STRUCTURAL: structural,
            IngestionRoute.SPREADSHEET: SpreadsheetParser(),
            IngestionRoute.TEXT: TextParser(),
            IngestionRoute.CITATION: CitationParser(),
        },
        ocr_engine=BilledOcr(),
    )


class RecordingCredits(CreditService):
    """The real service, recording each vendor call — or refusing it, as an unreachable
    analytics sink would."""

    def __init__(self, inner: CreditService, *, fails: bool = False) -> None:
        self.__dict__.update(inner.__dict__)
        self.vendor_calls: list[tuple[str, int]] = []
        self._fails = fails

    async def record_vendor_call(self, **kwargs: Any) -> None:
        if self._fails:
            raise ConnectionError("the analytics sink is unreachable")
        self.vendor_calls.append((kwargs["vendor"].value, kwargs["units"]))


@pytest.mark.parametrize("fails", [False, True], ids=["recorded", "sink-down"])
async def test_a_scan_read_by_a_billed_engine_files_its_pages_and_keeps_their_images(
    database: Database, student: uuid.UUID, metering: CreditService, fails: bool
) -> None:
    """§18.9 Group C: the pages a hosted engine read are an invoice line, filed as one — and
    an analytics sink that cannot take the row never costs the student their upload."""
    from dataclasses import replace

    from tests.eulen.knowledge.ingestion.conftest import imageless_pdf

    document = imageless_pdf(2)
    identifier, key = await _attachment(database, student, document)
    storage = FakeStorage({key: document})
    recording = RecordingCredits(metering, fails=fails)
    ingestor = replace(
        _ingestor(database, storage, metering), pipeline=_billed_pipeline(), credits=recording
    )

    result = await ingestor.run(identifier, language="en")

    assert result.status is IngestStatus.READY
    assert result.ocr_pages == 2
    assert recording.vendor_calls == ([] if fails else [("azure_document_intelligence", 2)])
    assert len([written for written in storage.written if written.startswith("page/")]) == 2


@pytest.mark.parametrize("answers", [True, False], ids=["vectors", "unavailable"])
async def test_an_upload_is_embedded_when_an_embedder_answers(
    database: Database, student: uuid.UUID, metering: CreditService, answers: bool
) -> None:
    """§10.4: vectors attach to the chunks just written; an embedder that answers nothing
    leaves them lexically rankable rather than failing the upload (§11.6)."""
    from dataclasses import replace

    from eulen.knowledge.models import CorpusChunkEmbedding

    async def embed(texts: Sequence[str]) -> tuple[list[float], ...] | None:
        return tuple([0.1] * 1024 for _ in texts) if answers else None

    document = born_digital_pdf(LINES)
    identifier, key = await _attachment(database, student, document)
    ingestor = replace(
        _ingestor(database, FakeStorage({key: document}), metering),
        embedding_model="text-embedder",
        embed=embed,
    )

    result = await ingestor.run(identifier, language="en")

    assert result.status is IngestStatus.READY
    async with database.session() as session:
        vectors = (await session.execute(select(CorpusChunkEmbedding))).scalars().all()
    assert len(vectors) == (result.chunks if answers else 0)
