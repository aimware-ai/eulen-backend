"""Explicit bidi properties for DOCX, XLSX and PPTX (§16.4, §22.1).

**None of the three Office writers shapes Arabic correctly by default.** Each emits
markup, and RTL requires an explicit property the writer does not set on its own:
`w:bidi` on a paragraph and `w:rtl` on a run for DOCX, `sheetView.rightToLeft` for XLSX,
and a paragraph's `rtl` attribute for PPTX. This module is the one place each is set, so
every renderer calls one function per format rather than re-deriving the XML.

**Direction is decided per span, not per document.** A document has no declared
language column (`Document` carries none — Writer content mixes languages freely), so
whether one run, cell or paragraph is Arabic is read from its own text via
`eulen/knowledge/text.py`'s script heuristic, exactly as §10.5's own lexical arm falls
back to it when nothing declared a language.
"""

from __future__ import annotations

from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph as DocxParagraph
from docx.text.run import Run as DocxRun
from pptx.text.text import _Paragraph as PptxParagraph

from eulen.knowledge.text import is_arabic


def is_rtl(text: str) -> bool:
    return is_arabic(None, sample=text)


def apply_docx_paragraph_direction(paragraph: DocxParagraph, *, rtl: bool) -> None:
    """Set `w:bidi` on a DOCX paragraph, and mirror its alignment (§16.4).

    `python-docx` exposes no higher-level property for this — the OOXML element has to
    be added directly, which is exactly the "explicit bidi properties" §16.4 warns are
    required rather than automatic.
    """
    if not rtl:
        return
    paragraph_properties = paragraph._p.get_or_add_pPr()
    bidi = paragraph_properties.makeelement(qn("w:bidi"), {})
    paragraph_properties.append(bidi)

    from docx.enum.text import WD_ALIGN_PARAGRAPH

    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT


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
    rtl_element = run_properties.makeelement(qn("w:rtl"), {qn("w:val"): "1"})
    run_properties.append(rtl_element)
    if bold:
        run_properties.append(run_properties.makeelement(qn("w:bCs"), {}))
    if italic:
        run_properties.append(run_properties.makeelement(qn("w:iCs"), {}))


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
