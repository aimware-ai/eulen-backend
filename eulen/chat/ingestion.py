"""The interactive attachment path: a student's upload becoming retrievable chunks (§7.6,
§7.7, §18.5, §24.3, §32.28).

**Seconds, not minutes — and that is the whole reason this is not `knowledge/ingestion/
batch.py`** (§32.28). A student waiting on a lecture-slide upload has a different latency,
quality and cost profile from a textbook on a rented batch machine, and treating the two as
one capability would force one engine choice to serve two incompatible requirements. What they
share is `knowledge/ingestion/pipeline.py` — the route table, the born-digital branch, the
quality gates and the chunker — and nothing else.

**This module lives in `chat` because `chat` owns `attachments`** (§4.2). The pipeline it
calls belongs to `knowledge`, and the direction is one-way: `chat` reads the corpus writer,
never the reverse.

**Idempotent, keyed on the SHA-256** (§24.3: *"Ingestion keys on the attachment's
`sha256`"*). At-least-once execution is assumed, so a retried job re-derives the same digest,
finds the same object, writes the same document under the attachment's own id, and replaces
its chunks rather than appending a second copy. A job that runs twice produces one corpus
document.

**The digest and the type are both re-derived here, and that is the point of doing it here.**
A presigned upload means the API never saw the bytes; the client declared a MIME type and a
digest, and §7.6 refuses to trust either. This is the first and only place both claims meet
the thing they describe — before any parser touches them.

**The object may not have arrived yet, and that is not a failure.** `POST /v1/attachments`
returns a presigned URL and enqueues this job; the upload happens afterwards, over a link a
student may be on. A missing object raises so ARQ's bounded exponential backoff retries it,
and an upload that never arrives ends as an honest `failed` row rather than a `pending` one
nobody explains.

**A failed ingestion never leaves a student charged** (§18.5, §29.2). The reservation opened
at the upload endpoint is released in full on every failure path, and closed at its full
weight on success — attachment processing is not token-priced, so there is nothing to
reconcile against and everything to refund when the work did not happen.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import Purpose, Reservation
from eulen.accounts.subscriptions import Subscription
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, sha256_digest
from eulen.knowledge import corpus
from eulen.knowledge.corpus import EmbedManyFn
from eulen.knowledge.ingestion.grobid import GrobidClient
from eulen.knowledge.ingestion.hardening import SanitisationError
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.pipeline import Extraction, Pipeline, RouteUnavailableError
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.runtime import BILLED_OCR_ENGINES
from eulen.knowledge.ingestion.sniff import UnrecognisedUploadError
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusChunkEmbedding,
    CorpusDocument,
    DocumentKind,
)

logger = logging.getLogger(__name__)


class ObjectNotUploadedError(RuntimeError):
    """The presigned upload has not landed yet.

    Raised rather than recorded, so ARQ's bounded exponential backoff retries — which is the
    correct response to a student still uploading over a slow link. When the retries are
    exhausted the job's failure handler writes `upload_not_received`, which is the honest
    terminal state for an upload that never arrived.
    """

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"No object is stored at {key}; the upload has not arrived.")


class IngestErrorReason:
    """The stable codes `attachments.error_reason` carries (§26.3).

    Codes rather than prose, for the reason every other failure in this codebase is: the copy
    a student reads is authored and bilingual (§22.1), and a library's exception text is
    exactly where a credential leaks into durable storage (§21.1).
    """

    DIGEST_MISMATCH: Final = "digest_mismatch"
    """The stored bytes are not the bytes the client said it was uploading (§7.6)."""

    TYPE_REJECTED: Final = "type_rejected"
    """Magic-byte re-validation refused the file. One code for "no accepted type" and "not
    the declared type", so a prober learns nothing from which they got (§21.2)."""

    NOT_SANITISABLE: Final = "not_sanitisable"
    """The file's active content could not be removed, so no parser was given it (§7.6)."""

    PARSE_FAILED: Final = "parse_failed"
    """An engine was given the bytes and could not read them."""

    ROUTE_UNAVAILABLE: Final = "route_unavailable"
    """No engine here serves this file's route (§32.44). Reachable only by a client that
    ignored `GET /v1/capabilities/attachments`."""

    NO_CONTENT: Final = "no_content"
    """The file parsed and held nothing quotable — a blank scan, an empty spreadsheet. A real
    document with nothing in it, which is a different fact from a parse that failed."""

    UPLOAD_NOT_RECEIVED: Final = "upload_not_received"
    """The presigned upload never arrived."""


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


