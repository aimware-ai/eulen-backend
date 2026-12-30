"""The one pipeline both paths share, and the fixed order it runs in (§7.7, §10.3, §32.28,
§32.37).

```
sniff → harden → branch → parse → gate → chunk
```

**Not a convention and not a sequence each caller assembles.** §32.28 makes the interactive
attachment path and the batch book-library path *separate pipelines sharing a chunk schema*,
and this module is what "sharing" means concretely: they differ in who calls them, with what
budget, and what they write the result onto — never in whether the PDF was sanitised or
whether the quality gates ran. A second route to `corpus_chunks` would be a second set of
rules about what may be indexed, which is the failure §21.4 closes on the retrieval side and
the same failure would be available here.

**The order is load-bearing at two points.** Sniffing precedes hardening because a sanitiser
must know what it is sanitising; hardening precedes parsing because §7.6 requires active
content gone before any parser or OCR engine sees the bytes. Everything after that is
mechanical.

**The branch is per page, not per document** (§10.3.2). A real scanned corpus is not uniform:
a born-digital textbook routinely carries a photographed appendix and a scan sometimes carries
a born-digital cover. `branch.probe_pdf` reports which pages carry text, the structural parser
reads those, and only the rest are rendered and recognised — so the OCR bill is proportional
to the pages that need it rather than to the book. A document where every page carries text
never renders a pixel, which is what §10.3.2's *"born-digital documents consume no OCR
budget"* means and what `Extraction.ocr_pages` lets a test assert by instrumentation rather
than by inspection.

**Recognition is bounded in memory and can be stopped between pages.** Rendering a page is the
memory cost, recognising it is the money, and a job that is cancelled or has run out of time
must be able to stop *between* them. So the scanned pages are rendered and recognised a batch
at a time and the batch's pixels released. The adopted engine bills per page and reads many at
once, and a batch is the wrong unit for it: its pool is as wide as `INGESTION_OCR_CONCURRENCY`
says, not as wide as a batch, and every worker that finished waited for the slowest page of its
batch. So its pages are a stream, rendered one batch ahead and taken by a worker only when one is
free — at most the pool's width plus two batches held at once, however long the book, and a third
batch of read pages when a caller wants them with their readings (below). A cancellation is honoured
before the next page of a stream and the next batch otherwise, and a failure reports how many
pages the vendor had already billed — because a hosted engine does not refund the pages it read
before the one that failed.

**A page is rendered once, whoever wants it.** A student's upload stores each page as it is
rendered (`KeepPage`). The book library is handed each page with its own reading through
`page_sink` (`RenderedPageSink`) — each batch as it is recognised, and on a stream each page as a
worker finishes it, collected and handed over between batches (`_SinkHooks`).

**Nothing here writes to the database.** The pipeline produces an `Extraction`;
`chat/ingestion.py`, `workspace/ingestion.py` and `batch.py` decide what row it becomes, who
owns it, and whether its licence has been cleared. Keeping the write out of here is what stops
the batch path acquiring an owner and the interactive path acquiring a licence date.
"""

from __future__ import annotations

import csv
import logging
import threading
import zlib
from collections import deque
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from typing import Final, Protocol

from eulen.knowledge import text as text_config
from eulen.knowledge.external.reader import ReaderUnavailableError
from eulen.knowledge.ingestion import apart, capture, chunking
from eulen.knowledge.ingestion.branch import Triage
from eulen.knowledge.ingestion.checkpoint import (
    OcrCheckpoint,
    PageHooks,
    PageOutcome,
    Saved,
    page_key,
    resumable,
)
from eulen.knowledge.ingestion.chunking import Chunk
from eulen.knowledge.ingestion.hardening import check_archive
from eulen.knowledge.ingestion.pages import PageRecord, page_records
from eulen.knowledge.ingestion.parsers import (
    DocumentParseError,
    DocumentParser,
    OcrEngine,
    PageImage,
    ParsedDocument,
    ParsedPage,
    SyntaxAware,
    Warmable,
)
from eulen.knowledge.ingestion.quality import DEFAULT_THRESHOLDS, GateThresholds, QualityFlag
from eulen.knowledge.ingestion.registry import (
    AcceptedType,
    IngestionRoute,
    SniffKind,
    for_routes,
)
from eulen.knowledge.ingestion.render import single_image
from eulen.knowledge.ingestion.sniff import sniff
from eulen.knowledge.ingestion.source import syntax_for
from eulen.knowledge.ingestion.transcribe import recording_seconds

logger = logging.getLogger(__name__)

MIXED_ENGINE_SEPARATOR: Final = "+"
"""How a document read by two engines records both on `corpus_documents.parse_engine`.

`docling+azure-document-intelligence` rather than one name or the other. A mixed document is
a real and common shape, and recording only the engine that read most of it would make
§10.3.4's per-engine quality attribution — the whole point of the bake-off — wrong for exactly
the documents where it matters most.
"""

PAGES_NAMED: Final = 20
"""How many page numbers a refusal or a log line names before it says how many more."""

DEFAULT_OCR_BATCH_PAGES: Final = 8
"""How many scanned pages are rendered together.

This is also how many an engine is handed at a time. For the adopted one it is only the unit
rendering runs ahead in, never a limit on its pool (`_recognise_streamed`): the pages held at once
are its concurrency plus two of these, which at the ceiling of 15 is 31 — about 21 MB at the 0.7 MB
a 200-DPI page averages
(`docs/evaluations/tessera/EVALUATION.md`, E4), and never a function of how long the book is.
Small enough that a 900-page scan never holds 900 rendered pages."""


