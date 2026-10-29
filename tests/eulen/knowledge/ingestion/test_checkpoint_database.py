"""The OCR checkpoint against real Postgres: the store's contract, the flow that uses it, and the
two ways its rows leave (`checkpoint.py`, `lifecycle.py`).

`test_checkpoint.py` holds the pipeline's side with an in-memory store. What only a database can
say is held here: that concurrent writers converge on one row, that a finished page is never
downgraded to a submitted one, that a fingerprint or a scope is a hard boundary, and — end to end
through the real upload job — that a scanned attachment which failed part-way is retried without
buying a page twice and charges the student for exactly the pages the retry read.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import func, select, update

from eulen.accounts.credits import CreditService
from eulen.accounts.metering import LedgerStatus
from eulen.accounts.pricing.vendors import Vendor
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.data.engine import Database
from eulen.knowledge import lifecycle
from eulen.knowledge.ingestion.azure_ocr import AZURE_DOCUMENT_INTELLIGENCE_ENGINE
from eulen.knowledge.ingestion.checkpoint import (
    DatabaseCheckpoint,
    PageOutcome,
)
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.models import CorpusDocument, DocumentKind, OcrPageResult
from tests.eulen.chat.test_ingestion import (
    FakeStorage,
    _attachment,
    _hold,
    _ingestor,
    _ledger_entry,
    metering,
    student,
)
from tests.eulen.knowledge.ingestion.conftest import scanned_pdf
from tests.eulen.knowledge.ingestion.test_checkpoint import FINGERPRINT, ResumableOcr, _page
from tests.eulen.knowledge.ingestion.test_pipeline_closure import StubPaged

__all__ = ["metering", "student"]  # fixtures this module requests

pytestmark = pytest.mark.usefixtures("database")

SCOPE = uuid.UUID("bbbbbbbb-0000-4000-8000-000000000001")
OTHER_SCOPE = uuid.UUID("bbbbbbbb-0000-4000-8000-000000000002")
KEY = "a" * 64


def _store(database: Database, scope: uuid.UUID = SCOPE) -> DatabaseCheckpoint:
    return DatabaseCheckpoint(database, asyncio.get_running_loop(), scope)


async def _rows(database: Database, scope: uuid.UUID = SCOPE) -> list[OcrPageResult]:
    async with database.session() as session:
        return list(
            (
                await session.execute(
                    select(OcrPageResult)
                    .where(OcrPageResult.scope_id == scope)
                    .order_by(OcrPageResult.page_sha256)
                )
            ).scalars()
        )


# ------------------------------------------------------------------- the store contract ---


async def test_a_page_is_submitted_then_completed_and_read_back(database: Database) -> None:
    store = _store(database)

    await asyncio.to_thread(store.submitted, FINGERPRINT, KEY, "op-1")
    submitted = await asyncio.to_thread(store.load, FINGERPRINT, {KEY})
    assert submitted[KEY].operation_id == "op-1"
    assert submitted[KEY].outcome is None
    assert submitted[KEY].submitted_at is not None

    outcome = PageOutcome(_page(4), warnings=("lowResolution",))
    await asyncio.to_thread(store.completed, FINGERPRINT, KEY, outcome)
    completed = await asyncio.to_thread(store.load, FINGERPRINT, {KEY})

    stored = completed[KEY].outcome
    assert stored is not None
    assert stored.at(4) == outcome
    assert len(await _rows(database)) == 1  # one row, upgraded in place


async def test_a_finished_page_is_never_downgraded_to_a_submitted_one(
    database: Database,
) -> None:
    """A late `submitted` — a retry that raced a worker that had already finished — must not
    erase the reading."""
    store = _store(database)
    await asyncio.to_thread(store.completed, FINGERPRINT, KEY, PageOutcome(_page(1)))

    await asyncio.to_thread(store.submitted, FINGERPRINT, KEY, "op-late")

    [row] = await _rows(database)
    assert row.result is not None
    assert row.operation_id is None


async def test_concurrent_writers_converge_on_one_row(database: Database) -> None:
    store = _store(database)

    await asyncio.gather(
        *(
            asyncio.to_thread(store.completed, FINGERPRINT, KEY, PageOutcome(_page(1, f"v{n}")))
            for n in range(8)
        ),
        *(asyncio.to_thread(store.submitted, FINGERPRINT, KEY, f"op-{n}") for n in range(8)),
    )

    [row] = await _rows(database)
    assert row.result is not None


async def test_another_fingerprint_or_scope_finds_nothing(database: Database) -> None:
    store = _store(database)
    await asyncio.to_thread(store.completed, FINGERPRINT, KEY, PageOutcome(_page(1)))

    other_engine = await asyncio.to_thread(store.load, "other|model|2024|map1", {KEY})
    other_document = await asyncio.to_thread(_store(database, OTHER_SCOPE).load, FINGERPRINT, {KEY})

    assert other_engine == {}
    assert other_document == {}


async def test_finishing_drops_other_fingerprints_and_pages_no_longer_present(
    database: Database,
) -> None:
    store = _store(database)
    keep, gone = "b" * 64, "c" * 64
    for key in (keep, gone):
        await asyncio.to_thread(store.completed, FINGERPRINT, key, PageOutcome(_page(1)))
    await asyncio.to_thread(store.completed, "old|model|2023|map0", keep, PageOutcome(_page(1)))
    await asyncio.to_thread(
        _store(database, OTHER_SCOPE).completed, FINGERPRINT, gone, PageOutcome(_page(1))
    )

    await asyncio.to_thread(store.finish, FINGERPRINT, {keep})

    assert [(row.page_sha256, row.fingerprint) for row in await _rows(database)] == [
        (keep, FINGERPRINT)
    ]
    assert len(await _rows(database, OTHER_SCOPE)) == 1  # another document's work is untouched


async def test_a_database_that_fails_is_a_miss_and_never_an_error(database: Database) -> None:
    """Best effort by construction: a checkpoint that could not be written costs a page's price,
    not the document."""

    def unreachable(*arguments: object) -> object:
        raise RuntimeError("the database is unreachable")

    store = DatabaseCheckpoint(
        cast(Database, SimpleNamespace(session=unreachable)), asyncio.get_running_loop(), SCOPE
    )

    assert await asyncio.to_thread(store.load, FINGERPRINT, {KEY}) == {}
    await asyncio.to_thread(store.submitted, FINGERPRINT, KEY, "op-1")
    await asyncio.to_thread(store.completed, FINGERPRINT, KEY, PageOutcome(_page(1)))
    await asyncio.to_thread(store.finish, FINGERPRINT, {KEY})


# --------------------------------------------------------------------- how rows leave ---


async def _document(database: Database, scope: uuid.UUID) -> None:
    async with database.session() as session:
        session.add(
            CorpusDocument(
                id=scope,
                kind=DocumentKind.USER_UPLOAD,
                title="scan.pdf",
                language="en",
                born_digital=False,
            )
        )


async def test_removing_a_document_removes_its_checkpoint(database: Database) -> None:
    await _document(database, SCOPE)
    await _document(database, OTHER_SCOPE)
    for scope in (SCOPE, OTHER_SCOPE):
        await asyncio.to_thread(
            _store(database, scope).completed, FINGERPRINT, KEY, PageOutcome(_page(1))
        )

    async with database.session() as session:
        await lifecycle.purge(session, SCOPE)

    assert await _rows(database, SCOPE) == []
    assert len(await _rows(database, OTHER_SCOPE)) == 1


async def _age(database: Database, scope: uuid.UUID, *, days: int) -> None:
    async with database.session() as session:
        await session.execute(
            update(OcrPageResult)
            .where(OcrPageResult.scope_id == scope)
            .values(updated_at=datetime.now(UTC) - timedelta(days=days))
        )


async def test_the_sweep_removes_only_old_rows_whose_document_never_existed(
    database: Database,
) -> None:
    orphan_old, orphan_new, kept = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _document(database, kept)
    for scope in (orphan_old, orphan_new, kept):
        await asyncio.to_thread(
            _store(database, scope).completed, FINGERPRINT, KEY, PageOutcome(_page(1))
        )
    await _age(database, orphan_old, days=30)
    await _age(database, kept, days=30)

    async with database.session() as session:
        removed = await lifecycle.sweep_orphan_checkpoints(session, older_than_days=14)

    assert removed == 1
    assert await _rows(database, orphan_old) == []
    assert len(await _rows(database, orphan_new)) == 1  # a retry may still be on its way
    assert len(await _rows(database, kept)) == 1  # its document exists


# ------------------------------------------------------------ the real upload, end to end ---


class BilledResumableOcr(ResumableOcr):
    """The checkpointing double under the billed engine's name, so the ledger bills it."""

    name = AZURE_DOCUMENT_INTELLIGENCE_ENGINE


