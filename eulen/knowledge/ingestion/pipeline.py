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

**Nothing here writes to the database.** The pipeline produces an `Extraction`; `interactive.py`
and `batch.py` decide what row it becomes, who owns it, and whether its licence has been
cleared. Keeping the write out of here is what stops the batch path acquiring an owner and the
interactive path acquiring a licence date.
"""

from __future__ import annotations

import io
import logging
import math
from dataclasses import dataclass, field
from typing import Final

from eulen.knowledge.ingestion import branch, chunking
from eulen.knowledge.ingestion.branch import Triage
from eulen.knowledge.ingestion.chunking import Chunk
from eulen.knowledge.ingestion.hardening import sanitise_pdf
from eulen.knowledge.ingestion.ocr import render_pages
from eulen.knowledge.ingestion.parsers import (
    DocumentParseError,
    DocumentParser,
    OcrEngine,
    PageImage,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.quality import DEFAULT_THRESHOLDS, GateThresholds
from eulen.knowledge.ingestion.registry import AcceptedType, IngestionRoute
from eulen.knowledge.ingestion.sniff import Sniffed, sniff

logger = logging.getLogger(__name__)

MIXED_ENGINE_SEPARATOR: Final = "+"
"""How a document read by two engines records both on `corpus_documents.parse_engine`.

