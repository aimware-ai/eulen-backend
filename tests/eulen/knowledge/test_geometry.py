"""Phase 7's bbox verification item: a reader's box becomes the rectangle a highlight is drawn
as (§10.4, §32.38).

That both readers measure the page as it is shown, turned and trimmed, is checked where each one
reads: `ingestion/test_structural.py` against PDFium's own rendering, and `ingestion/test_ocr.py`.
"""

from __future__ import annotations

import pytest

from eulen.knowledge.geometry import Box, DegenerateBoxError, Page, Rect, normalise

LETTER = Page(width=612.0, height=792.0)
"""A US Letter page in PDF points."""


def close(left: float, right: float, tolerance: float = 1e-6) -> bool:
    return abs(left - right) <= tolerance


# ------------------------------------------------------------------ the basic case ---


def test_the_origin_flips_from_bottom_left_to_top_left() -> None:
    """PDF points count up from the bottom; every screen coordinate system counts down
    from the top. Getting this wrong mirrors a highlight vertically, which reads as "the
    citation points at the wrong paragraph" rather than as a bug in geometry."""
    # A box in the top eighth of the page: y from 693 to 792 of 792.
    rect = normalise(Box(x0=0.0, y0=693.0, x1=612.0, y1=792.0), LETTER)

    assert close(rect.top, 0.0)
    assert close(rect.height, 99.0 / 792.0)


def test_a_box_is_expressed_as_fractions_of_the_page() -> None:
    """Fractions rather than points, so a client rendering at any zoom can use it without
    also holding the page dimensions that produced it."""
    rect = normalise(Box(x0=153.0, y0=396.0, x1=459.0, y1=594.0), LETTER)

    assert close(rect.left, 0.25)
    assert close(rect.width, 0.5)
    assert close(rect.top, 0.25)
    assert close(rect.height, 0.25)


def test_corners_reported_backwards_are_the_same_rectangle() -> None:
    """Parsers differ on whether `(x0, y0)` is the lower-left corner or merely the first
    one encountered, and a box described backwards is not an error."""
    forwards = normalise(Box(x0=100.0, y0=200.0, x1=300.0, y1=400.0), LETTER)
    backwards = normalise(Box(x0=300.0, y0=400.0, x1=100.0, y1=200.0), LETTER)

    assert forwards == backwards


# ------------------------------------------------------------------- what is refused ---


def test_a_box_with_no_area_is_refused() -> None:
    """A chunk addressed by a point is a chunk no highlight can be drawn for, and finding
    that out here is finding it out before it is stored."""
    with pytest.raises(DegenerateBoxError):
        normalise(Box(x0=100.0, y0=200.0, x1=100.0, y1=400.0), LETTER)


def test_a_page_with_no_area_is_refused() -> None:
    with pytest.raises(DegenerateBoxError):
        Page(width=0.0, height=792.0)


def test_a_box_outside_the_visible_page_is_clamped_rather_than_reported() -> None:
    """Parsers occasionally report a box a fraction of a point outside the crop, and a
    highlight at `-0.0004` is a rendering artefact rather than information."""
    rect = normalise(Box(x0=-10.0, y0=-10.0, x1=700.0, y1=900.0), LETTER)

    assert (rect.left, rect.top) == (0.0, 0.0)
    assert close(rect.width, 1.0) and close(rect.height, 1.0)


# ------------------------------------------------------------------------ storage ---


def test_a_rect_round_trips_through_the_stored_json_shape() -> None:
    """`corpus_chunks.bbox` holds exactly this object, and the client's `HighlightRect`
    reads exactly these four keys."""
    rect = Rect(top=0.25, left=0.1, width=0.5, height=0.2)

    assert Rect.from_json(rect.as_json()) == rect
    assert set(rect.as_json()) == {"top", "left", "width", "height"}
