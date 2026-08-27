"""Rectangle-addressed provenance: the coordinate transform a highlight depends on
(§10.4, §32.38).

**`EULEN_UX_BLUEPRINT.md` §6.2 promises the passage, not just a title — "exactly where the
claim came from".** That promise resolves, at the far end, to a rectangle drawn over a
rendered page. Between the parser's output and that rectangle sit three coordinate
questions §10.4 names explicitly as "cheap up front and expensive later", and this module
is where all three are answered once:

1. **`/Rotate`.** A page may declare a rotation of 90, 180 or 270 degrees. Parsers report
   boxes in the *unrotated* content space, and viewers render the rotated page — so a box
   that is correct in the file is drawn in the wrong place on screen, and by an amount that
   looks like a plausible layout rather than an obvious bug.
2. **`CropBox` versus `MediaBox`.** The visible page is the `CropBox`, and the coordinate
   origin is the `MediaBox`'s. A document whose `CropBox` is inset — every trimmed print
   edition — puts every box off by the inset, uniformly, in a way that is invisible on the
   first page anyone checks if that page happens to be untrimmed.
3. **PDF points versus the viewer's fractions.** `@anaralabs/lector`'s `HighlightRect` is
   `{pageNumber, top, left, height, width}` in fractions of the rendered page, and PDF
   points have their origin at the **bottom** left while every browser coordinate system
   has it at the top left. Getting the flip wrong mirrors a highlight vertically, which
   reads as "the citation points at the wrong paragraph" rather than as a bug in geometry.

**Stored boxes are already normalised.** `corpus_chunks.bbox` holds the output of
`normalise` — fractions of the visible, rotated page, top-left origin — so everything
downstream reads one space and no consumer has to know which parser produced a chunk or
what its page declared. That is what §10.4 means by reconciling the spaces "when OCR rather
than native parsing produced the box": an OCR engine reporting pixels on a rendered image
is a different `Box` and the same `Page`, and it arrives here in fractions like everything
else.

**Fractions rather than points, deliberately.** A stored point value is only meaningful
beside the page dimensions that produced it, so a renderer at any other zoom, or a client
that re-rendered the page at a different DPI, would need those dimensions to use it. A
fraction is meaningful on its own, survives every re-render, and is exactly the shape the
frontend counterpart consumes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

ROTATIONS: Final[frozenset[int]] = frozenset({0, 90, 180, 270})
"""The rotations a PDF page may declare.

