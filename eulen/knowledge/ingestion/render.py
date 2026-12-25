"""The OCR lane's shared half: rasterising pages, and an engine's pixels as fractions (§4.3,
§7.6, §7.7, §10.3.2, §10.3.3, §10.3.4, §10.4).

**Rendering happens once and serves two purposes.** A scanned page has to become pixels for
an OCR engine, and §4.3's `page/` prefix retains rendered page images "for citation
highlighting (§10.12)" — the same image. Rendering twice would double the most expensive
non-model step in the pipeline, so `render_pages` produces both and its caller decides what
to keep.

**Coordinates come back in image pixels and leave in fractions.** §10.4 names "reconciling
coordinate spaces when OCR rather than native parsing produced the box" as a caveat that is
cheap up front and expensive later; `rect_from_polygon` is where it is paid. An OCR box is a
polygon in pixels on the *rendered* page — already cropped, already rotated, top-left origin
— so its `Page` is the image's extent, and only the vertical flip separates it from
`geometry.Box`. Everything downstream then reads one space regardless of which engine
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
import math
from collections.abc import Sequence
from typing import Any, Final

from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat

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
"""The most pixels a page image has, whatever size the page declares.

A page can declare a `MediaBox` of any size, and drawing it at 200 DPI would allocate a bitmap
sized by the file. One past this is drawn smaller, never skipped: an A0 poster, 62 megapixels at
200 DPI, is read at 160. An uploaded picture is shrunk to it as well.
"""

MAXIMUM_IMAGE_PIXELS: Final = 70_000_000
"""The most pixels an uploaded picture may declare and still be opened.

A picture is decoded whole, at up to four bytes a pixel, before it can be shrunk, and a few
kilobytes of compressed PNG can declare hundreds of megabytes. Above an A0 scan at 200 DPI and
the 48 megapixels of a phone's largest common photograph.
"""

_UNREADABLE: Final = (
    EOFError,
    OSError,
    RuntimeError,
    SyntaxError,
    ValueError,
    Image.DecompressionBombError,
)
"""What Pillow and its HEIF plugin raise over a damaged picture. The bytes are in memory, so an
`OSError` is about them too."""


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

    PDFium is not thread-safe, and the book library and exports call this from worker threads
    (`knowledge/pdfium.py`). An upload's pages are drawn by `apart.render`.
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
            try:
                page = document[number - 1]
            except pdfium.PdfiumError:
                logger.warning(
                    "A page was skipped because it could not be opened",
                    extra={"ingestion_page": number},
                )
                continue
            width, height = page.get_width(), page.get_height()
            fitted = min(scale, math.sqrt(MAXIMUM_RENDER_PIXELS / max(width * height, 1.0)))
            if not min(width * fitted, height * fitted) >= 1:
                logger.warning(
                    "A page was skipped because its rendered size is not a page",
                    extra={"ingestion_page": number},
                )
                continue
            image = page.render(scale=fitted).to_pil()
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
    page = Page(width=float(image.width), height=float(image.height))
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


def open_image(data: bytes) -> Image.Image:
    """An uploaded picture, not yet decoded: opening reads the header alone, and a picture that
    declares more pixels than may be decoded is refused there."""
    register_heif()
    try:
        opened = Image.open(io.BytesIO(data))
    except _UNREADABLE as error:
        raise PageRenderError(f"the image could not be decoded ({type(error).__name__})") from (
            error
        )
    if opened.width * opened.height > MAXIMUM_IMAGE_PIXELS:
        raise PageRenderError("the image is larger than any page")
    return opened


def _paper(drawn: Image.Image) -> str:
    """The colour an `RGBA` picture is read on: black where what meets its clear ground is light, as
    in notes exported from a dark theme, and white otherwise. A shape's own filling is not asked:
    what is written inside it is read against it, and a chart of white boxes still has dark labels
    beside them."""
    seen = drawn.getchannel("A")
    clear = seen.point([255] + [0] * 255)
    meeting = ImageChops.darker(clear.filter(ImageFilter.MaxFilter(3)), seen)
    light = ImageStat.Stat(ImageChops.multiply(drawn.convert("L"), meeting)).sum[0]
    return "black" if 3 * light > 2 * ImageStat.Stat(meeting).sum[0] else "white"


def as_seen(opened: Image.Image) -> Image.Image:
    """The picture as a person sees it: upright, on paper its ink shows on, and nothing but its
    pixels.

    Two forms would otherwise come out blank. Ink on a transparent ground turns black on black,
    and a scan of sixteen bits a pixel is cut off at white, once either is read as plain RGB.
    """
    try:
        ImageOps.exif_transpose(opened, in_place=True)
        if opened.mode == "I;16":
            opened = opened.point(lambda level: level / 256).convert("L")
        if opened.has_transparency_data and opened.mode != "RGBA":
            opened = opened.convert("RGBA")
        # A fresh image, so no `info` (EXIF, GPS, device) survives onto the bytes uploaded.
        clear = opened.mode == "RGBA"
        page = Image.new("RGB", opened.size, _paper(opened) if clear else "white")
        page.paste(opened, mask=opened if clear else None)
    except _UNREADABLE as error:
        raise PageRenderError(f"the image could not be decoded ({type(error).__name__})") from (
            error
        )
    return page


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
    image = as_seen(open_image(data))
    fit = math.sqrt(MAXIMUM_RENDER_PIXELS / (image.width * image.height))
    if fit < 1:
        image.thumbnail((image.width * fit, image.height * fit))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return PageImage(number=1, content=buffer.getvalue(), width=image.width, height=image.height)


__all__ = [
    "MAXIMUM_IMAGE_PIXELS",
    "MAXIMUM_RENDER_PIXELS",
    "RENDER_DPI",
    "PageRenderError",
    "as_seen",
    "open_image",
    "rect_from_polygon",
    "register_heif",
    "render_pages",
    "single_image",
]