_DAMAGE: Final = (
    ArithmeticError,
    AttributeError,
    LookupError,
    RuntimeError,
    SyntaxError,
    TypeError,
    ValueError,
    csv.Error,
    zlib.error,
)
"""What `pypdf`, `docling-parse`, `openpyxl` and `mutagen`, and the archive, XML, CSV and JSON
readers under them, raise over a damaged file besides the errors their callers name."""

KeepPage = Callable[[PageImage], None]
"""Stores one page as it is rendered, and returns once it is stored (§4.3's `page/`).

Called on the thread that renders, before the page is read, so that a long scan is never held
whole. It must not raise: pages the engine has read are billed, and an error from here would end
the read without saying how many."""


class RouteUnavailableError(DocumentParseError):
    """No engine is configured for this document's route (§32.44).

    It is a refusal rather than a crash so the ingestion ends as an honest `failed` status
    naming the reason.

    **For every route but `PAGED`, this is reachable only by a client that ignored
    `GET /v1/capabilities/attachments`** — the registry filters offered types by exactly this
    question, so an absent OCR engine withdraws `IMAGE` before an upload is stored.

    **`PAGED` is the exception, and it is deliberate on both sides.** PDF stays published with
    no OCR engine at all, because the born-digital branch serves it and withdrawing every PDF
    would be a larger claim than the truth. So a *scanned* PDF reaches this line after being
    accepted and stored — the one rejection state §7.6 says should not exist. The resolution
    is a configuration one rather than a routing one: `INGESTION_OCR_ENDPOINT` and
    `INGESTION_OCR_API_KEY` are required in production (`config/production.py`), which makes
    this unreachable there while leaving it reachable — and correct — in a local checkout that
    has configured nothing.
    """

    def __init__(self, route: IngestionRoute) -> None:
        super().__init__("pipeline", f"no engine serves the {route.value} route here")
        self.route = route


class ExtractionCancelledError(DocumentParseError):
    """The caller asked the extraction to stop, and it stopped at the next page boundary.

    Raised by a worker thread that cannot be interrupted from outside: `asyncio.to_thread`
    keeps running after the awaiting job is cancelled, and a hosted engine keeps billing for
    every page it is still handed. The job sets the event; this is how the thread notices.
    """

    def __init__(self, engine: str, *, billed_units: int = 0) -> None:
        super().__init__(engine, "the extraction was cancelled", billed_units=billed_units)


class ExtractionInterruptedError(DocumentParseError):
    """There was no process to draw a scan's next pages in, which is no fault of the file's.

    Its job reads it again. This only carries, as any failure does, the pages already billed."""

    def __init__(self, engine: str) -> None:
        super().__init__(engine, "no process to draw its pages in")


@dataclass(frozen=True, slots=True)
class Extraction:
    """What the pipeline produced from one file."""

    document: ParsedDocument
    chunks: tuple[Chunk, ...]
    entry: AcceptedType
    source: bytes
    """The bytes every reader was given: the sanitised PDF for a paginated source, the upload
    itself for every other route (which has nothing to sanitise).

    Carried out so that a later stage — the reference service — is handed what the parsers
    were, rather than the original the sanitiser exists to keep away from them."""

    language: str | None = None
    """The language the document is written in: the one the caller declared, else the one its
    own text says (`text.dominant_language`), else `None` for a document that makes no claim
    — a table of figures. Never the account's interface language (§22.1)."""

    triage: Triage | None = None
    """The born-digital measurement, for a paginated source. `None` for every other route,
    where the question does not arise."""

    ocr_pages: tuple[int, ...] = field(default_factory=tuple)
    """The pages an OCR engine actually read.

    **The instrument §10.3.2's verification asks for.** "Born-digital documents consume no OCR
    budget" is only assertable if something counts, and a test that inspected the code rather
    than the count would keep passing on a pipeline that had quietly started spending. Empty
    for every born-digital document, and that emptiness is the assertion.
    """

    pages: tuple[PageRecord, ...] = field(default_factory=tuple)
    """One record per page of a paginated source, the empty ones included (§32.92).

    What `corpus_document_pages` is written from. **Computed with the chunks and not from them**:
    a page that read as nothing has no chunk to carry a flag, and this is how it stays in the
    record. Empty for a source with no pages."""

    capture: capture.CaptureAssessment | None = None
    """What the capture standard said about an uploaded **image** (`capture.py`), or `None` for
    every other route. Advisory: a capture below a floor is read anyway and its chunks are
    flagged (`QualityFlag.LOW_EXTRACTION_CONFIDENCE`), never refused — see `_finish`."""

    ocr_billed: int = 0
    """How many of `ocr_pages` this run was **charged** for.

    Fewer than `len(ocr_pages)` exactly when a checkpoint answered some of them: a page read by
    an earlier, interrupted run of the same document is not billed again (`checkpoint.py`).
    This, not the page count, is what is charged to the student and recorded as spend."""

    ocr_engine: str = ""
    """Which engine read `ocr_pages`, or empty where none did.

    **Carried because the count alone cannot say whether it cost anything.** Two of the five
    engines this build implements are hosted and bill per page, and three run on hardware Eulen
    already pays for. Eighty pages is an invoice line on the first and a CPU-second figure on the
    others, so the ledger needs the engine's own name to tell them apart (§18.9 Group C,
    `runtime.BILLED_OCR_ENGINES`).

    The engine's `name`, not `document.engine`: the latter joins every parser that touched a
    mixed document into one string, which is the right thing for a provenance field and the
    wrong thing to match a vendor on.
    """

    @property
    def audio_seconds(self) -> int:
        """Seconds of audio the transcription was billed for (§7.6); zero for any other route."""
        return self.document.billed_audio_seconds

    @property
    def ocr_estimated(self) -> int:
        """Page analyses the OCR service may have billed without a result (§32.110)."""
        return self.document.estimated_ocr_pages

    @property
    def estimated_audio_seconds(self) -> int:
        """Seconds of audio failed attempts may have been billed for (§32.110)."""
        return self.document.estimated_audio_seconds

    @property
    def parse_confidence(self) -> float | None:
        """The mean per-page confidence, for `corpus_documents.parse_confidence`.

        `None` where no page reported one — a structural parser measures no confidence, and
        averaging an absent number into `1.0` would put a fabricated figure into the column
        §10.3.3's ranking reads.
        """
        scored = [page.confidence for page in self.document.pages if page.confidence is not None]
        return sum(scored) / len(scored) if scored else None


