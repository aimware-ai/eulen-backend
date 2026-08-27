"""Phase 7's bbox verification item: a rectangle survives the coordinate transform,
including a rotated page and a `CropBox`-offset page (§10.4, §32.38).

**The round trip is the test that matters.** A transform can be wrong in a way no
one-directional check detects, because both directions of a wrong transform agree with each
other — so every case here converts a box to a `Rect` and back, and asserts it returns to
where it started. §10.4 names rotation, the crop offset and the OCR-versus-native
coordinate space as caveats that are "cheap up front and expensive later"; this is the
cheap part, spent.
"""

from __future__ import annotations

import pytest

from eulen.knowledge.geometry import (
    Box,
    DegenerateBoxError,
    InvalidRotationError,
    Page,
    Rect,
    denormalise,
    normalise,
)

LETTER = (0.0, 0.0, 612.0, 792.0)
"""A US Letter `MediaBox` in PDF points — the untrimmed case."""

TRIMMED = (36.0, 54.0, 576.0, 738.0)
"""A `CropBox` inset from the same `MediaBox`: every trimmed print edition."""


def close(left: float, right: float, tolerance: float = 1e-6) -> bool:
    return abs(left - right) <= tolerance


def same(one: Box, other: Box, tolerance: float = 1e-6) -> bool:
    return all(
        close(getattr(one, name), getattr(other, name), tolerance)
        for name in ("x0", "y0", "x1", "y1")
    )


# ------------------------------------------------------------------ the basic case ---


def test_the_origin_flips_from_bottom_left_to_top_left() -> None:
    """PDF points count up from the bottom; every screen coordinate system counts down
    from the top. Getting this wrong mirrors a highlight vertically, which reads as "the
    citation points at the wrong paragraph" rather than as a bug in geometry."""
    page = Page.of(media=LETTER)
    # A box in the top eighth of the page: y from 693 to 792 of 792.
    rect = normalise(Box(x0=0.0, y0=693.0, x1=612.0, y1=792.0), page)

    assert close(rect.top, 0.0)
    assert close(rect.height, 99.0 / 792.0)


def test_a_box_is_expressed_as_fractions_of_the_page() -> None:
    """Fractions rather than points, so a client rendering at any zoom can use it without
    also holding the page dimensions that produced it."""
    rect = normalise(Box(x0=153.0, y0=396.0, x1=459.0, y1=594.0), Page.of(media=LETTER))

    assert close(rect.left, 0.25)
    assert close(rect.width, 0.5)
    assert close(rect.top, 0.25)
    assert close(rect.height, 0.25)


def test_corners_reported_backwards_are_the_same_rectangle() -> None:
    """Parsers differ on whether `(x0, y0)` is the lower-left corner or merely the first
    one encountered, and a box described backwards is not an error."""
    page = Page.of(media=LETTER)
    forwards = normalise(Box(x0=100.0, y0=200.0, x1=300.0, y1=400.0), page)
    backwards = normalise(Box(x0=300.0, y0=400.0, x1=100.0, y1=200.0), page)

    assert forwards == backwards


# --------------------------------------------------------- the two named caveats ---


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_a_box_round_trips_through_every_rotation(rotation: int) -> None:
    """§10.4's `/Rotate` caveat. A parser reports boxes in the *unrotated* content space
    and a viewer renders the rotated page, so a box correct in the file is drawn in the
    wrong place on screen — by an amount that looks like a plausible layout."""
    page = Page.of(media=LETTER, rotation=rotation)
    box = Box(x0=100.0, y0=200.0, x1=300.0, y1=400.0)

    assert same(denormalise(normalise(box, page), page), box)


def test_a_box_round_trips_through_a_cropbox_offset_page() -> None:
    """§10.4's `CropBox`-versus-`MediaBox` caveat. The visible page is the `CropBox` and
    the origin is the `MediaBox`'s, so an inset page puts every box off by the inset —
    uniformly, and invisibly on the first page anyone checks if that page is untrimmed."""
    page = Page.of(media=LETTER, crop=TRIMMED)
    box = Box(x0=100.0, y0=200.0, x1=300.0, y1=400.0)

    assert same(denormalise(normalise(box, page), page), box)


