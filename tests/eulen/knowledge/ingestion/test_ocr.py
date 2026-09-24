"""The OCR lane: page rendering, the pixel-to-fraction coordinate transform, and the
handwriting capability §7.6 makes an engine declare.

**The coordinate cases are the ones that matter most here.** §10.4 names "reconciling
coordinate spaces when OCR rather than native parsing produced the box" as a caveat that is
cheap up front and expensive later, and an OCR box arrives in image pixels with a top-left
origin while `geometry.Box` reads bottom-left. Getting the flip wrong mirrors a highlight
vertically, which reads as "the citation points at the wrong paragraph" rather than as a bug in
geometry — so every case asserts a rectangle in a *known* part of the page.

**The recognition tests run the real engine.** They are slower and they download model weights
on first use, which is why they skip where the engine is absent — the same posture
`test_live_provider.py` takes to the inference provider (§29.3). What they prove is what a
double cannot: that the pipeline's coordinate space and the engine's actually agree.
"""

from __future__ import annotations

import io

import pytest

from eulen.knowledge.ingestion.ocr import (
    RENDER_DPI,
    OcrParser,
    PageRenderError,
    RapidOcrEngine,
    render_pages,
    single_image,
)
from tests.eulen.knowledge.ingestion.conftest import (
    born_digital_pdf,
    imageless_pdf,
    png,
    without_packages,
)

LINES = [
    "Cell Structure and Function",
    "The mitochondrion is the site of oxidative phosphorylation.",
]


# ----------------------------------------------------------------------- rendering ---


def test_a_page_renders_at_the_configured_resolution() -> None:
    """612 x 792 points at 200 DPI is 1700 x 2200 pixels."""
    images = render_pages(born_digital_pdf(LINES))

    assert len(images) == 1
    assert images[0].width == int(612 * RENDER_DPI / 72)
    assert images[0].height == int(792 * RENDER_DPI / 72)


def test_a_rendered_page_is_a_png() -> None:
    """Lossless, because an OCR engine reading a JPEG artefact is reading a compression
    decision rather than the page — and because a student looks at this behind a highlight."""
    assert render_pages(born_digital_pdf(LINES))[0].content[:8] == b"\x89PNG\r\n\x1a\n"


def test_only_the_named_pages_are_rendered() -> None:
    """**What makes the born-digital branch worth taking.**

    A mostly born-digital textbook with a photographed appendix renders the appendix and
    nothing else, so the OCR spend is proportional to the pages that need it rather than to
    the book.
    """
    images = render_pages(imageless_pdf(5), pages=(2, 4))

    assert [image.number for image in images] == [2, 4]


def test_a_page_number_outside_the_document_is_skipped_rather_than_fatal() -> None:
    assert render_pages(imageless_pdf(2), pages=(1, 99)) != ()
    assert [image.number for image in render_pages(imageless_pdf(2), pages=(99,))] == []


def test_an_unopenable_document_raises_a_render_error() -> None:
    with pytest.raises(PageRenderError):
        render_pages(b"not a pdf")


def test_an_uploaded_image_becomes_one_page() -> None:
    image = single_image(png(width=64, height=32))

    assert image.number == 1
    assert (image.width, image.height) == (64, 32)


def test_an_uploaded_image_is_re_encoded_to_png() -> None:
    """An engine and a `page/` render must see the same pixels.

    A HEIC that reached the engine as HEIC while the highlight was drawn over a PNG of it
    would be two images with two coordinate spaces, and the rectangle would land wrong by
    whatever the two decoders disagreed about.
    """
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (40, 20), (200, 100, 50)).save(buffer, format="JPEG")

    assert single_image(buffer.getvalue()).content[:8] == b"\x89PNG\r\n\x1a\n"


def test_a_page_declaring_an_impossible_size_is_skipped_rather_than_allocated() -> None:
    """A declared page size is not an allocation instruction.

    A malformed or hostile file can declare a `MediaBox` of arbitrary size, and rendering it
    at 200 DPI would allocate a bitmap sized by the file rather than by the page. The ceiling
    is far past any real scan -- an A0 poster at 200 DPI is about 30 megapixels -- so it is
    never reached by a document and always reached by an attack.
    """
    from tests.eulen.knowledge.ingestion.conftest import _assemble

    enormous = _assemble(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200000 200000] >>",
        ]
    )

    assert render_pages(enormous) == ()


def test_bytes_that_are_not_an_image_are_refused() -> None:
    with pytest.raises(PageRenderError):
        single_image(b"certainly not an image")


