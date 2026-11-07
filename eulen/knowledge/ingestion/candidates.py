"""§10.3.4's other bake-off candidates, behind the same `OcrEngine` protocol (§33.1 item 1).

**These exist to be measured, not to be depended on.** `ocr.py` holds the incumbent, and this
module holds what the acceptance gate scores it against — which is why the dependencies live
in `pyproject.toml`'s `bakeoff` group rather than `ingest`: §10.3.4 says the outcome changes
"a configuration value and a dependency", singular, so the winner is promoted and the rest stay
scoreable without weighing down the ingestion image.

**Every candidate implements the same protocol as the incumbent**, so the harness compares
engines rather than adapters, and so a winner is adopted by setting `INGESTION_OCR_ENGINE` —
no pipeline change, which is the whole property §10.3.4 asked the engine-agnostic design to
buy. `runtime.OCR_ENGINES` is what makes a name selectable; anything absent from that set is
refused at startup rather than silently ignored.

**Two lineages here, beside the incumbent.** PP-OCR (the incumbent's upstream) and
CRAFT/CRNN. The hosted vision-language candidate the bake-off also scored, `PaddleOCR-VL`, was
served only by the previous inference provider and was removed with it (founder decision,
2026-11-07); its recorded scores stay in `eval/ocr/`.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Final

from eulen.knowledge.ingestion.parsers import (
    DocumentParseError,
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.render import rect_from_polygon
from eulen.knowledge.text import ARABIC_SUBTAG

if TYPE_CHECKING:  # pragma: no cover - import-time typing only
    import easyocr
    from paddleocr import PaddleOCR

logger = logging.getLogger(__name__)

EASYOCR_ENGINE: Final = "easyocr"
PADDLEOCR_ENGINE: Final = "paddleocr"


class EasyOcrEngine:
    """JaidedAI's EasyOCR — a CRAFT detector over a CRNN recogniser (Apache-2.0).

    A genuinely different architecture from PP-OCR's, and the engine §10.3.4 names when it
    observes that `opendataloader-pdf`'s "only Arabic path is a transitive `python-bidi`
    dependency pulled in by `easyocr`". That dependency is the whole of its bidi handling,
    which is precisely the thing worth measuring rather than assuming.
    """

    def __init__(self, *, handwriting_accepted: bool = False) -> None:
        self._handwriting_accepted = handwriting_accepted
        self._readers: dict[str, easyocr.Reader] = {}

    @property
    def name(self) -> str:
        return EASYOCR_ENGINE

    def available(self) -> bool:
        try:
            import easyocr  # noqa: F401
        except ImportError:
            return False
        return True

    def handles_handwriting(self) -> bool:
        return self._handwriting_accepted

    def _reader(self, language: str | None) -> easyocr.Reader:
        import easyocr

        subtag = (language or "").strip().casefold().split("-")[0]
        # EasyOCR loads Arabic alongside English because its Arabic model is trained on the
        # mixed script real Arabic documents contain -- a DOI, a chemical formula, an English
        # title beside the Arabic one. Asking for Arabic alone would refuse the Latin runs
        # that §10.3.3's script check expects to see on a genuine Arabic page.
        languages = ["ar", "en"] if subtag == ARABIC_SUBTAG else ["en"]
        key = ",".join(languages)
        if key not in self._readers:
            logger.info("Building an EasyOCR reader", extra={"bakeoff_languages": key})
            self._readers[key] = easyocr.Reader(languages, gpu=False, verbose=False)
        return self._readers[key]

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        import numpy as np
        from PIL import Image

        reader = self._reader(language)
        pages: list[ParsedPage] = []
        for image in images:
            try:
                array = np.array(Image.open(io.BytesIO(image.content)).convert("RGB"))
                detections = reader.readtext(array)
            except Exception as error:
                raise DocumentParseError(EASYOCR_ENGINE, type(error).__name__) from error

            blocks: list[ParsedBlock] = []
            scores: list[float] = []
            for polygon, text, confidence in detections:
                body = str(text).strip()
                if not body:
                    continue
                scores.append(float(confidence))
                rect = rect_from_polygon(polygon, image)
                blocks.append(
                    ParsedBlock(
                        text=body,
                        page=image.number if rect is not None else None,
                        bbox=rect,
                        confidence=min(1.0, max(0.0, float(confidence))),
                    )
                )
            pages.append(
                ParsedPage(
                    number=image.number,
                    blocks=tuple(blocks),
                    confidence=sum(scores) / len(scores) if scores else None,
                )
            )

        return ParsedDocument(
            pages=tuple(pages),
            engine=EASYOCR_ENGINE,
            born_digital=False,
            page_count=len(images),
        )


class PaddleOcrEngine:
    """Baidu's PaddleOCR — the upstream PP-OCRv5 pipeline (Apache-2.0).

    The incumbent re-serves older PP-OCR exports through ONNX Runtime; this is the current
    pipeline on its own runtime. Scoring both answers the question the incumbent alone cannot:
    whether the newer models and the heavier runtime buy anything worth their weight.
    """

    def __init__(self, *, handwriting_accepted: bool = False) -> None:
        self._handwriting_accepted = handwriting_accepted
        self._pipelines: dict[str, PaddleOCR] = {}

    @property
    def name(self) -> str:
        return PADDLEOCR_ENGINE

    def available(self) -> bool:
        try:
            import paddleocr  # noqa: F401
        except ImportError:
            return False
        return True

    def handles_handwriting(self) -> bool:
        return self._handwriting_accepted

    def _pipeline(self, language: str | None) -> PaddleOCR:
        from paddleocr import PaddleOCR

        subtag = (language or "").strip().casefold().split("-")[0]
        key = "ar" if subtag == ARABIC_SUBTAG else "en"
        if key not in self._pipelines:
            logger.info("Building a PaddleOCR pipeline", extra={"bakeoff_language": key})
            self._pipelines[key] = PaddleOCR(
                lang=key,
                # The three enrichment stages are off because the harness measures
                # recognition, not layout restoration: leaving them on would score a
                # different pipeline from the one the incumbent runs and call the difference
                # an engine difference.
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=False,
                # **oneDNN off, and this is a correctness fix rather than a tuning choice.**
                # PaddlePaddle defaults to the oneDNN executor on CPU, and its PIR path
                # raises `ConvertPirAttribute2RuntimeAttribute not support` on the detection
                # model — every page, on this build. Left on, the engine would score zero
                # everywhere and the bake-off would report a library defect as an engine
                # verdict. The plain CPU executor produces the same numbers more slowly,
                # which is a fact about its performance the run should measure rather than
                # hide.
                enable_mkldnn=False,
            )
        return self._pipelines[key]

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        import numpy as np
        from PIL import Image

        pipeline = self._pipeline(language)
        pages: list[ParsedPage] = []
        for image in images:
            try:
                array = np.array(Image.open(io.BytesIO(image.content)).convert("RGB"))
                results = pipeline.predict(array)
            except Exception as error:
                raise DocumentParseError(PADDLEOCR_ENGINE, type(error).__name__) from error
            pages.append(self._page(results, image))

        return ParsedDocument(
            pages=tuple(pages),
            engine=PADDLEOCR_ENGINE,
            born_digital=False,
            page_count=len(images),
        )

    def _page(self, results: Any, image: PageImage) -> ParsedPage:
        texts: list[str] = []
        scores: list[float] = []
        polygons: list[Any] = []
        for result in results or ():
            payload = dict(result) if hasattr(result, "keys") else {}
            texts.extend(str(t) for t in (payload.get("rec_texts") or ()))
            scores.extend(float(s) for s in (payload.get("rec_scores") or ()))
            polygons.extend(payload.get("rec_polys") or payload.get("dt_polys") or ())

        blocks: list[ParsedBlock] = []
        for index, text in enumerate(texts):
            body = text.strip()
            if not body:
                continue
            rect = rect_from_polygon(polygons[index], image) if index < len(polygons) else None
            blocks.append(
                ParsedBlock(
                    text=body,
                    page=image.number if rect is not None else None,
                    bbox=rect,
                    confidence=(min(1.0, max(0.0, scores[index])) if index < len(scores) else None),
                )
            )
        return ParsedPage(
            number=image.number,
            blocks=tuple(blocks),
            confidence=sum(scores) / len(scores) if scores else None,
        )


__all__ = [
    "EASYOCR_ENGINE",
    "PADDLEOCR_ENGINE",
    "EasyOcrEngine",
    "PaddleOcrEngine",
]
