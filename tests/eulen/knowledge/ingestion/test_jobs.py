"""The attachment ingestion job: §24.3's "never silence", the upload wait and the action.

**The retry-exhaustion case is the one that matters.** §24.3 requires that *"a job that
exhausts retries writes a durable failure record and, where a student is waiting on it,
surfaces an honest failure state — never silence"*, and §18.5 requires that a failed operation
never leaves a student charged. Attachment ingestion is the first job in this codebase where
both apply at once, and ARQ exposes no failure hook — so the last attempt has to recognise
itself. That is asserted here against the real `job_try` contract.

**A slow upload is a wait, not a retry.** The job is enqueued before the bytes exist; it
schedules itself again with a growing delay for half an hour rather than raising and spending
an attempt per look, so it holds no worker and keeps every attempt for a real failure.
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
from eulen.accounts.events.tinybird import build_cost_ledger_stream
from eulen.accounts.ledger import reservation_for
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus
from eulen.accounts.models import User
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.ingestion import AttachmentIngestor
from eulen.data.engine import Database
from eulen.data.objects import StoragePrefix, content_addressed_key, sha256_digest
from eulen.data.redis import RedisConnection
from eulen.knowledge.ingestion.grobid import GrobidClient
from eulen.knowledge.ingestion.jobs import (
    CONTEXT_INGESTION,
    INGESTION_JOB_TIMEOUT_SECONDS,
    IngestionJobs,
    ingest_attachment,
)
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.plain import CitationParser, SpreadsheetParser, TextParser
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.staging import staged_key
from eulen.knowledge.ingestion.structural import DoclingParser
from eulen.knowledge.ingestion.upload import (
    UPLOAD_GRACE_SECONDS,
    IngestErrorReason,
    upload_wait_delay,
)
from tests.eulen.chat.test_ingestion import FakeStorage
from tests.eulen.knowledge.ingestion.conftest import born_digital_pdf, require_docling_models

MAX_TRIES = 5

LINES = [
    "Cell Structure and Function",
    "The mitochondrion is the site of oxidative phosphorylation in eukaryotic",
    "cells. Chloroplasts capture light energy and convert it into chemical",
    "energy stored as carbohydrate, which the cell later respires.",
]


def _pipeline() -> Pipeline:
    # An attachment job reads the same PDFs those attachment tests do, through the same
    # parser, so it needs the same weights on disk before it can be run at all.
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


class FakeArq:
    """The ARQ pool a job schedules its next look through."""

    def __init__(self) -> None:
        self.enqueued: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def enqueue_job(self, *args: Any, **kwargs: Any) -> None:
        self.enqueued.append((args, kwargs))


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
        queue_name="eulen:jobs:long_running",
        max_tries=MAX_TRIES,
    )
    return {CONTEXT_INGESTION: jobs, "redis": FakeArq(), **overrides}


async def _pending(database: Database, student: uuid.UUID, data: bytes) -> tuple[uuid.UUID, str]:
    """An upload's row before it is read, and where the student's copy of the file is sent."""
    digest = sha256_digest(data)
    identifier = uuid.uuid4()
    async with database.session() as session:
        session.add(
            Attachment(
                id=identifier,
                owner_user_id=student,
                filename="lecture.pdf",
                storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
                mime="application/pdf",
                bytes=len(data),
                sha256=digest,
                ingest_status=IngestStatus.PENDING,
            )
        )
    return identifier, staged_key(identifier)


async def _reserve(database: Database, metering: CreditService, student: uuid.UUID) -> uuid.UUID:
    async with database.session() as session:
        subscription = await resolve_subscription(session, student)
        admission = await metering.reserve(
            subscription, action=Action.ATTACHMENT_PROCESSING, now=datetime.now(UTC)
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
    storage = FakeStorage({key: document})
    context = _context(database, storage, metering, job_try=1)

    result = await ingest_attachment(context, str(identifier), str(reservation_id), "en")

    assert result == IngestStatus.READY.value
    # The file is kept once, under its content address: the copy it was sent as is gone.
    assert list(storage.objects) == [
        content_addressed_key(StoragePrefix.ATTACHMENT, sha256_digest(document))
    ]

    # Settled at exactly what was billed: a born-digital PDF reads no OCR page, and with no
    # embedder configured nothing else was billed either, so the whole hold came back.
    entry = await _entry(database, reservation_id)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == Decimal(0)


async def test_a_failed_job_charges_nothing(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§18.5, §29.2: a failed operation never leaves a student charged."""
    from tests.eulen.knowledge.ingestion.conftest import png

    document = png()
    identifier, key = await _pending(database, student, document)
    reservation_id = await _reserve(database, metering, student)
    storage = FakeStorage({key: document})
    context = _context(database, storage, metering, job_try=1)

    result = await ingest_attachment(context, str(identifier), str(reservation_id), "en")

    assert result == IngestStatus.FAILED.value
    assert (await _entry(database, reservation_id)).charged_credits == Decimal(0)
    # Their copy waits for as long as the bucket keeps it, so trying again sends nothing.
    assert storage.objects == {key: document}


