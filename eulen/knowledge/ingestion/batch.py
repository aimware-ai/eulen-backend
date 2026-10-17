"""The batch book-library path: consuming what the scanning operation produced (§10.3,
§10.3.1, §30.1, §32.1, §32.28).

**Hours, not seconds, and on a machine that is not always on** (§30.1, §32.1). The `ingest`
image is run-and-release: book-library ingestion is bursty, heavy, and has no latency
requirement, and paying for an idle GPU-adjacent worker between scanning batches is exactly
the utilization mistake the managed-provider decision exists to avoid. That is why this is a
separate module from `chat/ingestion.py` rather than the same code with a flag (§32.28), and
why it is a process (`eulen/knowledge/ingest.py`) and not a job on a shared queue.

**It consumes an external deliverable and completes without one** (plan §0.5). The scanning
operation — physical acquisition, in-house scanning university by university, and the legal
clearance that gates it — is produced outside engineering and is explicitly not blocking:
§10.1.1's hierarchy makes an absent or incomplete book library ordinary fallback. A run
against no manifest ingests nothing, reports nothing ingested, and exits zero. **That is the
phase passing, not the phase failing.**

**Incremental and re-runnable, keyed on content and on the pipeline** (§10.3.5's "one-time
scan-and-index pass", §24.3's idempotency). A document whose bytes are unchanged **and** whose
stored `ingestion_version` is current is not read again — not even downloaded, when the manifest
names its digest. A document whose bytes changed is re-ingested and its chunks *replaced*,
because appending would leave the superseded text citable and a citation resolving to a
paragraph the document no longer contains is exactly what §10.12 exists to prevent. A document
produced by an older pipeline is re-ingested once, because "unchanged" is a statement about the
file and not about the code that read it.

**An unchanged document can still have changed *around* it, and that is applied without
re-reading it.** A manifest is appended to as clearance lands: the later line says the same
book is now cleared for commercial use, or is filed under another university, or has a corrected
title. None of those is in the bytes, and none needs a page of OCR — so a run reconciles them
onto the stored document (`_unchanged`) and reports it `updated`. A run that skipped such a
document would leave a cleared book invisible to every student indefinitely, which is the one
failure the gate's design must not have.

**`licence_cleared_at` is copied from the manifest and never invented** (§10.3.1, §4.3.2). An
uncleared textbook is ingested, chunked, embedded and indexed — and `ranking.eligible` filters
it out of every student-facing query unconditionally. That is the gate working as designed:
evaluable internally, unreachable by a student, and enforced by the schema rather than by
process discipline. What the manifest says *now* is what the column says, in either direction;
a clearance is never retained against a manifest that no longer states it.

**Grobid is not reachable from here** (§32.13). Its scope is scholarly-article input only,
never textbooks, and the enforcement is that this module contains no call to it — a structural
scope rather than a check somebody can forget.

**Every page of a book is rendered and retained** (§4.3's `page/`), **a batch of pages at a
time**. Unlike a student's own upload, a textbook's source PDF is never served — the licence
gate is about *use*, and handing a student the scan would be the use it prevents. §6.2's "the
passage, exactly where the claim came from" therefore has nothing to draw a highlight over
unless the page image exists, which is why the batch path renders what the interactive path
does not. Each page's object is recorded in `corpus_page_images` — a content address says
nothing about which page it is — and embedded visually while its pixels are in hand, so a
nine-hundred-page book is never held in memory whole.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import reference
from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import ComputePurpose, ModelCall, Purpose
from eulen.accounts.models import Major, University
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, sha256_digest
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge import text as text_config
from eulen.knowledge.corpus import EmbedManyFn, PageEmbedded, PageEmbedFn
from eulen.knowledge.ingestion import INGESTION_VERSION
from eulen.knowledge.ingestion import manifest as manifest_reader
from eulen.knowledge.ingestion import pages as page_log
from eulen.knowledge.ingestion.checkpoint import DatabaseCheckpoint
from eulen.knowledge.ingestion.hardening import SanitisationError
from eulen.knowledge.ingestion.manifest import ManifestEntry
from eulen.knowledge.ingestion.ocr import render_pages
from eulen.knowledge.ingestion.parsers import DocumentParseError, PageImage
from eulen.knowledge.ingestion.pipeline import Extraction, Pipeline
from eulen.knowledge.ingestion.runtime import BILLED_OCR_ENGINES
from eulen.knowledge.ingestion.sniff import UnrecognisedUploadError
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusDocument,
    CorpusPageEmbedding,
    CorpusPageImage,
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

PAGE_BATCH: Final = 16
"""How many pages are rendered, stored and visually embedded together.

