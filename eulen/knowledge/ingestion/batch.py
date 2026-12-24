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
failure the gate's design must not have. The same step gives a page the vector an earlier run
could not get for it (`_finish_pages`), from the text already stored.

**`licence_cleared_at` is copied from the manifest and never invented** (§10.3.1, §4.3.2). An
uncleared textbook is ingested, chunked, embedded and indexed — and `ranking.eligible` filters
it out of every student-facing query unconditionally. That is the gate working as designed:
evaluable internally, unreachable by a student, and enforced by the schema rather than by
process discipline. What the manifest says *now* is what the column says, in either direction;
a clearance is never retained against a manifest that no longer states it.

**Grobid is not reachable from here** (§32.13). Its scope is scholarly-article input only,
never textbooks, and the enforcement is that this module contains no call to it — a structural
scope rather than a check somebody can forget.

**Every page of a book is rendered and retained** (§4.3's `page/`), **exactly once.** Unlike
a student's own upload, a textbook's source PDF is never served — the licence gate is about
*use*, and handing a student the scan would be the use it prevents. §6.2's "the passage,
exactly where the claim came from" therefore has nothing to draw a highlight over unless the
page image exists, which is why the batch path retains what the interactive path does not.

The rendering is the **OCR lane's**: `pipeline._recognise` rasterises every scanned page on
its way to an engine, and `_PageStream` takes each batch of those pages as it is recognised —
storing each page's object and embedding it visually while its pixels are in hand, so no page
is rasterised twice and a nine-hundred-page book is never held in memory whole. Pages the OCR
lane never rendered — a born-digital book's text pages, which are parsed rather than read as
pixels — are rendered by `_retain_pages` itself, a `PAGE_BATCH` at a time, with the next
batch's render overlapping this batch's store and embed. What the stream does not deliver is
rendered by `_retain_pages` exactly as it was before the stream existed: it is an accelerator,
never a dependency.
"""

from __future__ import annotations

import asyncio
import logging
import random
import threading
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import batched
from typing import Any, Final

from sqlalchemy import delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import reference
from eulen.accounts.credits import CreditService
from eulen.accounts.ledger import ComputePurpose, ModelCall, Purpose
from eulen.accounts.models import Major, University
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix, sha256_digest
from eulen.knowledge import corpus, lifecycle
from eulen.knowledge import text as text_config
from eulen.knowledge.corpus import (
    EmbedManyFn,
    PageEmbedded,
    PageEmbedFn,
    storable_embedding,
)
from eulen.knowledge.ingestion import INGESTION_VERSION
from eulen.knowledge.ingestion import manifest as manifest_reader
from eulen.knowledge.ingestion import pages as page_log
from eulen.knowledge.ingestion.checkpoint import DatabaseCheckpoint
from eulen.knowledge.ingestion.hardening import SanitisationError, sanitise_pdf
from eulen.knowledge.ingestion.manifest import ManifestEntry
from eulen.knowledge.ingestion.parsers import DocumentParseError, PageImage
from eulen.knowledge.ingestion.pipeline import Extraction, Pipeline, RenderedPageSink
from eulen.knowledge.ingestion.render import render_pages
from eulen.knowledge.ingestion.runtime import BILLED_OCR_ENGINES
from eulen.knowledge.ingestion.sniff import UnrecognisedUploadError
from eulen.knowledge.models import (
    EMBEDDING_DIMENSIONS,
    VISUAL_EMBEDDING_DIMENSIONS,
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
"""How many pages `_retain_pages` renders, stores and embeds together.

The pages the OCR lane already rendered arrive through `_PageStream`; this is the batch size
for the ones it did not — a born-digital book's text pages, a page it could not rasterise, or
everything, if the stream gave up. Sixteen 200-DPI renders are tens of megabytes; the bound
is what keeps a book's memory independent of its length, and it is several times the visual
embedder's concurrency so the network, not the render, is what each batch waits on."""

PAGE_STREAM_DEPTH: Final = 2
"""How many recognised batches `_PageStream` may hold ahead of its consumer.

Two, so the extraction thread can be rendering and recognising batch *n+1* while the consumer
stores and embeds batch *n* — the arrangement `docs/evaluations/tessera/EVALUATION.md` E5 measured
(harness B) — without holding more of a book in memory than a few dozen pages at most."""

PAGE_STREAM_OFFER_TIMEOUT_SECONDS: Final = 30.0
"""How long the extraction thread waits for the stream to take one batch, at most.

Backpressure with a ceiling, for the same reason `checkpoint.DATABASE_TIMEOUT_SECONDS` has
one: the stream is an accelerator, and billed OCR must not stall behind it. On expiry the
stream stops taking batches — one log line — and `_retain_pages` renders everything it did
not receive, which is the behaviour before the stream existed."""


MAX_WARM_UP_ATTEMPTS: Final = 3
"""How many times a run tries to load the structural parser's models before it stops asking.

A failed load is usually the network (the models download on first use unless they were
prefetched, §32.89), and one retry on the next document costs nothing the document would not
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
    """Documents whose bytes were current and which were brought up to date without being read:
    their manifest line had changed — clearance landing, a re-filing, a corrected title — or
    pages of theirs were still waiting for a vector."""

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
            self.visual_pages += outcome.visual_pages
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
class _RetainedPage:
    """One page that has been stored and/or embedded, before its rows are written.

    `corpus_page_images` and `corpus_page_embeddings` are keyed by a document `_write` has not
    created yet, and its transaction waits for no put and no embedding. So a batch's results
    are kept in this shape — the object's key and the vector, both expensive and already paid
    for — until `_write` has a document to write them under.

    `key` is `None` where the object could not be stored and `vector` is `None` where the page
    could not be embedded; either is a page that is simply left out of that row, the
    degradation the retention pass has always applied.
    """

    number: int
    key: str | None
    width: int
    height: int
    vector: list[float] | None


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
        for model in (self.embedding_model, self.visual_model if self.embed_page else None):
            if model is not None and await fuse.closed(self.metering.model_account(model), now):
                return True
        return False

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

        The page stream the OCR lane hands its rendered batches to belongs to this call, so
        every way out of it — a skip, a failure, a cancellation — closes the stream before the
        outcome is returned. `_retain_pages` finishes it on the success path; this is the path
        that takes it back when there is nothing to retain.
        """
        stream = _PageStream(self, document_id=entry.document_id)
        try:
            return await self._read(entry, stream=stream, warm=warm, report=report)
        finally:
            await stream.abandon()

    def _embedding_pages(self) -> bool:
        """Whether a visual embedder is configured for this run."""
        return self.embed_page is not None and self.visual_model is not None

    async def _read(
        self,
        entry: ManifestEntry,
        *,
        stream: _PageStream,
        warm: WarmUp | None = None,
        report: BatchReport | None = None,
    ) -> DocumentOutcome:
        """Everything `_document` does once it holds the stream."""
        async with self.database.session() as session:
            stored = await session.get(CorpusDocument, entry.document_id)
        current = stored is not None and stored.ingestion_version >= INGESTION_VERSION

        if (
            stored is not None
            and current
            and entry.content_sha256
            and stored.content_sha256 == entry.content_sha256
        ):
            return await self._unchanged(entry, entry.content_sha256)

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
            return await self._unchanged(entry, digest, data)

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
                cancel=cancel,
                checkpoint=checkpoint,
                page_sink=stream,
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

        await self._record_ocr_units(extraction.ocr_engine, extraction.ocr_billed)
        if not extraction.chunks:
            return DocumentOutcome(
                document_id=entry.document_id, status="failed", reason="no_content"
            )

        written, visual_pages = await self._write(entry, extraction, digest=digest, stream=stream)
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

        Only a **billed** engine writes a row (`BILLED_OCR_ENGINES`). The others run on hardware
        the ingestion image already pays for, and carrying their pages as money would overstate
        the register in the one direction it is otherwise careful never to move.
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

    async def _unchanged(
        self, entry: ManifestEntry, digest: str, data: bytes | None = None
    ) -> DocumentOutcome:
        """A document whose bytes and pipeline are current: reconcile what the manifest says
        *about* it, and finish its pages, without reading it again (see the module docstring).

        Title, silo and licence are columns; a language change is a column and also the
        configuration every chunk was lexed under, so it re-lexes the chunks in SQL — the one
        change that touches more than the document row, and still no page of OCR.

        `digest` is the file's, and `data` the file itself where finding the document unchanged
        took downloading it.
        """
        async with self.database.session() as session:
            document = await session.get_one(CorpusDocument, entry.document_id)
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
                        "licence_was_cleared": document.licence_cleared_at is not None,
                        "licence_is_cleared": entry.licence_cleared_at is not None,
                    },
                )
                document.licence_cleared_at = entry.licence_cleared_at
                changed.append("licence")
            if document.language != entry.language:
                document.language = entry.language
                await corpus.relex(
                    session,
                    document,
                    configuration=text_config.configuration(
                        entry.language,
                        english=self.english_configuration,
                        arabic=self.arabic_configuration,
                    ),
                )
                changed.append("language")
        try:
            visual_pages = await self._finish_pages(entry, digest, data)
        except Exception:
            # The book is as its manifest says. Its pages are asked for again by the next run.
            logger.warning(
                "An unchanged book's pages without a vector could not be finished",
                exc_info=True,
                extra={"document_id": str(entry.document_id)},
            )
            visual_pages = 0
        if visual_pages:
            changed.append("pages")
        if not changed:
            return DocumentOutcome(document_id=entry.document_id, status="skipped")
        return DocumentOutcome(
            document_id=entry.document_id,
            status="updated",
            visual_pages=visual_pages,
            reason=",".join(changed),
        )

    async def _finish_pages(self, entry: ManifestEntry, digest: str, data: bytes | None) -> int:
        """Embed the pages that hold citable text and have no vector, and count them.

        The run that read the book could not get one: the embedder was unreachable, refused, or
        was not configured yet. Until it has one a page is invisible to the visual ranking. Its
        text is read back from the chunks, so finishing it takes a render and an embedding and
        no OCR. Each batch is written as it is made; one that gets no vector at all ends the
        pass, since the embedder is still not answering and the next run asks again. In no fixed
        order, so that pages which can never have one do not hold back the rest.
        """
        texts = await self._unranked_pages(entry.document_id)
        if not texts:
            return 0
        if data is None and await self.storage.exists(entry.storage_key):
            data = await self.storage.get(entry.storage_key)
        if data is None or sha256_digest(data) != digest:
            logger.warning(
                "A book's pages cannot be finished: the file they were read from is not stored",
                extra={"document_id": str(entry.document_id)},
            )
            return 0
        source = await asyncio.to_thread(sanitise_pdf, data)
        finished = 0
        for batch in batched(random.sample(sorted(texts), len(texts)), PAGE_BATCH, strict=False):
            images = await asyncio.to_thread(
                render_pages, source, pages=batch, dpi=self.pipeline.render_dpi
            )
            retained = await self._retain_batch(images, texts, document_id=entry.document_id)
            async with self.database.session() as session:
                document = await session.get_one(CorpusDocument, entry.document_id)
                embedded = await self._write_pages(session, document, retained)
            if not embedded:
                break
            finished += embedded
        logger.info(
            "An unchanged book's pages without a vector were embedded",
            extra={
                "document_id": str(entry.document_id),
                "ingestion_visual_pages": finished,
                "ingestion_visual_pages_missing": len(texts) - finished,
            },
        )
        return finished

    async def _unranked_pages(self, document_id: uuid.UUID) -> dict[int, str]:
        """The document's pages with citable text and no vector from this run's visual model, and
        that text, without what a chunk repeats from the one before it."""
        if not self._embedding_pages():
            return {}
        ranked = exists().where(
            CorpusPageEmbedding.document_id == CorpusChunk.document_id,
            CorpusPageEmbedding.page == CorpusChunk.page,
            CorpusPageEmbedding.model == self.visual_model,
        )
        async with self.database.session() as session:
            found = await session.execute(
                select(CorpusChunk.page, CorpusChunk.text, CorpusChunk.carried_characters)
                .where(
                    CorpusChunk.document_id == document_id,
                    CorpusChunk.superseded_at.is_(None),
                    ~ranked,
                )
                .order_by(CorpusChunk.order_index)
            )
            texts: dict[int, list[str]] = {}
            for page, text, carried in found.tuples():
                if page is not None:
                    texts.setdefault(page, []).append(text[carried:])
        return {page: "\n".join(parts) for page, parts in texts.items()}

    async def _write(
        self,
        entry: ManifestEntry,
        extraction: Extraction,
        *,
        digest: str,
        stream: _PageStream | None = None,
    ) -> tuple[int, int]:
        """Persist one document: first everything that waits on a network, then every row.

        A book's vectors and page renders take minutes, and a turn that found something on the
        web waits for the lock the chunks are counted under (`corpus.lock_lexeme_statistics`).
        So nothing is embedded, rendered or stored inside the transaction, and the chunks go last
        in it: the lock is held from the first of them to the commit. A page object stored for a
        document that is then not written is left to `lifecycle.sweep_orphaned_page_images`.

        **Replaced, never appended to.** A re-scan can hold fewer pages than the one before it, and
        a page that is gone must leave no image and no vector behind; the old chunks are
        superseded rather than deleted, because a released answer may cite one
        (`knowledge/lifecycle.py`).

        `digest` is the file's own, so the next run can skip this document whether or not the
        manifest ever names one — which is what stops a re-run re-paying for OCR it has
        already bought.

        `stream` is the page stream the extraction was handed, where it was handed one.
        """
        vectors = await self._embed(tuple(piece.text for piece in extraction.chunks))
        pages = await self._retain_pages(entry.document_id, extraction, stream)
        async with self.database.session() as session:
            silo = await _resolve_silo(session, entry)
            document = await session.get(CorpusDocument, entry.document_id)
            if document is not None:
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
            document.ingestion_version = INGESTION_VERSION

            await page_log.replace(session, document.id, extraction.pages)
            await session.execute(
                delete(CorpusPageImage).where(CorpusPageImage.document_id == document.id)
            )
            await session.execute(
                delete(CorpusPageEmbedding).where(CorpusPageEmbedding.document_id == document.id)
            )
            visual_pages = await self._write_pages(session, document, pages)

            await lifecycle.supersede(session, document.id)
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
                        carried=piece.carried,
                    )
                )
            if self.embedding_model is not None and vectors is not None:
                for chunk, vector in zip(written, vectors, strict=True):
                    await corpus.add_embedding(
                        session, chunk, model=self.embedding_model, embedding=vector
                    )
            return len(written), visual_pages

    async def _embed(self, texts: Sequence[str]) -> Sequence[list[float]] | None:
        """A vector for each of a document's chunks (§10.4, §18.9 Group C), or `None`.

        In batches rather than one call per chunk: a 900-page textbook is thousands of chunks,
        and one round trip per paragraph would dominate the run. A failure leaves the
        chunks lexically rankable, which is §11.6's degradation rather than a failed ingestion.

        **A vector the schema cannot hold drops the document's vectors, all of them** — the
        same all-or-nothing rule `corpus.build_embedder` applies to a short reply, and for the
        same reason: half-embedded, the document's embedded chunks would outrank its own
        unembedded ones on the vector arm for no reason but which batch they fell in. Without
        this check the vector reaches the write, where pgvector refuses it and the whole
        document — chunks included — rolls back
        (`docs/evaluations/tessera/EVALUATION.md` problem 4).
        """
        if self.embed is None or self.embedding_model is None or not texts:
            return None
        embedded = await self.embed(texts)
        await self._record_embeddings(embedded.calls)
        if embedded.vectors is None:
            return None
        if not all(
            storable_embedding(vector, dimensions=EMBEDDING_DIMENSIONS)
            for vector in embedded.vectors
        ):
            logger.warning(
                "A chunk embedding this schema cannot store came back; the document is "
                "indexed lexically only",
                extra={"embedding_dimensions": EMBEDDING_DIMENSIONS},
            )
            return None
        return embedded.vectors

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
        self, document_id: uuid.UUID, extraction: Extraction, stream: _PageStream | None
    ) -> list[_RetainedPage]:
        """Store and visually embed every page of a book, for `_write` to write.

        **The pages the OCR lane rendered arrive through `stream`** — stored, embedded and
        priced while the extraction was still running. The rest are rendered here, a
        `PAGE_BATCH` at a time, **with the next batch's render running while this batch stores
        and embeds** (`docs/evaluations/tessera/EVALUATION.md` F2, E5's harness B: -30.9 % to
        -46.7 % wall time). A book's pixels are never all in memory either way.

        **A page that fails to embed is left out of `corpus_page_embeddings`, not treated as a
        failed document.** `VisualPageSource` already degrades past a page with no vector — the
        same "flag rather than delete" reasoning §10.3.3 applies to a chunk's quality flags,
        applied here to a page's visual rankability — and the next run asks for it again
        (`_finish_pages`). A page that fails to *store* is no failed document either: a book
        without its highlight image is still a book that answers.
        """
        if extraction.triage is None:
            return []
        texts = {page.number: page.text for page in extraction.document.pages}
        delivered = await stream.finish() if stream is not None else {}
        retained = list(delivered.values())
        missing = [
            number
            for number in range(1, extraction.triage.page_count + 1)
            if number not in delivered
        ]
        pending: asyncio.Task[tuple[PageImage, ...]] | None = None
        try:
            for start in range(0, len(missing), PAGE_BATCH):
                batch = missing[start : start + PAGE_BATCH]
                following = missing[start + PAGE_BATCH : start + 2 * PAGE_BATCH]
                if pending is None:
                    images = await asyncio.to_thread(
                        render_pages,
                        extraction.source,
                        pages=batch,
                        dpi=self.pipeline.render_dpi,
                    )
                else:
                    images = await pending
                    pending = None
                if following:
                    pending = asyncio.create_task(
                        asyncio.to_thread(
                            render_pages,
                            extraction.source,
                            pages=following,
                            dpi=self.pipeline.render_dpi,
                        )
                    )
                retained += await self._retain_batch(images, texts, document_id=document_id)
        finally:
            if pending is not None:
                _discard(pending)
        return retained

    async def _retain_batch(
        self, images: Sequence[PageImage], texts: Mapping[int, str], *, document_id: uuid.UUID
    ) -> list[_RetainedPage]:
        """Store each rendered page and embed it in the confirmed `visual_text` formulation.

        The one implementation of what retention does with a batch of pixels — used by the
        stream's consumer, which runs while the extraction is still reading, by the fallback
        pass above, and by `_finish_pages`. Storage comes first and is per page (a page whose
        object cannot be stored is logged and left out); the embedder then runs under
        `visual_concurrency`, and the batch's calls are filed (§18.9) *as they are made*,
        because a document that fails later was still billed.
        """
        retained: dict[int, _RetainedPage] = {
            image.number: _RetainedPage(
                number=image.number, key=None, width=image.width, height=image.height, vector=None
            )
            for image in images
        }
        for image in images:
            try:
                key = await self.storage.put(
                    StoragePrefix.PAGE_IMAGE, image.content, content_type="image/png"
                )
            except Exception:
                logger.warning(
                    "A page image could not be stored",
                    exc_info=True,
                    extra={"document_id": str(document_id), "ingestion_page": image.number},
                )
                continue
            retained[image.number] = replace(retained[image.number], key=key)
        if self._embedding_pages():
            for number, result in await self._embed_pages(images, texts):
                if result.vector is None:
                    continue
                if not storable_embedding(
                    result.vector, dimensions=VISUAL_EMBEDDING_DIMENSIONS, half_precision=True
                ):
                    # The write boundary's own check, whatever embedder is injected: a vector
                    # the `halfvec(2048)` column cannot hold would abort the statement — and the
                    # transaction that also holds the document's chunks with it
                    # (`docs/evaluations/tessera/EVALUATION.md` problem 4). The page is left out
                    # instead, which is the same degradation as a page that could not be embedded
                    # at all.
                    logger.warning(
                        "A page's vector cannot be stored; the page is left visually unrankable",
                        extra={"document_id": str(document_id), "ingestion_page": number},
                    )
                    continue
                retained[number] = replace(retained[number], vector=result.vector)
        return list(retained.values())

    async def _embed_pages(
        self, images: Sequence[PageImage], texts: Mapping[int, str]
    ) -> list[tuple[int, PageEmbedded]]:
        """Embed a batch of pages, bounded, and file what the batch cost.

        One page per call is the model's own shape (§33.1 item 5); `visual_concurrency` pages
        are in flight at a time, mirroring the experiments' own fan-out so a book does not
        arrive at the provider as a burst it rate-limits.

        **A page whose embedder raises is a page that failed to embed**, the same degradation as
        one that answered `vector=None` — and it is isolated rather than fatal to the batch,
        because the batch's *other* pages have already been billed and their vectors are the
        document's. Every call that answered is filed (§18.9) before this returns, which is also
        why the gather collects exceptions rather than propagating the first: an accounting that
        loses seven paid calls because the eighth raised is an accounting that understates the
        register, and the register is what §25.2 reconciles against the vendor's invoices.
        """
        assert self.embed_page is not None and self.visual_model is not None
        gate = asyncio.Semaphore(self.visual_concurrency)
        embed_page = self.embed_page

        async def embed_one(image: PageImage) -> tuple[int, PageEmbedded]:
            async with gate:
                result = await embed_page(image.content, texts.get(image.number) or None)
                return image.number, result

        gathered = await asyncio.gather(
            *(embed_one(image) for image in images), return_exceptions=True
        )
        results: list[tuple[int, PageEmbedded]] = []
        for image, outcome in zip(images, gathered, strict=True):
            if isinstance(outcome, asyncio.CancelledError):
                # Not a page's failure: this worker is being told to stop, and a cancellation
                # that arrived as a value here must stay a cancellation.
                raise outcome
            if isinstance(outcome, BaseException):
                logger.warning(
                    "A page could not be embedded",
                    exc_info=outcome,
                    extra={"ingestion_page": image.number},
                )
                results.append((image.number, PageEmbedded(vector=None, call=None)))
                continue
            results.append(outcome)
        await self._record_embeddings([result.call for _, result in results if result.call])
        return results

    async def _write_pages(
        self,
        session: AsyncSession,
        document: CorpusDocument,
        pages: Sequence[_RetainedPage],
    ) -> int:
        """Write these pages' rows — the images stored, the vectors made — over any they already
        have, and count the vectors."""
        embedded = 0
        for page in pages:
            if page.key is not None:
                await session.merge(
                    CorpusPageImage(
                        document_id=document.id,
                        page=page.number,
                        storage_key=page.key,
                        width=page.width,
                        height=page.height,
                    )
                )
            if page.vector is None:
                continue
            assert self.visual_model is not None
            await corpus.add_page_embedding(
                session,
                document,
                page=page.number,
                model=self.visual_model,
                role=PageEmbeddingRole.VISUAL_TEXT,
                embedding=page.vector,
            )
            embedded += 1
        return embedded


