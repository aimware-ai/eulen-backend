"""The interactive attachment path: a student's upload becoming retrievable chunks (§7.6,
§7.7, §18.5, §24.3, §32.28).

**Seconds, not minutes — and that is the whole reason this is not `knowledge/ingestion/
batch.py`** (§32.28). A student waiting on a lecture-slide upload has a different latency,
quality and cost profile from a textbook on a rented batch machine, and treating the two as
one capability would force one engine choice to serve two incompatible requirements. What they
share is `knowledge/ingestion/pipeline.py` — the route table, the born-digital branch, the
quality gates and the chunker — and nothing else.

**This module lives in `chat` because `chat` owns `attachments`** (§4.2). The flow itself —
claim, download, verify, clear, extract, write, settle — is written once in
`knowledge/ingestion/upload.py` and shared with the Library door; what is here is the one
thing that differs, which table holds an attachment's state, and the wrapper that returns it in
the shape the attachment routes and tests read. The direction is one-way: `chat` reads the
corpus writer, never the reverse.

**Idempotent, keyed on the SHA-256** (§24.3: *"Ingestion keys on the attachment's `sha256`"*).
At-least-once execution is assumed, so a retried job re-derives the same digest, finds the same
object, writes the same document under the attachment's own id, and replaces its chunks rather
than appending a second copy. A job that runs twice produces one corpus document.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.ledger import Reservation
from eulen.accounts.subscriptions import Subscription
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.knowledge.corpus import EmbedManyFn
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.staging import READING, read_for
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


@dataclass(frozen=True, slots=True)
class IngestionResult:
    """What one attachment ingestion produced."""

    status: IngestStatus
    chunks: int = 0
    engine: str = ""
    page_count: int | None = None
    error_reason: str | None = None
    ocr_pages: int = 0
    """Pages an OCR engine read. Zero for every born-digital document, which is the
    instrument §10.3.2's verification asks for rather than an inspection of the code."""


