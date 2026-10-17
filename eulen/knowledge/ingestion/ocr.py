"""The OCR lane: rendering pages once, reading pixels, and the handwriting capability §7.6
requires an engine to declare (§7.6, §7.7, §10.3.2, §10.3.4, §10.4, §22.1).

**Rendering happens once and serves two purposes.** A scanned page has to become pixels for
an OCR engine, and §4.3's `page/` prefix retains rendered page images "for citation
highlighting (§10.12)" — the same image. Rendering twice would double the most expensive
non-model step in the pipeline, so `render_pages` produces both and `pipeline.py` decides
what to keep.

**Coordinates come back in image pixels and leave in fractions.** §10.4 names "reconciling
coordinate spaces when OCR rather than native parsing produced the box" as a caveat that is
cheap up front and expensive later; `_rect` is where it is paid. An OCR box is a polygon in
pixels on the *rendered* page — already cropped, already rotated, top-left origin — so its
`Page` is the image extent with no rotation, and only the vertical flip separates it from
`geometry.Box`. Everything downstream then reads one space regardless of which engine
produced a chunk.

**Handwriting is a declared engine capability, not a route** (§7.6). A photograph of lecture
notes and a photograph of a printed page are the same bytes with the same signature, so
nothing an upload handler sees can separate them — §7.6 makes handwriting a distinct
*capability* and §10.3.4's acceptance gate is where an engine earns it. `handles_handwriting`
answers from the gate's recorded outcome (`bakeoff.py`'s report), never from a vendor claim,
and an engine that has not been scored on handwriting answers `False`.

**Arabic is a model selection, not an afterthought** (§22.1, §10.3.4). RapidOCR ships a
recognition model per script, and running Arabic pages through a Latin model produces
confident nonsense that every quality gate downstream would pass. The document's declared
language selects the model; an undeclared one falls back to the Latin model, and the
interactive path passes the student's own preferred language rather than leaving the question
open — which is the closest thing to a declaration that exists for a photograph.

**The engine is one candidate, and that is the point of the protocol.** §10.3.4 ranks
`PaddleOCR-VL`, `QARI-OCR`, `Baseer`, `Docling` and the `Surya`/`RapidOCR` low-cost tier, and
leaves the choice to the bake-off — with Surya's OpenRAIL-M weight licence flagged in §28 as
a commercial blocker rather than a technical consideration. RapidOCR is here because it is
Apache-2.0 and runs on ONNX rather than a training framework, so it can be installed beside
this stack and scored. Registering another candidate is an adapter in this shape and a line
in the ingestion dependency group.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Final

from eulen.knowledge.geometry import Box, DegenerateBoxError, Page, Rect, normalise
from eulen.knowledge.ingestion.parsers import (
    DocumentParseError,
    OcrEngine,
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.pdfium import PDFIUM_LOCK
from eulen.knowledge.text import ARABIC_SUBTAG

if TYPE_CHECKING:  # pragma: no cover - import-time typing only
    from rapidocr import RapidOCR

logger = logging.getLogger(__name__)

RAPIDOCR_ENGINE: Final = "rapidocr"

RENDER_DPI: Final = 200
"""The resolution a page is rendered at for OCR and for `page/` retention.

200 DPI rather than 300 for what it costs, not for what it reads: a 300-DPI page is 2.25× the
pixels, and pixels are what an OCR engine's runtime and a scanned corpus's storage are both
linear in. A page image is also what a student sees behind a citation highlight, where 200 DPI
is well past screen resolution.

**Whether 300 DPI would be read more accurately is not known, and this value does not claim
it would not.** This used to say that recognition accuracy on printed text is flat between
the two. No measurement behind that sentence exists: no comparison of any engine at the two
resolutions is in the repository or its history, and the acceptance gate (`eval/ocr/README.md`)
scores the images of its corpus as they are, not pages rendered here. What is measured is the
cost side — a render at this value takes about 190 ms a page (`tessera/EVALUATION.md`, E4) —
and the service's own limit, 10,000 pixels a side (`azure_ocr.MAXIMUM_SIDE_PIXELS`), which
neither value approaches. Raising it is a re-run of the acceptance gate over pages this
function rendered, and it re-reads every checkpointed page, whose key is the digest of the
exact PNG the engine was shown (`checkpoint.page_key`).
"""

TEXT_SCORE_FLOOR: Final = 0.5
"""The recognition score beneath which a detected line is not admitted as text.

