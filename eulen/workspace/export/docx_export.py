"""DOCX export of a Writer `doc` document (§16.2, §16.4).

Renders `writer_content.DocContent` directly rather than through `plain_text` — a citation
is written as a footnote-style bracketed reference `[n]` inline, and a bibliography of
every cited passage's source is appended (`references.py`), because a DOCX export is what a
student submits and a stripped citation would silently discard the attribution the document
earned.

**A diagram is embedded as the PNG the export job rendered** (§16.4.1): a chart always,
rasterised by `pdf_export.rasterise` so it matches the PDF's; a Mermaid diagram wherever the
deployment configured its renderer. It is laid out at its own size, scaled down only to fit
the page's text width. **Where there is no picture** — Mermaid with no renderer, or a
specification that fails validation — the diagram is carried as its specification, labelled
as such and set in a monospaced face. Writing a placeholder in its place would drop what the
student wrote from the one copy they hand in.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Mapping
from typing import Final

from docx import Document as DocxDocument
from docx.document import Document as DocxDocumentType
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Emu, RGBColor
from docx.text.paragraph import Paragraph as DocxParagraph
from docx.text.run import Run as DocxRun

from eulen.accounts.copy import EXPORT_DIAGRAM_SOURCE, EXPORT_REFERENCES
from eulen.accounts.models import Language
from eulen.workspace.diagrams import RenderedDiagram
from eulen.workspace.export.bidi import (
    apply_docx_paragraph_direction,
    apply_docx_run_direction,
    is_rtl,
)
from eulen.workspace.export.metadata import rewrite_application, stamp_docx
from eulen.workspace.export.references import References, Source, collect
from eulen.workspace.writer_content import (
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    ParagraphBlock,
    Run,
)
from eulen.workspace.xml_text import xml_safe

MONOSPACE = "Courier New"
"""A face every Office install carries, so a diagram's source keeps its alignment."""

EMU_PER_CSS_PIXEL = 9_525
"""914,400 EMU to the inch over CSS's 96 pixels to the inch."""

_HYPERLINK_COLOUR: Final = RGBColor(0x05, 0x63, 0xC1)
"""The colour every Office release underlines a hyperlink in, so a link looks like one."""


def render_doc_docx(
    content: DocContent,
    *,
    title: str,
    language: Language,
    sources: Mapping[uuid.UUID, Source],
    diagrams: Mapping[int, RenderedDiagram],
) -> bytes:
    """`diagrams` maps a diagram block's index in `content.blocks` to its rendered PNG."""
    document = DocxDocument()
    # The metadata part is XML too: a title the body may carry is a title `docProps/core.xml`
    # cannot, and one illegal character there fails the save exactly as it does in a run.
    title_text = xml_safe(title)
    stamp_docx(document, title=title_text)
    numbering = _Numbering(document)
    text_width = _text_width(document)
    heading = document.add_heading(title_text, level=0)
    apply_docx_paragraph_direction(heading, rtl=is_rtl(title_text))
    references = collect(content, sources=sources, language=language)

    for index, block in enumerate(content.blocks):
        if isinstance(block, HeadingBlock):
            block_text = xml_safe(block.text)
            heading = document.add_heading(block_text, level=block.level)
            apply_docx_paragraph_direction(heading, rtl=is_rtl(block_text))
        elif isinstance(block, ParagraphBlock):
            _add_runs(document.add_paragraph(), block.runs, references)
        elif isinstance(block, ListBlock):
            style = "List Bullet" if block.type == "bullet_list" else "List Number"
            numbered = numbering.new_list(block.start) if block.type == "numbered_list" else None
            for item in block.items:
                paragraph = document.add_paragraph(style=style)
                if numbered is not None:
                    _number_item(paragraph, numbered)
                _add_runs(paragraph, item, references)
        elif isinstance(block, DiagramBlock):
            rendered = diagrams.get(index)
            if rendered is not None:
                width = round(rendered.width * EMU_PER_CSS_PIXEL)
                document.add_picture(io.BytesIO(rendered.data), width=Emu(min(width, text_width)))
            else:
                label = xml_safe(EXPORT_DIAGRAM_SOURCE.resolve(language))
                labelled = document.add_paragraph(label)
                apply_docx_paragraph_direction(labelled, rtl=is_rtl(label))
                source = document.add_paragraph()
                source.add_run(xml_safe(block.spec)).font.name = MONOSPACE

    if references.lines:
        heading_text = xml_safe(EXPORT_REFERENCES.resolve(language))
        heading = document.add_heading(heading_text, level=1)
        apply_docx_paragraph_direction(heading, rtl=is_rtl(heading_text))
        for line in references.lines:
            text = xml_safe(line)
            paragraph = document.add_paragraph(text)
            apply_docx_paragraph_direction(paragraph, rtl=is_rtl(text))

    buffer = io.BytesIO()
    document.save(buffer)
    # `docProps/app.xml` still says the template's authoring application wrote the file; the
    # package is rewritten so it says Eulen did (§26.3), as the XLSX writer's is.
    return rewrite_application(buffer.getvalue())