@dataclass(frozen=True, slots=True)
class BillingBound:
    """The most one file can cost to ingest, in each billed unit, before any of it is spent.

    What the cost ceiling is asked for once an upload's bytes exist (§18.5): every page a billed
    OCR engine could be asked to read, and every second of audio a transcription could be
    billed for. Measured locally — a page count, a container's own duration — so taking it
    costs nothing.
    """

    ocr_pages: int
    audio_seconds: int
    hardened: bytes | None = None
    """The sanitised PDF the page count was read from, so `extract` can be handed it instead
    of sanitising the same file a second time. `None` for every other route."""


class RenderedPageSink(Protocol):
    """Where the OCR lane hands each batch of pages it has rendered and recognised.

    **The seam that stops a scanned page being rasterised twice.** `_recognise` renders a
    batch of pages for OCR and, without a sink, releases the pixels when the batch is done;
    the batch path's page retention then rendered the same pages again — 193.0 ms per page
    of raster and encode (`docs/evaluations/tessera/EVALUATION.md` E4), for the same bytes at the
    same `render_dpi`. A sink receives each recognised batch instead, so a page is rasterised
    once and still retained.

    Called **from the extraction thread**, once per batch, *after* that batch has been
    recognised — `texts` is each page's own recognised text, which the confirmed
    `visual_text` formulation needs beside the image, and a batch is the first moment both
    exist together. An implementation therefore runs across a thread boundary; `batch.py`'s
    hands the batch to a consumer on the event loop and waits, bounded, for room.

    **It must never fail the extraction.** A sink is an accelerator: whatever it does not
    take, and whatever it does not deliver, is rendered by the retention pass — exactly what
    happened before this seam existed. `_offer` logs a sink that raises and the run
    continues.
    """

    def offer(self, pages: Sequence[PageImage], texts: Mapping[int, str]) -> None: ...


@contextmanager
def _refusing_damage() -> Generator[None]:
    """End a file its reader could not follow as a file that cannot be read, on the first attempt.

    Only around the steps that read the file. What a database, a bucket or a stopping process
    raises says nothing about it, and has to reach the job to be tried again.
    """
    try:
        yield
    except ReaderUnavailableError:
        # There was no process to read the file in, which says nothing about it either.
        raise
    except _DAMAGE as error:
        # An error, because a fault in the code around a reader looks the same from here.
        logger.exception("A file's reader failed")
        raise DocumentParseError("pipeline", type(error).__name__) from error


