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
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, sha256_digest
from eulen.knowledge import corpus
from eulen.knowledge.corpus import EmbedManyFn
from eulen.knowledge.ingestion.grobid import GrobidClient
from eulen.knowledge.ingestion.hardening import SanitisationError
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.pipeline import Extraction, Pipeline, RouteUnavailableError
from eulen.knowledge.ingestion.registry import IngestionRoute
from eulen.knowledge.ingestion.sniff import UnrecognisedUploadError
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusChunkEmbedding,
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
    UPLOAD_NOT_RECEIVED: Final = "upload_not_received"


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
    english_configuration: str
    arabic_configuration: str
    embedding_model: str | None = None
    embed: EmbedManyFn | None = None

    async def run(
        self, library_item_id: uuid.UUID, *, language: str | None = None
    ) -> LibraryIngestionResult:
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

        try:
            data = await self._download(storage_key)
        except ObjectNotUploadedError:
            raise

        digest = sha256_digest(data)
        if digest != expected_digest:
            return await self._fail(library_item_id, LibraryIngestErrorReason.DIGEST_MISMATCH)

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

        if not extraction.chunks:
            return await self._fail(library_item_id, LibraryIngestErrorReason.NO_CONTENT)

        await self._write(
            library_item_id,
            owner_user_id=owner_user_id,
            extraction=extraction,
            language=language,
            filename=filename,
            digest=digest,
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

    async def _fail(
        self, library_item_id: uuid.UUID, reason: str
    ) -> LibraryIngestionResult:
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
    ) -> None:
        now = datetime.now(UTC)
        document_language = language or ""
        async with self.database.session() as session:
            existing = await session.get(CorpusDocument, library_item_id)
            if existing is not None:
                await _delete_chunks(session, library_item_id)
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
            await self._embed(session, written)

    async def _embed(self, session: AsyncSession, chunks: list[CorpusChunk]) -> None:
        if self.embed is None or self.embedding_model is None or not chunks:
            return
        vectors = await self.embed(tuple(chunk.text for chunk in chunks))
        if vectors is None:
            return
        for chunk, vector in zip(chunks, vectors, strict=False):
            await corpus.add_embedding(session, chunk, model=self.embedding_model, embedding=vector)


async def _delete_chunks(session: AsyncSession, document_id: uuid.UUID) -> None:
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
    "LibraryIngestErrorReason",
    "LibraryIngestionResult",
    "LibraryIngestor",
    "ObjectNotUploadedError",
]
