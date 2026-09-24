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

**Three lineages, deliberately.** PP-OCR (the incumbent, and its upstream), CRAFT/CRNN, and a
vision-language model. Scoring three members of one family would measure one family three
times and answer nothing about whether Eulen has picked the right *kind* of engine.

**The hosted candidate adds a cost axis the local ones do not have.** A local engine's marginal
cost is CPU on a machine already paid for; a hosted one bills per page, and §18.9 Group C names
book-library OCR the largest single item on the platform-cost register. `HostedVlmEngine`
records the provider's own reported cost per call so the comparison is measured rather than
estimated — and `tools/ocr_bakeoff.py` files that measurement against §32.72's `activity`
dimension, so the same number is both in the run's report and in §18.9's register.
"""

from __future__ import annotations

import base64
import io
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Final

from eulen.inference.client import CredentialReference
from eulen.knowledge.geometry import Box, DegenerateBoxError, Page, normalise
from eulen.knowledge.ingestion.parsers import (
    DocumentParseError,
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.text import ARABIC_SUBTAG

if TYPE_CHECKING:  # pragma: no cover - import-time typing only
    import easyocr
    from paddleocr import PaddleOCR

logger = logging.getLogger(__name__)

EASYOCR_ENGINE: Final = "easyocr"
PADDLEOCR_ENGINE: Final = "paddleocr"
PADDLEOCR_VL_ENGINE: Final = "paddleocr-vl"

PADDLEOCR_VL_MODEL: Final = "PaddlePaddle/PaddleOCR-VL-0.9B"
"""The hosted checkpoint §10.3.4 names as the one candidate with a published Arabic number
— edit distance 0.122, against Qwen2.5-VL-72B's 0.405 and MinerU2.5's 0.978.

Served over `INFERENCE_BASE_URL`, so scoring it adds no vendor: it is the same endpoint, the
same credential reference and the same per-request resolution every other model call uses
(§21.1).
"""

OCR_INSTRUCTION: Final = (
    "Transcribe every character of this document image exactly. Output only the "
    "transcription, with no commentary, translation, description or markdown."
)
"""What the hosted model is asked for, and the one thing here that had to be measured.

**A terse `OCR:` does not hold on degraded pages.** It was tried first, on the reasoning that
a model trained for document parsing needs no prompt and that every instruction token is paid
for on every page. On clean born-digital Arabic that reasoning held — but on the scanned
historical bucket the model abandoned transcription and began *describing* the page in English
prose ("This image contains a passage written in Arabic calligraphy...", "### Transcription
(Approximate Arabic):"), emitting 3.5x the page's own character count. Over `eval/ocr/
acceptance-v1`'s ten scanned Arabic pages, replacing it with the sentence above moved mean
text fidelity from 0.101 to 0.800 and the produced-to-truth length ratio from 3.46 to 0.95.

The cost argument was simply wrong in the direction it assumed: the terse form is cheaper in
input tokens and far more expensive in output ones, because a runaway page bills every token
of the commentary and can exhaust the request timeout outright.

**This is scoring apparatus, and its wording is part of the measurement.** Changing it changes
what a published report means, so a report's `fingerprint` covers the case set and this module
is version-controlled beside it — an engine is compared with other engines at one instruction,
never across two.
"""


def _rect(polygon: Any, image: PageImage) -> Any:
    """One detector polygon in `corpus_chunks.bbox`'s space.

    The same conversion `ocr.py` performs for the incumbent, applied here so that a chunk's
    rectangle means the same thing whichever engine produced it (§10.4). Duplicated rather
    than shared because these adapters are evaluation-only and must not become a reason the
    production module changes shape.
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
                rect = _rect(polygon, image)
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
            rect = _rect(polygons[index], image) if index < len(polygons) else None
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


class HostedVlmEngine:
    """A document-parsing VLM on the endpoint Eulen already talks to (§10.3.4).

    **No new vendor.** It is `INFERENCE_BASE_URL` with a different model name, the same
    credential resolved per request from a reference (§21.1), and the same OpenAI-compatible
    wire contract — so scoring it costs no provisioning and adopting it would cost none
    either.

    **It reports what it cost.** The provider returns `estimated_cost` per call, which is the
    number the local engines have no equivalent of and the one §18.9 Group C actually needs:
    a per-page price against a corpus measured in hundreds of thousands of pages. Recorded on
    the engine rather than computed from token counts, because a rate table drifts and a
    reported figure does not.

    **No rectangles.** A VLM returns text, not detections, so its blocks are unpaginated —
    which is a real difference from the local engines and one the report should show rather
    than paper over: §10.4's rectangle addressing is what `EULEN_UX_BLUEPRINT.md` §6.2's
    highlight depends on, and an engine that cannot produce one is not a drop-in replacement
    however well it reads.
    """

    def __init__(
        self,
        *,
        base_url: str | None,
        credential: CredentialReference,
        model: str = PADDLEOCR_VL_MODEL,
        timeout_seconds: float = 180.0,
        handwriting_accepted: bool = False,
        max_output_tokens: int = 4096,
    ) -> None:
        self._base_url = base_url
        self._credential = credential
        self._model = model
        self._timeout = timeout_seconds
        self._handwriting_accepted = handwriting_accepted
        self._max_output_tokens = max_output_tokens
        self.cost_usd = 0.0
        """What this engine has spent so far, from the provider's own reported figure."""
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    @property
    def name(self) -> str:
        return PADDLEOCR_VL_ENGINE if self._model == PADDLEOCR_VL_MODEL else self._model

    def available(self) -> bool:
        return bool(self._base_url)

    def handles_handwriting(self) -> bool:
        return self._handwriting_accepted

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        import httpx

        blocks: list[ParsedBlock] = []
        for image in images:
            payload = {
                "model": self._model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": "data:image/png;base64,"
                                    + base64.b64encode(image.content).decode()
                                },
                            },
                            {"type": "text", "text": OCR_INSTRUCTION},
                        ],
                    }
                ],
                "max_tokens": self._max_output_tokens,
            }
            try:
                response = httpx.post(
                    f"{self._base_url}/chat/completions",
                    json=payload,
                    headers={"Authorization": f"Bearer {self._credential.resolve()}"},
                    timeout=self._timeout,
                )
                response.raise_for_status()
                body: dict[str, Any] = response.json()
            except Exception as error:
                # The provider's own message is discarded rather than propagated: §21.1
                # keeps third-party error text out of anything durable.
                raise DocumentParseError(self.name, type(error).__name__) from error

            self._record(body.get("usage") or {})
            choices = body.get("choices") or []
            text = str(((choices[0] if choices else {}).get("message") or {}).get("content") or "")
            for piece in text.split("\n"):
                stripped = piece.strip()
                if stripped:
                    blocks.append(ParsedBlock(text=stripped))

        return ParsedDocument(
            blocks=tuple(blocks),
            engine=self.name,
            born_digital=False,
            page_count=len(images),
        )

    def _record(self, usage: dict[str, Any]) -> None:
        self.calls += 1
        self.input_tokens += int(usage.get("prompt_tokens") or 0)
        self.output_tokens += int(usage.get("completion_tokens") or 0)
        reported = usage.get("estimated_cost")
        if reported is not None:
            self.cost_usd += float(reported)


__all__ = [
    "EASYOCR_ENGINE",
    "OCR_INSTRUCTION",
    "PADDLEOCR_ENGINE",
    "PADDLEOCR_VL_ENGINE",
    "PADDLEOCR_VL_MODEL",
    "EasyOcrEngine",
    "HostedVlmEngine",
    "PaddleOcrEngine",
]