class Pipeline:
    """Route resolution and the fixed order, built once per process.

    Parsers are injected rather than imported here, which is what makes §10.3.4's bake-off a
    configuration change: `runtime.py` decides which engine serves which route, and this class
    never names one.
    """

    def __init__(
        self,
        *,
        parsers: dict[IngestionRoute, DocumentParser],
        ocr_engine: OcrEngine | None = None,
        thresholds: GateThresholds = DEFAULT_THRESHOLDS,
        chunk_characters: int = chunking.DEFAULT_CHARACTERS,
        chunk_overlap: int = chunking.DEFAULT_OVERLAP,
        render_dpi: int = 200,
        ocr_batch_pages: int = DEFAULT_OCR_BATCH_PAGES,
    ) -> None:
        self._parsers = parsers
        self._ocr = ocr_engine
        self._resumable = resumable(ocr_engine)
        self._thresholds = thresholds
        self._chunk_characters = chunk_characters
        self._chunk_overlap = chunk_overlap
        self._render_dpi = render_dpi
        self._ocr_batch_pages = max(1, ocr_batch_pages)

    @property
    def render_dpi(self) -> int:
        """The resolution pages are rendered at, so a caller that renders its own (the batch
        path's page retention) renders what the OCR engine was shown."""
        return self._render_dpi

    @property
    def ocr_engine_name(self) -> str | None:
        """The configured OCR engine's name — what decides whether its pages are billed
        (`runtime.BILLED_OCR_ENGINES`) — or `None` where none is configured."""
        return self._ocr.name if self._ocr is not None else None

    def warm_up(self) -> None:
        """Build, once, whatever each parser would otherwise build on its first document
        (§32.89). One parser serves several routes, so each is warmed once."""
        for parser in {id(parser): parser for parser in self._parsers.values()}.values():
            if isinstance(parser, Warmable):
                parser.warm_up()

    def available_routes(self) -> frozenset[IngestionRoute]:
        """Which routes this deployment can actually serve (§7.6's property 1, §32.44).

        What the accepted-type registry is filtered by, so an unconfigured transcription model
        removes audio from the published list rather than producing an upload that fails after
        the student has waited for it.
        """
        return frozenset(route for route, parser in self._parsers.items() if parser.available())

    def accepted_types(self) -> tuple[AcceptedType, ...]:
        """The registry rows this pipeline can actually serve (§7.6's property 1).

        One answer for every door an upload comes through — `GET /v1/capabilities/attachments`,
        a chat attachment's `POST` and a Library upload's — so a type one door offers is a type
        every door accepts, and no door accepts one the pipeline would then refuse."""
        return for_routes(self.available_routes())

    @_refusing_damage()
    def billing_bound(
        self, data: bytes, *, declared_mime: str, cancel: threading.Event | None = None
    ) -> BillingBound:
        """What ingesting `data` could at most be billed, measured before anything is billed.

        A paginated source may send every page to OCR, and the bound is its page count, read
        from the sanitised file exactly as the branch will read it; an image is one page; a
        recording is its container's own duration, rounded up. Every other route bills
        nothing per unit. Raises what `extract` would raise for a file that cannot be read,
        so an unreadable upload is refused before it has held anything more. `cancel` is what it
        is there: once it is set, a file still being sanitised is let go of.
        """
        entry = sniff(data, declared=declared_mime)
        route = entry.route
        self._check_container(entry, data)
        if route is IngestionRoute.PAGED:
            with apart.stopped_by(cancel):
                hardened, pages = apart.sanitise(data)
            return BillingBound(ocr_pages=pages, audio_seconds=0, hardened=hardened)
        if route is IngestionRoute.IMAGE:
            return BillingBound(ocr_pages=1, audio_seconds=0)
        if route is IngestionRoute.AUDIO:
            return BillingBound(ocr_pages=0, audio_seconds=recording_seconds(data))
        return BillingBound(ocr_pages=0, audio_seconds=0)

    def extract(
        self,
        data: bytes,
        *,
        declared_mime: str,
        language: str | None = None,
        filename: str | None = None,
        hardened: bytes | None = None,
        keep_page: KeepPage | None = None,
        cancel: threading.Event | None = None,
        checkpoint: OcrCheckpoint | None = None,
        page_sink: RenderedPageSink | None = None,
    ) -> Extraction:
        """Run one file through the whole pipeline (§7.7).

        `filename` is the name the file was uploaded under. Only the text route reads it, and
        only to tell Python apart from the other languages that share its accepted type
        (`source.syntax_for`); every decision about what the bytes *are* is the sniffer's.

        `language` is the language the *document* is declared to be in — the book library's
        manifest says so — and `None` for an upload, which declares nothing. It is a claim the
        branch and the gates test pages against, so it must never be a stand-in: an upload
        read against its owner's interface language routes a page of English to a billed OCR
        engine for an Arabic-interface student. An undeclared document makes no script claim
        and is labelled afterwards from what it actually says (`Extraction.language`).

        `hardened` is the sanitised PDF `billing_bound` already produced for this same file.

        `keep_page` is handed every page rendered for OCR, for `page/`; the batch path takes the
        very same pages through `page_sink` instead, with their readings. `cancel` is set by a
        job that has given up on this call.

        `checkpoint` is where a billed engine's finished pages are kept as they finish, and
        asked for before a page is read, so a scan that failed part-way resumes instead of
        being bought again. Without one — a test driving the pipeline alone, or an engine that
        costs nothing to re-run — every scanned page is read.
        """
        with _refusing_damage():
            entry = sniff(data, declared=declared_mime)
            self._check_container(entry, data)
        route = entry.route

        parser = self._parsers.get(route)
        if parser is None or not parser.available():
            raise RouteUnavailableError(route)
        self._raise_if_cancelled(cancel)

        if route is IngestionRoute.PAGED:
            return self._paged(
                data,
                entry=entry,
                parser=parser,
                language=language,
                hardened=hardened,
                keep_page=keep_page,
                cancel=cancel,
                checkpoint=checkpoint,
                page_sink=page_sink,
            )

        with _refusing_damage(), apart.stopped_by(cancel):
            assessment = capture.assess(data) if route is IngestionRoute.IMAGE else None
            if isinstance(parser, SyntaxAware):
                document = parser.parse_text(
                    data,
                    syntax=syntax_for(entry.mime, filename),
                    target_characters=self._chunk_characters,
                    language=language,
                )
            else:
                document = parser.parse(data, language=language)
        return self._finish(
            document,
            entry=entry,
            source=data,
            language=language,
            triage=None,
            assessment=assessment,
            # An image is read by the OCR engine as its one page, and that page is billed like
            # any page of a scan — counted here so it is charged (§18.9), which it was not.
            ocr_pages=(1,) if route is IngestionRoute.IMAGE else (),
            ocr_billed=1 if route is IngestionRoute.IMAGE else 0,
        )

    @_refusing_damage()
    def unread_picture(self, data: bytes, *, declared_mime: str) -> Extraction:
        """An uploaded image as it stands without its text: one page that no engine read, and so
        no engine's name. For a door that shows the model the image itself (§7.7).

        Raises for a picture that cannot be decoded, as `extract` does: there is nothing to show.
        """
        entry = sniff(data, declared=declared_mime)
        page = single_image(data)
        return self._finish(
            ParsedDocument(
                pages=(ParsedPage(number=page.number),), born_digital=False, page_count=1
            ),
            entry=entry,
            source=data,
            language=None,
            triage=None,
        )

    @staticmethod
    def _check_container(entry: AcceptedType, data: bytes) -> None:
        """Bound a ZIP container before any parser opens it (`hardening.check_archive`)."""
        if entry.sniff is SniffKind.ZIP_MEMBER:
            check_archive(data)

    def _raise_if_cancelled(self, cancel: threading.Event | None, *, billed: int = 0) -> None:
        if cancel is not None and cancel.is_set():
            # Named for the engine, because the error is what tells the ledger whose pages the
            # `billed` ones were.
            raise ExtractionCancelledError(self.ocr_engine_name or "pipeline", billed_units=billed)

    def _paged(
        self,
        data: bytes,
        *,
        entry: AcceptedType,
        parser: DocumentParser,
        language: str | None,
        hardened: bytes | None,
        keep_page: KeepPage | None,
        cancel: threading.Event | None,
        checkpoint: OcrCheckpoint | None,
        page_sink: RenderedPageSink | None,
    ) -> Extraction:
        """§10.3.2's branch, and the mixed case it exists to handle."""
        with _refusing_damage(), apart.stopped_by(cancel):
            source = hardened if hardened is not None else apart.sanitise(data)[0]
            triage = apart.probe(source, language=language)
        scanned = triage.scanned_pages

        if scanned and (self._ocr is None or not self._ocr.available()):
            raise RouteUnavailableError(IngestionRoute.PAGED)

        if scanned and len(scanned) == triage.page_count:
            recognised, billed = self._recognise(
                source,
                scanned,
                language=language,
                keep_page=keep_page,
                cancel=cancel,
                checkpoint=checkpoint,
                sink=page_sink,
            )
            return self._finish(
                recognised,
                entry=entry,
                source=source,
                language=language,
                triage=triage,
                ocr_pages=scanned,
                ocr_billed=billed,
                born_digital=False,
            )

        with _refusing_damage(), apart.stopped_by(cancel):
            structural = parser.parse(source, language=language)
        # A page the branch found text on and the parser returned nothing for is not a blank
        # page: it is a page the parser failed on (§32.86), read the way a scanned one is.
        unread = tuple(number for number in structural.unread_pages if number not in scanned)
        recover = tuple(sorted({*scanned, *unread}))

        if not recover:
            return self._finish(
                structural,
                entry=entry,
                source=source,
                language=language,
                triage=triage,
                # Every page carried its own text. Nothing was recognised, so nothing about
                # this document is OCR output — which is what stops §10.3.3's repetition gate
                # running over a textbook's legitimate repetition.
                born_digital=True,
            )

        if self._ocr is None or not self._ocr.available():
            raise DocumentParseError(
                structural.engine,
                f"pages {_numbered(unread)} could not be read and no OCR engine is configured",
            )

        self._raise_if_cancelled(cancel)
        recognised, billed = self._recognise(
            source,
            recover,
            language=language,
            keep_page=keep_page,
            cancel=cancel,
            checkpoint=checkpoint,
            sink=page_sink,
        )
        if lost := _unrecovered(recognised, unread):
            # Read twice and still nothing: not a page this file will give up, and a document
            # missing it would index as complete. The pages OCR did read were billed.
            raise DocumentParseError(
                self.ocr_engine_name or structural.engine,
                f"pages {_numbered(lost)} could not be read by either engine",
                billed_units=billed,
                estimated_units=recognised.estimated_ocr_pages,
            )

        self._raise_if_cancelled(cancel, billed=billed)
        return self._finish(
            replace(
                _merge(structural, recognised, scanned=frozenset(recover)),
                estimated_ocr_pages=recognised.estimated_ocr_pages,
            ),
            entry=entry,
            source=source,
            language=language,
            triage=triage,
            ocr_pages=recover,
            ocr_billed=billed,
            born_digital=False,
        )

    def _recognise(
        self,
        source: bytes,
        scanned: Sequence[int],
        *,
        language: str | None,
        keep_page: KeepPage | None,
        cancel: threading.Event | None,
        checkpoint: OcrCheckpoint | None,
        sink: RenderedPageSink | None = None,
    ) -> tuple[ParsedDocument, int]:
        """Read the scanned pages and say how many of them this run was charged for.

        **Two ways to read, chosen by what the engine can do.** One that can resume
        (`checkpoint.ResumableEngine`) takes the pages as a stream (`_recognise_streamed`), so its
        pool is as wide as its configuration says and never waits on a group of pages. Every other
        engine takes them a batch at a time (`_recognise_batched`).

        A page that cannot be rendered (a damaged one, or one with no size) is not lost: it enters
        the document as an empty page and a warning, so the book keeps its page numbers rather
        than a page vanishing from it. It yields no chunk, so the record that says so is its
        page record (`Extraction.pages`, flagged `sparse_page`, §32.92), beside the warning
        `_finish` logs.

        Each page is offered to `sink` once it has been recognised, pixels and reading
        together, so a caller that retains pages gets the ones this run already rendered
        (`RenderedPageSink`): a batch at a time on the batched path, and on the streamed path as
        each worker finishes a page (`_SinkHooks`).
        """
        if self._resumable is not None:
            return self._recognise_streamed(
                source,
                scanned,
                language=language,
                keep_page=keep_page,
                cancel=cancel,
                checkpoint=checkpoint,
                sink=sink,
            )
        return self._recognise_batched(
            source, scanned, language=language, keep_page=keep_page, cancel=cancel, sink=sink
        )

    def _render(
        self,
        source: bytes,
        numbers: Sequence[int],
        keep_page: KeepPage | None,
        cancel: threading.Event | None,
    ) -> tuple[PageImage, ...]:
        """One batch of pages as pixels, each stored first where the caller stores them."""
        try:
            with _refusing_damage(), apart.stopped_by(cancel):
                rendered = apart.render(source, pages=numbers, dpi=self._render_dpi)
        except ReaderUnavailableError as error:
            # The job gave up, or no process started: either error can carry the pages billed
            # before these.
            self._raise_if_cancelled(cancel)
            raise ExtractionInterruptedError(self.ocr_engine_name or "pipeline") from error
        except DocumentParseError as failure:
            # Named for the engine, because the error is what tells the ledger whose pages the
            # ones billed before these were.
            raise DocumentParseError(
                self.ocr_engine_name or failure.engine, failure.reason
            ) from failure
        if keep_page is not None:
            for image in rendered:
                keep_page(image)
        return rendered

    def _recognise_batched(
        self,
        source: bytes,
        scanned: Sequence[int],
        *,
        language: str | None,
        keep_page: KeepPage | None,
        cancel: threading.Event | None,
        sink: RenderedPageSink | None,
    ) -> tuple[ParsedDocument, int]:
        """Render and read the scanned pages a batch at a time (see the module docstring)."""
        assert self._ocr is not None
        pages: list[ParsedPage] = []
        warnings: list[str] = []
        engine = ""
        billed = 0
        for numbers in _batches(scanned, self._ocr_batch_pages):
            self._raise_if_cancelled(cancel, billed=billed)
            try:
                rendered = self._render(source, numbers, keep_page, cancel)
                part = self._ocr.recognise(rendered, language=language)
            except DocumentParseError as failure:
                failure.billed_units += billed
                raise
            billed += len(rendered)
            engine = part.engine or engine
            pages.extend(part.pages)
            warnings.extend(part.warnings)
            for number in sorted(set(numbers) - {image.number for image in rendered}):
                pages.append(ParsedPage(number=number))
                warnings.append(f"page {number} could not be rendered")
            if sink is not None:
                _offer(sink, rendered, part.pages)
        document = ParsedDocument(
            pages=tuple(sorted(pages, key=lambda page: page.number)),
            engine=engine,
            born_digital=False,
            page_count=len(scanned),
            warnings=tuple(dict.fromkeys(warnings)),
        )
        return document, billed

    def _recognise_streamed(
        self,
        source: bytes,
        scanned: Sequence[int],
        *,
        language: str | None,
        keep_page: KeepPage | None,
        cancel: threading.Event | None,
        checkpoint: OcrCheckpoint | None,
        sink: RenderedPageSink | None,
    ) -> tuple[ParsedDocument, int]:
        """Read the scanned pages as a stream the engine takes from as its workers free up.

        **A sliding window, bounded at both ends.** The engine takes the next page only when a
        worker can read it, and `_to_read` renders one batch ahead of the batch being taken, so
        a page waits for a worker and a worker never waits for a page — neither on the slowest
        page of a group (there are no groups) nor on the renderer (it runs ahead). Pages held at
        once are at most the engine's concurrency plus two batches, whatever the book's length,
        which is the bound the module docstring promises.

        Without a barrier a stalled page no longer holds eight others behind it, so the stop
        conditions are page-grained: a cancellation or a failed page ends the stream at the next
        page, and the engine counts what its workers had already read (`billed_units`).

        A `sink` is handed each page the engine reads, with its reading, as the worker that read
        it finishes — the stream's only moment where both exist — and a page the checkpoint
        already held as it is prepared (`_SinkHooks`). What it is not handed (a page identical to
        an earlier one, a page that failed) is the caller's retention pass's to render, as on
        the batched path.
        """
        engine = self._resumable
        assert engine is not None
        fingerprint = engine.checkpoint_fingerprint
        reading = _Reading()
        recorded = (
            PageHooks(checkpoint, fingerprint, reading.saved) if checkpoint is not None else None
        )
        handed = _SinkHooks(sink, recorded) if sink is not None else None
        hooks = handed if handed is not None else recorded
        with closing(
            self._to_read(
                source,
                scanned,
                keep_page=keep_page,
                cancel=cancel,
                checkpoint=checkpoint,
                fingerprint=fingerprint,
                reading=reading,
                handed=handed,
            )
        ) as pages:
            recognised = engine.recognise_stream(pages, language=language, hooks=hooks)
        if handed is not None:
            # The pages read since the renderer last handed any over. The stream has closed, so
            # no worker can still be adding to them.
            handed.flush()

        outcomes = {
            **reading.reused,
            **{page.number: PageOutcome(page) for page in recognised.pages},
        }
        for number, original in reading.copies.items():
            outcomes[number] = outcomes[original].at(number)
        warnings = [
            *recognised.warnings,
            *(warning for outcome in outcomes.values() for warning in outcome.warnings),
            *(f"page {number} could not be rendered" for number in reading.unrendered),
        ]
        if checkpoint is not None:
            checkpoint.finish(fingerprint, reading.keys)
        document = ParsedDocument(
            pages=tuple(
                sorted(
                    [
                        *(outcome.page for outcome in outcomes.values()),
                        *(ParsedPage(number=number) for number in reading.unrendered),
                    ],
                    key=lambda page: page.number,
                )
            ),
            engine=recognised.engine or engine.name,
            born_digital=False,
            page_count=len(scanned),
            warnings=tuple(dict.fromkeys(warnings)),
            estimated_ocr_pages=recognised.estimated_ocr_pages,
        )
        return document, len(recognised.pages)

    def _to_read(
        self,
        source: bytes,
        scanned: Sequence[int],
        *,
        keep_page: KeepPage | None,
        cancel: threading.Event | None,
        checkpoint: OcrCheckpoint | None,
        fingerprint: str,
        reading: _Reading,
        handed: _SinkHooks | None = None,
    ) -> Generator[PageImage]:
        """The pages the engine is to read, in page order, each rendered before it is wanted.

        A thread of its own prepares the next batch — rendering it, and asking the checkpoint
        which of its pages are already held and which are identical to one read earlier — while
        the engine works through the current one. That is the whole of the overlap, and it is
        enough because a batch takes the pool far longer to read than the renderer takes to
        produce.

        Cancellation is looked at before every page, not every batch: a page handed to the
        engine is a page billed.

        `handed` is a retaining caller's (`_SinkHooks`). The pages its workers have read since the
        last batch are handed over here, on this thread, before the next batch is rendered — so
        the wait a full sink imposes falls on the renderer running ahead, never on a worker the
        vendor is billing — and a page the checkpoint already held is collected as it is placed.
        """
        first: dict[str, int] = {}

        def prepare(numbers: tuple[int, ...]) -> deque[PageImage]:
            if handed is not None:
                handed.flush()
            rendered = self._render(source, numbers, keep_page, cancel)
            reading.unrendered.extend(sorted(set(numbers) - {image.number for image in rendered}))
            if checkpoint is None:
                return deque(rendered)
            keys = {image.number: page_key(image) for image in rendered}
            reading.keys.update(keys.values())
            reading.saved.update(checkpoint.load(fingerprint, set(keys.values())))
            unread: deque[PageImage] = deque()
            for image in rendered:
                key = keys[image.number]
                held = reading.saved.get(key)
                if held is not None and held.outcome is not None:
                    reading.reused[image.number] = held.outcome.at(image.number)
                    if handed is not None:
                        handed.collect(image, reading.reused[image.number].page)
                elif key in first:
                    reading.copies[image.number] = first[key]
                else:
                    first[key] = image.number
                    unread.append(image)
            return unread

        batches = list(_batches(scanned, self._ocr_batch_pages))
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="ocr-render") as renderer:
            ahead = renderer.submit(prepare, batches[0])
            for following in (*batches[1:], None):
                ready = ahead.result()
                if following is not None:
                    ahead = renderer.submit(prepare, following)
                while ready:
                    self._raise_if_cancelled(cancel)
                    yield ready.popleft()

    def _finish(
        self,
        document: ParsedDocument,
        *,
        entry: AcceptedType,
        source: bytes,
        language: str | None,
        triage: Triage | None,
        ocr_pages: tuple[int, ...] = (),
        ocr_billed: int = 0,
        born_digital: bool | None = None,
        assessment: capture.CaptureAssessment | None = None,
    ) -> Extraction:
        if born_digital is not None and document.born_digital != born_digital:
            document = replace(document, born_digital=born_digital)
        if document.warnings:
            # What an engine said about the parse reaches a reader here, once per document:
            # until it did, a page the structural parser failed on was reported only into a
            # field nothing read.
            logger.warning(
                "An engine reported problems reading a document",
                extra={
                    "ingestion_engine": document.engine,
                    "ingestion_warning_count": len(document.warnings),
                    "ingestion_warnings": list(document.warnings[:PAGES_NAMED]),
                },
            )
        # One value for both callers, so a page's record and the chunks cut from it are judged
        # by the same gate on the same pages (§32.92). Page by page for a paginated source,
        # where a mixed document's structural pages are not OCR output; every other route is
        # judged as the document it is.
        judged_ocr_pages = frozenset(ocr_pages) if triage is not None else None
        chunks = chunking.chunk(
            document,
            language=language,
            target_characters=self._chunk_characters,
            overlap_characters=self._chunk_overlap,
            thresholds=self._thresholds,
            ocr_pages=judged_ocr_pages,
        )
        advisory = assessment is not None and not assessment.accepted
        if assessment is not None and not assessment.accepted:
            # **Advisory, and on purpose** (`capture.py`'s "not a gate"): a capture below a floor
            # is read, because the floors were measured on dense full-page scans and refuse
            # legible screenshots, small notes and sparse whiteboards. What is done instead is
            # what §10.3.3 does for every suspect page — flag it, so retrieval ranks what was
            # read from a poor capture below what was read from a good one.
            logger.info(
                "An uploaded image is below the capture standard",
                extra={
                    "capture_verdict": assessment.verdict.value,
                    "capture_reasons": list(assessment.reasons),
                },
            )
            chunks = tuple(
                replace(
                    chunk,
                    quality_flags=tuple(
                        dict.fromkeys((*chunk.quality_flags, QualityFlag.LOW_EXTRACTION_CONFIDENCE))
                    ),
                )
                for chunk in chunks
            )
        return Extraction(
            document=document,
            chunks=chunks,
            entry=entry,
            source=source,
            language=language or text_config.dominant_language(document.text),
            triage=triage,
            pages=page_records(
                document,
                language=language,
                ocr_pages=judged_ocr_pages,
                extra_flags=(QualityFlag.LOW_EXTRACTION_CONFIDENCE,) if advisory else (),
                thresholds=self._thresholds,
            ),
            capture=assessment,
            ocr_pages=ocr_pages,
            ocr_billed=ocr_billed,
            # The engine only where it read something: an empty `ocr_pages` with an engine
            # name would read as "this engine was used and charged for nothing".
            ocr_engine=(self._ocr.name if ocr_pages and self._ocr is not None else ""),
        )