def _text_width(document: DocxDocumentType) -> int:
    """The width between the margins, which no picture is laid out wider than."""
    section = document.sections[-1]
    page, left, right = section.page_width, section.left_margin, section.right_margin
    assert page is not None and left is not None and right is not None, (
        "python-docx's default template sets the page size and both margins"
    )
    return page - left - right


def _add_runs(paragraph: DocxParagraph, runs: tuple[Run, ...], references: References) -> None:
    """One paragraph's or list item's runs: direction, emphasis, links and citation numbers."""
    texts = tuple(xml_safe(block_run.text) for block_run in runs)
    apply_docx_paragraph_direction(paragraph, rtl=is_rtl("".join(texts)))
    for block_run, text in zip(runs, texts, strict=True):
        run = (
            _hyperlink(paragraph, text, xml_safe(block_run.link))
            if block_run.link is not None
            else paragraph.add_run(text)
        )
        run.bold = block_run.bold
        run.italic = block_run.italic
        apply_docx_run_direction(
            run, rtl=is_rtl(text), bold=block_run.bold, italic=block_run.italic
        )
        if block_run.citation is not None:
            paragraph.add_run(f" [{references.number(block_run.citation)}]")


class _Numbering:
    """One numbering instance per numbered list, so two lists count independently.

    Every "List Number" paragraph in a document shares the one `w:num` its style names, so a
    second numbered list continued the first — 4, 5, 6 where the student wrote 1, 2, 3, and a
    list the model split at its item bound ran on instead of restarting. A fresh `w:num` over
    the style's own `w:abstractNum` is a separate list to Word with the same marker and the
    same indent; `w:startOverride` is how the part says one begins at 3.
    """

    def __init__(self, document: DocxDocumentType) -> None:
        self._numbering = document.part.numbering_part.element
        self._abstract = self._abstract_id(document)

    def _abstract_id(self, document: DocxDocumentType) -> str:
        """The abstract numbering definition behind the `List Number` style."""
        properties = document.styles["List Number"].element.find(qn("w:pPr"))
        assert properties is not None, "python-docx's default template numbers List Number"
        style_number = properties.find(f"{qn('w:numPr')}/{qn('w:numId')}")
        assert style_number is not None, "python-docx's default template numbers List Number"
        style_id = style_number.get(qn("w:val"))
        instance = next(
            number
            for number in self._numbering.findall(qn("w:num"))
            if number.get(qn("w:numId")) == style_id
        )
        abstract = instance.find(qn("w:abstractNumId"))
        assert abstract is not None, "a numbering instance always names its abstract definition"
        value = abstract.get(qn("w:val"))
        assert value is not None, "an abstract numbering definition always names itself"
        return str(value)

    def new_list(self, start: int) -> int:
        """A numbering instance for one list, numbering from `start`."""
        number_id = (
            max(
                int(number.get(qn("w:numId")) or 0)
                for number in self._numbering.findall(qn("w:num"))
            )
            + 1
        )
        instance = OxmlElement("w:num")
        instance.set(qn("w:numId"), str(number_id))
        abstract = OxmlElement("w:abstractNumId")
        abstract.set(qn("w:val"), self._abstract)
        instance.append(abstract)
        if start != 1:
            override = OxmlElement("w:lvlOverride")
            override.set(qn("w:ilvl"), "0")
            beginning = OxmlElement("w:startOverride")
            beginning.set(qn("w:val"), str(start))
            override.append(beginning)
            instance.append(override)
        self._numbering.append(instance)
        return number_id


def _number_item(paragraph: DocxParagraph, number_id: int) -> None:
    """Bind `paragraph` to numbering instance `number_id`.

    Set before the paragraph's direction is: `w:numPr` precedes `w:bidi` in `w:pPr`'s
    sequence, and a part Word reads out of order is a part it may refuse.
    """
    properties = paragraph._p.get_or_add_pPr()
    numbering = OxmlElement("w:numPr")
    level = OxmlElement("w:ilvl")
    level.set(qn("w:val"), "0")
    instance = OxmlElement("w:numId")
    instance.set(qn("w:val"), str(number_id))
    numbering.append(level)
    numbering.append(instance)
    properties.append(numbering)


def _hyperlink(paragraph: DocxParagraph, text: str, address: str) -> DocxRun:
    """`text` as a run that opens `address`.

    `python-docx` has no hyperlink API, and the `w:hyperlink` element is not decoration: Word
    follows the relationship it names and ignores a URL left in the text, so a link exported
    as plain text is a link that no longer works. The run itself is built by the library, so
    its text is escaped and preserved, and then moved inside the element rather than written
    by hand.
    """
    relationship = paragraph.part.relate_to(address, RT.HYPERLINK, is_external=True)
    element = OxmlElement("w:hyperlink")
    element.set(qn("r:id"), relationship)
    run = paragraph.add_run(text)
    run.font.color.rgb = _HYPERLINK_COLOUR
    run.font.underline = True
    element.append(run._r)
    paragraph._p.append(element)
    return run


__all__ = ["render_doc_docx"]
