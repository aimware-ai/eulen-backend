"""The batch book-library path: consuming what the scanning operation produced (§10.3,
§10.3.1, §24.1, §30.1, §32.1, §32.28).

**Hours, not seconds, and on a machine that is not always on** (§30.1, §32.1). The `ingest`
image is run-and-release: book-library ingestion is bursty, heavy, and has no latency
requirement, and paying for an idle GPU-adjacent worker between scanning batches is exactly
the utilization mistake the managed-provider decision exists to avoid. That is why this is a
separate module from `chat/ingestion.py` rather than the same code with a flag (§32.28).

**It consumes an external deliverable and completes without one** (plan §0.5). The scanning
operation — physical acquisition, in-house scanning university by university, and the legal
clearance that gates it — is produced outside engineering and is explicitly not blocking:
§10.1.1's hierarchy makes an absent or incomplete book library ordinary fallback. A run
against no manifest ingests nothing, reports nothing ingested, and exits zero. **That is the
phase passing, not the phase failing.**

**Incremental and re-runnable, keyed on content** (§10.3.5's "one-time scan-and-index pass",
§24.3's idempotency). A document whose manifest digest matches what was ingested last time is
skipped without being downloaded; a document whose bytes changed is re-ingested and its chunks
*replaced*, because appending would leave the superseded text citable and a citation resolving
to a paragraph the document no longer contains is exactly what §10.12 exists to prevent.

**`licence_cleared_at` is copied from the manifest and never invented** (§10.3.1, §4.3.2). An
uncleared textbook is ingested, chunked, embedded and indexed — and `ranking.eligible` filters
it out of every student-facing query unconditionally. That is the gate working as designed:
evaluable internally, unreachable by a student, and enforced by the schema rather than by
process discipline.

**Grobid is not reachable from here** (§32.13). Its scope is scholarly-article input only,
never textbooks, and the enforcement is that this module contains no call to it — a structural
scope rather than a check somebody can forget.

**Every page of a book is rendered and retained** (§4.3's `page/`). Unlike a student's own
upload, a textbook's source PDF is never served — the licence gate is about *use*, and handing
a student the scan would be the use it prevents. §6.2's "the passage, exactly where the claim
came from" therefore has nothing to draw a highlight over unless the page image exists, which
is why the batch path renders what the interactive path does not.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import reference
from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import ModelCall, Purpose
from eulen.accounts.models import Major, University
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, sha256_digest
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge.corpus import EmbedManyFn, PageEmbedded, PageEmbedFn
from eulen.knowledge.ingestion import manifest as manifest_reader
from eulen.knowledge.ingestion.manifest import ManifestEntry
from eulen.knowledge.ingestion.parsers import DocumentParseError, PageImage
from eulen.knowledge.ingestion.pipeline import Extraction, Pipeline
from eulen.knowledge.ingestion.runtime import BILLED_OCR_ENGINES
from eulen.knowledge.ingestion.sniff import UnrecognisedUploadError
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusDocument,
    DocumentKind,
    PageEmbeddingRole,
)

logger = logging.getLogger(__name__)

PDF_MIME = "application/pdf"
"""What a scanned textbook is declared as.

