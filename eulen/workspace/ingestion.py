"""The Library upload path: a student's personal file becoming a retrievable
`corpus_documents` row (§16.1, §7.6, §7.7).

**`AttachmentIngestor`'s twin over a different table — and the same flow.** `eulen/chat/
ingestion.py` owns the `attachments` table; this owns `library_items`. Both run
`knowledge/ingestion/upload.py`, which is the route table, the born-digital branch, the quality
gates, the chunker, the cost clearance and the settlement written once. They were once two copies,
and the copies drifted; what is left here is the one thing that differs, which row holds an upload's
state. Building one ingestor for both tables would give `workspace` a dependency on `chat`'s row
shape or the reverse, and neither package depends on the other today.

**`document_id` is the Library item's own id**, the same alias `chat/ingestion.py`
establishes for attachments — `knowledge/library.py`'s personal-material rung resolves
either identifier straight to a document id.

**Charged exactly as an attachment is**, through the one `UploadMetering` both
ingestors share (`eulen/knowledge/ingestion/metering.py`): the upload admits the same
action, runs the same pipeline, and costs the same pages, seconds and tokens.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.ledger import Reservation
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.knowledge.corpus import EmbedManyFn
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.staging import read_for
from eulen.knowledge.ingestion.upload import (
    Extraction,
    GrobidClient,
    IngestErrorReason,
    Pipeline,
    Standing,
    UploadIngestor,
    UploadOutcome,
    UploadSubject,
)
from eulen.workspace.models import LibraryIngestStatus, LibraryItem


@dataclass(frozen=True, slots=True)
class LibraryIngestionResult:
    status: LibraryIngestStatus
    chunks: int = 0
    engine: str = ""
    page_count: int | None = None
    error_reason: str | None = None


class LibraryStore:
    """`library_items` as the upload flow's state store."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def claim(
        self, subject_id: uuid.UUID, action: uuid.UUID | None
    ) -> UploadSubject | UploadOutcome | None:
        async with self._database.session() as session:
            item = await session.get(LibraryItem, subject_id, with_for_update={"key_share": True})
            if item is None:
                return None
            if item.ingest_status is LibraryIngestStatus.READY:
                return UploadOutcome(
                    ready=True, engine=item.ingest_engine or "", page_count=item.page_count
                )
            if read_for(item.ingest_engine) not in (None, action):
                return UploadOutcome(ready=False)
            if item.mime is None or item.bytes is None or item.sha256 is None:
                # Not an upload at all — a bookmark has nothing to ingest — and saying so is the
                # state.
                item.ingest_status = LibraryIngestStatus.FAILED
                item.ingest_status_changed_at = datetime.now(UTC)
                item.error_reason = IngestErrorReason.TYPE_REJECTED
                return UploadOutcome(ready=False, error_reason=IngestErrorReason.TYPE_REJECTED)
            item.ingest_status = LibraryIngestStatus.PROCESSING
            item.ingest_status_changed_at = datetime.now(UTC)
            item.error_reason = None
            return UploadSubject(
                id=item.id,
                owner_user_id=item.user_id,
                title=item.title,
                mime=item.mime,
                bytes=item.bytes,
                sha256=item.sha256,
                action=action,
            )

    async def owner_of(self, subject_id: uuid.UUID) -> uuid.UUID | None:
        async with self._database.session() as session:
            item = await session.get(LibraryItem, subject_id)
            return item.user_id if item is not None else None

    async def standing(self, session: AsyncSession, subject_id: uuid.UUID) -> Standing | None:
        """The item, locked as removal, restoration and erasure lock it (`library._locked_item`),
        and in their order: the item, then its document."""
        item = await session.get(LibraryItem, subject_id, with_for_update={"key_share": True})
        return None if item is None else Standing(removed_at=item.deleted_at)

    async def mark_ready(
        self, subject_id: uuid.UUID, extraction: Extraction, action: uuid.UUID | None
    ) -> bool:
        async with self._database.session() as session:
            item = await session.get(LibraryItem, subject_id, with_for_update={"key_share": True})
            if item is None:
                return False
            now = datetime.now(UTC)
            item.mime = extraction.entry.mime
            item.ingest_status = LibraryIngestStatus.READY
            item.ingest_status_changed_at = now
            item.ingest_engine = extraction.document.engine
            item.page_count = extraction.document.page_count
            item.error_reason = None
            item.ingested_at = now
            return True

    async def mark_failed(
        self, subject_id: uuid.UUID, reason: str, action: uuid.UUID | None
    ) -> bool | None:
        async with self._database.session() as session:
            item = await session.get(LibraryItem, subject_id, with_for_update={"key_share": True})
            if item is None:
                return None
            if item.ingest_status is LibraryIngestStatus.READY:
                return False
            if item.ingest_status is LibraryIngestStatus.FAILED:
                return None  # It already says why.
            if read_for(item.ingest_engine) not in (None, action):
                return None
            item.ingest_status = LibraryIngestStatus.FAILED
            item.ingest_status_changed_at = datetime.now(UTC)
            item.error_reason = reason
            return True

    async def end_stalled(self, session: AsyncSession, *, cutoff: datetime, now: datetime) -> int:
        """End every Library item left non-terminal past `cutoff` (§24.3, §4.3 B5).

        The stalled-ingestion sweep owns the schedule and lives in `knowledge`; this row is
        `workspace`'s, so the statement lives here and the sweep calls it through the shape it
        declares (`knowledge.jobs.StalledLibraryItems`) — with the sweep's own session, so the
        Library half and `chat`'s attachment half still commit together.
        """
        result = await session.execute(
            update(LibraryItem)
            .where(
                LibraryItem.ingest_status.in_(
                    (LibraryIngestStatus.PENDING, LibraryIngestStatus.PROCESSING)
                ),
                LibraryItem.ingest_status_changed_at < cutoff,
            )
            .values(
                ingest_status=LibraryIngestStatus.FAILED,
                ingest_status_changed_at=now,
                error_reason=IngestErrorReason.INTERRUPTED,
            )
        )
        return int(getattr(result, "rowcount", 0) or 0)


