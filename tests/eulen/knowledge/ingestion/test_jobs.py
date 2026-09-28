"""Ingestion's two jobs: the queue split, and §24.3's "never silence".

**The retry-exhaustion case is the one that matters.** §24.3 requires that *"a job that
exhausts retries writes a durable failure record and, where a student is waiting on it,
surfaces an honest failure state — never silence"*, and §18.5 requires that a failed operation
never leaves a student charged. Attachment ingestion is the first job in this codebase where
both apply at once, and ARQ exposes no failure hook — so the last attempt has to recognise
itself. That is asserted here against the real `job_try` contract.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx2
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
from eulen.chat.ingestion import AttachmentIngestor, IngestErrorReason
from eulen.data.engine import Database
from eulen.data.objects import StoragePrefix, content_addressed_key, sha256_digest
from eulen.data.redis import RedisConnection
from eulen.knowledge.ingestion.batch import BookLibraryIngestor
from eulen.knowledge.ingestion.grobid import GrobidClient
from eulen.knowledge.ingestion.jobs import (
    CONTEXT_INGESTION,
    IngestionJobs,
    ingest_attachment,
    ingest_book_library,
)
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.plain import CitationParser, SpreadsheetParser, TextParser
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.structural import DoclingParser
from tests.eulen.chat.test_ingestion import FakeStorage
from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf

MAX_TRIES = 5

LINES = [
    "Cell Structure and Function",
    "The mitochondrion is the site of oxidative phosphorylation in eukaryotic",
    "cells. Chloroplasts capture light energy and convert it into chemical",
    "energy stored as carbohydrate, which the cell later respires.",
]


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
        user = User(email="jobs@example.edu.jo", email_verified_at=datetime.now(UTC))
        session.add(user)
        await session.flush()
        return user.id


@pytest.fixture
def metering(database_settings: Any, redis: RedisConnection, database: Database) -> CreditService:
    return CreditService(
        database_settings,
        BucketEngine(redis),
        build_cost_ledger_stream(database_settings, httpx2.AsyncClient()),
        database=database,
        overage_purchasable=False,
    )


def _context(
    database: Database, storage: FakeStorage, metering: CreditService, **overrides: Any
) -> dict[str, Any]:
    pipeline = _pipeline()
    jobs = IngestionJobs(
        database=database,
        attachments=AttachmentIngestor(
            database=database,
            storage=storage,  # type: ignore[arg-type]
            pipeline=pipeline,
            grobid=GrobidClient(None, httpx2.AsyncClient(), timeout_seconds=1.0),
            metering=UploadMetering(
                credits=metering,
                database=database,
                ocr_engine=pipeline.ocr_engine_name,
                transcription_model=None,
            ),
            english_configuration="english",
            arabic_configuration="arabic",
        ),
        library=BookLibraryIngestor(
            database=database,
            storage=storage,  # type: ignore[arg-type]
            pipeline=_pipeline(),
            manifest_key="ingest/manifest.jsonl",
            english_configuration="english",
            arabic_configuration="arabic",
        ),
        max_tries=MAX_TRIES,
    )
    return {CONTEXT_INGESTION: jobs, **overrides}


async def _pending(database: Database, student: uuid.UUID, data: bytes) -> tuple[uuid.UUID, str]:
    digest = sha256_digest(data)
    key = content_addressed_key(StoragePrefix.ATTACHMENT, digest)
    identifier = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Attachment(
                id=identifier,
                owner_user_id=student,
                filename="lecture.pdf",
                storage_key=key,
                mime="application/pdf",
                bytes=len(data),
                sha256=digest,
                ingest_status=IngestStatus.PENDING,
            )
        )
    return identifier, key


async def _reserve(database: Database, metering: CreditService, student: uuid.UUID) -> uuid.UUID:
    async with database.session() as session:
        subscription = await resolve_subscription(session, student)
        admission = await metering.reserve(
            session,
            subscription,
            action=Action.ATTACHMENT_PROCESSING,
            now=datetime.now(UTC),
            hold=Decimal(1),
        )
    assert admission.reservation is not None
    return admission.reservation.id


async def _entry(database: Database, reservation_id: uuid.UUID) -> CreditLedgerEntry:
    async with database.session() as session:
        return (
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


# --------------------------------------------------------------- the attachment job ---


async def test_a_successful_job_readies_the_row_and_closes_the_reservation(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    document = born_digital_pdf(LINES)
    identifier, key = await _pending(database, student, document)
    reservation_id = await _reserve(database, metering, student)
    context = _context(database, FakeStorage({key: document}), metering, job_try=1)

    result = await ingest_attachment(context, str(identifier), str(reservation_id), "en")

    assert result == IngestStatus.READY.value

    # Settled at exactly what was billed: a born-digital PDF reads no OCR page, and with no
    # embedder configured nothing else was billed either, so the whole hold came back.
    entry = await _entry(database, reservation_id)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == Decimal(0)


async def test_a_failed_job_refunds_in_full(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§18.5, §29.2: a failed operation never leaves a student charged."""
    from tests.eulen.knowledge.ingestion.conftest import png

    document = png()
    identifier, key = await _pending(database, student, document)
    reservation_id = await _reserve(database, metering, student)
    context = _context(database, FakeStorage({key: document}), metering, job_try=1)

    result = await ingest_attachment(context, str(identifier), str(reservation_id), "en")

    assert result == IngestStatus.FAILED.value
    assert (await _entry(database, reservation_id)).charged_credits == Decimal(0)