The batch path takes one type rather than the whole accepted-type registry, and that is a
statement about the scanning operation rather than a limitation: §4.3.1's pipeline is physical
acquisition then scanning, and a scanner produces a PDF. The sniffer still re-validates it,
because a manifest is a claim like any other.
"""


@dataclass(frozen=True, slots=True)
class DocumentOutcome:
    """What happened to one manifest entry."""

    document_id: uuid.UUID
    status: str
    chunks: int = 0
    ocr_pages: int = 0
    visual_pages: int = 0
    born_digital: bool = True
    reason: str = ""


@dataclass(slots=True)
class BatchReport:
    """What one run of the batch pipeline did.

    Written to the run's log and returned by the entry point, because §10.3.3's triage
    publishes its own precision and recall and §18.9 Group C names book-library OCR the
    largest single item on the platform-cost register. A run that reported only "done" would
    make both unmeasurable.
    """

    ingested: int = 0
    skipped: int = 0
    failed: int = 0
    chunks: int = 0
    ocr_pages: int = 0
    """Pages an OCR engine read across the whole run — §10.3.2's spend, counted.

    The number that makes "born-digital documents consume no OCR budget" an assertion rather
    than a claim: a corpus of born-digital PDFs reports zero here.

    **It is literally an invoice line, and it is now in the ledger rather than only here.**
    §10.3.4's acceptance gate selected a hosted engine, so a page is billed rather than
    merely costed in CPU. This counter used to be the *only* record of §18.9 Group C's
    largest item — a figure in a run log, which nothing could sum against the product's
    cost — and `activity_totals` reported the whole line as zero. Each billed page now
    reaches §25.2's stream as a `vendor_call` row (`_record_ocr_pages`), and this stays
    what it always was: the run's own account of what it did, checkable against the
    register rather than standing in for it.
    """

    visual_pages: int = 0
    """Pages the confirmed `visual_text` embedder read across the whole run (§33.1 item 5).

    **Unlike `ocr_pages`, this is not a vendor unit.** The visual embedder is billed per
    *token* at its catalogued rate (`eulen/accounts/pricing/catalog.toml`), on the same account as
    every other model call, so each page's spend reaches §25.2's stream as a model-call row
    and this counter is a page tally rather than an invoice quantity. It reconstructs the
    run's shape, not its bill."""

    paused: bool = False
    """Whether the run stopped before the end of the manifest because an account it bills
    reached its daily spend ceiling (`eulen.accounts.fuse`). What it did not reach is
    ingested by the next run: the pipeline is incremental by content hash."""

    outcomes: list[DocumentOutcome] = field(default_factory=list)

    def record(self, outcome: DocumentOutcome) -> None:
        self.outcomes.append(outcome)
        if outcome.status == "ingested":
            self.ingested += 1
            self.chunks += outcome.chunks
            self.ocr_pages += outcome.ocr_pages
            self.visual_pages += outcome.visual_pages
        elif outcome.status == "skipped":
            self.skipped += 1
        else:
            self.failed += 1

    def as_log_fields(self) -> dict[str, int]:
        return {
            "ingest_documents": self.ingested,
            "ingest_skipped": self.skipped,
            "ingest_failed": self.failed,
            "ingest_chunks": self.chunks,
            "ingest_ocr_pages": self.ocr_pages,
            "ingest_visual_pages": self.visual_pages,
            "ingest_paused": int(self.paused),
        }


