"""The OCR lane's shared half: rasterising pages, and an engine's pixels as fractions (§4.3,
§7.6, §7.7, §10.3.2, §10.3.3, §10.3.4, §10.4).

**Rendering happens once and serves two purposes.** A scanned page has to become pixels for
an OCR engine, and §4.3's `page/` prefix retains rendered page images "for citation
highlighting (§10.12)" — the same image. Rendering twice would double the most expensive
non-model step in the pipeline, so `render_pages` produces both and `pipeline.py` decides
what to keep.

**Coordinates come back in image pixels and leave in fractions.** §10.4 names "reconciling
coordinate spaces when OCR rather than native parsing produced the box" as a caveat that is
cheap up front and expensive later; `rect_from_polygon` is where it is paid. An OCR box is a
polygon in pixels on the *rendered* page — already cropped, already rotated, top-left origin
— so its `Page` is the image extent with no rotation, and only the vertical flip separates it
from `geometry.Box`. Everything downstream then reads one space regardless of which engine
produced a chunk.

**It sits beside the protocol because every engine shares it (B11).** `parsers.py`'s
`OcrEngine` is the one contract an engine implements; rendering and box conversion are not
engine behaviour, so they live here, outside the `document-engines` contract's module list.
The local engine (`ocr.py`) and the hosted one (`azure_ocr.py`) call this module rather than
each other, which is what makes the two interchangeable.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Sequence
from typing import Any, Final

from eulen.knowledge.geometry import Box, DegenerateBoxError, Page, Rect, normalise
from eulen.knowledge.ingestion.parsers import DocumentParseError, PageImage
from eulen.knowledge.pdfium import PDFIUM_LOCK

logger = logging.getLogger(__name__)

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
cost side — a render at this value takes about 190 ms a page
(`docs/evaluations/tessera/EVALUATION.md`, E4) — and the service's own limit, 10,000 pixels a
side (`azure_ocr.MAXIMUM_SIDE_PIXELS`), which neither value approaches. Raising it is a
re-run of the acceptance gate over pages this function rendered, and it re-reads every
checkpointed page, whose key is the digest of the exact PNG the engine was shown
(`checkpoint.page_key`).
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
    "RENDER_DPI",
    "PageRenderError",
    "rect_from_polygon",
    "register_heif",
    "render_pages",
    "single_image",
]