# ------------------------------------------------------------- handwriting capability ---


def test_an_engine_does_not_claim_handwriting_by_default() -> None:
    """§7.6 makes handwriting a distinct capability and §10.3.4 makes the acceptance gate
    score it. Until a run says otherwise, the answer is no — never a vendor's word."""
    assert not RapidOcrEngine().handles_handwriting()


def test_a_scored_engine_declares_the_capability() -> None:
    """What an operator sets from `tools/ocr_bakeoff.py`'s report."""
    assert RapidOcrEngine(handwriting_accepted=True).handles_handwriting()


# -------------------------------------------------------------- the availability probe ---


def test_no_inference_backend_means_no_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """§32.44, at the one place where the wrapper and its runtime come from different groups.

    `rapidocr` is not declared in `ingest` — it arrives there transitively, because `docling`
    requires it — while `onnxruntime`, the backend it defaults to and declares nothing about,
    is declared in `bakeoff`. So the `ingest` image the `Procfile` builds is exactly this
    state: the wrapper imports and nothing can run under it.

    A probe that asked only about the wrapper would answer `True` here, the IMAGE route would
    be offered, and a student would be shown an image type in the composer whose parse raises
    `ImportError` from inside the library. That is the rejection state §7.6 says should not
    exist, reached through the one door an import probe was supposed to close.
    """
    without_packages(monkeypatch, frozenset({"onnxruntime"}))

    assert not RapidOcrEngine().available()


def test_no_wrapper_means_no_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other half, so the probe cannot be satisfied by the backend alone."""
    without_packages(monkeypatch, frozenset({"rapidocr"}))

    assert not RapidOcrEngine().available()


# ------------------------------------------------------------------ the real engine ---

real_engine = pytest.mark.skipif(
    not RapidOcrEngine().available(),
    reason="the bakeoff group is not installed; rapidocr has no inference backend here",
)


@pytest.fixture(scope="module")
def engine() -> RapidOcrEngine:
    """One engine for the module: an ONNX session loads weights on construction."""
    return RapidOcrEngine()


@real_engine
def test_the_engine_reads_a_rendered_page(engine: RapidOcrEngine) -> None:
    document = engine.recognise(render_pages(born_digital_pdf(LINES)), language="en")

    assert "Cell Structure" in document.text
    assert not document.born_digital


@real_engine
def test_every_recognised_line_carries_a_confidence(engine: RapidOcrEngine) -> None:
    """§10.3.3 gate 1's input. An engine that reported none would leave the flag unraisable,
    and a fabricated one would make a real cost model a fiction."""
    document = engine.recognise(render_pages(born_digital_pdf(LINES)), language="en")
    page = document.pages[0]

    assert page.confidence is not None
    assert 0.0 <= page.confidence <= 1.0
    assert all(block.confidence is not None for block in page.blocks)


@real_engine
def test_a_recognised_rectangle_lands_in_the_right_part_of_the_page(
    engine: RapidOcrEngine,
) -> None:
    """The pixel-to-fraction transform, end to end against a real engine.

    The fixture draws its first line near the top of the page, so its rectangle must sit in
    the top tenth — a vertical flip that was wrong would put it in the bottom tenth, which is
    the failure mode that reads as a wrong paragraph rather than as a bug.
    """
    document = engine.recognise(render_pages(born_digital_pdf(LINES)), language="en")
    first = document.pages[0].blocks[0]

    assert first.bbox is not None
    assert first.bbox.top < 0.15
    assert 0.0 <= first.bbox.left < 0.2
    assert 0.0 <= first.bbox.top + first.bbox.height <= 1.0


@real_engine
def test_a_page_with_nothing_on_it_is_empty_rather_than_missing(
    engine: RapidOcrEngine,
) -> None:
    """A page with no recognised text is a `sparse_page` flag on a page that exists.

    Dropping it would make it indistinguishable from a page nobody scanned.
    """
    document = engine.recognise(render_pages(imageless_pdf(1)))

    assert len(document.pages) == 1
    assert document.pages[0].blocks == ()


@real_engine
def test_the_parser_adapter_routes_a_pdf_and_an_image_alike(engine: RapidOcrEngine) -> None:
    """The route resolves to one protocol; rendering is what the adapter adds."""
    parser = OcrParser(engine)

    assert "Cell Structure" in parser.parse(born_digital_pdf(LINES), language="en").text
    assert parser.parse(png(width=200, height=80), language="en").engine == engine.name