async def test_an_early_attempt_raises_so_arq_retries(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """A student uploading over a slow link is the ordinary case, not an error."""
    from eulen.chat.ingestion import ObjectNotUploadedError

    identifier, _ = await _pending(database, student, born_digital_pdf(LINES))
    reservation_id = await _reserve(database, metering, student)
    context = _context(database, FakeStorage(), metering, job_try=1)

    with pytest.raises(ObjectNotUploadedError):
        await ingest_attachment(context, str(identifier), str(reservation_id), "en")

    assert (await _entry(database, reservation_id)).status is LedgerStatus.RESERVED


async def test_the_last_attempt_records_the_failure_and_refunds(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§24.3's "never silence", and §18.5's guarantee, at the one point ARQ gives no hook.

    A row left in `processing` forever with the metering spent would breach both at once.
    """
    identifier, _ = await _pending(database, student, born_digital_pdf(LINES))
    reservation_id = await _reserve(database, metering, student)
    context = _context(database, FakeStorage(), metering, job_try=MAX_TRIES)

    result = await ingest_attachment(context, str(identifier), str(reservation_id), "en")

    assert result == IngestStatus.FAILED.value

    async with database.session() as session:
        stored = await session.get(Attachment, identifier)

    assert stored is not None
    assert stored.ingest_status is IngestStatus.FAILED
    assert stored.error_reason == IngestErrorReason.UPLOAD_NOT_RECEIVED
    assert (await _entry(database, reservation_id)).charged_credits == Decimal(0)


async def test_a_closed_reservation_is_not_closed_twice(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§24.3 assumes at-least-once execution, so the job must be safe to run again."""
    document = born_digital_pdf(LINES)
    identifier, key = await _pending(database, student, document)
    reservation_id = await _reserve(database, metering, student)
    context = _context(database, FakeStorage({key: document}), metering, job_try=1)

    await ingest_attachment(context, str(identifier), str(reservation_id), "en")
    await ingest_attachment(context, str(identifier), str(reservation_id), "en")

    async with database.session() as session:
        assert await reservation_for(session, reservation_id) is None


async def test_a_job_whose_reservation_is_gone_still_completes(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """The upload endpoint could not open one, or it is already closed. Both are states
    `release` would ignore, and neither should fail the ingestion."""
    document = born_digital_pdf(LINES)
    identifier, key = await _pending(database, student, document)
    context = _context(database, FakeStorage({key: document}), metering, job_try=1)

    result = await ingest_attachment(context, str(identifier), str(uuid.uuid4()), "en")

    assert result == IngestStatus.READY.value


# ------------------------------------------------------------------- the batch job ---


async def test_the_batch_job_summarises_its_run(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """ARQ keeps a result in Redis for an hour and Redis is never the system of record
    (§4.4), so the job returns a summary and the detail stays in the run's log."""
    context = _context(database, FakeStorage(), metering)

    result = await ingest_book_library(context)

    assert result == "ingested=0 skipped=0 failed=0 chunks=0 ocr_pages=0"


async def test_the_batch_job_is_unmetered(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§18.9 Group C: book-library ingestion is platform-borne compute with no student, no
    reservation and no bucket."""
    context = _context(database, FakeStorage(), metering)

    await ingest_book_library(context)

    async with database.session() as session:
        entries = list((await session.execute(select(CreditLedgerEntry))).scalars())

    assert entries == []


def test_a_worker_without_the_collaborators_fails_loudly() -> None:
    """A wiring defect that produced a silently no-op ingestion queue would be discovered by
    a student whose upload never became ready."""
    from eulen.knowledge.ingestion.jobs import _jobs

    with pytest.raises(RuntimeError, match="ingestion collaborators"):
        _jobs({CONTEXT_INGESTION: object()})