def _numbered(numbers: Sequence[int]) -> str:
    """Page numbers for a refusal: the first few, then how many more, so a document that lost
    most of its pages (a timeout) does not write them all into one line."""
    shown = ", ".join(str(number) for number in numbers[:PAGES_NAMED])
    hidden = len(numbers) - PAGES_NAMED
    return f"{shown} and {hidden} more" if hidden > 0 else shown


def _unrecovered(recognised: ParsedDocument, unread: Sequence[int]) -> tuple[int, ...]:
    """The pages of `unread` that OCR returned no text for."""
    read = {page.number for page in recognised.pages if page.text.strip()}
    return tuple(number for number in unread if number not in read)


@dataclass(slots=True)
class _Reading:
    """What one streamed pass learns about a document's pages besides what the engine reads.

    Written by the thread that prepares pages and read only once the stream has closed, which
    is when that thread has finished — except `saved`, which the engine's workers consult
    through `PageHooks` while pages are still being prepared and which only ever gains entries.
    """

    reused: dict[int, PageOutcome] = field(default_factory=dict)
    """Pages whose reading the checkpoint already held, placed without a call."""

    copies: dict[int, int] = field(default_factory=dict)
    """Pages identical to one read earlier in the document, by that page's number."""

    unrendered: list[int] = field(default_factory=list)
    """Pages the renderer refused."""

    keys: set[str] = field(default_factory=set)
    """The digest of every page rendered: what the checkpoint keeps when the document finishes."""

    saved: dict[str, Saved] = field(default_factory=dict)
    """What the checkpoint held for those digests."""