def _scan_pipeline(engine: ResumableOcr) -> Pipeline:
    return Pipeline(
        parsers={IngestionRoute.PAGED: StubPaged(1)}, ocr_engine=engine, ocr_batch_pages=2
    )


async def test_a_scanned_attachment_that_failed_part_way_is_retried_without_buying_a_page_twice(
    database: Database, student: uuid.UUID, metering: CreditService
) -> None:
    """The whole defect, through the real job, ledger and database.

    Six pages; the engine refuses after four. The student is released in full and the four pages
    already read become Eulen's cost. The retry — a re-POST, which reuses the row and takes a
    fresh hold — reads pages 5 and 6 and nothing else, and the student is charged for those two.
    """
    document = scanned_pdf(6)
    identifier, key = await _attachment(database, student, document)
    storage = FakeStorage({key: document})

    failing = BilledResumableOcr(fail_after=4)
    first = _ingestor(database, storage, metering, pipeline=_scan_pipeline(failing))
    subscription, reservation = await _hold(database, metering, student, first)
    failed = await first.run(
        identifier, language="en", subscription=subscription, reservation=reservation
    )
    await first.metering.close(subscription, reservation, succeeded=False)

    assert failed.status is IngestStatus.FAILED
    assert failing.read == [1, 2, 3, 4]
    assert (await _ledger_entry(database, reservation.id)).status is LedgerStatus.RELEASED
    assert len(await _rows(database, identifier)) == 4

    async with database.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None
        row.ingest_status = IngestStatus.PENDING
        row.error_reason = None

    resuming = BilledResumableOcr()
    second = _ingestor(database, storage, metering, pipeline=_scan_pipeline(resuming))
    subscription, reservation = await _hold(database, metering, student, second)
    done = await second.run(
        identifier, language="en", subscription=subscription, reservation=reservation
    )
    await second.metering.close(subscription, reservation, succeeded=True)

    page = metering.vendor_credits(Vendor.AZURE_DOCUMENT_INTELLIGENCE, 1, datetime.now(UTC))
    entry = await _ledger_entry(database, reservation.id)
    assert done.status is IngestStatus.READY
    assert resuming.read == [5, 6]
    assert done.ocr_pages == 2
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == 2 * page
    assert len(await _rows(database, identifier)) == 6

    async with database.session() as session:
        chunks = (
            await session.execute(
                select(func.count())
                .select_from(CorpusDocument)
                .where(CorpusDocument.id == identifier)
            )
        ).scalar_one()
    assert chunks == 1
