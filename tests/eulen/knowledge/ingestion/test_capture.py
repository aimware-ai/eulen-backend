"""The production capture-quality standard (§7.6, §33.1 item 1).

**What is asserted here is the standard's behaviour, not the numbers behind it.** The
thresholds come from `tools/ocr_capture_quality.py`'s measured curves
(`eval/ocr/capture-quality-v1/report.json`); a test that hard-coded 0.75 or 1,600 would have to
be edited every time a curve was re-measured, and would then be asserting a constant rather than
a rule. So every case below is built *relative to its own floor* — a page at the resolution
floor and one beneath it — and the properties that make the standard trustworthy are what is
held: a clean page passes, each named defect is caught, a lossless format is not punished for
compressing, orientation is read, and an undecodable upload is a verdict rather than a crash.
"""

from __future__ import annotations

import io
from typing import Any

from PIL import Image, ImageDraw, ImageFilter

from eulen.knowledge.ingestion import capture

WHITE = 255


def _page(
    width: int,
    height: int,
    *,
    bars: int = 12,
    bar_height: int = 4,
    ink: int = 0,
    blur: float = 0.0,
    gradient: bool = False,
    fmt: str = "PNG",
    quality: int = 95,
    orientation: int | None = None,
) -> bytes:
    """A synthetic page: thin dark ruled lines on white, the shape a text page measures as.

    Thin lines and a white ground, because a real page is mostly white — a fixture that filled
    half the frame would be a page of solid ink, which is not the shape any threshold here is
    about. `ink` sets how dark the lines are, so a washed-out page can be produced by drawing
    them almost white. `gradient` replaces the ruled lines with a smooth full-range ramp, which
    is the limit an out-of-focus edge approaches: high contrast, no high-frequency detail.
    """
    if gradient:
        image = Image.linear_gradient("L").resize((width, height))
    else:
        image = Image.new("L", (width, height), WHITE)
        draw = ImageDraw.Draw(image)
        spacing = max(bar_height + 1, height // (bars + 1))
        for index in range(bars):
            top = spacing * (index + 1)
            draw.rectangle((width // 10, top, width - width // 10, top + bar_height), fill=ink)
    if blur:
        image = image.filter(ImageFilter.GaussianBlur(blur))
    # `exif` is passed only when one was asked for: handing Pillow `exif=None` sets an encoder
    # field it then tries to measure, which raises from inside the JPEG plugin.
    save: dict[str, Any] = {"format": fmt, "quality": quality}
    if orientation is not None:
        exif = Image.Exif()
        exif[0x0112] = orientation
        save["exif"] = exif
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, **save)
    return buffer.getvalue()


def _accepted_page(**overrides: Any) -> bytes:
    """A page exactly at the two size floors, so only the defect under test can fail it."""
    overrides.setdefault("width", capture.MINIMUM_SHORT_EDGE_PIXELS)
    overrides.setdefault("height", capture.MINIMUM_LONG_EDGE_PIXELS)
    return _page(**overrides)


def test_a_page_that_meets_every_floor_is_accepted() -> None:
    """The control the whole standard rests on: a clean capture is not refused.

    Without this, a floor set too high would look like a working standard while refusing every
    real page — which is the specific way a capture policy does damage rather than good.
    """
    assessment = capture.assess(_accepted_page())

    assert assessment.verdict is capture.Verdict.ACCEPT
    assert assessment.reasons == ()
    assert assessment.accepted
    assert assessment.metrics is not None
    assert assessment.metrics.long_edge == capture.MINIMUM_LONG_EDGE_PIXELS


def test_a_page_below_the_resolution_floor_is_a_retry() -> None:
    """A capture too small to read is an acquisition problem, so it is `RETRY` — re-photograph
    closer — rather than a `REJECT` no re-acquisition could fix."""
    small = _page(
        max(1, capture.MINIMUM_SHORT_EDGE_PIXELS // 2),
        max(1, capture.MINIMUM_LONG_EDGE_PIXELS // 2),
    )

    assessment = capture.assess(small)

    assert assessment.verdict is capture.Verdict.RETRY
    assert any("long edge" in reason for reason in assessment.reasons)


def test_a_capture_with_no_edge_energy_is_a_retry() -> None:
    """Blur is the defect a resolution check cannot see: a large out-of-focus capture passes
    every size floor and reads as nothing.

    A smooth full-range ramp is the limit an out-of-focus edge approaches — plenty of contrast,
    no high-frequency detail — which isolates the sharpness floor from the contrast one. A
    Gaussian blur of an ordinary ruled page is not a reliable fixture here: at these page sizes
    the edges survive well past the radius the standard was measured at.
    """
    assessment = capture.assess(_accepted_page(gradient=True))

    assert assessment.metrics is not None
    assert assessment.metrics.contrast > capture.MINIMUM_CONTRAST
    assert assessment.verdict is capture.Verdict.RETRY
    assert any("sharpness" in reason for reason in assessment.reasons)


def test_a_washed_out_page_is_a_retry() -> None:
    """A page whose ink is nearly the colour of its paper is refused before an OCR call.

    The floor is low — the measured engine reads even a very flat page — so the fixture has to be
    extreme to cross it, which is the point: the check exists to catch a blank or near-blank
    frame, not to second-guess a legible low-contrast capture.
    """
    nearly_blank = _accepted_page(ink=252)

    assert capture.measure(nearly_blank).contrast < capture.MINIMUM_CONTRAST
    assert capture.assess(nearly_blank).verdict is capture.Verdict.RETRY
    assert any("contrast" in reason for reason in capture.assess(nearly_blank).reasons)


def test_an_undecodable_upload_is_a_reject_rather_than_a_crash() -> None:
    """A corrupt upload is an ordinary input; `REJECT` is reserved for it because no
    re-acquisition helps an image nothing can open."""
    assessment = capture.assess(b"certainly not an image")

    assert assessment.verdict is capture.Verdict.REJECT
    assert assessment.metrics is None
    assert not assessment.accepted


def test_a_lossless_page_is_not_refused_for_its_compression() -> None:
    """A PNG compresses flat paper almost to nothing without losing a character.

    The bytes-per-pixel floor is a lossy-format signal, and applying it to a lossless page would
    refuse the captures that are safest — which is exactly what the corpus's own clean PNG pages
    (0.012 bytes/pixel) demonstrate.
    """
    content = _accepted_page(fmt="PNG")

    assert capture.measure(content).format == "PNG"
    assert "PNG" not in capture.LOSSY_IMAGE_FORMATS
    assert capture.assess(content).verdict is capture.Verdict.ACCEPT


def test_a_hard_compressed_jpeg_is_a_retry() -> None:
    """A page compressed hard enough to destroy its Arabic ligatures is a page to re-capture,
    and the byte count is the only signal a decoder gives without re-encoding.

    A page-sized fixture rather than one at the resolution floors: at the smallest size the
    JPEG's own header dominates the byte count, so the ratio stops describing the compression.
    """
    content = _page(1_000, 1_400, fmt="JPEG", quality=1, blur=1.0)

    assert capture.measure(content).bytes_per_pixel < capture.MINIMUM_BYTES_PER_PIXEL
    assert "JPEG" in capture.LOSSY_IMAGE_FORMATS
    assert any("bytes/pixel" in reason for reason in capture.assess(content).reasons)


def test_the_orientation_tag_is_read_even_though_only_the_transpose_acts_on_it() -> None:
    """Orientation is the one property the standard corrects for rather than rejects on.

    A phone capture carries its rotation in EXIF; `ocr.single_image` transposes it, and this
    records the tag so the correction is visible in the metrics rather than implicit.
    """
    metrics = capture.measure(_accepted_page(orientation=6))

    assert metrics.orientation == 6


def test_an_upright_capture_reads_as_orientation_one() -> None:
    assert capture.measure(_accepted_page()).orientation == 1


def test_the_declared_format_is_reported() -> None:
    """The format is what separates a decode failure from a decode that went badly, so it has to
    be the container's own answer rather than the caller's guess."""
    assert capture.measure(_accepted_page(fmt="JPEG")).format == "JPEG"
    assert capture.measure(_accepted_page(fmt="PNG")).format == "PNG"