@dataclass(frozen=True, slots=True)
class AttachmentIngestor:
    """Everything the interactive path needs, assembled once per worker process."""

    database: Database
    storage: ObjectStorage
    pipeline: Pipeline
    grobid: GrobidClient
    credits: CreditService
    english_configuration: str
    arabic_configuration: str
    embedding_model: str | None = None
    embed: EmbedManyFn | None = None
    """How a batch of chunk texts becomes vectors, or `None` where no model is configured.

    `None` is a real state (§32.44): §10.5's lexical arm still ranks the chunks, which is the
    degradation §11.6 asks for rather than a document that failed to ingest.
    """

    async def run(
        self, attachment_id: uuid.UUID, *, language: str | None = None
    ) -> IngestionResult:
        """Ingest one attachment, end to end (§7.7).

        `language` is the student's own preferred language, passed as the OCR recognition
        hint. A photograph of Arabic lecture notes carries no declaration of anything, and the
        account's language is the closest thing to one that exists — running it through a
        Latin recognition model would produce confident nonsense every quality gate downstream
        would pass (§22.1).
        """
        async with self.database.session() as session:
            attachment = await session.get(Attachment, attachment_id)
            if attachment is None:
                logger.warning(
                    "Ingestion asked for an attachment that does not exist",
                    extra={"attachment_id": str(attachment_id)},
                )
                return IngestionResult(status=IngestStatus.FAILED)
            if attachment.ingest_status is IngestStatus.READY:
                # §24.3's at-least-once execution: a retry of a completed job is a no-op
                # rather than a second corpus document.
                return IngestionResult(
                    status=IngestStatus.READY,
                    engine=attachment.ingest_engine or "",
                    page_count=attachment.page_count,
                )
            attachment.ingest_status = IngestStatus.PROCESSING
            attachment.error_reason = None
            declared_mime = attachment.mime
            expected_digest = attachment.sha256
            owner_user_id = attachment.owner_user_id
            storage_key = attachment.storage_key
            filename = attachment.filename

        try:
            data = await self._download(storage_key)
        except ObjectNotUploadedError:
            # Left in `processing` deliberately: the job will be retried, and a `failed` row
            # written now would be overwritten by a success two seconds later.
            raise

        digest = sha256_digest(data)
        if digest != expected_digest:
            return await self._fail(attachment_id, IngestErrorReason.DIGEST_MISMATCH)

        try:
            extraction = await asyncio.to_thread(
                self.pipeline.extract,
                data,
                declared_mime=declared_mime,
                language=language,
            )
        except UnrecognisedUploadError:
            return await self._fail(attachment_id, IngestErrorReason.TYPE_REJECTED)
        except SanitisationError:
            return await self._fail(attachment_id, IngestErrorReason.NOT_SANITISABLE)
        except RouteUnavailableError:
            return await self._fail(attachment_id, IngestErrorReason.ROUTE_UNAVAILABLE)
        except DocumentParseError as failure:
            reason = IngestErrorReason.PARSE_FAILED
            logger.warning(
                "An attachment could not be parsed",
                extra={"attachment_id": str(attachment_id), "ingestion_engine": failure.engine},
            )
            return await self._fail(attachment_id, reason)

        if not extraction.chunks:
            return await self._fail(attachment_id, IngestErrorReason.NO_CONTENT)

        await self._record_ocr_pages(extraction, owner_user_id=owner_user_id)
        await self._store_page_images(extraction)
        await self._write(
            attachment_id,
            owner_user_id=owner_user_id,
            extraction=extraction,
            language=language,
            filename=filename,
            digest=digest,
        )
        await self._extract_references(data, extraction)

        async with self.database.session() as session:
            attachment = await session.get(Attachment, attachment_id)
            if attachment is not None:
                attachment.mime = extraction.entry.mime
                attachment.ingest_status = IngestStatus.READY
                attachment.ingest_engine = extraction.document.engine
                attachment.page_count = extraction.document.page_count
                attachment.error_reason = None
                attachment.ingested_at = datetime.now(UTC)

        logger.info(
            "Attachment ingested",
            extra={
                "attachment_id": str(attachment_id),
                "ingestion_engine": extraction.document.engine,
                "ingestion_chunks": len(extraction.chunks),
                "ingestion_ocr_pages": len(extraction.ocr_pages),
            },
        )
        return IngestionResult(
            status=IngestStatus.READY,
            chunks=len(extraction.chunks),
            engine=extraction.document.engine,
            page_count=extraction.document.page_count,
            ocr_pages=len(extraction.ocr_pages),
        )

    async def _record_ocr_pages(self, extraction: Extraction, *, owner_user_id: uuid.UUID) -> None:
        """File the pages a hosted OCR engine read, as the invoice line they are (§18.9).

        **§18.9 Group C names book-library OCR the largest single item on the platform-cost
        register, and until this existed the register reported it as zero.** Not "this was
        free" — the ledger simply had no shape that could hold a page. `BatchReport.ocr_pages`
        counted them into a run log, which is a number nobody can sum against the product's.

        Only a **billed** engine writes a row. Four of the five this build implements run on
        hardware the ingestion image already pays for, so their pages are CPU-seconds and the
        register would be wrong to carry them as money.

        No bucket moves. §18.3 prices attachment processing by weight and the reservation is
        settled there; what Azure charged Aimware is the separate fact §18.9 asks for.
        """
        vendor = BILLED_OCR_ENGINES.get(extraction.ocr_engine)
        if vendor is None or not extraction.ocr_pages:
            return
        try:
            await self.credits.record_vendor_call(
                vendor=vendor,
                units=len(extraction.ocr_pages),
                purpose=Purpose.CHAT,
                at=datetime.now(UTC),
                user_id=owner_user_id,
            )
        except Exception:
            # §32.44: measuring what work cost never gates the work. A student whose
            # upload succeeded does not lose it because an analytics append failed.
            logger.warning(
                "OCR page spend could not be recorded",
                exc_info=True,
                extra={"ingestion_engine": extraction.ocr_engine},
            )

    async def _download(self, key: str) -> bytes:
        if not await self.storage.exists(key):
            raise ObjectNotUploadedError(key)
        return await self.storage.get(key)

    async def _fail(self, attachment_id: uuid.UUID, reason: str) -> IngestionResult:
        async with self.database.session() as session:
            attachment = await session.get(Attachment, attachment_id)
            if attachment is not None:
                attachment.ingest_status = IngestStatus.FAILED
                attachment.error_reason = reason
        logger.warning(
            "Attachment ingestion failed",
            extra={"attachment_id": str(attachment_id), "ingestion_reason": reason},
        )
        return IngestionResult(status=IngestStatus.FAILED, error_reason=reason)

    async def _store_page_images(self, extraction: Extraction) -> None:
        """Retain the pages this run rendered, under §4.3's `page/` prefix.

        Only pages OCR already rendered — the render is paid for either way, and keeping it
        costs one upload. A born-digital upload renders nothing and stores nothing: the
        student's own file is what a highlight is drawn over, and `@anaralabs/lector` renders
        it client-side from the object they already own.
        """
        if not extraction.page_images or not self.storage.is_configured():
            return
        for image in extraction.page_images:
            await self.storage.put(
                StoragePrefix.PAGE_IMAGE, image.content, content_type="image/png"
            )

    async def _write(
        self,
        attachment_id: uuid.UUID,
        *,
        owner_user_id: uuid.UUID,
        extraction: Extraction,
        language: str | None,
        filename: str,
        digest: str,
    ) -> None:
        """Write the corpus document and its chunks (§10.4, §32.21).

        **`document_id` is the attachment's own id**, which is what makes §10.6's per-turn
        scope resolve without a lookup table: `knowledge/library.py` treats an attachment id
        as the document it was ingested into, and this is the phase that creates the mapping.

        **`licence_cleared_at` is set to now**, and that is not a weakening of §10.3.1's gate.
        The gate governs *textbooks*, whose clearance is recorded by an external legal process
        this backend cannot see; a student's own file needs no clearance from anyone, and
        leaving the column null would make a student's own upload invisible to the student who
        uploaded it. The same reasoning `external/materialise.py` records for an open-access
        abstract.
        """
        now = datetime.now(UTC)
        document_language = language or ""
        async with self.database.session() as session:
            existing = await session.get(CorpusDocument, attachment_id)
            if existing is not None:
                # A re-run replaces rather than appends: appending would leave the previous
                # run's chunks citable beside this run's, and a citation resolving to a
                # paragraph the document no longer contains is exactly the failure §10.12
                # exists to prevent — verified, and false.
                await _delete_chunks(session, attachment_id)
                existing.title = _title(filename)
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
                    title=_title(filename),
                    language=document_language,
                    licence_cleared_at=now,
                    owner_user_id=owner_user_id,
                    born_digital=extraction.document.born_digital,
                    parse_engine=extraction.document.engine,
                    parse_confidence=extraction.parse_confidence,
                    content_sha256=digest,
                    document_id=attachment_id,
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

            await self._embed(session, written)

    async def _embed(self, session: AsyncSession, chunks: list[CorpusChunk]) -> None:
        """Attach vectors to freshly written chunks (§10.4, §18.9 Group C).

        Platform-borne compute rather than a student debit: §18.9's register puts corpus
        embedding in Group C, and the student has already paid the attachment-processing
        weight. A failure leaves the chunks lexically rankable, which is §11.6's degradation
        applied to §10.5's two arms rather than an ingestion that failed.
        """
        if self.embed is None or self.embedding_model is None or not chunks:
            return
        vectors = await self.embed(tuple(chunk.text for chunk in chunks))
        if vectors is None:
            return
        for chunk, vector in zip(chunks, vectors, strict=False):
            await corpus.add_embedding(session, chunk, model=self.embedding_model, embedding=vector)

    async def _extract_references(self, data: bytes, extraction: Extraction) -> None:
        """Grobid's reference lane, for a scholarly PDF (§16.4, §32.13).

        **Never for a textbook**, which §32.13 scopes it away from — the book-library pipeline
        contains no call to Grobid at all, so the scope is structural rather than a check. Here
        it runs for a student's own PDF, after the document is already chunked and citable, and
        a failure is logged rather than raised: a bibliography nobody could extract is an
        export affordance that is absent, not an upload that failed.
        """
        if extraction.entry.route is not IngestionRoute.PAGED or not self.grobid.available():
            return
        references = await self.grobid.references(data)
        if references:
            logger.info(
                "References extracted from an uploaded document",
                extra={"grobid_reference_count": len(references)},
            )

    async def release_reservation(
        self,
        subscription: Subscription,
        reservation: Reservation,
        *,
        succeeded: bool,
    ) -> None:
        """Close the upload's reservation (§18.5, §18.6, §29.2).

        **A failed ingestion never leaves a student charged**, which §29.2 lists as a test
        that is not optional. Attachment processing is not token-priced — the cost is OCR or
        transcription compute, which §18.9 puts in Group C — so there is nothing to reconcile
        a settlement against: success closes the reservation at its full weight and failure
        returns all of it. `release` is idempotent, so a retried handler cannot refund twice.
        """
        async with self.database.session() as session:
            await self.credits.release(
                session,
                subscription,
                reservation=reservation,
                performed_credits=reservation.credits if succeeded else Decimal(0),
                at=datetime.now(UTC),
            )


