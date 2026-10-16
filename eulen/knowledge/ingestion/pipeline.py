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
must be able to stop *between* them. The engines that run on hardware Eulen already pays for
read one page after another, so the scanned pages are rendered and recognised a batch at a
time and the batch's pixels released (unless the caller asked to keep them for `page/`). The
hosted engine bills per page and reads many at once, and a batch is the wrong unit for it: its
pool is as wide as `INGESTION_OCR_CONCURRENCY` says, not as wide as a batch, and every worker
that finished waited for the slowest page of its batch. So its pages are a stream, rendered one
batch ahead and taken by a worker only when one is free — at most the pool's width plus two
batches held at once, however long the book. A cancellation is honoured before the next page
of a stream and the next batch otherwise, and a failure reports how many pages the vendor had
already billed — because a hosted engine does not refund the pages it read before the one that
failed.

**Nothing here writes to the database.** The pipeline produces an `Extraction`;
`chat/ingestion.py`, `workspace/ingestion.py` and `batch.py` decide what row it becomes, who
owns it, and whether its licence has been cleared. Keeping the write out of here is what stops
the batch path acquiring an owner and the interactive path acquiring a licence date.
"""

from __future__ import annotations

import io
import logging
import math
import threading
from collections import deque
from collections.abc import Generator, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field, replace
from typing import Final

from eulen.knowledge import text as text_config
from eulen.knowledge.ingestion import branch, capture, chunking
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
from eulen.knowledge.ingestion.hardening import check_archive, sanitise_pdf
from eulen.knowledge.ingestion.ocr import render_pages
from eulen.knowledge.ingestion.parsers import (
    DocumentParseError,
    DocumentParser,
    OcrEngine,
    PageImage,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.quality import DEFAULT_THRESHOLDS, GateThresholds, QualityFlag
from eulen.knowledge.ingestion.registry import (
    AcceptedType,
    IngestionRoute,
    SniffKind,
    for_routes,
)
from eulen.knowledge.ingestion.sniff import Sniffed, sniff

logger = logging.getLogger(__name__)

MIXED_ENGINE_SEPARATOR: Final = "+"
"""How a document read by two engines records both on `corpus_documents.parse_engine`.

`docling+azure-document-intelligence` rather than one name or the other. A mixed document is
a real and common shape, and recording only the engine that read most of it would make
§10.3.4's per-engine quality attribution — the whole point of the bake-off — wrong for exactly
the documents where it matters most.
"""

DEFAULT_OCR_BATCH_PAGES: Final = 8
"""How many scanned pages are rendered together.

