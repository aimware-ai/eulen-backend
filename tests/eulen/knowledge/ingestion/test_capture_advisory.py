"""The capture standard is applied to uploaded images — as advice, never as a gate
(`capture.py`, `pipeline.py`).

**The decision these tests pin.** `capture.assess` states a measured floor for a page capture.
Whether an upload below it should be *refused* was open, and the evidence says no. The floors were
read off degradation curves of dense full-page Arabic scans; a Laplacian-variance sharpness floor
is content-dependent by its own docstring; and a long list of obviously legible things a student
photographs or screenshots — a one-line definition, a note on a card, a marker on a whiteboard —
fall below one floor or another. Every hosted OCR service the product could have chosen (Azure
Document Intelligence, Google Document AI, AWS Textract) publishes minimum-quality *guidance* and
returns quality signals with the result; none pre-rejects. A wrongly processed poor image costs a
few cents; a wrongly refused legible one costs the student their material and breaks §7.6's
promise that there is no "try uploading it anyway" state.

So the standard runs on every uploaded image, its verdict is recorded, and a capture below a floor
is read and its chunks are flagged `low_extraction_confidence` — §10.3.3's own discipline, *flag
rather than delete* — so retrieval ranks what was read from a poor capture below what was read
from a good one. The standard remains an acquisition standard for the scanning operation, where
re-photographing is possible and the pages are dense.
"""

from __future__ import annotations

import io
from collections.abc import Sequence

import pytest
from PIL import Image, ImageDraw, ImageFont

from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion.capture import Verdict, assess
from eulen.knowledge.ingestion.ocr import OcrParser
from eulen.knowledge.ingestion.parsers import (
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.quality import QualityFlag
from eulen.knowledge.ingestion.registry import IngestionRoute

PNG = "image/png"


class Reads:
    name = "reads"

    def __init__(self) -> None:
        self.calls = 0

    def available(self) -> bool:
        return True

    def handles_handwriting(self) -> bool:
        return False

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        self.calls += len(images)
        return ParsedDocument(
            pages=tuple(
                ParsedPage(
                    number=image.number,
                    blocks=(
                        ParsedBlock(
                            text="Entropy is a measure of disorder in a system.",
                            page=image.number,
                            bbox=Rect(top=0.1, left=0.1, width=0.5, height=0.2),
                            confidence=0.95,
                        ),
                    ),
                    confidence=0.95,
                )
                for image in images
            ),
            engine=self.name,
            born_digital=False,
            page_count=len(images),
        )


def _pipeline(ocr: Reads) -> Pipeline:
    return Pipeline(parsers={IngestionRoute.IMAGE: OcrParser(ocr)}, ocr_engine=ocr)


def _picture(size: tuple[int, int], text: str, *, font: int, colour: str = "white") -> bytes:
    image = Image.new("RGB", size, colour)
    ImageDraw.Draw(image).text((10, 10), text, fill="black", font=ImageFont.load_default(size=font))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


LEGIBLE_BUT_BELOW_A_FLOOR = {
    "a one-line screenshot": _picture((640, 120), "Definition: entropy is disorder.", font=28),
    "a note on a card": _picture((300, 100), "Exam Monday, chapter 5", font=24),
    "marker on a whiteboard": _picture((1600, 900), "F = m a", font=120, colour="#f4f4f0"),
}
"""Each is perfectly readable by a person, and each is `RETRY` under the standard — the measured
reason a verdict must not decide whether a student's file is read."""


@pytest.mark.parametrize("name", LEGIBLE_BUT_BELOW_A_FLOOR)
def test_a_legible_image_below_a_floor_is_read_not_refused(name: str) -> None:
    data = LEGIBLE_BUT_BELOW_A_FLOOR[name]
    ocr = Reads()

    assert assess(data).verdict is Verdict.RETRY  # the standard does object...
    extraction = _pipeline(ocr).extract(data, declared_mime=PNG)

    assert ocr.calls == 1  # ...and the image is read anyway,
    assert extraction.chunks
    assert extraction.capture is not None
    assert extraction.capture.verdict is Verdict.RETRY
    assert all(
        QualityFlag.LOW_EXTRACTION_CONFIDENCE in chunk.quality_flags for chunk in extraction.chunks
    )  # and marked, so retrieval can weigh it.


def test_a_capture_that_meets_the_standard_is_not_marked_down_for_its_capture() -> None:
    page = chr(10).join(
        ["The mitochondrion is the site of oxidative phosphorylation in cells."] * 40
    )
    data = _picture((1700, 2200), page, font=22)
    ocr = Reads()

    extraction = _pipeline(ocr).extract(data, declared_mime=PNG)

    assert extraction.capture is not None and extraction.capture.accepted
    assert all(
        QualityFlag.LOW_EXTRACTION_CONFIDENCE not in chunk.quality_flags
        for chunk in extraction.chunks
    )


def test_the_standard_is_applied_to_images_and_to_nothing_else() -> None:
    from tests.eulen.knowledge.ingestion.samples import sample_for
    from tests.eulen.knowledge.ingestion.test_pipeline_closure import StubPaged

    pipeline = Pipeline(
        parsers={IngestionRoute.PAGED: StubPaged(1), IngestionRoute.IMAGE: OcrParser(Reads())},
        ocr_engine=Reads(),
    )

    extraction = pipeline.extract(sample_for("application/pdf"), declared_mime="application/pdf")

    assert extraction.capture is None