@dataclass(frozen=True, slots=True)
class BookLibraryIngestor:
    """The batch pipeline, assembled once per run."""

    database: Database
    storage: ObjectStorage
    pipeline: Pipeline
    manifest_key: str
    english_configuration: str
    arabic_configuration: str
    metering: CreditService | None = None
    """The cost ledger this run files its OCR pages against (§18.9 Group C, §25.2).

    Optional because one caller legitimately has no metering to hand —
    `tools/pixel_retrieval.py`'s harness, whose spend its own recorder files — and a run that
    cannot record still reports its page count in `BatchReport`, which is what it has always
    done. The scheduled worker and the one-shot `ingest.py` entry point pass the real
    service, so the corpus ingestion that actually spends money is the one that files it —
    and the one the spend fuse can stop (`paused`).
    """

    embedding_model: str | None = None
    embed: EmbedManyFn | None = None
    visual_model: str | None = None
    embed_page: PageEmbedFn | None = None
    visual_concurrency: int = 8
    """Bounded fan-out over one document's pages (§33.1 item 5), mirroring
    `tools/pixel_retrieval.py:CONCURRENCY` — unbounded concurrency over a book's hundreds
    of pages would be the one difference between the confirmed experiment's shape and a
    burst that trips the provider's own rate limit."""

    async def run(self) -> BatchReport:
        """Ingest every entry in the manifest, incrementally (§10.3, plan §0.5).

        **An absent manifest is a complete run with nothing in it.** §10.1.1 makes an empty
        book library ordinary fallback rather than failure, so this returns an empty report
        rather than raising — and the phase's verification that "the whole phase passes with an
        empty book library" is exactly this path.
        """
        report = BatchReport()
        entries = await self._manifest()
        if not entries:
            logger.info("The book-library manifest is absent or empty; nothing to ingest")
            return report

        for entry in entries:
            if await self._paused():
                report.paused = True
                logger.error(
                    "The book-library run stopped: an account it bills reached its daily "
                    "spend ceiling; the next run ingests the rest",
                    extra={"document_id": str(entry.document_id)},
                )
                break
            try:
                report.record(await self._document(entry))
            except Exception:
                # One book's failure never stops the corpus. The same reasoning
                # `external/materialise.py` records for one malformed provider record vetoing
                # a rung, applied to a run over hundreds of physical textbooks.
                logger.warning(
                    "A manifest entry failed and the run continues",
                    exc_info=True,
                    extra={"document_id": str(entry.document_id)},
                )
                report.record(
                    DocumentOutcome(
                        document_id=entry.document_id, status="failed", reason="unhandled"
                    )
                )

        logger.info("Book-library ingestion complete", extra=report.as_log_fields())
        return report

    async def _paused(self) -> bool:
        """Whether the OCR engine's account or the model provider's has reached its daily
        spend ceiling (§18.9). Checked before each document, so the run never starts a book
        it could not finish paying for within the ceiling."""
        if self.metering is None:
            return False
        now = datetime.now(UTC)
        fuse = self.metering.fuse
        vendor = BILLED_OCR_ENGINES.get(self.pipeline.ocr_engine_name or "")
        if vendor is not None and await fuse.closed(vendor.value, now):
            return True
        return await fuse.closed(self.metering.spend_account(None), now)

    async def _manifest(self) -> tuple[ManifestEntry, ...]:
        if not self.storage.is_configured():
            logger.info("No object storage is configured; the batch pipeline has no input")
            return ()
        if not await self.storage.exists(self.manifest_key):
            return ()
        raw = await self.storage.get(self.manifest_key)
        return manifest_reader.read(raw.decode("utf-8"))

    async def _document(self, entry: ManifestEntry) -> DocumentOutcome:
        """One textbook, from manifest line to indexed chunks."""
        if entry.content_sha256 and await self._already_ingested(
            entry.document_id, entry.content_sha256
        ):
            return DocumentOutcome(document_id=entry.document_id, status="skipped")

        if not await self.storage.exists(entry.storage_key):
            logger.warning(
                "A manifest entry names an object that is not stored",
                extra={"document_id": str(entry.document_id)},
            )
            return DocumentOutcome(
                document_id=entry.document_id, status="failed", reason="object_missing"
            )

        data = await self.storage.get(entry.storage_key)
        digest = sha256_digest(data)
        if entry.content_sha256 and digest != entry.content_sha256:
            # The manifest's digest is a claim about the file, checked against the file. A
            # mismatch means the two are out of step, and ingesting either one would record a
            # corpus whose provenance nobody can reconstruct.
            return DocumentOutcome(
                document_id=entry.document_id, status="failed", reason="digest_mismatch"
            )

        # **A manifest line with no digest is now checked against a computed one**, and the
        # reason is §10.3.4's outcome rather than tidiness: the adopted OCR engine bills per
        # page, so a document the operation shipped without a digest used to cost a wasted CPU
        # pass on every re-run and now costs the whole document again, every time, forever.
        # Nothing is trusted that was not before — the digest is derived from the bytes rather
        # than taken from the manifest — and the price of the guarantee falls from a full
        # recognition pass to one object read.
        if not entry.content_sha256 and await self._already_ingested(entry.document_id, digest):
            return DocumentOutcome(document_id=entry.document_id, status="skipped")

        try:
            extraction = await asyncio.to_thread(
                self.pipeline.extract,
                data,
                declared_mime=PDF_MIME,
                language=entry.language,
                render_all_pages=True,
            )
        except UnrecognisedUploadError:
            return DocumentOutcome(
                document_id=entry.document_id, status="failed", reason="type_rejected"
            )
        except DocumentParseError as failure:
            logger.warning(
                "A scanned document could not be parsed",
                extra={
                    "document_id": str(entry.document_id),
                    "ingestion_engine": failure.engine,
                },
            )
            return DocumentOutcome(
                document_id=entry.document_id, status="failed", reason="parse_failed"
            )

        if not extraction.chunks:
            return DocumentOutcome(
                document_id=entry.document_id, status="failed", reason="no_content"
            )

        for image in extraction.page_images:
            await self.storage.put(
                StoragePrefix.PAGE_IMAGE, image.content, content_type="image/png"
            )

        await self._record_ocr_pages(extraction)
        written, visual_pages = await self._write(entry, extraction, digest=digest)
        logger.info(
            "A textbook was ingested",
            extra={
                "document_id": str(entry.document_id),
                "ingestion_chunks": written,
                "ingestion_ocr_pages": len(extraction.ocr_pages),
                "ingestion_visual_pages": visual_pages,
                "ingestion_born_digital": extraction.document.born_digital,
                "ingestion_licence_cleared": entry.licence_cleared_at is not None,
            },
        )
        return DocumentOutcome(
            document_id=entry.document_id,
            status="ingested",
            chunks=written,
            ocr_pages=len(extraction.ocr_pages),
            visual_pages=visual_pages,
            born_digital=extraction.document.born_digital,
        )

    async def _record_ocr_pages(self, extraction: Extraction) -> None:
        """File the pages a hosted OCR engine read, as the invoice line they are (§18.9).

        **This is §18.9 Group C's largest single item, and the register used to report it as
        zero.** Not "the book library cost nothing" — §25.2's ledger had no shape that could
        hold a page, so nothing was ever written, and the aggregate could not tell the
        difference between unmeasured and free. `BatchReport.ocr_pages` counted the quantity
        into a run log, where no `GROUP BY` could reach it.

        **Platform-borne, with no student and no reservation.** A textbook enters the shared
        corpus for everyone; §18.9's attribution rule gives it to Aimware rather than to
        whichever student happens to read it first, which is exactly the shape
        `record_vendor_call` takes with its three identity arguments left null.

        Only a **billed** engine writes a row. Four of the five engines this build implements
        run on hardware the ingestion image already pays for, and carrying their pages as
        money would overstate the register in the one direction it is otherwise careful never
        to move.
        """
        vendor = BILLED_OCR_ENGINES.get(extraction.ocr_engine)
        if self.metering is None or vendor is None or not extraction.ocr_pages:
            return
        try:
            await self.metering.record_vendor_call(
                vendor=vendor,
                units=len(extraction.ocr_pages),
                purpose=Purpose.CHAT,
                at=datetime.now(UTC),
            )
        except Exception:
            # §32.44: measuring what work cost never gates the work. A batch run that has
            # already parsed a textbook does not lose it to an analytics append.
            logger.warning(
                "OCR page spend could not be recorded",
                exc_info=True,
                extra={"ingestion_engine": extraction.ocr_engine},
            )

    async def _already_ingested(self, document_id: uuid.UUID, digest: str) -> bool:
        """Whether this exact content is already in the corpus (§10.3, plan §0.5).

        Compared against `corpus_documents.content_sha256`, recorded by the run that ingested
        it. `digest` is the manifest's where it supplied one and the file's own where it did
        not — never absent, so a document is skipped because its bytes are unchanged rather
        than because nobody said they were.
        """
        async with self.database.session() as session:
            document = await session.get(CorpusDocument, document_id)
            return document is not None and bool(digest) and document.content_sha256 == digest

    async def _write(
        self, entry: ManifestEntry, extraction: Extraction, *, digest: str
    ) -> tuple[int, int]:
        """Persist one document and its chunks.

        `digest` is the file's own, so the next run can skip this document whether or not the
        manifest ever names one — which is what stops a re-run re-paying for OCR it has
        already bought.
        """
        async with self.database.session() as session:
            silo = await _resolve_silo(session, entry)
            document = await session.get(CorpusDocument, entry.document_id)
            if document is not None:
                await _supersede_document(session, entry.document_id)
                document.title = entry.title
                document.language = entry.language
                document.university_id = silo[0]
                document.major_id = silo[1]
                document.licence_cleared_at = entry.licence_cleared_at
                document.born_digital = extraction.document.born_digital
                document.parse_engine = extraction.document.engine
                document.parse_confidence = extraction.parse_confidence
                document.content_sha256 = digest
            else:
                document = await corpus.add_document(
                    session,
                    kind=DocumentKind.BOOK,
                    title=entry.title,
                    language=entry.language,
                    # Copied, never invented. §4.3.2's standing sourcing principle is enforced
                    # in the schema, and this is the one line that would break it.
                    licence_cleared_at=entry.licence_cleared_at,
                    university_id=silo[0],
                    major_id=silo[1],
                    born_digital=extraction.document.born_digital,
                    parse_engine=extraction.document.engine,
                    parse_confidence=extraction.parse_confidence,
                    content_sha256=digest,
                    document_id=entry.document_id,
                )

            written: list[CorpusChunk] = []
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
            visual_pages = await self._embed_pages(session, document, extraction)
            return len(written), visual_pages

    async def _embed(self, session: AsyncSession, chunks: Sequence[CorpusChunk]) -> None:
        """Embed a document's chunks (§10.4, §18.9 Group C).

        In batches rather than one call per chunk: a 900-page textbook is tens of thousands of
        chunks, and one round trip per paragraph would dominate the run. A failure leaves the
        chunks lexically rankable, which is §11.6's degradation rather than a failed ingestion.
        """
        if self.embed is None or self.embedding_model is None or not chunks:
            return
        embedded = await self.embed(tuple(chunk.text for chunk in chunks))
        await self._record_embeddings(embedded.calls)
        if embedded.vectors is None:
            return
        for chunk, vector in zip(chunks, embedded.vectors, strict=False):
            await corpus.add_embedding(session, chunk, model=self.embedding_model, embedding=vector)

    async def _record_embeddings(self, calls: Sequence[ModelCall]) -> None:
        """File a textbook's embedding calls as Eulen's cost (§18.9 Group C).

        Platform-borne for the reason the OCR pages are: a textbook enters the shared corpus
        for everyone, so there is no student to charge. Recording never gates the work — a
        batch run that has already embedded a book does not lose it to an analytics append.
        """
        if self.metering is None:
            return
        for call in calls:
            try:
                await self.metering.record_platform_call(
                    purpose=Purpose.EMBEDDING, call=call, at=call.occurred_at
                )
            except Exception:
                logger.warning("Embedding spend could not be recorded", exc_info=True)

    async def _embed_pages(
        self, session: AsyncSession, document: CorpusDocument, extraction: Extraction
    ) -> int:
        """Embed a document's pages in the confirmed `visual_text` formulation, and return
        how many pages actually got a vector (§33.1 item 5).

        **Bounded concurrency over the network calls, then sequential writes** — the same
        two-phase shape `_embed`'s batching gives the text arm, adapted to a route with no
        batch form of its own (`corpus.PageEmbedFn`'s own docstring). Sequential writes are
        not an optimisation left undone: one `AsyncSession` is not safe for concurrent use,
        so every write in this pipeline is already sequential — only the network fan-out
        can run concurrently.

        **A page that fails to embed is left out of `corpus_page_embeddings`, not treated
        as a failed document.** `VisualPageSource` already degrades past a page with no
        vector — the same "flag rather than delete" reasoning §10.3.3 applies to a chunk's
        quality flags, applied here to a page's visual rankability.
        """
        if self.embed_page is None or self.visual_model is None or not extraction.page_images:
            return 0
        texts = {page.number: page.text for page in extraction.document.pages}
        gate = asyncio.Semaphore(self.visual_concurrency)
        embed_page = self.embed_page

        async def embed_one(image: PageImage) -> tuple[int, PageEmbedded]:
            async with gate:
                result = await embed_page(image.content, texts.get(image.number) or None)
                return image.number, result

        results = await asyncio.gather(*(embed_one(image) for image in extraction.page_images))
        await self._record_embeddings(
            [result.call for _, result in results if result.call is not None]
        )
        embedded = 0
        for number, result in results:
            vector = result.vector
            if vector is None:
                continue
            await corpus.add_page_embedding(
                session,
                document,
                page=number,
                model=self.visual_model,
                role=PageEmbeddingRole.VISUAL_TEXT,
                embedding=vector,
            )
            embedded += 1
        return embedded