class _PageStream(RenderedPageSink):
    """Store and embed each batch the OCR lane rendered, while it renders the next one.

    `pipeline.RenderedPageSink`'s implementation for this path, and the mechanism behind the
    module docstring's "exactly once": the extraction thread hands each recognised batch over
    (`offer`), a consumer task on the event loop stores and embeds it, and the extraction
    thread carries on rendering and recognising the batch after it — the arrangement
    `docs/evaluations/tessera/EVALUATION.md` E5 measured as harness B.

    **It writes no rows, and cannot.** The document `corpus_page_images` and
    `corpus_page_embeddings` are keyed by is created after extraction, by `_write`, which
    writes what the stream kept (`_RetainedPage`) with it.

    **It is an accelerator, never a dependency.** What it never receives is rendered by
    `_retain_pages`; a batch it fails to process is rendering's job again; and an offer that
    cannot be taken inside `PAGE_STREAM_OFFER_TIMEOUT_SECONDS` stops the stream for the rest
    of the document with one log line. Billed OCR must never stall behind it, and no failure
    inside it may fail a document.
    """

    def __init__(self, ingestor: BookLibraryIngestor, *, document_id: uuid.UUID) -> None:
        self._ingestor = ingestor
        self._document_id = document_id
        self._loop = asyncio.get_running_loop()
        self._queue: asyncio.Queue[tuple[tuple[PageImage, ...], dict[int, str]] | None] = (
            asyncio.Queue(maxsize=PAGE_STREAM_DEPTH)
        )
        self._retained: dict[int, _RetainedPage] = {}
        self._discarding = False
        self._closed = False
        self._consumer: asyncio.Task[None] = asyncio.create_task(self._consume())

    def offer(self, pages: Sequence[PageImage], texts: Mapping[int, str]) -> None:
        """Take one recognised batch, from the extraction thread. Never raises.

        Waiting is the backpressure — `PAGE_STREAM_DEPTH` batches is the memory bound, and the
        extraction thread waits here while the queue is full — and it is bounded, for the
        reason the class docstring gives. A stream that has already stopped taking batches
        returns immediately: `_retain_pages` is going to render those pages anyway.
        """
        if self._closed or self._discarding or not pages:
            return
        try:
            future = asyncio.run_coroutine_threadsafe(self._provide(pages, texts), self._loop)
            future.result(PAGE_STREAM_OFFER_TIMEOUT_SECONDS)
        except Exception:
            self._discarding = True
            logger.warning(
                "The page retention stream stopped taking batches; the pages it did not take "
                "are rendered by the retention pass",
                exc_info=True,
                extra={
                    "document_id": str(self._document_id),
                    "ingestion_stream_pages": len(pages),
                },
            )

    async def _provide(self, pages: Sequence[PageImage], texts: Mapping[int, str]) -> None:
        if self._closed:
            # The offer that scheduled this was abandoned (its wait expired) and the stream has
            # since stopped: nothing is waiting for the batch, so nothing takes it.
            return
        await self._queue.put((tuple(pages), dict(texts)))

    async def _consume(self) -> None:
        """Store and embed batches until `finish` or `abandon` says there are no more."""
        while True:
            item = await self._queue.get()
            if item is None:
                return
            if self._discarding:
                # Queued but not started: dropped rather than processed, and never embedded, so
                # dropping it costs nothing — the pages are rendered by `_retain_pages`.
                continue
            pages, texts = item
            try:
                retained = await self._ingestor._retain_batch(
                    pages, texts, document_id=self._document_id
                )
            except Exception:
                # Retaining a page never fails the document — §10.3.3's flag-rather-than-delete
                # one layer out. The stream stops, and `_retain_pages` renders and retries
                # whatever this consumer did not keep.
                self._discarding = True
                logger.warning(
                    "A batch of page retention failed; those pages are rendered by the "
                    "retention pass",
                    exc_info=True,
                    extra={"document_id": str(self._document_id)},
                )
                continue
            self._retained.update({page.number: page for page in retained})

    async def finish(self) -> dict[int, _RetainedPage]:
        """Stop accepting batches, drain the consumer, and return what it retained.

        The sentinel is queued *behind* any batch already accepted, so nothing queued is
        dropped.
        """
        self._closed = True
        await self._queue.put(None)
        await asyncio.gather(self._consumer, return_exceptions=True)
        return self._retained

    async def abandon(self) -> None:
        """Give the stream up. Every path out of `_document` calls it; after `finish` it finds
        the consumer done and does nothing.

        **Graceful rather than cancelled, so that the ledger stays exact.** Batches still
        queued are dropped unprocessed (they cost nothing: nothing was embedded for them), but
        the batch *in flight* is allowed to finish, because its provider calls have already been
        made and the only place their cost is ever stated is the result that batch is waiting
        for. A batch's latency is the bound on how long this waits.

        A cancelled worker runs this too: a cancellation is delivered once, and the unwind that
        follows it executes this like any other call. The guard below is for the *second*
        cancellation, the one a runner sends while this is already unwinding: it stops the
        consumer rather than leaving it running with nobody to collect it.
        """
        if not self._closed:
            self._closed = True
            self._discarding = True
        try:
            if not self._consumer.done():
                # Queued behind whatever the consumer already accepted, so nothing processed is
                # dropped: it stops after the batch in front of it.
                await self._queue.put(None)
            await asyncio.gather(self._consumer, return_exceptions=True)
        except asyncio.CancelledError:
            self._consumer.cancel()
            raise


def _discard(task: asyncio.Task[Any]) -> None:
    """Let a prefetched render go: cancel it if it is running, never leave its error behind.

    The prefetch exists to overlap one batch's render with the previous batch's store and
    embed; when that loop ends early — an error, a cancellation — the batch it was rendering
    is no longer wanted. PDFium cannot be stopped mid-render, so a cancelled task's thread
    finishes, releases `PDFIUM_LOCK`, and its result is dropped.
    """
    if task.done():
        if not task.cancelled():
            task.exception()
        return
    task.cancel()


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


__all__ = [
    "PAGE_BATCH",
    "PDF_MIME",
    "BatchReport",
    "BookLibraryIngestor",
    "DocumentOutcome",
]