class _SinkHooks:
    """`RecognitionHooks` that also hand each page a stream reads to a `RenderedPageSink`.

    A stream has no batch boundary at which a page's pixels and its own reading exist together:
    a worker reads a page whenever it is free. The engine's `completed` hook is that moment, so
    the page is collected there — after the checkpoint has recorded it, which is what the hook
    is first for — and `flush` hands what has collected to the sink as one batch.

    **A worker only ever appends.** The sink's `offer` may wait, bounded, for room, and a worker
    the vendor is billing must never wait on retention, so the hand-over happens on the thread
    that renders ahead (`Pipeline._to_read`), before each batch, and once more when the stream
    has closed. What collects between two hand-overs is at most about one batch of read pages,
    which is the third batch the module docstring's memory bound names.

    None of this may raise, as no hook may: `_offer` already swallows a sink that does.
    """

    def __init__(self, sink: RenderedPageSink, recorded: PageHooks | None) -> None:
        self._sink = sink
        self._recorded = recorded
        self._lock = threading.Lock()
        self._images: list[PageImage] = []
        self._pages: list[ParsedPage] = []

    def resume(self, image: PageImage) -> str | None:
        return self._recorded.resume(image) if self._recorded is not None else None

    def submitted(self, image: PageImage, operation_id: str) -> None:
        if self._recorded is not None:
            self._recorded.submitted(image, operation_id)

    def completed(self, image: PageImage, outcome: PageOutcome) -> None:
        if self._recorded is not None:
            self._recorded.completed(image, outcome)
        self.collect(image, outcome.page)

    def collect(self, image: PageImage, page: ParsedPage) -> None:
        """Keep one read page, pixels and reading, for the next hand-over."""
        with self._lock:
            self._images.append(image)
            self._pages.append(page)

    def flush(self) -> None:
        """Hand everything collected so far to the sink, as one batch."""
        with self._lock:
            images, pages = self._images, self._pages
            self._images, self._pages = [], []
        if images:
            _offer(self._sink, images, pages)