def _title(filename: str) -> str:
    """What a citation to this attachment names (§10.4).

    **The student's own filename**, not a heading extracted from the document. A citation to
    an upload has to be recognisable to the person who uploaded it — "lecture-07-slides.pdf"
    is what they will look for, and a title lifted from the first line of the parse would name
    the file something they never called it.

    Non-null by schema, because a passage a student cannot attribute fails §6.2's promise;
    the fallback covers a row whose filename was somehow empty rather than inventing a title
    from content.
    """
    return filename.strip()[:200] or "Untitled upload"


async def _delete_chunks(session: AsyncSession, document_id: uuid.UUID) -> None:
    """Remove a document's chunks and their embeddings, for a re-run.

    Reachable only before an attachment is `ready`, which is what keeps it safe against
    `message_citations.chunk_id`: a turn can only cite a chunk of a ready attachment, and a
    ready attachment short-circuits the job before this runs.
    """
    ids = (
        await session.execute(select(CorpusChunk.id).where(CorpusChunk.document_id == document_id))
    ).scalars()
    chunk_ids = list(ids)
    if not chunk_ids:
        return
    await session.execute(
        delete(CorpusChunkEmbedding).where(CorpusChunkEmbedding.chunk_id.in_(chunk_ids))
    )
    await session.execute(delete(CorpusChunk).where(CorpusChunk.id.in_(chunk_ids)))
    await session.flush()


__all__ = [
    "AttachmentIngestor",
    "IngestErrorReason",
    "IngestionResult",
    "ObjectNotUploadedError",
]