@dataclass(frozen=True, slots=True)
class LibraryIngestor:
    database: Database
    storage: ObjectStorage
    pipeline: Pipeline
    grobid: GrobidClient
    metering: UploadMetering
    english_configuration: str
    arabic_configuration: str
    embedding_model: str | None = None
    embed: EmbedManyFn | None = None

    @property
    def core(self) -> UploadIngestor:
        """The shared flow, over this table."""
        return UploadIngestor(
            database=self.database,
            storage=self.storage,
            pipeline=self.pipeline,
            grobid=self.grobid,
            metering=self.metering,
            store=LibraryStore(self.database),
            english_configuration=self.english_configuration,
            arabic_configuration=self.arabic_configuration,
            embedding_model=self.embedding_model,
            embed=self.embed,
        )

    async def run(
        self,
        library_item_id: uuid.UUID,
        *,
        language: str | None = None,
        subscription: Subscription | None = None,
        reservation: Reservation | None = None,
    ) -> LibraryIngestionResult:
        """Ingest one Library upload, clearing each billed step first (§16.1, §18.5).

        `reservation` is the upload's action; without one — a test driving the pipeline alone
        — nothing is cleared or recorded. `language` is the owner's interface language, a label of
        last resort for a document that says nothing of its own (`UploadIngestor.run`).
        """
        outcome = await self.core.run(
            library_item_id,
            fallback_language=language,
            subscription=subscription,
            reservation=reservation,
        )
        return LibraryIngestionResult(
            status=LibraryIngestStatus.READY if outcome.ready else LibraryIngestStatus.FAILED,
            chunks=outcome.chunks,
            engine=outcome.engine,
            page_count=outcome.page_count,
            error_reason=outcome.error_reason,
        )


__all__ = ["LibraryIngestionResult", "LibraryIngestor", "LibraryStore"]