`docling+azure-document-intelligence` rather than one name or the other. A mixed document is
a real and common shape, and recording only the engine that read most of it would make
§10.3.4's per-engine quality attribution — the whole point of the bake-off — wrong for exactly
the documents where it matters most.
"""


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


@dataclass(frozen=True, slots=True)
class Extraction:
    """What the pipeline produced from one file."""

    document: ParsedDocument
    chunks: tuple[Chunk, ...]
    entry: AcceptedType
    triage: Triage | None = None
    """The born-digital measurement, for a paginated source. `None` for every other route,
    where the question does not arise."""

    page_images: tuple[PageImage, ...] = field(default_factory=tuple)
    """Pages this run rendered, for §4.3's `page/` retention.

    Only pages that were actually rasterised. The interactive path gets them for free — they
    were rendered for OCR anyway — and the batch path renders the rest deliberately, because a
    textbook's source PDF is never served to a student and a highlight then has nothing to be
    drawn over.
    """

    ocr_pages: tuple[int, ...] = field(default_factory=tuple)
    """The pages an OCR engine actually read.

    **The instrument §10.3.2's verification asks for.** "Born-digital documents consume no OCR
    budget" is only assertable if something counts, and a test that inspected the code rather
    than the count would keep passing on a pipeline that had quietly started spending. Empty
    for every born-digital document, and that emptiness is the assertion.
    """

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
    ) -> None:
        self._parsers = parsers
        self._ocr = ocr_engine
        self._thresholds = thresholds
        self._chunk_characters = chunk_characters
        self._chunk_overlap = chunk_overlap
        self._render_dpi = render_dpi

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

    def billing_bound(
        self, data: bytes, *, declared_mime: str, password: str | None = None
    ) -> BillingBound:
        """What ingesting `data` could at most be billed, measured before anything is billed.

        A paginated source may send every page to OCR, and the bound is its page count, read
        from the sanitised file exactly as the branch will read it; an image is one page; a
        recording is its container's own duration, rounded up. Every other route bills
        nothing per unit. Raises what `extract` would raise for a file that cannot be read,
        so an unreadable upload is refused before it has held anything more.
        """
        sniffed = sniff(data, declared=declared_mime)
        route = sniffed.entry.route
        if route is IngestionRoute.PAGED:
            from pypdf import PdfReader

            hardened = sanitise_pdf(data, password=password)
            return BillingBound(
                ocr_pages=len(PdfReader(io.BytesIO(hardened)).pages), audio_seconds=0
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
        password: str | None = None,
        render_all_pages: bool = False,
    ) -> Extraction:
        """Run one file through the whole pipeline (§7.7).

        `render_all_pages` is the batch path's one deviation, and it is a storage decision
        rather than a parsing one: a book's source PDF is never served to a student (§10.3.1's
        licence gate), so `page/` must hold every page for a highlight to be drawable over
        one. An attachment's source *is* served, so only the pages OCR already rendered are
        kept.
        """
        sniffed = sniff(data, declared=declared_mime)
        entry = sniffed.entry
        route = entry.route

        parser = self._parsers.get(route)
        if parser is None or not parser.available():
            raise RouteUnavailableError(route)

        if route is IngestionRoute.PAGED:
            return self._paged(
                data,
                sniffed=sniffed,
                parser=parser,
                language=language,
                password=password,
                render_all_pages=render_all_pages,
            )

        document = parser.parse(data, language=language)
        return self._finish(
            document,
            entry=entry,
            language=language,
            triage=None,
            images=(),
            # An image is read by the OCR engine as its one page, and that page is billed like
            # any page of a scan — counted here so it is charged (§18.9), which it was not.
            ocr_pages=(1,) if route is IngestionRoute.IMAGE else (),
        )

    def _paged(
        self,
        data: bytes,
        *,
        sniffed: Sniffed,
        parser: DocumentParser,
        language: str | None,
        password: str | None,
        render_all_pages: bool,
    ) -> Extraction:
        """§10.3.2's branch, and the mixed case it exists to handle."""
        hardened = sanitise_pdf(data, password=password)
        triage = branch.probe_pdf(hardened, language=language)
        scanned = triage.scanned_pages

        if not scanned:
            document = parser.parse(hardened, language=language)
            images = render_pages(hardened, dpi=self._render_dpi) if render_all_pages else ()
            return self._finish(
                document,
                entry=sniffed.entry,
                language=language,
                triage=triage,
                images=images,
                # Every page carried its own text. Nothing was recognised, so nothing about
                # this document is OCR output — which is what stops §10.3.3's repetition gate
                # running over a textbook's legitimate repetition.
                born_digital=True,
            )

        if self._ocr is None or not self._ocr.available():
            raise RouteUnavailableError(IngestionRoute.PAGED)

        rendered = render_pages(
            hardened,
            pages=None if render_all_pages else scanned,
            dpi=self._render_dpi,
        )
        recognised = self._ocr.recognise(
            tuple(image for image in rendered if image.number in scanned), language=language
        )

        if len(scanned) == triage.page_count:
            return self._finish(
                recognised,
                entry=sniffed.entry,
                language=language,
                triage=triage,
                images=rendered,
                ocr_pages=scanned,
                born_digital=False,
            )

        structural = parser.parse(hardened, language=language)
        return self._finish(
            _merge(structural, recognised, scanned=frozenset(scanned)),
            entry=sniffed.entry,
            language=language,
            triage=triage,
            images=rendered,
            ocr_pages=scanned,
            born_digital=False,
        )

    def _finish(
        self,
        document: ParsedDocument,
        *,
        entry: AcceptedType,
        language: str | None,
        triage: Triage | None,
        images: tuple[PageImage, ...],
        ocr_pages: tuple[int, ...] = (),
        born_digital: bool | None = None,
    ) -> Extraction:
        if born_digital is not None and document.born_digital != born_digital:
            document = ParsedDocument(
                pages=document.pages,
                blocks=document.blocks,
                engine=document.engine,
                born_digital=born_digital,
                page_count=document.page_count,
                warnings=document.warnings,
            )
        chunks = chunking.chunk(
            document,
            language=language,
            target_characters=self._chunk_characters,
            overlap_characters=self._chunk_overlap,
            thresholds=self._thresholds,
        )
        return Extraction(
            document=document,
            chunks=chunks,
            entry=entry,
            triage=triage,
            page_images=images,
            ocr_pages=ocr_pages,
            # The engine only where it read something: an empty `ocr_pages` with an engine
            # name would read as "this engine was used and charged for nothing".
            ocr_engine=(self._ocr.name if ocr_pages and self._ocr is not None else ""),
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


__all__ = ["MIXED_ENGINE_SEPARATOR", "Extraction", "Pipeline", "RouteUnavailableError"]
