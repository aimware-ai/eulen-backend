"""The OCR lane's local engine: reading pixels, and the handwriting capability §7.6 requires
an engine to declare (§7.6, §7.7, §10.3.2, §10.3.4, §10.4, §22.1).

**The shared half lives in `render.py`, beside the protocol (B11).** Rendering pages and
converting an engine's pixels into fractions are what every engine needs, so they live
outside this module and `azure_ocr.py` reaches them there rather than through the local
engine. `render_pages` stays importable from this module because `ingestion.ocr` is the
frozen public surface the export writer and the offline tools already read it through; its
definition is `render.py`'s.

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

from eulen.knowledge.ingestion.parsers import (
    DocumentParseError,
    OcrEngine,
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.render import (
    RENDER_DPI,
    rect_from_polygon,
    render_pages,
    single_image,
)
from eulen.knowledge.text import ARABIC_SUBTAG

if TYPE_CHECKING:  # pragma: no cover - import-time typing only
    from rapidocr import RapidOCR

logger = logging.getLogger(__name__)

RAPIDOCR_ENGINE: Final = "rapidocr"

TEXT_SCORE_FLOOR: Final = 0.5
"""The recognition score beneath which a detected line is not admitted as text.

Half rather than higher, because §10.3.3's discipline is **flag rather than delete**: a
low-confidence line is real ink on a real page, and the page's mean score is what earns it a
`low_extraction_confidence` flag at the retrieval boundary. What this floor removes is the
tier beneath that -- a detection with no recognisable content, which is noise rather than a
doubtful reading.
"""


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


__all__ = [
    "RAPIDOCR_ENGINE",
    "TEXT_SCORE_FLOOR",
    "OcrParser",
    "RapidOcrEngine",
    # Re-exported for the callers outside this package that read it through the frozen public
    # surface (`workspace/export/pdf_export.py`, `tools/pixel_retrieval.py`); see the module
    # docstring.
    "render_pages",
]