Sixteen 200-DPI renders are tens of megabytes; the bound is what keeps a book's memory
independent of its length, and it is several times the visual embedder's concurrency so the
network, not the render, is what each batch waits on."""


MAX_WARM_UP_ATTEMPTS: Final = 3
"""How many times a run tries to load the structural parser's models before it stops asking.

A failed load is usually the network (the models download on first use unless they were
prefetched, §32.88), and one retry on the next document costs nothing the document would not
have paid. Three is the point where it is no longer a blip: from then on each document builds
the parser itself, as it always did, and fails or succeeds on its own."""


@dataclass(slots=True)
class WarmUp:
    """Loads the structural parser's models once per run, at the first document that is read.

    **Not before the run, and not for every document.** The batch image's empty run (§10.1.1)
    must not need the network, and a corpus whose books are all unchanged must not load 1.3 GB
    to skip them, so this is asked for only after a document has been found to need reading
    (`BookLibraryIngestor._document`) and does nothing once it has succeeded. It runs after every
    way of skipping a document (the manifest's digest and the computed one) and before the bytes
    are sanitised and probed, so a missing or unreachable model surfaces ahead of that work.

    **A failure never stops the run.** A book whose pages are all scanned does not touch the
    parser, so losing the models costs it nothing; one that does fails on its own with a
    `parse_failed` and the run goes on. What the warm-up adds is the early, named log line and
    the count in the report, not a new way to stop.
    """

    attempts: int = 0
    warm: bool = False

    async def ensure(self, pipeline: Pipeline, report: BatchReport) -> None:
        if self.warm or self.attempts >= MAX_WARM_UP_ATTEMPTS:
            return
        self.attempts += 1
        try:
            await asyncio.to_thread(pipeline.warm_up)
        except Exception:
            report.warm_up_failures += 1
            logger.warning(
                "The structural parser could not be warmed; the document builds it itself",
                exc_info=True,
                extra={
                    "ingest_warm_up_attempt": self.attempts,
                    "ingest_warm_up_attempts_left": MAX_WARM_UP_ATTEMPTS - self.attempts,
                },
            )
        else:
            self.warm = True
            logger.info(
                "The structural parser is warm", extra={"ingest_warm_up_attempt": self.attempts}
            )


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
    updated: int = 0
    """Documents whose bytes were current and whose manifest line had changed — clearance
    landing, a re-filing, a corrected title — and which were reconciled without being read."""

    failed: int = 0
    chunks: int = 0
    ocr_pages: int = 0
    """Pages an OCR engine read across the whole run — §10.3.2's spend, counted.

    The number that makes "born-digital documents consume no OCR budget" an assertion rather
    than a claim: a corpus of born-digital PDFs reports zero here.

    **It is literally an invoice line, and it is now in the ledger rather than only here.**
    §10.3.4's acceptance gate selected a hosted engine, so a page is billed rather than
    merely costed in CPU. Each billed page reaches §25.2's stream as a `vendor_call` row
    (`_record_ocr_units`) — **including the pages a document that then failed had already
    been billed for** — and this stays what it always was: the run's own account of what it
    did, checkable against the register rather than standing in for it.
    """

    visual_pages: int = 0
    """Pages the confirmed `visual_text` embedder read across the whole run (§33.1 item 5).

    **Unlike `ocr_pages`, this is not a vendor unit.** The visual embedder is billed per
    *token* at its catalogued rate (`eulen/accounts/pricing/catalog.toml`), on the same account as
    every other model call, so each page's spend reaches §25.2's stream as a model-call row
    and this counter is a page tally rather than an invoice quantity. It reconstructs the
    run's shape, not its bill."""

    warm_up_failures: int = 0
    """How many times loading the structural parser's models failed (`WarmUp`). Zero on a run
    that never needed them, which is the common case for an incremental one."""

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
        elif outcome.status == "updated":
            self.updated += 1
        else:
            self.failed += 1

    def as_log_fields(self) -> dict[str, int]:
        return {
            "ingest_documents": self.ingested,
            "ingest_skipped": self.skipped,
            "ingest_updated": self.updated,
            "ingest_failed": self.failed,
            "ingest_chunks": self.chunks,
            "ingest_ocr_pages": self.ocr_pages,
            "ingest_visual_pages": self.visual_pages,
            "ingest_warm_up_failures": self.warm_up_failures,
            "ingest_paused": int(self.paused),
        }


@dataclass(frozen=True, slots=True)
class _Stored:
    """What a document already in the corpus says about itself, read once per entry."""

    content_sha256: str | None
    ingestion_version: int
    title: str
    language: str
    university_id: uuid.UUID | None
    major_id: uuid.UUID | None
    licence_cleared_at: datetime | None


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
    done. The one-shot `ingest.py` entry point passes the real service, so the corpus
    ingestion that actually spends money is the one that files it — and the one the spend fuse
    can stop (`paused`).
    """

    embedding_model: str | None = None
    embed: EmbedManyFn | None = None
    visual_model: str | None = None
    embed_page: PageEmbedFn | None = None
    visual_concurrency: int = 8
    """Bounded fan-out over one batch of a document's pages (§33.1 item 5), mirroring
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

        warm = WarmUp()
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
                report.record(await self._document(entry, warm, report))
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

    async def _document(
        self, entry: ManifestEntry, warm: WarmUp | None = None, report: BatchReport | None = None
    ) -> DocumentOutcome:
        """One textbook, from manifest line to indexed chunks.

        `warm` and `report` are the run's: the first document that is actually read loads the
        parser's models (`WarmUp`). Without them, as when a caller reads one entry alone, the
        parser builds itself on first use exactly as before.
        """
        stored = await self._stored(entry.document_id)
        current = stored is not None and stored.ingestion_version >= INGESTION_VERSION

        if (
            stored is not None
            and current
            and entry.content_sha256
            and stored.content_sha256 == entry.content_sha256
        ):
            return await self._unchanged(entry, stored)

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

        # **A manifest line with no digest is checked against a computed one**, and the reason
        # is §10.3.4's outcome rather than tidiness: the adopted OCR engine bills per page, so a
        # document the operation shipped without a digest would cost the whole document again,
        # every time, forever. Nothing is trusted that was not before — the digest is derived
        # from the bytes, never taken from the manifest — and the price of the guarantee falls
        # from a full recognition pass to one object read.
        if stored is not None and current and stored.content_sha256 == digest:
            return await self._unchanged(entry, stored)

        # The document is now known to need reading, which is the first moment the parser's
        # models are worth loading - after every way of skipping it, and before the bytes are
        # sanitised and probed, so an unreachable model surfaces ahead of that work.
        if warm is not None and report is not None:
            await warm.ensure(self.pipeline, report)

        cancel = threading.Event()
        # A scanned book is a long, billed read: its finished pages are kept as they finish, so
        # a failure on page 290 resumes at page 290 and the re-read a pipeline-version bump
        # asks for does not buy the pages again (`checkpoint.py`).
        checkpoint = DatabaseCheckpoint(
            self.database, asyncio.get_running_loop(), entry.document_id
        )
        try:
            extraction = await asyncio.to_thread(
                self.pipeline.extract,
                data,
                declared_mime=PDF_MIME,
                language=entry.language,
                keep_page_images=False,
                cancel=cancel,
                checkpoint=checkpoint,
            )
        except asyncio.CancelledError:
            cancel.set()
            raise
        except UnrecognisedUploadError:
            return DocumentOutcome(
                document_id=entry.document_id, status="failed", reason="type_rejected"
            )
        except SanitisationError as failure:
            logger.warning(
                "A scanned document could not be sanitised",
                extra={
                    "document_id": str(entry.document_id),
                    "sanitisation_reason": failure.reason,
                },
            )
            return DocumentOutcome(
                document_id=entry.document_id, status="failed", reason="not_sanitisable"
            )
        except DocumentParseError as failure:
            logger.warning(
                "A scanned document could not be parsed",
                extra={
                    "document_id": str(entry.document_id),
                    "ingestion_engine": failure.engine,
                    "ingestion_failure": failure.reason,
                    "ingestion_billed_units": failure.billed_units,
                },
            )
            # The pages the vendor read before this one failed were billed, and a failed book
            # is exactly where that is most of a bill.
            await self._record_ocr_units(failure.engine, failure.billed_units)
            return DocumentOutcome(
                document_id=entry.document_id, status="failed", reason="parse_failed"
            )

        if not extraction.chunks:
            await self._record_ocr_units(extraction.ocr_engine, extraction.ocr_billed)
            return DocumentOutcome(
                document_id=entry.document_id, status="failed", reason="no_content"
            )

        await self._record_ocr_units(extraction.ocr_engine, extraction.ocr_billed)
        written, visual_pages = await self._write(entry, extraction, digest=digest)
        logger.info(
            "A textbook was ingested",
            extra={
                "document_id": str(entry.document_id),
                "ingestion_chunks": written,
                "ingestion_ocr_pages": len(extraction.ocr_pages),
                "ingestion_ocr_billed": extraction.ocr_billed,
                "ingestion_visual_pages": visual_pages,
                "ingestion_born_digital": extraction.document.born_digital,
                "ingestion_licence_cleared": entry.licence_cleared_at is not None,
                "ingestion_version": INGESTION_VERSION,
            },
        )
        return DocumentOutcome(
            document_id=entry.document_id,
            status="ingested",
            chunks=written,
            ocr_pages=extraction.ocr_billed,
            visual_pages=visual_pages,
            born_digital=extraction.document.born_digital,
        )

    async def _record_ocr_units(self, engine: str, units: int) -> None:
        """File the pages a hosted OCR engine read, as the invoice line they are (§18.9).

        **This is §18.9 Group C's largest single item, and the register used to report it as
        zero.** Not "the book library cost nothing" — §25.2's ledger had no shape that could
        hold a page, so nothing was ever written, and the aggregate could not tell the
        difference between unmeasured and free.

        **Platform-borne, with no student and no reservation.** A textbook enters the shared
        corpus for everyone; §18.9's attribution rule gives it to Aimware rather than to
        whichever student happens to read it first, which is exactly the shape
        `record_vendor_call` takes with its three identity arguments left null.

        Only a **billed** engine writes a row. Four of the five engines this build implements
        run on hardware the ingestion image already pays for, and carrying their pages as
        money would overstate the register in the one direction it is otherwise careful never
        to move.
        """
        vendor = BILLED_OCR_ENGINES.get(engine)
        if self.metering is None or vendor is None or units <= 0:
            return
        try:
            await self.metering.record_vendor_call(
                vendor=vendor, units=units, purpose=Purpose.CHAT, at=datetime.now(UTC)
            )
        except Exception:
            # §32.44: measuring what work cost never gates the work. A batch run that has
            # already parsed a textbook does not lose it to an analytics append.
            logger.warning(
                "OCR page spend could not be recorded",
                exc_info=True,
                extra={"ingestion_engine": engine},
            )

    async def _stored(self, document_id: uuid.UUID) -> _Stored | None:
        async with self.database.session() as session:
            document = await session.get(CorpusDocument, document_id)
            if document is None:
                return None
            return _Stored(
                content_sha256=document.content_sha256,
                ingestion_version=document.ingestion_version,
                title=document.title,
                language=document.language,
                university_id=document.university_id,
                major_id=document.major_id,
                licence_cleared_at=document.licence_cleared_at,
            )

    async def _unchanged(self, entry: ManifestEntry, stored: _Stored) -> DocumentOutcome:
        """A document whose bytes and pipeline are current: reconcile what the manifest says
        *about* it, without reading it again (see the module docstring).

        Title, silo and licence are columns; a language change is a column and also the
        configuration every chunk was lexed under, so it re-lexes the chunks in SQL — the one
        change that touches more than the document row, and still no page of OCR.
        """
        async with self.database.session() as session:
            document = await session.get(CorpusDocument, entry.document_id)
            if document is None:  # pragma: no cover — read a moment ago in `_stored`
                return DocumentOutcome(document_id=entry.document_id, status="skipped")
            silo = await _resolve_silo(session, entry)
            changed: list[str] = []
            if document.title != entry.title:
                document.title = entry.title
                changed.append("title")
            if (document.university_id, document.major_id) != silo:
                document.university_id, document.major_id = silo
                changed.append("silo")
            if document.licence_cleared_at != entry.licence_cleared_at:
                logger.warning(
                    "A book's licence clearance changed",
                    extra={
                        "document_id": str(entry.document_id),
                        "licence_was_cleared": stored.licence_cleared_at is not None,
                        "licence_is_cleared": entry.licence_cleared_at is not None,
                    },
                )
                document.licence_cleared_at = entry.licence_cleared_at
                changed.append("licence")
            if document.language != entry.language:
                document.language = entry.language
                configuration = text_config.configuration(
                    entry.language,
                    english=self.english_configuration,
                    arabic=self.arabic_configuration,
                )
                await session.execute(
                    update(CorpusChunk)
                    .where(CorpusChunk.document_id == entry.document_id)
                    .values(search_vector=text_config.to_tsvector(configuration, CorpusChunk.text))
                )
                changed.append("language")
        if not changed:
            return DocumentOutcome(document_id=entry.document_id, status="skipped")
        return DocumentOutcome(
            document_id=entry.document_id, status="updated", reason=",".join(changed)
        )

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
                document.ingestion_version = INGESTION_VERSION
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
                document.ingestion_version = INGESTION_VERSION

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
            await page_log.replace(session, document.id, extraction.pages)
            await self._embed(session, written)
            visual_pages = await self._retain_pages(session, document, extraction)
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
                    purpose=ComputePurpose.EMBEDDING, call=call, at=call.occurred_at
                )
            except Exception:
                logger.warning("Embedding spend could not be recorded", exc_info=True)

    async def _retain_pages(
        self, session: AsyncSession, document: CorpusDocument, extraction: Extraction
    ) -> int:
        """Render, store, address and visually embed every page of a book, a batch at a time.

        **Rendered here and not by the pipeline**, so a book's pixels are never all in memory:
        each batch is rendered, its objects stored and recorded in `corpus_page_images`, its
        pages embedded in the confirmed `visual_text` formulation (§33.1 item 5), and then
        released. Returns how many pages actually got a vector.

        **Bounded concurrency over the network calls, then sequential writes** — one
        `AsyncSession` is not safe for concurrent use, so every write in this pipeline is
        sequential; only the network fan-out runs concurrently.

        **A page that fails to embed is left out of `corpus_page_embeddings`, not treated as a
        failed document.** `VisualPageSource` already degrades past a page with no vector — the
        same "flag rather than delete" reasoning §10.3.3 applies to a chunk's quality flags,
        applied here to a page's visual rankability. A page that fails to *store* is the same:
        a book without its highlight image is still a book that answers.
        """
        if extraction.triage is None:
            return 0
        retain = self.storage.is_configured()
        visual = self.embed_page is not None and self.visual_model is not None
        if not retain and not visual:
            return 0

        await session.execute(
            delete(CorpusPageImage).where(CorpusPageImage.document_id == document.id)
        )
        texts = {page.number: page.text for page in extraction.document.pages}
        embedded = 0
        numbers = list(range(1, extraction.triage.page_count + 1))
        for start in range(0, len(numbers), PAGE_BATCH):
            batch = numbers[start : start + PAGE_BATCH]
            images = await asyncio.to_thread(
                render_pages, extraction.source, pages=batch, dpi=self.pipeline.render_dpi
            )
            if retain:
                for image in images:
                    try:
                        key = await self.storage.put(
                            StoragePrefix.PAGE_IMAGE, image.content, content_type="image/png"
                        )
                    except Exception:
                        logger.warning(
                            "A page image could not be stored",
                            exc_info=True,
                            extra={"document_id": str(document.id), "ingestion_page": image.number},
                        )
                        continue
                    session.add(
                        CorpusPageImage(
                            document_id=document.id,
                            page=image.number,
                            storage_key=key,
                            width=image.width,
                            height=image.height,
                        )
                    )
            if visual:
                embedded += await self._embed_pages(session, document, images, texts)
        return embedded

    async def _embed_pages(
        self,
        session: AsyncSession,
        document: CorpusDocument,
        images: Sequence[PageImage],
        texts: dict[int, str],
    ) -> int:
        assert self.embed_page is not None and self.visual_model is not None
        gate = asyncio.Semaphore(self.visual_concurrency)
        embed_page = self.embed_page

        async def embed_one(image: PageImage) -> tuple[int, PageEmbedded]:
            async with gate:
                result = await embed_page(image.content, texts.get(image.number) or None)
                return image.number, result

        results = await asyncio.gather(*(embed_one(image) for image in images))
        await self._record_embeddings([result.call for _, result in results if result.call])
        count = 0
        for number, result in results:
            if result.vector is None:
                continue
            await corpus.add_page_embedding(
                session,
                document,
                page=number,
                model=self.visual_model,
                role=PageEmbeddingRole.VISUAL_TEXT,
                embedding=result.vector,
            )
            count += 1
        return count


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
    behind forever: their own `corpus_chunks` rows are retired, so `VisualPageSource` would
    rank a page with no chunk to resolve it to, silently contributing nothing while still
    costing the ANN index a stale entry. Deleting by `document_id` alone, unconditionally, is
    what makes "replace, never append" true for this table exactly as it already is for chunks.
    """
    await session.execute(
        delete(CorpusPageEmbedding).where(CorpusPageEmbedding.document_id == document_id)
    )
    await lifecycle.supersede(session, document_id)


__all__ = [
    "PAGE_BATCH",
    "PDF_MIME",
    "BatchReport",
    "BookLibraryIngestor",
    "DocumentOutcome",
]