def _batches(numbers: Sequence[int], size: int) -> Iterator[tuple[int, ...]]:
    for start in range(0, len(numbers), size):
        yield tuple(numbers[start : start + size])


def _offer(
    sink: RenderedPageSink, rendered: Sequence[PageImage], recognised: Sequence[ParsedPage]
) -> None:
    """Hand one recognised batch to the sink, and never fail the extraction for it.

    `texts` is keyed by page number and built from the batch's own readings: retention embeds
    a page with the text recognised *for that page* (the confirmed `visual_text`
    formulation), and this is the first moment the pixels and their reading exist together.

    The failure path is a warning rather than an error on purpose — see `RenderedPageSink`:
    a sink that refuses a batch costs the run a second rasterisation of those pages at
    retention time, and never the document.
    """
    try:
        sink.offer(rendered, {page.number: page.text for page in recognised})
    except Exception:
        logger.warning(
            "A page sink refused a batch; those pages are rendered by retention instead",
            exc_info=True,
        )


def _merge(
    structural: ParsedDocument, recognised: ParsedDocument, *, scanned: frozenset[int]
) -> ParsedDocument:
    """One document from two engines, page by page (§10.3.2's mixed case).

    The recognised pages replace the structural parser's version of the same page numbers
    rather than being appended, because a page the branch called scanned is a page whose text
    layer the branch already judged worthless — keeping both would index the garbage beside
    its correction and let a query match either.
    """
    pages: dict[int, ParsedPage] = {
        page.number: page for page in structural.pages if page.number not in scanned
    }
    for page in recognised.pages:
        pages[page.number] = page

    engines = [name for name in (structural.engine, recognised.engine) if name]
    return ParsedDocument(
        pages=tuple(pages[number] for number in sorted(pages)),
        blocks=structural.blocks,
        engine=MIXED_ENGINE_SEPARATOR.join(dict.fromkeys(engines)),
        born_digital=False,
        page_count=structural.page_count or recognised.page_count,
        warnings=structural.warnings + recognised.warnings,
    )


__all__ = [
    "DEFAULT_OCR_BATCH_PAGES",
    "MIXED_ENGINE_SEPARATOR",
    "BillingBound",
    "Extraction",
    "ExtractionCancelledError",
    "ExtractionInterruptedError",
    "KeepPage",
    "Pipeline",
    "RenderedPageSink",
    "RouteUnavailableError",
]
