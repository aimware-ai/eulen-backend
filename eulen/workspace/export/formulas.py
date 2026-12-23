"""A formula as a picture, for the exports that have no TeX of their own (§16.4).

A Writer formula is stored as the TeX it was written as (`writer_content.MathBlock`, `Run.math`).
The screen typesets it with KaTeX; a PDF and a DOCX have nothing to typeset it with, so it is
set here as SVG by `ziamath`, in pure Python and with the maths font the package carries. PDF
embeds the SVG; DOCX, which cannot hold one, embeds it rasterised as it does a chart.

**A formula that cannot be set correctly is printed as its TeX, never as a wrong formula.** The
reader turns a command it does not know into the letters of its name, and its font draws an empty
box for a character it does not have, Arabic among them. Either would put something on the page
the student did not write, so both are looked for and refused, as is TeX that does not parse.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Final
from xml.etree.ElementTree import Element

from defusedxml.ElementTree import fromstring
from ziamath.config import config
from ziamath.tex import tex2mml
from ziamath.zmath import Math

from eulen.services.diagrams import RenderedDiagram
from eulen.workspace.writer_content import DocContent, MathBlock, run_groups

logger = logging.getLogger(__name__)

TEXT_SIZE: Final = 16
"""A page's 12-point text in CSS pixels, so a formula stands at the size of the words beside it."""

_MAX_EXTENT: Final = 4_000.0
"""The widest or tallest a formula may ask to be, in CSS pixels. `\\rule{100em}{100em}` is a few
characters that would otherwise be a wall over the page, and megabytes once rasterised."""

_UNREAD_COMMAND: Final = re.compile(r"\\[A-Za-z]+")

# Every glyph as a path of its own: the default shares them through SVG 2's `<symbol>`, which the
# PDF writer does not place reliably. A setting of the library's, and this is its one user.
config.svg2 = False


@dataclass(frozen=True, slots=True)
class FormulaPicture:
    """One formula, drawn. `descent` is how far below the line of text it reaches."""

    picture: RenderedDiagram
    descent: float


type Formulas = Mapping[tuple[str, bool], FormulaPicture]
"""Each formula's picture by its TeX and whether it stands on its own line. One that is absent
could not be set, and is printed as its TeX."""


def draw_all(content: DocContent) -> dict[tuple[str, bool], FormulaPicture]:
    """Every formula `content` holds that can be set, each drawn once."""
    drawn: dict[tuple[str, bool], FormulaPicture] = {}
    for key in dict.fromkeys(_formulas(content)):
        picture = draw(key[0], display=key[1])
        if picture is not None:
            drawn[key] = picture
    return drawn


def _formulas(content: DocContent) -> Iterator[tuple[str, bool]]:
    for block in content.blocks:
        if isinstance(block, MathBlock):
            yield block.tex, True
    for runs in run_groups(content):
        for run in runs:
            if run.math:
                yield run.text, False


def draw(tex: str, *, display: bool) -> FormulaPicture | None:
    """`tex` as an SVG, or `None` where it cannot be set as what it says."""
    try:
        root: Element = fromstring(tex2mml(tex, inline=not display))
        words = "".join(root.itertext())
        if _UNREAD_COMMAND.search(words) is not None:
            return None
        formula = Math(root, size=TEXT_SIZE)
        if any(not formula.font.glyphindex(char) for char in words if not char.isspace()):
            return None
        width, height = formula.getsize()
        if not 0 < width <= _MAX_EXTENT or not 0 < height <= _MAX_EXTENT:
            return None
        svg = formula.svgxml()
        # The drawing's own box, which is a little larger than the size asked for above.
        box = [float(value) for value in svg.attrib["viewBox"].split()]
        data = formula.svg().encode("utf-8")
    except Exception as error:
        # The reader and the typesetter each report TeX they cannot follow with whichever error
        # they ran into, and what a student typed must cost them the picture, not the export.
        logger.info("a formula could not be set", extra={"reason": type(error).__name__})
        return None
    _, top, box_width, box_height = box
    return FormulaPicture(
        picture=RenderedDiagram(
            data=data, media_type="image/svg+xml", width=box_width, height=box_height
        ),
        descent=max(0.0, top + box_height),
    )


def with_picture(formula: FormulaPicture, picture: RenderedDiagram) -> FormulaPicture:
    """`formula` drawn as `picture`: the same formula, rasterised."""
    return replace(formula, picture=picture)


__all__ = ["FormulaPicture", "Formulas", "draw", "draw_all", "with_picture"]