Half rather than higher, because §10.3.3's discipline is **flag rather than delete**: a
low-confidence line is real ink on a real page, and the page's mean score is what earns it a
`low_extraction_confidence` flag at the retrieval boundary. What this floor removes is the
tier beneath that -- a detection with no recognisable content, which is noise rather than a
doubtful reading.
"""

MAXIMUM_RENDER_PIXELS: Final = 40_000_000
"""A ceiling on one rendered page, in pixels.

A malformed or hostile page can declare a `MediaBox` of arbitrary size, and rendering it at
200 DPI would allocate a bitmap sized by the file rather than by the page. Forty megapixels
is far past any real scan — an A0 poster at 200 DPI is about 30 — so the bound is never
reached by a document and is always reached by an attack.
"""


_HEIF_REGISTERED: bool = False


def register_heif() -> None:
    """Teach Pillow the HEIF family, once, where the decode-only plugin is installed.

    Pillow reads none of HEIC on its own, and HEIC is what an iPhone writes by default —
    §7.6 accepts it by name. The plugin is `pi-heif` rather than `pillow-heif` because the
    latter's wheels also bundle an HEVC *encoder* under the GPL, and decoding is the only
    thing an ingestion path does. Where it is absent the registry withdraws the HEIC row
    (`AcceptedType.requires`), so this is reached only by an image that can be read.
    """
    global _HEIF_REGISTERED
    if _HEIF_REGISTERED:
        return
    try:
        from pi_heif import register_heif_opener
    except ImportError:
        return
    register_heif_opener()
    _HEIF_REGISTERED = True


class PageRenderError(DocumentParseError):
    """A document's pages could not be rendered, so OCR has nothing to read."""

    def __init__(self, reason: str) -> None:
        super().__init__("render", reason)


def render_pages(
    data: bytes, *, pages: Sequence[int] | None = None, dpi: int = RENDER_DPI
) -> tuple[PageImage, ...]:
    """Rasterise a PDF's pages to PNG, under the process-wide PDFium lock.

    PDFium is not thread-safe and the web path reads PDFs in threads of its own
    (`knowledge/pdfium.py`), so this takes the same lock they do.
    """
    with PDFIUM_LOCK:
        return _render_pages(data, pages=pages, dpi=dpi)


def _render_pages(data: bytes, *, pages: Sequence[int] | None, dpi: int) -> tuple[PageImage, ...]:
    """Rasterise a PDF's pages to PNG (§4.3's `page/`, §10.3.2's OCR route).

    `pages` names the 1-based pages to render, or `None` for all of them. **Naming them is
    what makes the born-digital branch worth taking**: a mostly born-digital textbook with a
    photographed appendix renders the appendix and nothing else, so the OCR spend is
    proportional to the pages that need it rather than to the book.

    PNG rather than JPEG, because an OCR engine reading a JPEG artefact is reading a
    compression decision rather than the page, and because a citation highlight is drawn over
    an image a student will look at.
    """
    import pypdfium2 as pdfium

    scale = dpi / 72.0
    rendered: list[PageImage] = []
    try:
        document = pdfium.PdfDocument(io.BytesIO(data))
    except Exception as error:
        raise PageRenderError(f"the document could not be opened ({type(error).__name__})") from (
            error
        )

    try:
        wanted = range(1, len(document) + 1) if pages is None else pages
        for number in wanted:
            if not 1 <= number <= len(document):
                continue
            page = document[number - 1]
            width = int(page.get_width() * scale)
            height = int(page.get_height() * scale)
            if width <= 0 or height <= 0 or width * height > MAXIMUM_RENDER_PIXELS:
                logger.warning(
                    "A page was skipped because its rendered size is not a page",
                    extra={"ingestion_page": number},
                )
                continue
            image = page.render(scale=scale).to_pil()
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            rendered.append(
                PageImage(
                    number=number,
                    content=buffer.getvalue(),
                    width=image.width,
                    height=image.height,
                )
            )
    finally:
        document.close()
    return tuple(rendered)