class AttachmentStore:
    """`attachments` as the upload flow's state store, and the one row rule the sweep applies."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def claim(
        self, subject_id: uuid.UUID, action: uuid.UUID | None
    ) -> UploadSubject | UploadOutcome | None:
        async with self._database.session() as session:
            attachment = await session.get(
                Attachment, subject_id, with_for_update={"key_share": True}
            )
            if attachment is None:
                return None
            stored_key = None
            if attachment.ingest_status is not IngestStatus.READY:
                if read_for(attachment.ingest_engine) not in (None, action):
                    return UploadOutcome(ready=False)
                attachment.ingest_status = IngestStatus.PROCESSING
                attachment.ingest_status_changed_at = datetime.now(UTC)
                attachment.error_reason = None
            elif attachment.read_again_for(action):
                stored_key = attachment.storage_key
            else:
                # §24.3's at-least-once execution: a retry of a completed job is a no-op
                # rather than a second corpus document. So is one that finds the picture being
                # read again for another action, which is the one its student is to pay.
                return UploadOutcome(
                    ready=True,
                    engine="" if attachment.shown_unread else attachment.ingest_engine or "",
                    page_count=attachment.page_count,
                )
            return UploadSubject(
                id=attachment.id,
                owner_user_id=attachment.owner_user_id,
                title=attachment.filename,
                mime=attachment.mime,
                bytes=attachment.bytes,
                sha256=attachment.sha256,
                stored_key=stored_key,
                action=action,
            )

    async def owner_of(self, subject_id: uuid.UUID) -> uuid.UUID | None:
        async with self._database.session() as session:
            attachment = await session.get(Attachment, subject_id)
            return attachment.owner_user_id if attachment is not None else None

    async def standing(self, session: AsyncSession, subject_id: uuid.UUID) -> Standing | None:
        """An attachment is never removed, since the messages that carry it keep it (§7.4). It goes
        only with its account (`analytics.account_erasure`), whose delete waits for this lock. So
        does a new name for its file (`kit.files.store`), which a document written first then
        takes, and one written after is given here."""
        attachment = await session.get(Attachment, subject_id, with_for_update={"key_share": True})
        return None if attachment is None else Standing(title=attachment.filename)

    async def mark_ready(
        self, subject_id: uuid.UUID, extraction: Extraction, action: uuid.UUID | None
    ) -> bool:
        async with self._database.session() as session:
            attachment = await session.get(
                Attachment, subject_id, with_for_update={"key_share": True}
            )
            if attachment is None:
                return False
            if (
                not extraction.document.engine
                and attachment.ingest_engine
                and not attachment.read_again_for(action)
            ):
                # Another run read it, or is reading it.
                return attachment.ingest_status is IngestStatus.READY
            now = datetime.now(UTC)
            attachment.mime = extraction.entry.mime
            attachment.ingest_status = IngestStatus.READY
            attachment.ingest_status_changed_at = now
            attachment.ingest_engine = extraction.document.engine
            attachment.page_count = extraction.document.page_count
            attachment.error_reason = None
            attachment.ingested_at = now
            return True

    async def mark_failed(
        self, subject_id: uuid.UUID, reason: str, action: uuid.UUID | None
    ) -> bool | None:
        async with self._database.session() as session:
            attachment = await session.get(
                Attachment, subject_id, with_for_update={"key_share": True}
            )
            if attachment is None:
                return None
            if attachment.ingest_status is IngestStatus.READY:
                attachment.stop_reading_again(action)
                return False
            if attachment.ingest_status is IngestStatus.FAILED:
                return None  # It already says why.
            if read_for(attachment.ingest_engine) not in (None, action):
                return None
            attachment.ingest_status = IngestStatus.FAILED
            attachment.ingest_status_changed_at = datetime.now(UTC)
            attachment.error_reason = reason
            return True

    async def end_stalled(self, session: AsyncSession, *, cutoff: datetime, now: datetime) -> int:
        """End every attachment left non-terminal past `cutoff` (§24.3, §4.3 B7).

        The stalled-ingestion sweep owns the schedule and ends the Library items; this row is
        `chat`'s, so the statement lives here and the sweep calls it through the shape it
        declares (`knowledge.jobs.StalledAttachments`) — with the sweep's own session, so both
        halves commit together.

        A picture being read again is `ready` and stays so; what it lets go of is the reading.
        """
        await session.execute(
            update(Attachment)
            .where(
                Attachment.ingest_status == IngestStatus.READY,
                Attachment.ingest_engine.startswith(READING),
                Attachment.ingest_status_changed_at < cutoff,
            )
            .values(ingest_engine="")
        )
        result = await session.execute(
            update(Attachment)
            .where(
                Attachment.ingest_status.in_((IngestStatus.PENDING, IngestStatus.PROCESSING)),
                Attachment.ingest_status_changed_at < cutoff,
            )
            .values(
                ingest_status=IngestStatus.FAILED,
                ingest_status_changed_at=now,
                error_reason=IngestErrorReason.INTERRUPTED,
            )
        )
        return int(getattr(result, "rowcount", 0) or 0)


@dataclass(frozen=True, slots=True)
class AttachmentIngestor:
    """Everything the interactive path needs, assembled once per worker process."""

    database: Database
    storage: ObjectStorage
    pipeline: Pipeline
    grobid: GrobidClient
    metering: UploadMetering
    english_configuration: str
    arabic_configuration: str
    embedding_model: str | None = None
    embed: EmbedManyFn | None = None
    """How a batch of chunk texts becomes vectors, or `None` where no model is configured.

    `None` is a real state (§32.44): §10.5's lexical arm still ranks the chunks, which is the
    degradation §11.6 asks for rather than a document that failed to ingest.
    """

    @property
    def core(self) -> UploadIngestor:
        """The shared flow, over this table."""
        return UploadIngestor(
            database=self.database,
            storage=self.storage,
            pipeline=self.pipeline,
            grobid=self.grobid,
            metering=self.metering,
            store=AttachmentStore(self.database),
            english_configuration=self.english_configuration,
            arabic_configuration=self.arabic_configuration,
            embedding_model=self.embedding_model,
            embed=self.embed,
            shows_images=True,
        )

    async def run(
        self,
        attachment_id: uuid.UUID,
        *,
        language: str | None = None,
        subscription: Subscription | None = None,
        reservation: Reservation | None = None,
    ) -> IngestionResult:
        """Ingest one attachment, end to end (§7.7).

        `language` is the owner's interface language and is **not** a claim about the file:
        an Arabic-interface student reads English course material, and treating the one as the
        other sent English pages to a billed OCR engine and forced an Arabic prior on a
        transcriber. It labels a document whose own text says nothing (see
        `UploadIngestor.run`).
        """
        outcome = await self.core.run(
            attachment_id,
            fallback_language=language,
            subscription=subscription,
            reservation=reservation,
        )
        return IngestionResult(
            status=IngestStatus.READY if outcome.ready else IngestStatus.FAILED,
            chunks=outcome.chunks,
            engine=outcome.engine,
            page_count=outcome.page_count,
            error_reason=outcome.error_reason,
            ocr_pages=outcome.ocr_pages,
        )


__all__ = ["AttachmentIngestor", "AttachmentStore", "IngestionResult"]
