"""The Library upload path: a student's personal file becoming a retrievable
`corpus_documents` row (§16.1, §7.6, §7.7).

**`AttachmentIngestor`'s twin, not its reuse.** `eulen/chat/ingestion.py` owns the
`attachments` table; this owns `library_items`. Both call the same
`eulen/knowledge/ingestion/pipeline.py` — the route table, the born-digital branch, the
quality gates, the chunker — and nothing else, exactly as chat's own module states for
the batch-versus-interactive split (§32.28). Building one ingestor for both tables would
either give `workspace` a dependency on `chat`'s row shape or give `chat` one on
`workspace`'s, and neither package depends on the other today.

**`document_id` is the Library item's own id**, the same alias `chat/ingestion.py`
establishes for attachments — `knowledge/library.py`'s personal-material rung resolves
either identifier straight to a document id.

**Held and charged exactly as an attachment is**, through the one `UploadMetering` both
ingestors share (`eulen/knowledge/ingestion/metering.py`): the upload reserves the same
action, runs the same pipeline, and costs the same pages, seconds and tokens.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.ledger import Reservation
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, sha256_digest
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge.corpus import EmbedManyFn
from eulen.knowledge.ingestion.grobid import GrobidClient
from eulen.knowledge.ingestion.hardening import SanitisationError
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.pipeline import Extraction, Pipeline, RouteUnavailableError
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.sniff import UnrecognisedUploadError
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusDocument,
    DocumentKind,
)
from eulen.workspace.models import LibraryIngestStatus, LibraryItem

logger = logging.getLogger(__name__)


class ObjectNotUploadedError(RuntimeError):
    """The presigned upload has not landed yet — the same retryable state
    `chat/ingestion.py` names for an attachment."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"No object is stored at {key}; the upload has not arrived.")


class LibraryIngestErrorReason:
    """Stable failure codes for `library_items.error_reason` (§26.3) — the same
    vocabulary `chat/ingestion.py`'s `IngestErrorReason` uses for an attachment."""

    DIGEST_MISMATCH: Final = "digest_mismatch"
    TYPE_REJECTED: Final = "type_rejected"
    NOT_SANITISABLE: Final = "not_sanitisable"
    PARSE_FAILED: Final = "parse_failed"
    ROUTE_UNAVAILABLE: Final = "route_unavailable"
    NO_CONTENT: Final = "no_content"
    INSUFFICIENT_CREDITS: Final = "insufficient_credits"
    """The file is larger than the student's window can hold: refused before any page of it
    was billed, with the window to refill as the remedy."""

    UPLOAD_NOT_RECEIVED: Final = "upload_not_received"
    NOT_DISPATCHED: Final = "not_dispatched"
    """The ingestion could not be handed to a worker at all, so nothing will ever run it —
    recorded, with the reservation returned, rather than left `pending` holding credits."""


