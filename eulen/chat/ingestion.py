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
student may be on. A missing object raises so the worker retries it with bounded backoff
(`eulen/worker.py`'s `retrying` — ARQ itself retries no ordinary exception),
and an upload that never arrives ends as an honest `failed` row rather than a `pending` one
nobody explains.

**Held before every billed step, and charged exactly** (§18.5, §18.6), through the
`UploadMetering` a Library upload shares (`eulen/knowledge/ingestion/metering.py`). A top-up
the student's window cannot afford stops there honestly: before extraction, as
`insufficient_credits`; before embedding, by leaving the chunks lexically rankable.

**A failed ingestion never leaves a student charged** (§18.5, §29.2). A failure releases the
whole hold, and whatever the failed run had been billed is recorded as Eulen's.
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
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, sha256_digest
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

logger = logging.getLogger(__name__)


class ObjectNotUploadedError(RuntimeError):
    """The presigned upload has not landed yet.

    Raised rather than recorded, so the worker retries with bounded backoff
    (`eulen/worker.py`'s `retrying`) — which is the correct response to a student still
    uploading over a slow link. On the last attempt the job stops raising and writes
    `upload_not_received` (`eulen/knowledge/ingestion/jobs.py`), the honest terminal state
    for an upload that never arrived.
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

    NOT_DISPATCHED: Final = "not_dispatched"
    """The ingestion could not be handed to a worker at all, so nothing would ever have run
    it. Recorded, with the reservation returned, rather than left `pending` holding credits."""

    INSUFFICIENT_CREDITS: Final = "insufficient_credits"
    """The file would cost more to read than the student's window can hold (§18.5). Refused
    before anything was billed, with the hold returned; a smaller file, or waiting for the
    window to refill, is the remedy."""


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
    metering: UploadMetering
    english_configuration: str
    arabic_configuration: str
    embedding_model: str | None = None
    embed: EmbedManyFn | None = None
    """How a batch of chunk texts becomes vectors, or `None` where no model is configured.

    `None` is a real state (§32.44): §10.5's lexical arm still ranks the chunks, which is the
    degradation §11.6 asks for rather than a document that failed to ingest.
    """

    async def run(
        self,
        attachment_id: uuid.UUID,
        *,
        language: str | None = None,
        subscription: Subscription | None = None,
        reservation: Reservation | None = None,
    ) -> IngestionResult:
        """Ingest one attachment, end to end (§7.7).

        `reservation` is the upload's hold, topped up here before each billed step; without
        one — a test driving the pipeline alone — nothing is held or recorded.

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
            # The object at this content address is not the content the address names, so
            # it is nobody's upload: left in place it would be stored for good and would
            # answer the next honest upload of the real bytes as "already stored" (§32.22).
            await self.storage.delete(storage_key)
            return await self._fail(attachment_id, IngestErrorReason.DIGEST_MISMATCH)

        try:
            bound = await asyncio.to_thread(
                self.pipeline.billing_bound, data, declared_mime=declared_mime
            )
        except UnrecognisedUploadError:
            return await self._fail(attachment_id, IngestErrorReason.TYPE_REJECTED)
        except SanitisationError:
            return await self._fail(attachment_id, IngestErrorReason.NOT_SANITISABLE)
        except DocumentParseError:
            return await self._fail(attachment_id, IngestErrorReason.PARSE_FAILED)
        if await self.metering.paused(reservation, bound):
            return await self._fail(attachment_id, IngestErrorReason.ROUTE_UNAVAILABLE)
        if not await self.metering.hold(
            subscription, reservation, self.metering.bound_credits(bound)
        ):
            return await self._fail(attachment_id, IngestErrorReason.INSUFFICIENT_CREDITS)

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

        self.metering.record_extraction(reservation, extraction)
        if not extraction.chunks:
            return await self._fail(attachment_id, IngestErrorReason.NO_CONTENT)

        await self._store_page_images(extraction)
        await self._write(
            attachment_id,
            owner_user_id=owner_user_id,
            extraction=extraction,
            language=language,
            filename=filename,
            digest=digest,
            subscription=subscription,
            reservation=reservation,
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
        subscription: Subscription | None = None,
        reservation: Reservation | None = None,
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
                # run's chunks retrievable beside this run's, and a citation resolving to a
                # paragraph the document no longer contains is exactly the failure §10.12
                # exists to prevent — verified, and false.
                #
                # Superseded rather than deleted (`knowledge/lifecycle.py`). Only a
                # not-yet-`ready` attachment reaches here, so nothing could have cited these
                # chunks and deleting them was safe — but that safety lives in a guard in
                # another function, and a replaced document has one lifecycle here rather
                # than one per caller's reading of how it was reached.
                await lifecycle.supersede(session, attachment_id)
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

            await self._embed(session, written, subscription, reservation)

    async def _embed(
        self,
        session: AsyncSession,
        chunks: list[CorpusChunk],
        subscription: Subscription | None,
        reservation: Reservation | None,
    ) -> None:
        """Attach vectors to freshly written chunks (§10.4), charged to the student (§18.9).

        The student's own upload, so the student's cost: held at the chunks' own token count
        before it is spent. A window that cannot hold it, or a provider that fails, leaves the
        chunks lexically rankable — §11.6's degradation applied to §10.5's two arms rather
        than an ingestion that failed.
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
        if embedded.vectors is not None:
            for chunk, vector in zip(chunks, embedded.vectors, strict=False):
                await corpus.add_embedding(
                    session, chunk, model=self.embedding_model, embedding=vector
                )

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


__all__ = [
    "AttachmentIngestor",
    "IngestErrorReason",
    "IngestionResult",
    "ObjectNotUploadedError",
]