def rect_from_polygon(polygon: Any, image: PageImage) -> Rect | None:
    """One OCR polygon as `corpus_chunks.bbox` stores it.

    An engine reports four corners in image pixels with a top-left origin. The rectangle is
    the polygon's own bounding box — a rotated line of text is reported as a slanted
    quadrilateral, and a highlight is a rectangle — and the vertical flip is what turns image
    coordinates into the bottom-left space `geometry.Box` reads before `normalise` flips them
    back. Round-tripping through `geometry` rather than dividing here is deliberate: one
    module owns the coordinate question (§10.4).

    Public because the OCR lane now has more than one production engine in it, and a second
    copy of this conversion is the failure §10.4 names: the caveat it calls "cheap up front
    and expensive later" is paid once, here, or it is paid separately per engine and the
    rectangles stop meaning the same thing.
    """
    try:
        xs = [float(point[0]) for point in polygon]
        ys = [float(point[1]) for point in polygon]
    except (TypeError, ValueError, IndexError):
        return None
    if not xs or not ys:
        return None
    page = Page.of(media=(0.0, 0.0, float(image.width), float(image.height)))
    try:
        return normalise(
            Box(
                x0=min(xs),
                y0=float(image.height) - max(ys),
                x1=max(xs),
                y1=float(image.height) - min(ys),
            ),
            page,
        )
    except DegenerateBoxError:
        return None


class RapidOcrEngine:
    """§10.3.4's low-cost OCR tier, behind §7.6's handwriting declaration.

    One recognition session per language, built lazily and kept: an ONNX session loads
    weights on construction, and building one per page would reload them per page across a
    whole scanned corpus.
    """

    def __init__(self, *, handwriting_accepted: bool = False) -> None:
        self._handwriting_accepted = handwriting_accepted
        self._sessions: dict[str, RapidOCR] = {}

    @property
    def name(self) -> str:
        return RAPIDOCR_ENGINE

    def available(self) -> bool:
        """Whether this engine can actually run here (§32.44).

        **Two imports, because `rapidocr` is a wrapper and the runtime it wraps is a separate
        package.** `rapidocr` declares no inference backend of its own and resolves one at
        session construction, defaulting to `onnxruntime` for detection, classification and
        recognition alike — and `_session` builds a session on the library's own defaults. The
        two packages are also in different dependency groups: `onnxruntime` is declared in
        `bakeoff`, while `rapidocr` arrives in `ingest` transitively, because `docling`
        requires it. So the `ingest` image the `Procfile` builds has `rapidocr` importable and
        no backend under it, and probing the wrapper alone would answer `True` there.

        That answer is the one thing §32.44 exists to prevent: the route would be offered, a
        student would be shown an image type in the composer, and the parse would raise
        `ImportError` from inside the library rather than the upload being refused before it
        was stored. An engine with no runtime is an absent engine, which is what this says.
        """
        try:
            import onnxruntime  # noqa: F401
            import rapidocr  # noqa: F401
        except ImportError:
            return False
        return True

    def handles_handwriting(self) -> bool:
        """Whether §10.3.4's acceptance gate has cleared this engine for handwriting.

        **Configuration, and deliberately not a default of `True`.** §7.6 accepts handwritten
        notes from day one and §10.3.4 requires the acceptance bar to actually include
        handwriting, so this answers from what the bake-off recorded (`bakeoff.py` writes the
        report; `runtime.py` reads it into this flag). An engine that has not been scored on
        handwriting says so, and the accepted-type registry keeps offering images for typeset
        OCR while the product never claims a capability nobody measured.
        """
        return self._handwriting_accepted

    def _session(self, language: str | None) -> RapidOCR:
        from rapidocr import LangRec, RapidOCR

        subtag = (language or "").strip().casefold().split("-")[0]
        recognition = LangRec.ARABIC if subtag == ARABIC_SUBTAG else LangRec.EN
        key = recognition.value
        if key not in self._sessions:
            logger.info(
                "Building an OCR recognition session", extra={"ingestion_ocr_language": key}
            )
            self._sessions[key] = RapidOCR(params={"Rec.lang_type": recognition})
        return self._sessions[key]

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        """Read rendered pages into §10.4's schema.

        A page the engine returns nothing for is an empty `ParsedPage` rather than a missing
        one, so the document keeps its page numbers and a page nobody scanned stays
        distinguishable from one that read as blank. It yields no chunk, so
        `corpus_document_pages` is what records it, flagged `sparse_page` (§32.92).
        """
        import numpy as np
        from PIL import Image

        session = self._session(language)
        pages: list[ParsedPage] = []
        for image in images:
            try:
                array = np.array(Image.open(io.BytesIO(image.content)).convert("RGB"))
                result = session(array, text_score=TEXT_SCORE_FLOOR)
            except Exception as error:
                raise DocumentParseError(RAPIDOCR_ENGINE, type(error).__name__) from error
            pages.append(self._page(result, image))

        return ParsedDocument(
            pages=tuple(pages),
            engine=RAPIDOCR_ENGINE,
            born_digital=False,
            page_count=len(images),
        )

    def _page(self, result: Any, image: PageImage) -> ParsedPage:
        texts = tuple(getattr(result, "txts", None) or ())
        scores = tuple(float(score) for score in (getattr(result, "scores", None) or ()))
        polygons = getattr(result, "boxes", None)

        blocks: list[ParsedBlock] = []
        for index, text in enumerate(texts):
            body = str(text).strip()
            if not body:
                continue
            rect = (
                rect_from_polygon(polygons[index], image)
                if polygons is not None and index < len(polygons)
                else None
            )
            confidence = scores[index] if index < len(scores) else None
            blocks.append(
                ParsedBlock(
                    text=body,
                    page=image.number if rect is not None else None,
                    bbox=rect,
                    confidence=confidence,
                )
            )

        return ParsedPage(
            number=image.number,
            blocks=tuple(blocks),
            # The page's confidence is the mean of its lines', which is what an engine
            # actually knows: there is no page-level score, and reporting the minimum would
            # let one difficult figure caption condemn a clean page.
            confidence=sum(scores) / len(scores) if scores else None,
            replacement_ratio=0.0,
        )