def test_a_box_round_trips_through_rotation_and_a_crop_offset_together() -> None:
    """The two caveats interact, and the order they are applied in is the correctness
    argument: translating after rotating would rotate an offset defined in the unrotated
    space."""
    page = Page.of(media=LETTER, crop=TRIMMED, rotation=270)
    box = Box(x0=120.0, y0=240.0, x1=320.0, y1=440.0)

    assert same(denormalise(normalise(box, page), page), box)


def test_the_crop_offset_is_visible_in_the_result() -> None:
    """A regression check with teeth: on a trimmed page, a box at the `CropBox`'s own
    lower-left corner is at the *bottom left of the visible page*, not inset from it.

    Without the translation it would land at a fraction of the way in, which is exactly the
    "plausible and wrong" failure this module exists to prevent.
    """
    page = Page.of(media=LETTER, crop=TRIMMED)
    rect = normalise(Box(x0=36.0, y0=54.0, x1=136.0, y1=154.0), page)

    assert close(rect.left, 0.0)
    assert close(rect.top + rect.height, 1.0)


def test_a_quarter_turn_swaps_the_page_extents() -> None:
    """A rotated page is rendered with its width and height exchanged, so the fractions are
    taken against the rotated extent — a box the full width of an unrotated page is the full
    *height* of one turned ninety degrees."""
    page = Page.of(media=LETTER, rotation=90)
    rect = normalise(Box(x0=0.0, y0=0.0, x1=612.0, y1=79.2), page)

    assert close(rect.height, 1.0)
    assert close(rect.width, 79.2 / 792.0)


# ------------------------------------------------------------------- what is refused ---


def test_a_rotation_that_is_not_a_quarter_turn_is_refused() -> None:
    """Refused rather than rounded: silently treating 45 degrees as zero would put every
    highlight in that document somewhere plausible and wrong."""
    with pytest.raises(InvalidRotationError):
        Page.of(media=LETTER, rotation=45)


@pytest.mark.parametrize("rotation", [-90, 360, 630])
def test_over_turned_and_negative_rotations_are_normalised(rotation: int) -> None:
    """Both appear in real files and both are unambiguous."""
    assert Page.of(media=LETTER, rotation=rotation).rotation in (0, 90, 180, 270)


def test_a_box_with_no_area_is_refused() -> None:
    """A chunk addressed by a point is a chunk no highlight can be drawn for, and finding
    that out here is finding it out before it is stored."""
    with pytest.raises(DegenerateBoxError):
        normalise(Box(x0=100.0, y0=200.0, x1=100.0, y1=400.0), Page.of(media=LETTER))


def test_a_page_with_no_area_is_refused() -> None:
    with pytest.raises(DegenerateBoxError):
        Page.of(media=(0.0, 0.0, 0.0, 792.0))


def test_a_box_outside_the_visible_page_is_clamped_rather_than_reported() -> None:
    """Parsers occasionally report a box a fraction of a point outside the crop, and a
    highlight at `-0.0004` is a rendering artefact rather than information."""
    rect = normalise(Box(x0=-10.0, y0=-10.0, x1=700.0, y1=900.0), Page.of(media=LETTER))

    assert (rect.left, rect.top) == (0.0, 0.0)
    assert close(rect.width, 1.0) and close(rect.height, 1.0)


# ------------------------------------------------------------------------ storage ---


def test_a_rect_round_trips_through_the_stored_json_shape() -> None:
    """`corpus_chunks.bbox` holds exactly this object, and the client's `HighlightRect`
    reads exactly these four keys."""
    rect = Rect(top=0.25, left=0.1, width=0.5, height=0.2)

    assert Rect.from_json(rect.as_json()) == rect
    assert set(rect.as_json()) == {"top", "left", "width", "height"}