For an engine that reads one page after another this is also how many it is handed at a time.
For the hosted engine it is only the unit rendering runs ahead in, never a limit on its pool
(`_recognise_streamed`): the pages held at once are its concurrency plus two of these, which at
the ceiling of 15 is 31 — about 21 MB at the 0.7 MB a 200-DPI page averages (`tessera/
EVALUATION.md`, E4), and never a function of how long the book is. Small enough that a
900-page scan never holds 900 rendered pages."""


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

    page_images: tuple[PageImage, ...] = field(default_factory=tuple)
    """Pages this run rendered and was asked to keep, for §4.3's `page/` retention.

    Only pages that were actually rasterised for OCR, and only when the caller wanted them:
    the batch path renders and stores its own, a page at a time."""

    ocr_pages: tuple[int, ...] = field(default_factory=tuple)
    """The pages an OCR engine actually read.

    **The instrument §10.3.2's verification asks for.** "Born-digital documents consume no OCR
    budget" is only assertable if something counts, and a test that inspected the code rather
    than the count would keep passing on a pipeline that had quietly started spending. Empty
    for every born-digital document, and that emptiness is the assertion.
    """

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

    **Carried because the count alone cannot say whether it cost anything.** §10.3.4's gate
    selected a hosted engine that bills per page, and three of the five engines this build
    implements run on hardware Eulen already pays for. Eighty pages is an invoice line on
    one and a CPU-second figure on the others, so the ledger needs the engine's own name to
    tell them apart (§18.9 Group C, `runtime.BILLED_OCR_ENGINES`).

    The engine's `name`, not `document.engine`: the latter joins every parser that touched a
    mixed document into one string, which is the right thing for a provenance field and the
    wrong thing to match a vendor on.
    """

    @property
    def audio_seconds(self) -> int:
        """Seconds of audio the transcription was billed for (§7.6); zero for any other route."""
        return self.document.billed_audio_seconds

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

    What an upload's hold is topped up to once its bytes exist (§18.5): every page a billed
    OCR engine could be asked to read, and every second of audio a transcription could be
    billed for. Measured locally — a page count, a container's own duration — so taking it
    costs nothing.
    """

    ocr_pages: int
    audio_seconds: int
    hardened: bytes | None = None
    """The sanitised PDF the page count was read from, so `extract` can be handed it instead
    of sanitising the same file a second time. `None` for every other route."""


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

    def billing_bound(self, data: bytes, *, declared_mime: str) -> BillingBound:
        """What ingesting `data` could at most be billed, measured before anything is billed.

        A paginated source may send every page to OCR, and the bound is its page count, read
        from the sanitised file exactly as the branch will read it; an image is one page; a
        recording is its container's own duration, rounded up. Every other route bills
        nothing per unit. Raises what `extract` would raise for a file that cannot be read,
        so an unreadable upload is refused before it has held anything more.
        """
        sniffed = sniff(data, declared=declared_mime)
        route = sniffed.entry.route
        self._check_container(sniffed, data)
        if route is IngestionRoute.PAGED:
            from pypdf import PdfReader

            hardened = sanitise_pdf(data)
            return BillingBound(
                ocr_pages=len(PdfReader(io.BytesIO(hardened)).pages),
                audio_seconds=0,
                hardened=hardened,
            )
        if route is IngestionRoute.IMAGE:
            return BillingBound(ocr_pages=1, audio_seconds=0)
        if route is IngestionRoute.AUDIO:
            import mutagen

            recording = mutagen.File(io.BytesIO(data))
            length = getattr(getattr(recording, "info", None), "length", None)
            if not isinstance(length, (int, float)) or length <= 0:
                raise DocumentParseError("audio", "the recording's duration could not be read")
            return BillingBound(ocr_pages=0, audio_seconds=math.ceil(length))
        return BillingBound(ocr_pages=0, audio_seconds=0)

    def extract(
        self,
        data: bytes,
        *,
        declared_mime: str,
        language: str | None = None,
        hardened: bytes | None = None,
        keep_page_images: bool = True,
        cancel: threading.Event | None = None,
        checkpoint: OcrCheckpoint | None = None,
    ) -> Extraction:
        """Run one file through the whole pipeline (§7.7).

        `language` is the language the *document* is declared to be in — the book library's
        manifest says so — and `None` for an upload, which declares nothing. It is a claim the
        branch and the gates test pages against, so it must never be a stand-in: an upload
        read against its owner's interface language routes a page of English to a billed OCR
        engine for an Arabic-interface student. An undeclared document makes no script claim
        and is labelled afterwards from what it actually says (`Extraction.language`).

        `hardened` is the sanitised PDF `billing_bound` already produced for this same file.

        `keep_page_images` retains the pages OCR rendered for `page/`; the batch path passes
        `False` and renders and stores its own a page at a time, so a 900-page book never sits
        in memory whole. `cancel` is set by a job that has given up on this call.

        `checkpoint` is where a billed engine's finished pages are kept as they finish, and
        asked for before a page is read, so a scan that failed part-way resumes instead of
        being bought again. Without one — a test driving the pipeline alone, or an engine that
        costs nothing to re-run — every scanned page is read.
        """
        sniffed = sniff(data, declared=declared_mime)
        entry = sniffed.entry
        route = entry.route

        parser = self._parsers.get(route)
        if parser is None or not parser.available():
            raise RouteUnavailableError(route)
        self._check_container(sniffed, data)
        self._raise_if_cancelled(cancel)

        if route is IngestionRoute.PAGED:
            return self._paged(
                data,
                sniffed=sniffed,
                parser=parser,
                language=language,
                hardened=hardened,
                keep_page_images=keep_page_images,
                cancel=cancel,
                checkpoint=checkpoint,
            )

        assessment = capture.assess(data) if route is IngestionRoute.IMAGE else None
        document = parser.parse(data, language=language)
        return self._finish(
            document,
            entry=entry,
            source=data,
            language=language,
            triage=None,
            images=(),
            assessment=assessment,
            # An image is read by the OCR engine as its one page, and that page is billed like
            # any page of a scan — counted here so it is charged (§18.9), which it was not.
            ocr_pages=(1,) if route is IngestionRoute.IMAGE else (),
            ocr_billed=1 if route is IngestionRoute.IMAGE else 0,
        )

    @staticmethod
    def _check_container(sniffed: Sniffed, data: bytes) -> None:
        """Bound a ZIP container before any parser opens it (`hardening.check_archive`)."""
        if sniffed.entry.sniff is SniffKind.ZIP_MEMBER:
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
        sniffed: Sniffed,
        parser: DocumentParser,
        language: str | None,
        hardened: bytes | None,
        keep_page_images: bool,
        cancel: threading.Event | None,
        checkpoint: OcrCheckpoint | None,
    ) -> Extraction:
        """§10.3.2's branch, and the mixed case it exists to handle."""
        source = hardened if hardened is not None else sanitise_pdf(data)
        triage = branch.probe_pdf(source, language=language)
        scanned = triage.scanned_pages

        if not scanned:
            document = parser.parse(source, language=language)
            return self._finish(
                document,
                entry=sniffed.entry,
                source=source,
                language=language,
                triage=triage,
                images=(),
                # Every page carried its own text. Nothing was recognised, so nothing about
                # this document is OCR output — which is what stops §10.3.3's repetition gate
                # running over a textbook's legitimate repetition.
                born_digital=True,
            )

        if self._ocr is None or not self._ocr.available():
            raise RouteUnavailableError(IngestionRoute.PAGED)

        recognised, images, billed = self._recognise(
            source,
            scanned,
            language=language,
            keep=keep_page_images,
            cancel=cancel,
            checkpoint=checkpoint,
        )

        if len(scanned) == triage.page_count:
            return self._finish(
                recognised,
                entry=sniffed.entry,
                source=source,
                language=language,
                triage=triage,
                images=images,
                ocr_pages=scanned,
                ocr_billed=billed,
                born_digital=False,
            )

        self._raise_if_cancelled(cancel, billed=billed)
        structural = parser.parse(source, language=language)
        return self._finish(
            _merge(structural, recognised, scanned=frozenset(scanned)),
            entry=sniffed.entry,
            source=source,
            language=language,
            triage=triage,
            images=images,
            ocr_pages=scanned,
            ocr_billed=billed,
            born_digital=False,
        )

    def _recognise(
        self,
        source: bytes,
        scanned: Sequence[int],
        *,
        language: str | None,
        keep: bool,
        cancel: threading.Event | None,
        checkpoint: OcrCheckpoint | None,
    ) -> tuple[ParsedDocument, tuple[PageImage, ...], int]:
        """Read the scanned pages and say how many of them this run was charged for.

        **Two ways to read, chosen by what the engine can do.** An engine that bills per page
        and reads pages concurrently takes them as a stream (`_recognise_streamed`), so its pool
        is as wide as its configuration says and never waits on a group of pages. Every other
        engine runs on hardware Eulen already pays for, reads one page after another, and takes
        them a batch at a time (`_recognise_batched`).

        A page that cannot be rendered (an impossible declared size) is not lost: it enters
        the document as an empty page, which §10.3.3's first gate flags `sparse_page` — a page
        that exists and says nothing, rather than a page that vanished from the book.
        """
        if self._resumable is not None:
            return self._recognise_streamed(
                source, scanned, language=language, keep=keep, cancel=cancel, checkpoint=checkpoint
            )
        return self._recognise_batched(source, scanned, language=language, keep=keep, cancel=cancel)

    def _recognise_batched(
        self,
        source: bytes,
        scanned: Sequence[int],
        *,
        language: str | None,
        keep: bool,
        cancel: threading.Event | None,
    ) -> tuple[ParsedDocument, tuple[PageImage, ...], int]:
        """Render and read the scanned pages a batch at a time (see the module docstring)."""
        assert self._ocr is not None
        pages: list[ParsedPage] = []
        warnings: list[str] = []
        kept: list[PageImage] = []
        engine = ""
        billed = 0
        for numbers in _batches(scanned, self._ocr_batch_pages):
            self._raise_if_cancelled(cancel, billed=billed)
            try:
                rendered = render_pages(source, pages=numbers, dpi=self._render_dpi)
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
            if keep:
                kept.extend(rendered)
        document = ParsedDocument(
            pages=tuple(sorted(pages, key=lambda page: page.number)),
            engine=engine,
            born_digital=False,
            page_count=len(scanned),
            warnings=tuple(dict.fromkeys(warnings)),
        )
        return document, tuple(kept), billed

    def _recognise_streamed(
        self,
        source: bytes,
        scanned: Sequence[int],
        *,
        language: str | None,
        keep: bool,
        cancel: threading.Event | None,
        checkpoint: OcrCheckpoint | None,
    ) -> tuple[ParsedDocument, tuple[PageImage, ...], int]:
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
        """
        engine = self._resumable
        assert engine is not None
        fingerprint = engine.checkpoint_fingerprint
        reading = _Reading()
        hooks = (
            PageHooks(checkpoint, fingerprint, reading.saved) if checkpoint is not None else None
        )
        with closing(
            self._to_read(
                source,
                scanned,
                keep=keep,
                cancel=cancel,
                checkpoint=checkpoint,
                fingerprint=fingerprint,
                reading=reading,
            )
        ) as pages:
            recognised = engine.recognise_stream(pages, language=language, hooks=hooks)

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
        )
        return document, tuple(reading.kept), len(recognised.pages)

    def _to_read(
        self,
        source: bytes,
        scanned: Sequence[int],
        *,
        keep: bool,
        cancel: threading.Event | None,
        checkpoint: OcrCheckpoint | None,
        fingerprint: str,
        reading: _Reading,
    ) -> Generator[PageImage]:
        """The pages the engine is to read, in page order, each rendered before it is wanted.

        A thread of its own prepares the next batch — rendering it, and asking the checkpoint
        which of its pages are already held and which are identical to one read earlier — while
        the engine works through the current one. That is the whole of the overlap: PDFium
        renders one page at a time under its process-wide lock, so one thread is as many as
        could help, and it is enough because a batch takes the pool far longer to read than the
        renderer takes to produce.

        Cancellation is looked at before every page, not every batch: a page handed to the
        engine is a page billed.
        """
        first: dict[str, int] = {}

        def prepare(numbers: tuple[int, ...]) -> deque[PageImage]:
            rendered = render_pages(source, pages=numbers, dpi=self._render_dpi)
            reading.unrendered.extend(sorted(set(numbers) - {image.number for image in rendered}))
            if keep:
                reading.kept.extend(rendered)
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
        images: tuple[PageImage, ...],
        ocr_pages: tuple[int, ...] = (),
        ocr_billed: int = 0,
        born_digital: bool | None = None,
        assessment: capture.CaptureAssessment | None = None,
    ) -> Extraction:
        if born_digital is not None and document.born_digital != born_digital:
            document = replace(document, born_digital=born_digital)
        chunks = chunking.chunk(
            document,
            language=language,
            target_characters=self._chunk_characters,
            overlap_characters=self._chunk_overlap,
            thresholds=self._thresholds,
            # Page by page for a paginated source, where a mixed document's structural pages
            # are not OCR output; every other route is judged as the document it is.
            ocr_pages=frozenset(ocr_pages) if triage is not None else None,
        )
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
            page_images=images,
            capture=assessment,
            ocr_pages=ocr_pages,
            ocr_billed=ocr_billed,
            # The engine only where it read something: an empty `ocr_pages` with an engine
            # name would read as "this engine was used and charged for nothing".
            ocr_engine=(self._ocr.name if ocr_pages and self._ocr is not None else ""),
        )


@dataclass(slots=True)
class _Reading:
    """What one streamed pass learns about a document's pages besides what the engine reads.

    Written by the thread that prepares pages and read only once the stream has closed, which
    is when that thread has finished — except `saved`, which the engine's workers consult
    through `PageHooks` while pages are still being prepared and which only ever gains entries.
    """

    kept: list[PageImage] = field(default_factory=list)
    """Every page rendered, when the caller asked to keep them for `page/`."""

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


def _batches(numbers: Sequence[int], size: int) -> Iterator[tuple[int, ...]]:
    for start in range(0, len(numbers), size):
        yield tuple(numbers[start : start + size])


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
    "Pipeline",
    "RouteUnavailableError",
]
