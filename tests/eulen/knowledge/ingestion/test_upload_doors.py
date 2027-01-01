"""How an upload that could not be read ends, at both doors: through each store's own claim, for the
reservation it was sent under, against real Postgres. The bucket is a double, so this runs where
the doors' own modules, which need a real one, do not."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.metering import LedgerStatus
from eulen.accounts.models import User
from eulen.chat.attachments import Attachment
from eulen.chat.ingestion import AttachmentStore
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.knowledge.ingestion.staging import reading_for
from eulen.knowledge.ingestion.upload import IngestErrorReason, UploadStore
from eulen.workspace.ingestion import LibraryStore
from eulen.workspace.models import LibraryItem
from tests.eulen.chat.test_ingestion import (
    TEXT,
    FakeStorage,
    _admitted,
    _attachment,
    _ingestor,
    _ledger_entry,
    _metering,
    _run,
)
from tests.eulen.workspace.test_library_ingestion import _item

BLANK = b"   \n  "


@pytest.fixture
async def student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email="doors@example.edu.jo", email_verified_at=datetime.now(UTC))
        session.add(user)
        await session.flush()
        return user.id


async def _row(session: AsyncSession, door: str, identifier: uuid.UUID) -> Attachment | LibraryItem:
    row = (
        await session.get(Attachment, identifier)
        if door == "chat"
        else await session.get(LibraryItem, identifier)
    )
    assert row is not None
    return row


@pytest.mark.parametrize("door", ["chat", "library"])
@pytest.mark.parametrize(
    ("landed", "reason"),
    [
        (b"different bytes entirely", IngestErrorReason.DIGEST_MISMATCH),
        (BLANK, IngestErrorReason.NO_CONTENT),
    ],
    ids=["not-what-was-declared", "nothing-to-read"],
)
async def test_an_upload_that_could_not_be_read_says_so_and_costs_nothing(
    database: Database,
    student: uuid.UUID,
    database_settings: Any,
    redis: RedisConnection,
    door: str,
    landed: bytes,
    reason: str,
) -> None:
    metering = _metering(database_settings, redis, database)
    _, reservation = await _admitted(database, metering, student)
    store: UploadStore
    if door == "chat":
        store = AttachmentStore(database)
        identifier, key = await _attachment(
            database, student, BLANK, mime=TEXT, filename="empty.txt"
        )
    else:
        store = LibraryStore(database)
        identifier, key = await _item(database, student, BLANK, mime=TEXT, title="empty.txt")
    async with database.session() as session:
        (await _row(session, door, identifier)).ingest_engine = reading_for(reservation.id)
    ingestor = replace(_ingestor(database, FakeStorage({key: landed}), metering).core, store=store)

    assert await _run(ingestor, identifier, reservation) == "failed"

    async with database.session() as session:
        row = await _row(session, door, identifier)
        assert row.ingest_status is not None
        assert (row.ingest_status.value, row.error_reason) == ("failed", reason)
    entry = await _ledger_entry(database, reservation.id)
    assert (entry.status, entry.charged_credits) == (LedgerStatus.RELEASED, Decimal(0))
