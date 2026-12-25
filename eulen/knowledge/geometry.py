"""Rectangle-addressed provenance: where on its page a passage is (§10.4, §32.38).

**`EULEN_UX_BLUEPRINT.md` §6.2 promises the passage, not just a title — "exactly where the
claim came from".** That promise resolves, at the far end, to a rectangle drawn over a
rendered page, and this module is the one place a reader's box becomes that rectangle.

**A box is measured on the page as it is shown.** A page may declare a quarter turn
(`/Rotate`) or a `CropBox` inset from its `MediaBox`, and a box measured on any other page is
drawn in the wrong place by an amount that looks like a plausible layout rather than an
obvious bug. Both readers measure the turned and trimmed page — Docling in points
(`ingestion.structural`), an OCR engine in the pixels of the rendered image
(`ingestion.render`) — so what is left to reconcile is the axis and the scale:
`@anaralabs/lector`'s `HighlightRect` is `{pageNumber, top, left, height, width}` in fractions
of the rendered page, and PDF points have their origin at the **bottom** left while every
browser coordinate system has it at the top left. Getting the flip wrong mirrors a highlight
vertically, which reads as "the citation points at the wrong paragraph" rather than as a bug
in geometry.

**Stored boxes are already normalised.** `corpus_chunks.bbox` holds the output of
`normalise` — fractions of the visible page, top-left origin — so everything downstream reads
one space and no consumer has to know which reader produced a chunk.

**Fractions rather than points, deliberately.** A stored point value is only meaningful
beside the page dimensions that produced it, so a renderer at any other zoom, or a client
that re-rendered the page at a different DPI, would need those dimensions to use it. A
fraction is meaningful on its own, survives every re-render, and is exactly the shape the
frontend counterpart consumes.
"""

from __future__ import annotations

from dataclasses import dataclass


class DegenerateBoxError(ValueError):
    """A box has no area, or a page has none.

    A zero-width page cannot be divided into fractions, and a zero-area box addresses a
    point rather than a passage. Both mean the parse stage produced something the citation
    layer cannot render, and finding out here is finding out before it is stored.
    """

    def __init__(self, what: str) -> None:
        super().__init__(f"{what} has no area, so it cannot address a passage.")


@dataclass(frozen=True, slots=True)
class Box:
    """A rectangle in the page's own content space, in PDF points.

    Bottom-left origin, matching the PDF coordinate system a parser reports in. `y0` is the
    *lower* edge and `y1` the upper, so `y1 > y0` — the opposite of every screen coordinate
    system, which is precisely why the conversion is a named function rather than four
    subtractions at each call site.
    """

    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    def ordered(self) -> Box:
        """The same rectangle with its corners the right way round.

        Parsers differ on whether they report `(x0, y0)` as the lower-left corner or merely
        as the first corner they encountered, and a box with `x1 < x0` is the same rectangle
        described backwards rather than an error. Normalising here means every function
        below can assume ordering instead of re-checking it.
        """
        return Box(
            x0=min(self.x0, self.x1),
            y0=min(self.y0, self.y1),
            x1=max(self.x0, self.x1),
            y1=max(self.y0, self.y1),
        )


@dataclass(frozen=True, slots=True)
class Page:
    """The size of the visible page a box was measured on, in the box's own units."""

    width: float
    height: float

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise DegenerateBoxError("The page's visible area")


@dataclass(frozen=True, slots=True)
class Rect:
    """A rectangle as the client's highlighter consumes it (§10.4, §32.38).

    Fractions of the visible page with a **top-left** origin — the shape
    `@anaralabs/lector`'s `HighlightRect` takes, minus its page number, which
    `corpus_chunks.page` already carries.

    Every value is clamped into `[0, 1]`: a parser occasionally reports a box a fraction of
    a point outside the crop, and a highlight at `-0.0004` is a rendering artefact rather
    than information. Clamping is the one lossy step here and it is bounded by construction.
    """

    top: float
    left: float
    width: float
    height: float

    def as_json(self) -> dict[str, float]:
        """The `jsonb` shape `corpus_chunks.bbox` stores."""
        return {"top": self.top, "left": self.left, "width": self.width, "height": self.height}

    @classmethod
    def from_json(cls, stored: dict[str, float]) -> Rect:
        """A stored rectangle, read back."""
        return cls(
            top=stored["top"],
            left=stored["left"],
            width=stored["width"],
            height=stored["height"],
        )


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def normalise(box: Box, page: Page) -> Rect:
    """One reader's box, in the space a highlight is drawn in (§10.4).

    Raises `DegenerateBoxError` for a box with no area: a chunk addressed by a point is a
    chunk no highlight can be drawn for, and storing one would push the failure to the
    frontend where the file is no longer available to diagnose it.
    """
    ordered = box.ordered()
    if ordered.width <= 0 or ordered.height <= 0:
        raise DegenerateBoxError("The chunk's bounding box")
    left = _clamp(ordered.x0 / page.width)
    right = _clamp(ordered.x1 / page.width)
    # `y1` is the box's upper edge in PDF space, so it becomes the *top* on screen.
    top = _clamp((page.height - ordered.y1) / page.height)
    bottom = _clamp((page.height - ordered.y0) / page.height)
    return Rect(top=top, left=left, width=right - left, height=bottom - top)


__all__ = [
    "Box",
    "DegenerateBoxError",
    "Page",
    "Rect",
    "normalise",
]
