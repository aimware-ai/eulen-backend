"""The scheduled sweep that ends an upload no worker will ever finish (§7.7, §24.3, §24.4).

An ingestion job can die without writing anything: the process is killed mid-OCR, the broker
loses the job, a deploy lands between the claim and the write. The row then sits `processing`
for good, the student's spinner never resolves, and its action counts as an upload still
running until the action sweep releases it — a state the product has no word for. The sweep
gives it one (`failed` / `interrupted`) at the same horizon the action sweep uses, so the two
agree about when a job is no longer alive.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from eulen.accounts.models import User
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.ingestion import AttachmentStore
from eulen.data.engine import Database
from eulen.data.objects import StoragePrefix, content_addressed_key
from eulen.data.scheduling import DueWork
from eulen.knowledge.ingestion.upload import IngestErrorReason
from eulen.knowledge.jobs import (
    CONTEXT_INGESTION_SWEEP,
    STALLED_SWEEP_INTERVAL,
    SWEEP_STALLED_INGESTIONS,
    IngestionSweep,
    sweep_stalled_ingestions,
)
from eulen.workspace.ingestion import LibraryStore
from eulen.workspace.models import LibraryIngestStatus, LibraryItem, LibraryItemKind

HORIZON = timedelta(hours=2)

pytestmark = pytest.mark.usefixtures("database")


@pytest.fixture
async def owner(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


def _context(database: Database) -> dict[str, object]:
    return {
        CONTEXT_INGESTION_SWEEP: IngestionSweep(
            database=database,
            horizon=HORIZON,
            attachments=AttachmentStore(database),
            library=LibraryStore(database),
        )
    }


async def _attachment(
    database: Database, owner: uuid.UUID, status: IngestStatus, *, age: timedelta
) -> uuid.UUID:
    identifier = uuid.uuid4()
    digest = uuid.uuid4().hex * 2
    async with database.session() as session:
        session.add(
            Attachment(
                id=identifier,
                owner_user_id=owner,
                filename="notes.pdf",
                storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
                mime="application/pdf",
                bytes=10,
                sha256=digest,
                ingest_status=status,
                ingest_status_changed_at=datetime.now(UTC) - age,
            )
        )
    return identifier


async def _item(
    database: Database, owner: uuid.UUID, status: LibraryIngestStatus, *, age: timedelta
) -> uuid.UUID:
    identifier = uuid.uuid4()
    digest = uuid.uuid4().hex * 2
    async with database.session() as session:
        session.add(
            LibraryItem(
                id=identifier,
                user_id=owner,
                kind=LibraryItemKind.UPLOAD,
                title="notes.pdf",
                tags=[],
                mime="application/pdf",
                bytes=10,
                sha256=digest,
                storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
                ingest_status=status,
                ingest_status_changed_at=datetime.now(UTC) - age,
            )
        )
    return identifier


async def test_a_row_stuck_past_the_horizon_is_ended_as_interrupted(
    database: Database, owner: uuid.UUID
) -> None:
    pending = await _attachment(database, owner, IngestStatus.PENDING, age=HORIZON * 2)
    processing = await _attachment(database, owner, IngestStatus.PROCESSING, age=HORIZON * 2)
    item = await _item(database, owner, LibraryIngestStatus.PROCESSING, age=HORIZON * 2)

    ended = await sweep_stalled_ingestions(_context(database))

    assert ended == 3
    async with database.session() as session:
        for identifier in (pending, processing):
            row = await session.get(Attachment, identifier)
            assert row is not None
            assert row.ingest_status is IngestStatus.FAILED
            assert row.error_reason == IngestErrorReason.INTERRUPTED
        library = await session.get(LibraryItem, item)
    assert library is not None
    assert library.ingest_status is LibraryIngestStatus.FAILED
    assert library.error_reason == IngestErrorReason.INTERRUPTED


async def test_a_row_still_inside_the_horizon_is_left_alone(
    database: Database, owner: uuid.UUID
) -> None:
    """A scanned book legitimately takes minutes; the horizon is the action's lease (two hours),
    well past the job's own one-hour ceiling."""
    running = await _attachment(database, owner, IngestStatus.PROCESSING, age=timedelta(minutes=30))

    assert await sweep_stalled_ingestions(_context(database)) == 0

    async with database.session() as session:
        row = await session.get(Attachment, running)
    assert row is not None
    assert row.ingest_status is IngestStatus.PROCESSING


async def test_a_ready_or_already_failed_row_is_never_touched(
    database: Database, owner: uuid.UUID
) -> None:
    ready = await _attachment(database, owner, IngestStatus.READY, age=HORIZON * 5)
    failed = await _attachment(database, owner, IngestStatus.FAILED, age=HORIZON * 5)
    async with database.session() as session:
        row = await session.get(Attachment, failed)
        assert row is not None
        row.error_reason = IngestErrorReason.PARSE_FAILED

    assert await sweep_stalled_ingestions(_context(database)) == 0

    async with database.session() as session:
        kept = await session.get(Attachment, ready)
        reason = await session.get(Attachment, failed)
    assert kept is not None
    assert kept.ingest_status is IngestStatus.READY
    assert reason is not None
    assert reason.error_reason == IngestErrorReason.PARSE_FAILED  # not overwritten


async def test_running_it_twice_ends_each_row_once(database: Database, owner: uuid.UUID) -> None:
    await _attachment(database, owner, IngestStatus.PROCESSING, age=HORIZON * 2)

    assert await sweep_stalled_ingestions(_context(database)) == 1
    assert await sweep_stalled_ingestions(_context(database)) == 0


async def test_it_schedules_its_own_successor_before_doing_any_work(
    database: Database,
) -> None:
    """Every sweep does, so one that fails cannot lose its schedule (OPERATIONS §3)."""
    await sweep_stalled_ingestions(_context(database))

    async with database.session() as session:
        rows = list(
            (
                await session.execute(
                    select(DueWork).where(DueWork.kind == SWEEP_STALLED_INGESTIONS)
                )
            ).scalars()
        )
    assert len(rows) == 1
    assert rows[0].next_run_at > datetime.now(UTC) + STALLED_SWEEP_INTERVAL - timedelta(minutes=1)