@dataclass(frozen=True, slots=True)
class LibraryIngestionResult:
    status: LibraryIngestStatus
    chunks: int = 0
    engine: str = ""
    page_count: int | None = None
    error_reason: str | None = None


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

    async def run(
        self,
        library_item_id: uuid.UUID,
        *,
        language: str | None = None,
        subscription: Subscription | None = None,
        reservation: Reservation | None = None,
    ) -> LibraryIngestionResult:
        """Ingest one Library upload, holding before each billed step (§16.1, §18.5).

        `reservation` is the upload's hold; without one — a test driving the pipeline alone
        — nothing is held or recorded.
        """
        async with self.database.session() as session:
            item = await session.get(LibraryItem, library_item_id)
            if item is None:
                logger.warning(
                    "Ingestion asked for a Library item that does not exist",
                    extra={"library_item_id": str(library_item_id)},
                )
                return LibraryIngestionResult(status=LibraryIngestStatus.FAILED)
            if item.ingest_status is LibraryIngestStatus.READY:
                return LibraryIngestionResult(
                    status=LibraryIngestStatus.READY,
                    engine=item.ingest_engine or "",
                    page_count=item.page_count,
                )
            item.ingest_status = LibraryIngestStatus.PROCESSING
            item.error_reason = None
            declared_mime = item.mime
            expected_digest = item.sha256
            owner_user_id = item.user_id
            storage_key = item.storage_key
            filename = item.title

        if storage_key is None or declared_mime is None or expected_digest is None:
            return await self._fail(library_item_id, LibraryIngestErrorReason.TYPE_REJECTED)

        # Raises `ObjectNotUploadedError` while the upload is still in flight; the job retries,
        # and on its last attempt calls `abandon` instead (`eulen/workspace/jobs.py`).
        data = await self._download(storage_key)

        digest = sha256_digest(data)
        if digest != expected_digest:
            # Not the content its address names, so nobody's upload (`chat/ingestion.py`
            # gives the full reason): deleted rather than stored for good.
            await self.storage.delete(storage_key)
            return await self._fail(library_item_id, LibraryIngestErrorReason.DIGEST_MISMATCH)

        try:
            bound = await asyncio.to_thread(
                self.pipeline.billing_bound, data, declared_mime=declared_mime
            )
        except UnrecognisedUploadError:
            return await self._fail(library_item_id, LibraryIngestErrorReason.TYPE_REJECTED)
        except SanitisationError:
            return await self._fail(library_item_id, LibraryIngestErrorReason.NOT_SANITISABLE)
        except DocumentParseError:
            return await self._fail(library_item_id, LibraryIngestErrorReason.PARSE_FAILED)
        if await self.metering.paused(reservation, bound):
            return await self._fail(library_item_id, LibraryIngestErrorReason.ROUTE_UNAVAILABLE)
        if not await self.metering.hold(
            subscription, reservation, self.metering.bound_credits(bound)
        ):
            return await self._fail(library_item_id, LibraryIngestErrorReason.INSUFFICIENT_CREDITS)

        try:
            extraction = await asyncio.to_thread(
                self.pipeline.extract, data, declared_mime=declared_mime, language=language
            )
        except UnrecognisedUploadError:
            return await self._fail(library_item_id, LibraryIngestErrorReason.TYPE_REJECTED)
        except SanitisationError:
            return await self._fail(library_item_id, LibraryIngestErrorReason.NOT_SANITISABLE)
        except RouteUnavailableError:
            return await self._fail(library_item_id, LibraryIngestErrorReason.ROUTE_UNAVAILABLE)
        except DocumentParseError:
            return await self._fail(library_item_id, LibraryIngestErrorReason.PARSE_FAILED)

        self.metering.record_extraction(reservation, extraction)
        if not extraction.chunks:
            return await self._fail(library_item_id, LibraryIngestErrorReason.NO_CONTENT)

        await self._write(
            library_item_id,
            owner_user_id=owner_user_id,
            extraction=extraction,
            language=language,
            filename=filename,
            digest=digest,
            subscription=subscription,
            reservation=reservation,
        )
        if extraction.entry.route is IngestionRoute.PAGED and self.grobid.available():
            references = await self.grobid.references(data)
            if references:
                logger.info(
                    "References extracted from a Library upload",
                    extra={"grobid_reference_count": len(references)},
                )

        async with self.database.session() as session:
            item = await session.get(LibraryItem, library_item_id)
            if item is not None:
                item.mime = extraction.entry.mime
                item.ingest_status = LibraryIngestStatus.READY
                item.ingest_engine = extraction.document.engine
                item.page_count = extraction.document.page_count
                item.error_reason = None
                item.ingested_at = datetime.now(UTC)

        return LibraryIngestionResult(
            status=LibraryIngestStatus.READY,
            chunks=len(extraction.chunks),
            engine=extraction.document.engine,
            page_count=extraction.document.page_count,
        )

    async def _download(self, key: str) -> bytes:
        if not await self.storage.exists(key):
            raise ObjectNotUploadedError(key)
        return await self.storage.get(key)

    async def abandon(self, library_item_id: uuid.UUID, reason: str) -> LibraryIngestionResult:
        """The terminal state for an item whose work never ran — an upload that never arrived
        after every retry, or one that could not be dispatched at all (§24.3's durable failure
        record, never a row left `processing`). A row that did become `ready` meanwhile is
        left as it is."""
        async with self.database.session() as session:
            item = await session.get(LibraryItem, library_item_id)
            if item is not None and item.ingest_status is LibraryIngestStatus.READY:
                return LibraryIngestionResult(status=LibraryIngestStatus.READY)
        return await self._fail(library_item_id, reason)

    async def _fail(self, library_item_id: uuid.UUID, reason: str) -> LibraryIngestionResult:
        async with self.database.session() as session:
            item = await session.get(LibraryItem, library_item_id)
            if item is not None:
                item.ingest_status = LibraryIngestStatus.FAILED
                item.error_reason = reason
        return LibraryIngestionResult(status=LibraryIngestStatus.FAILED, error_reason=reason)

    async def _write(
        self,
        library_item_id: uuid.UUID,
        *,
        owner_user_id: uuid.UUID,
        extraction: Extraction,
        language: str | None,
        filename: str,
        digest: str,
        subscription: Subscription | None,
        reservation: Reservation | None,
    ) -> None:
        now = datetime.now(UTC)
        document_language = language or ""
        async with self.database.session() as session:
            existing = await session.get(CorpusDocument, library_item_id)
            if existing is not None:
                # Superseded rather than deleted (`knowledge/lifecycle.py`). A re-ingest
                # reaching here has already passed the `READY` short-circuit above, so the
                # item's chunks were never citable and deleting them was safe — but "safe
                # because of a guard three call frames up" is not a property this file
                # states or a future edit preserves, and there is one lifecycle for a
                # replaced document rather than one per caller's confidence.
                await lifecycle.supersede(session, library_item_id)
                existing.title = filename.strip()[:200] or "Untitled upload"
                existing.language = document_language
                existing.born_digital = extraction.document.born_digital
                existing.parse_engine = extraction.document.engine
                existing.parse_confidence = extraction.parse_confidence
                existing.content_sha256 = digest
                document = existing
            else:
                document = await corpus.add_document(
                    session,
                    kind=DocumentKind.USER_UPLOAD,
                    title=filename.strip()[:200] or "Untitled upload",
                    language=document_language,
                    licence_cleared_at=now,
                    owner_user_id=owner_user_id,
                    born_digital=extraction.document.born_digital,
                    parse_engine=extraction.document.engine,
                    parse_confidence=extraction.parse_confidence,
                    content_sha256=digest,
                    document_id=library_item_id,
                )

            written = []
            for piece in extraction.chunks:
                written.append(
                    await corpus.add_chunk(
                        session,
                        document,
                        body=piece.text,
                        order_index=piece.order_index,
                        page=piece.page,
                        bbox=piece.bbox.as_json() if piece.bbox is not None else None,
                        quality_flags=piece.flag_values,
                        english_configuration=self.english_configuration,
                        arabic_configuration=self.arabic_configuration,
                    )
                )
            await self._embed(session, written, subscription, reservation)

    async def _embed(
        self,
        session: AsyncSession,
        chunks: list[CorpusChunk],
        subscription: Subscription | None,
        reservation: Reservation | None,
    ) -> None:
        """Attach vectors to freshly written chunks, held for before they are made (§18.9).

        A window that cannot hold them, or a provider that fails, leaves the chunks lexically
        rankable — §11.6's degradation rather than an ingestion that failed.
        """
        if self.embed is None or self.embedding_model is None or not chunks:
            return
        if not await self.metering.hold_embedding(
            subscription,
            reservation,
            self.embedding_model,
            [chunk.token_count or 0 for chunk in chunks],
        ):
            logger.info("The window cannot hold this upload's embedding; indexed lexically only")
            return
        embedded = await self.embed(tuple(chunk.text for chunk in chunks))
        self.metering.record_calls(reservation, embedded.calls)
        if embedded.vectors is None:
            return
        for chunk, vector in zip(chunks, embedded.vectors, strict=False):
            await corpus.add_embedding(session, chunk, model=self.embedding_model, embedding=vector)


__all__ = [
    "LibraryIngestErrorReason",
    "LibraryIngestionResult",
    "LibraryIngestor",
    "ObjectNotUploadedError",
]