async def _resolve_silo(
    session: AsyncSession, entry: ManifestEntry
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """The university and major this book belongs to (§10.5).

    Resolved through the same matcher onboarding uses (§5.4), so a book and a student who
    arrive at "University of Jordan" by two different routes land in the same silo. An
    unresolvable name is the **global layer** rather than an error: §10.5's nulls are the
    fallback covering everything, which is what makes §4.4.4's degradation a ranking property
    rather than a failure.
    """
    resolver = reference.ReferenceResolver(session)
    university = await resolver.resolve(University, entry.university) if entry.university else None
    major = await resolver.resolve(Major, entry.major) if entry.major else None
    return (
        university.id if university is not None else None,
        major.id if major is not None else None,
    )


async def _supersede_document(session: AsyncSession, document_id: uuid.UUID) -> None:
    """Retire a document's current chunks and drop every vector that could find them.

    A re-ingest replaces rather than appends: appending would leave superseded text
    retrievable, and a citation that resolves to a paragraph the document no longer contains
    is exactly the failure §10.12 exists to prevent — verified, and false.

    **The chunks are superseded rather than deleted** (`knowledge/lifecycle.py`). A corpus
    document's chunks are citable by every student, so deleting one a released answer had
    cited raised a foreign-key violation on `message_citations.chunk_id` and failed the
    whole document's re-ingest (`eval/thinking/REPORT.md` §3.6). Superseding retires the
    text from retrieval while leaving the citation resolvable, which is what both guarantees
    require. `lifecycle.supersede` removes the chunk embeddings for the same reason this
    function already removed them: a vector exists only so a chunk can be found.

    **`corpus_page_embeddings` is deleted here too, not only overwritten by the upsert in
    `_embed_pages`** (§33.1 item 5). `add_page_embedding` upserts by `(document_id, page,
    model)`, which replaces a page that still exists in the new version — but a re-scan
    that produced *fewer* pages than before would otherwise leave the extra pages' vectors
    behind forever: their own `corpus_chunks` rows are gone (deleted below), so
    `VisualPageSource` would rank a page with no chunk to resolve it to, silently
    contributing nothing while still costing the ANN index a stale entry. Deleting by
    `document_id` alone, unconditionally, is what makes "replace, never append" true for
    this table exactly as it already is for chunks.
    """
    from eulen.knowledge.models import CorpusPageEmbedding

    await session.execute(
        delete(CorpusPageEmbedding).where(CorpusPageEmbedding.document_id == document_id)
    )
    await lifecycle.supersede(session, document_id)


__all__ = [
    "PDF_MIME",
    "BatchReport",
    "BookLibraryIngestor",
    "DocumentOutcome",
]