class OcrParser:
    """An `OcrEngine` presented as a `DocumentParser` (§10.3.4).

    The pipeline resolves a route to one protocol, and OCR needs rendering first — so this is
    where a PDF or an image becomes `PageImage`s and the engine sees only pixels. It is a
    thin adapter on purpose: everything about *reading* pixels belongs to the engine, which
    is what the bake-off swaps.
    """

    def __init__(self, engine: OcrEngine, *, dpi: int = RENDER_DPI) -> None:
        self._engine = engine
        self._dpi = dpi

    @property
    def name(self) -> str:
        return self._engine.name

    def available(self) -> bool:
        return self._engine.available()

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        images = (
            render_pages(data, dpi=self._dpi) if data[:5] == b"%PDF-" else (single_image(data),)
        )
        if not images:
            raise DocumentParseError(self._engine.name, "the document rendered no pages")
        return self._engine.recognise(images, language=language)


def single_image(data: bytes) -> PageImage:
    """An uploaded image as the one page it is.

    Re-encoded to PNG rather than passed through, and for one reason: an engine and a `page/`
    render must see the same pixels. A HEIC that reached the engine as HEIC and a student's
    highlight drawn over a PNG of it would be two images with two coordinate spaces, and the
    rectangle would land in the wrong place by whatever the two decoders disagreed about.

    **Orientation is applied, and metadata is dropped.** A phone capture carries its rotation
    in EXIF, and §7.6 accepts phone captures: read without transposing, an `Orientation=6`
    photograph reaches the engine sideways and OCR returns either nothing or confident nonsense
    — a capture-quality failure produced by the ingestion path rather than by the capture. The
    transpose is the one transform that is lossless and unambiguous, so it is applied here
    (`capture.py` records the orientation tag it read). The image is then rebuilt from pixels
    rather than saved from the decoded object, so a capture's EXIF — including a phone's GPS
    and device model — never travels on the PNG that leaves the process for a hosted engine
    (§21.1, and the data-minimisation decision this phase records).
    """
    from PIL import Image, ImageOps, UnidentifiedImageError

    register_heif()
    unreadable = (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError)
    try:
        opened = Image.open(io.BytesIO(data))
    except unreadable as error:
        raise PageRenderError(f"the image could not be decoded ({type(error).__name__})") from (
            error
        )
    # Checked on the header, before a pixel is decoded: `open` reads only the declared size,
    # and a few kilobytes of compressed PNG can declare a bitmap of hundreds of megabytes —
    # the same "a declared size is not an allocation instruction" rule `render_pages` holds.
    if opened.width * opened.height > MAXIMUM_RENDER_PIXELS:
        raise PageRenderError("the image is larger than any page")
    try:
        upright = ImageOps.exif_transpose(opened).convert("RGB")
        # A fresh image, so no `info` (EXIF, GPS, device) survives onto the bytes uploaded.
        image = Image.new("RGB", upright.size)
        image.paste(upright)
    except unreadable as error:
        raise PageRenderError(f"the image could not be decoded ({type(error).__name__})") from (
            error
        )
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return PageImage(number=1, content=buffer.getvalue(), width=image.width, height=image.height)


__all__ = [
    "MAXIMUM_RENDER_PIXELS",
    "RAPIDOCR_ENGINE",
    "RENDER_DPI",
    "TEXT_SCORE_FLOOR",
    "OcrParser",
    "PageRenderError",
    "RapidOcrEngine",
    "rect_from_polygon",
    "register_heif",
    "render_pages",
    "single_image",
]