`/Rotate` is defined as a multiple of 90; anything else is a malformed page rather than a
rotation this module should try to interpret. `Page` normalises negative and over-turned
values into this set rather than refusing them, because a `-90` and a `630` are both
unambiguous and both appear in real files.
"""


class InvalidRotationError(ValueError):
    """A page declared a rotation that is not a multiple of 90.

    Refused rather than rounded. A rotation of 45 degrees is not a page orientation, and
    silently treating it as zero would put every highlight in that document somewhere
    plausible and wrong — the failure mode this whole module exists to prevent.
    """

    def __init__(self, rotation: int) -> None:
        self.rotation = rotation
        super().__init__(
            f"A page rotation of {rotation} is not a multiple of 90. `/Rotate` is defined "
            "as a quarter-turn, and a value that is not one describes no orientation."
        )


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
    """The geometry of one page, as the file declares it.

    `crop` is the visible page — the `CropBox` where one is present, the `MediaBox` where it
    is not — expressed in the same space the boxes are, which is the `MediaBox`'s origin.
    Carrying it as a `Box` rather than as a width and a height is what makes the inset
    expressible: a trimmed page's visible area does not start at `(0, 0)`.
    """

    crop: Box
    rotation: int = 0

    def __post_init__(self) -> None:
        normalised = self.rotation % 360
        if normalised not in ROTATIONS:
            raise InvalidRotationError(self.rotation)
        object.__setattr__(self, "rotation", normalised)
        object.__setattr__(self, "crop", self.crop.ordered())
        if self.crop.width <= 0 or self.crop.height <= 0:
            raise DegenerateBoxError("The page's visible area")

    @classmethod
    def of(
        cls,
        *,
        media: tuple[float, float, float, float],
        crop: tuple[float, float, float, float] | None = None,
        rotation: int = 0,
    ) -> Page:
        """A page from the two boxes a PDF actually carries.

        `crop` absent means the page is untrimmed and the `MediaBox` is what is visible,
        which is what the specification says and what most born-digital documents do. Taking
        the `MediaBox` as the fallback rather than assuming an origin at `(0, 0)` matters
        because a `MediaBox` need not start there either.
        """
        visible = crop if crop is not None else media
        return cls(crop=Box(*visible), rotation=rotation)


@dataclass(frozen=True, slots=True)
class Rect:
    """A rectangle as the client's highlighter consumes it (§10.4, §32.38).

    Fractions of the visible, rotated page with a **top-left** origin — the shape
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
    """One parser-reported box, in the space a highlight is drawn in (§10.4).

    Three transforms in a fixed order, and the order is the whole correctness argument:

    1. **Translate into the visible page**, by subtracting the crop's own origin. This is
       the `CropBox`-versus-`MediaBox` step, and doing it after the rotation would rotate an
       offset that is defined in the unrotated space.
    2. **Rotate**, mapping the unrotated content space onto what the viewer renders. A
       quarter turn exchanges the page's width and height, which is why the fractions are
       taken *after* this step against the rotated extent rather than before it.
    3. **Flip the vertical axis**, because PDF points count up from the bottom and every
       screen coordinate system counts down from the top.

    Raises `DegenerateBoxError` for a box with no area: a chunk addressed by a point is a
    chunk no highlight can be drawn for, and storing one would push the failure to the
    frontend where the file is no longer available to diagnose it.
    """
    ordered = box.ordered()
    if ordered.width <= 0 or ordered.height <= 0:
        raise DegenerateBoxError("The chunk's bounding box")

    # 1. Into the visible page's own coordinates.
    x0 = ordered.x0 - page.crop.x0
    y0 = ordered.y0 - page.crop.y0
    x1 = ordered.x1 - page.crop.x0
    y1 = ordered.y1 - page.crop.y0
    width = page.crop.width
    height = page.crop.height

    # 2. Rotate. Each branch maps the unrotated (x, y) onto the rendered page's axes; the
    # extents swap on a quarter turn, which is what `rendered_*` below carries forward.
    if page.rotation == 90:
        x0, y0, x1, y1 = height - y1, x0, height - y0, x1
        rendered_width, rendered_height = height, width
    elif page.rotation == 180:
        x0, y0, x1, y1 = width - x1, height - y1, width - x0, height - y0
        rendered_width, rendered_height = width, height
    elif page.rotation == 270:
        x0, y0, x1, y1 = y0, width - x1, y1, width - x0
        rendered_width, rendered_height = height, width
    else:
        rendered_width, rendered_height = width, height

    # 3. Fractions, with the vertical axis flipped. `y1` is the box's upper edge in PDF
    # space, so it becomes the *top* on screen.
    left = _clamp(x0 / rendered_width)
    right = _clamp(x1 / rendered_width)
    top = _clamp((rendered_height - y1) / rendered_height)
    bottom = _clamp((rendered_height - y0) / rendered_height)
    return Rect(top=top, left=left, width=right - left, height=bottom - top)


def denormalise(rect: Rect, page: Page) -> Box:
    """The inverse of `normalise`, back into the page's own points.

    **The round trip is what makes the transform testable rather than merely plausible.**
    §10.4 lists rotation and the crop offset as caveats to settle in a coordinate prototype;
    a prototype that only converts one way can be wrong in a way no test detects, because
    both directions of a wrong transform agree with each other. `tests/eulen/knowledge/
    test_geometry.py` runs a rotated page and a `CropBox`-offset page through both.

    Exact only up to the clamping in `normalise`: a box that lay partly outside the visible
    page comes back clipped to it, which is the same information a viewer would have drawn.
    """
    width = page.crop.width
    height = page.crop.height
    rendered_width, rendered_height = (
        (height, width) if page.rotation in (90, 270) else (width, height)
    )

    # Undo step 3: fractions back to points, top-left origin back to bottom-left.
    x0 = rect.left * rendered_width
    x1 = (rect.left + rect.width) * rendered_width
    y1 = rendered_height - rect.top * rendered_height
    y0 = rendered_height - (rect.top + rect.height) * rendered_height

    # Undo step 2.
    if page.rotation == 90:
        x0, y0, x1, y1 = y0, height - x1, y1, height - x0
    elif page.rotation == 180:
        x0, y0, x1, y1 = width - x1, height - y1, width - x0, height - y0
    elif page.rotation == 270:
        x0, y0, x1, y1 = width - y1, x0, width - y0, x1

    # Undo step 1.
    return Box(
        x0=x0 + page.crop.x0,
        y0=y0 + page.crop.y0,
        x1=x1 + page.crop.x0,
        y1=y1 + page.crop.y0,
    ).ordered()


__all__ = [
    "ROTATIONS",
    "Box",
    "DegenerateBoxError",
    "InvalidRotationError",
    "Page",
    "Rect",
    "denormalise",
    "normalise",
]