async def test_an_upload_that_has_not_arrived_is_waited_for_not_retried(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """A student uploading over a slow link is the ordinary case, not an error — and waiting
    for them must not spend the job's attempts or hold a worker. The job schedules itself
    again, a little later, and the action stays open."""
    identifier, _ = await _pending(database, student, born_digital_pdf(LINES))
    reservation_id = await _reserve(database, metering, student)
    context = _context(database, FakeStorage(), metering, job_try=1)

    result = await ingest_attachment(context, str(identifier), str(reservation_id), "en")

    assert result == "waiting"
    [(args, options)] = context["redis"].enqueued
    assert args == ("ingest_attachment", str(identifier), str(reservation_id), "en", 1)
    assert options == {"_defer_by": upload_wait_delay(0), "_queue_name": "eulen:jobs:long_running"}
    assert (await _entry(database, reservation_id)).status is LedgerStatus.RESERVED


def test_each_look_waits_longer_until_the_grace_period_is_spent() -> None:
    """The schedule is a number someone can read: 2, 4, 8, 16, 32, then a minute at a time,
    for half an hour in all."""
    assert [upload_wait_delay(index) for index in range(7)] == [2, 4, 8, 16, 32, 60, 60]
    spent = 0.0
    waited = 0
    while (delay := upload_wait_delay(waited)) is not None:
        spent += delay
        waited += 1
    assert spent <= UPLOAD_GRACE_SECONDS
    assert spent > UPLOAD_GRACE_SECONDS - 60


async def test_an_upload_that_never_arrives_ends_honestly_and_uncharged(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§24.3's "never silence", and §18.5's guarantee, once the grace period is spent: a row
    left in `processing` forever with its action open would breach both at once."""
    identifier, _ = await _pending(database, student, born_digital_pdf(LINES))
    reservation_id = await _reserve(database, metering, student)
    context = _context(database, FakeStorage(), metering, job_try=1)
    spent = 0
    while upload_wait_delay(spent) is not None:
        spent += 1

    result = await ingest_attachment(context, str(identifier), str(reservation_id), "en", spent)

    assert result == "failed"
    assert context["redis"].enqueued == []
    async with database.session() as session:
        stored = await session.get(Attachment, identifier)
    assert stored is not None
    assert stored.ingest_status is IngestStatus.FAILED
    assert stored.error_reason == IngestErrorReason.UPLOAD_NOT_RECEIVED
    assert (await _entry(database, reservation_id)).charged_credits == Decimal(0)


async def test_a_defect_keeps_the_hold_for_the_retry_and_the_last_attempt_releases_it(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Releasing the action on a defect made the retry run with none — an ingestion nobody
    pays for. A non-final attempt re-raises with the action open; only the final attempt ends
    the upload (`interrupted`) and releases it."""
    document = born_digital_pdf(LINES)
    identifier, key = await _pending(database, student, document)
    reservation_id = await _reserve(database, metering, student)

    def defective(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("a defect")

    monkeypatch.setattr(Pipeline, "extract", defective)
    early = _context(database, FakeStorage({key: document}), metering, job_try=1)

    with pytest.raises(RuntimeError):
        await ingest_attachment(early, str(identifier), str(reservation_id), "en")

    assert (await _entry(database, reservation_id)).status is LedgerStatus.RESERVED

    final = _context(database, FakeStorage({key: document}), metering, job_try=MAX_TRIES)
    with pytest.raises(RuntimeError):
        await ingest_attachment(final, str(identifier), str(reservation_id), "en")

    async with database.session() as session:
        stored = await session.get(Attachment, identifier)
    assert stored is not None
    assert stored.error_reason == IngestErrorReason.INTERRUPTED
    assert (await _entry(database, reservation_id)).status is LedgerStatus.RELEASED


async def test_a_closed_reservation_is_not_closed_twice(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """§24.3 assumes at-least-once execution, so the job must be safe to run again."""
    document = born_digital_pdf(LINES)
    identifier, key = await _pending(database, student, document)
    reservation_id = await _reserve(database, metering, student)
    context = _context(database, FakeStorage({key: document}), metering, job_try=1)

    await ingest_attachment(context, str(identifier), str(reservation_id), "en")
    second = await ingest_attachment(context, str(identifier), str(reservation_id), "en")

    assert second == "ready"
    async with database.session() as session:
        assert await reservation_for(session, reservation_id) is None


async def test_a_job_with_no_open_action_ingests_nothing_for_nobody(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """The first build ran an upload with no action to charge — unmetered, free to the student
    and unrecorded for Eulen. An action that is gone ends the upload as `interrupted` instead;
    the file is intact and uploading it again opens a fresh one."""
    document = born_digital_pdf(LINES)
    identifier, key = await _pending(database, student, document)
    context = _context(database, FakeStorage({key: document}), metering, job_try=1)

    result = await ingest_attachment(context, str(identifier), str(uuid.uuid4()), "en")

    assert result == "failed"
    async with database.session() as session:
        stored = await session.get(Attachment, identifier)
    assert stored is not None
    assert stored.error_reason == IngestErrorReason.INTERRUPTED
    assert stored.ingest_status is IngestStatus.FAILED


def test_the_jobs_time_limit_and_the_upload_grace_fit_inside_the_actions_lease(
    database_settings: Any,
) -> None:
    """A job may wait `UPLOAD_GRACE_SECONDS` for its bytes and then run for its time limit; the
    stranded-action sweep releases an action at the lease. If the sum passed the lease, an
    action would be released, uncharged, while the work it pays for was still running."""
    lease = database_settings.metering_concurrency_lease_seconds

    assert lease > UPLOAD_GRACE_SECONDS + INGESTION_JOB_TIMEOUT_SECONDS


def test_a_worker_without_the_collaborators_fails_loudly() -> None:
    """A wiring defect that produced a silently no-op ingestion queue would be discovered by
    a student whose upload never became ready."""
    from eulen.knowledge.ingestion.jobs import _jobs

    # A worker that serves no pipeline job never sets the key at all (WP-R), so the absent
    # case is the one that actually reaches the guard.
    with pytest.raises(RuntimeError, match="ingestion collaborators"):
        _jobs({})
    with pytest.raises(RuntimeError, match="ingestion collaborators"):
        _jobs({CONTEXT_INGESTION: object()})
