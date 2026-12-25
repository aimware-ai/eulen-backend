"""Explicit bidi properties for DOCX, XLSX and PPTX (§16.4, §22.1).

**None of the three Office writers shapes Arabic correctly by default.** Each emits
markup, and RTL requires an explicit property the writer does not set on its own:
`w:bidi` on a paragraph and `w:rtl` on a run for DOCX, `sheetView.rightToLeft` for XLSX,
and a paragraph's `rtl` attribute for PPTX. This module is the one place each is set, so
every renderer calls one function per format rather than re-deriving the XML.

**Direction is decided per span, not per document.** A document has no declared
language column (`Document` carries none — Writer content mixes languages freely), so
whether one run, cell or paragraph is Arabic is read from its own text.

**Read the way every platform reads it: the first strong character (§22.1).** UAX #9's
paragraph rules P2 and P3 take a paragraph's direction from its first strong character —
the rule behind HTML's `dir="auto"`, Word's automatic direction and a browser's own
default — because a paragraph is written in one language and quotes another. The
heuristic §10.5 uses to choose a *stemmer* is a different question and answers a different
one: "does any of this text contain Arabic" is right for indexing and wrong for layout,
where one Arabic word inside an English sentence — the ordinary bilingual sentence —
reversed the whole paragraph, and one Arabic comment in an English workbook turned every
cell on the sheet right-to-left. A text with no strong character at all (digits, a URL, an
empty cell) is left alone, which is P3's default too.
"""

from __future__ import annotations

import unicodedata
from typing import Any, Final

from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph as DocxParagraph
from docx.text.run import Run as DocxRun
from pptx.text.text import _Paragraph as PptxParagraph

_RIGHT_TO_LEFT: Final = frozenset({"AL", "R"})
"""Unicode bidi classes that are strong and right-to-left: Arabic and Hebrew."""

_LEFT_TO_RIGHT: Final = "L"
"""The class of a strong left-to-right character, which settles the question once reached."""


def is_rtl(text: str) -> bool:
    """Whether `text` — a paragraph, a run, a cell — should be set right-to-left.

    The first character whose bidi class is strong decides, and nothing else: not a count, not
    a share, not a later character. A neutral or weak character (a digit, a bracket, a space,
    an Arabic-Indic numeral) is passed over because it takes its direction from its
    surroundings rather than giving one.
    """
    for character in text:
        direction = unicodedata.bidirectional(character)
        if direction in _RIGHT_TO_LEFT:
            return True
        if direction == _LEFT_TO_RIGHT:
            return False
    return False


_PARAGRAPH_PROPERTIES: Final = tuple(
    f"w:{name}"
    for name in (
        "pStyle",
        "keepNext",
        "keepLines",
        "pageBreakBefore",
        "framePr",
        "widowControl",
        "numPr",
        "suppressLineNumbers",
        "pBdr",
        "shd",
        "tabs",
        "suppressAutoHyphens",
        "kinsoku",
        "wordWrap",
        "overflowPunct",
        "topLinePunct",
        "autoSpaceDE",
        "autoSpaceDN",
        "bidi",
        "adjustRightInd",
        "snapToGrid",
        "spacing",
        "ind",
        "contextualSpacing",
        "mirrorIndents",
        "suppressOverlap",
        "jc",
        "textDirection",
        "textAlignment",
        "textboxTightWrap",
        "outlineLvl",
        "divId",
        "cnfStyle",
        "rPr",
        "sectPr",
        "pPrChange",
    )
)
"""`CT_PPr`'s children, in the order the schema requires them."""

_RUN_PROPERTIES: Final = tuple(
    f"w:{name}"
    for name in (
        "rStyle",
        "rFonts",
        "b",
        "bCs",
        "i",
        "iCs",
        "caps",
        "smallCaps",
        "strike",
        "dstrike",
        "outline",
        "shadow",
        "emboss",
        "imprint",
        "noProof",
        "snapToGrid",
        "vanish",
        "webHidden",
        "color",
        "spacing",
        "w",
        "kern",
        "position",
        "sz",
        "szCs",
        "highlight",
        "u",
        "effect",
        "bdr",
        "shd",
        "fitText",
        "vertAlign",
        "rtl",
        "cs",
        "em",
        "lang",
        "eastAsianLayout",
        "specVanish",
        "oMath",
    )
)
"""`CT_RPr`'s children, in the order the schema requires them."""


def _element_in_order(properties: Any, sequence: tuple[str, ...], name: str, element: Any) -> None:
    """Add `element` to `properties` at `name`'s place in `sequence`.

    **`w:pPr` and `w:rPr` are sequences, not sets.** Appending to the end would put `w:bCs`
    after `w:rtl` and `w:bidi` after `w:ind`, and a part whose children are out of the order its
    schema declares is a part Word may refuse to open — the file is what a student hands in,
    so "may" is enough to matter. The element goes before the first sibling the schema puts
    after it, and at the end only when nothing follows.
    """
    later = frozenset(qn(tag) for tag in sequence[sequence.index(name) + 1 :])
    successor = next((child for child in properties if child.tag in later), None)
    if successor is None:
        properties.append(element)
    else:
        successor.addprevious(element)


def apply_docx_paragraph_direction(paragraph: DocxParagraph, *, rtl: bool) -> None:
    """Set `w:bidi` on a DOCX paragraph (§16.4).

    `python-docx` exposes no higher-level property for this — the OOXML element has to
    be added directly, which is exactly the "explicit bidi properties" §16.4 warns are
    required rather than automatic.

    It moves the paragraph to the right-hand margin as well, because an unaligned paragraph
    starts from the side its direction starts at. No `w:jc` is written beside it: in such a
    paragraph `right` means the end of the line, which is the left-hand margin.
    """
    if not rtl:
        return
    paragraph_properties = paragraph._p.get_or_add_pPr()
    _element_in_order(
        paragraph_properties,
        _PARAGRAPH_PROPERTIES,
        "w:bidi",
        paragraph_properties.makeelement(qn("w:bidi"), {}),
    )


def apply_docx_run_direction(
    run: DocxRun, *, rtl: bool, bold: bool = False, italic: bool = False
) -> None:
    """Set `w:rtl` on a DOCX run, and the complex-script emphasis beside it.

    A run's `w:b`/`w:i` govern its Latin-script text; OOXML gives complex-script text (Arabic,
    Hebrew) its own `w:bCs`/`w:iCs`, which Word applies to an Arabic run in place of `w:b`. A
    bold Arabic sentence written with `w:b` alone renders thin — the same "explicit bidi
    properties" §16.4 warns are required and not automatic, extended to emphasis.
    """
    if not rtl:
        return
    run_properties = run._r.get_or_add_rPr()
    _element_in_order(
        run_properties,
        _RUN_PROPERTIES,
        "w:rtl",
        run_properties.makeelement(qn("w:rtl"), {qn("w:val"): "1"}),
    )
    if bold:
        _element_in_order(
            run_properties, _RUN_PROPERTIES, "w:bCs", run_properties.makeelement(qn("w:bCs"), {})
        )
    if italic:
        _element_in_order(
            run_properties, _RUN_PROPERTIES, "w:iCs", run_properties.makeelement(qn("w:iCs"), {})
        )


def apply_pptx_paragraph_direction(paragraph: PptxParagraph, *, rtl: bool) -> None:
    """Set a PPTX paragraph's `rtl` attribute, the format's equivalent of DOCX's
    `w:bidi`."""
    from pptx.enum.text import PP_ALIGN

    paragraph_properties = paragraph._p.get_or_add_pPr()
    paragraph_properties.set("rtl", "1" if rtl else "0")
    if rtl:
        paragraph.alignment = PP_ALIGN.RIGHT


__all__ = [
    "apply_docx_paragraph_direction",
    "apply_docx_run_direction",
    "apply_pptx_paragraph_direction",
    "is_rtl",
]
