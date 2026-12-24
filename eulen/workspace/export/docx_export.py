"""DOCX export of a Writer `doc` document (§16.2, §16.4).

Renders `writer_content.DocContent` directly rather than through `plain_text` — a citation
is written as a footnote-style bracketed reference `[n]` inline, and a bibliography of
every cited passage's source is appended (`references.py`), because a DOCX export is what a
student submits and a stripped citation would silently discard the attribution the document
earned.

**A diagram is embedded as the PNG the export job rendered** (§16.4.1): a chart rasterised by
`pdf_export.rasterise` so it matches the PDF's; a Mermaid diagram, or a chart with a word written
from the right, wherever the deployment configured its renderer. It is laid out at its own size,
scaled down only to fit the page's text width. A formula is a picture too (`formulas.py`),
standing on the line of the words beside it, with its TeX as its description. **Where there is no
picture** — no renderer, or a specification that fails validation — the diagram is carried as its
specification, labelled as such and set in a monospaced face. Writing a placeholder in its
place would drop what the student wrote from the one copy they hand in. A formula that could not
be set is its TeX, in the same face.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Mapping
from typing import Final

from docx import Document as DocxDocument
from docx.document import Document as DocxDocumentType
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Emu, Pt, RGBColor
from docx.table import Table as DocxTable
from docx.text.paragraph import Paragraph as DocxParagraph
from docx.text.run import Run as DocxRun

from eulen.accounts.copy import EXPORT_DIAGRAM_SOURCE, EXPORT_REFERENCES
from eulen.accounts.models import Language
from eulen.services.diagrams import RenderedDiagram
from eulen.services.xml_text import xml_safe
from eulen.workspace.export.bidi import (
    apply_docx_paragraph_direction,
    apply_docx_run_direction,
    is_rtl,
)
from eulen.workspace.export.formulas import FormulaPicture, Formulas
from eulen.workspace.export.layout import EMU_PER_CSS_PIXEL, MONOSPACE
from eulen.workspace.export.metadata import rewrite_application, stamp_docx
from eulen.workspace.export.references import References, Source, collect
from eulen.workspace.writer_content import (
    BibliographyBlock,
    CodeBlock,
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    MathBlock,
    ParagraphBlock,
    Run,
    TableBlock,
    words_of,
)

_HYPERLINK_COLOUR: Final = RGBColor(0x05, 0x63, 0xC1)
"""The colour every Office release underlines a hyperlink in, so a link looks like one."""

HANGING_INDENT: Final = Pt(36)
"""How far a bibliography entry's lines after its first stand in: the half inch the styles ask."""


def render_doc_docx(
    content: DocContent,
    *,
    title: str,
    language: Language,
    sources: Mapping[uuid.UUID, Source],
    diagrams: Mapping[int, RenderedDiagram],
    formulas: Formulas,
) -> bytes:
    """`diagrams` maps a diagram block's index in `content.blocks` to its rendered PNG;
    `formulas` holds the formulas' PNGs."""
    document = DocxDocument()
    # The metadata part is XML too: a title the body may carry is a title `docProps/core.xml`
    # cannot, and one illegal character there fails the save exactly as it does in a run.
    title_text = xml_safe(title)
    stamp_docx(document, title=title_text)
    numbering = _Numbering(document)
    text_width = _text_width(document)
    _direct(document.add_heading(title_text, level=0), title_text)
    references = collect(content, sources=sources, language=language)

    for index, block in enumerate(content.blocks):
        if isinstance(block, HeadingBlock):
            block_text = xml_safe(block.text)
            _direct(document.add_heading(block_text, level=block.level), block_text)
        elif isinstance(block, ParagraphBlock):
            _add_runs(document.add_paragraph(), block.runs, references, formulas)
        elif isinstance(block, ListBlock):
            style = "List Bullet" if block.type == "bullet_list" else "List Number"
            numbered = numbering.new_list(block.start) if block.type == "numbered_list" else None
            for item in block.items:
                paragraph = document.add_paragraph(style=style)
                if numbered is not None:
                    _number_item(paragraph, numbered)
                _add_runs(paragraph, item, references, formulas)
        elif isinstance(block, TableBlock):
            _add_table(document, block, references, formulas)
        elif isinstance(block, CodeBlock):
            document.add_paragraph().add_run(xml_safe(block.text)).font.name = MONOSPACE
        elif isinstance(block, MathBlock):
            paragraph = document.add_paragraph()
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _add_formula(paragraph, block.tex, formulas.get((block.tex, True)), width=text_width)
        elif isinstance(block, BibliographyBlock):
            for entry in block.entries:
                paragraph = document.add_paragraph()
                paragraph.paragraph_format.left_indent = HANGING_INDENT
                paragraph.paragraph_format.first_line_indent = -HANGING_INDENT
                _add_runs(paragraph, entry.runs, references, formulas)
        elif isinstance(block, DiagramBlock):
            rendered = diagrams.get(index)
            if rendered is not None:
                width = round(rendered.width * EMU_PER_CSS_PIXEL)
                document.add_picture(io.BytesIO(rendered.data), width=Emu(min(width, text_width)))
            else:
                label = xml_safe(EXPORT_DIAGRAM_SOURCE.resolve(language))
                _direct(document.add_paragraph(label), label)
                source = document.add_paragraph()
                source.add_run(xml_safe(block.spec)).font.name = MONOSPACE

    if references.lines:
        heading_text = xml_safe(EXPORT_REFERENCES.resolve(language))
        _direct(document.add_heading(heading_text, level=1), heading_text)
        for line in references.lines:
            text = xml_safe(line)
            _direct(document.add_paragraph(text), text)

    buffer = io.BytesIO()
    document.save(buffer)
    # `docProps/app.xml` still says the template's authoring application wrote the file; the
    # package is rewritten so it says Eulen did (§26.3), as the XLSX writer's is.
    return rewrite_application(buffer.getvalue())


def _direct(paragraph: DocxParagraph, text: str) -> None:
    """Give a paragraph written whole, and the run that holds it, the direction of its `text`."""
    rtl = is_rtl(text)
    apply_docx_paragraph_direction(paragraph, rtl=rtl)
    for run in paragraph.runs:
        apply_docx_run_direction(run, rtl=rtl)


def _text_width(document: DocxDocumentType) -> int:
    """The width between the margins, which no picture is laid out wider than."""
    section = document.sections[-1]
    page, left, right = section.page_width, section.left_margin, section.right_margin
    assert page is not None and left is not None and right is not None, (
        "python-docx's default template sets the page size and both margins"
    )
    return page - left - right


def _add_table(
    document: DocxDocumentType, block: TableBlock, references: References, formulas: Formulas
) -> None:
    """A ruled table whose header row is bold and repeats on every page it runs over.

    Its columns run from the right where its words do: `w:bidiVisual` is the table's own
    direction, which the direction of the paragraphs inside it does not set.
    """
    table: DocxTable = document.add_table(len(block.rows), len(block.rows[0]), style="Table Grid")
    if is_rtl(words_of(run for row in block.rows for cell in row for run in cell)):
        properties = table._tbl.tblPr
        style = properties.find(qn("w:tblStyle"))
        assert style is not None, "the table was just given a style"
        style.addnext(properties.makeelement(qn("w:bidiVisual"), {}))
    for number, cells in enumerate(block.rows):
        header = block.header and number == 0
        row = table.rows[number]
        if header:
            row._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
        for cell, runs in zip(row.cells, cells, strict=True):
            shown = tuple(run.model_copy(update={"bold": True}) for run in runs) if header else runs
            _add_runs(cell.paragraphs[0], shown, references, formulas)
    # Word joins a table to the next one unless something stands between them, and a document may
    # not end in a table.
    document.add_paragraph()


def _add_formula(
    paragraph: DocxParagraph, tex: str, formula: FormulaPicture | None, *, width: int | None = None
) -> None:
    """A formula as its picture on the text's own baseline, or as its TeX where it has none."""
    run = paragraph.add_run()
    if formula is None:
        run.text = xml_safe(tex)
        run.font.name = MONOSPACE
        return
    laid_out = round(formula.picture.width * EMU_PER_CSS_PIXEL)
    shape = run.add_picture(
        io.BytesIO(formula.picture.data),
        width=Emu(laid_out if width is None else min(laid_out, width)),
    )
    shape._inline.docPr.set("descr", xml_safe(tex))
    if width is None:
        # In half-points, as the format counts: 96 pixels are 72 points.
        position = OxmlElement("w:position")
        position.set(qn("w:val"), str(-round(formula.descent * 1.5)))
        run._r.get_or_add_rPr().append(position)


def _add_runs(
    paragraph: DocxParagraph, runs: tuple[Run, ...], references: References, formulas: Formulas
) -> None:
    """One paragraph's, list item's or cell's runs: direction, emphasis, links, formulas and
    citation numbers."""
    texts = tuple(xml_safe(block_run.text) for block_run in runs)
    apply_docx_paragraph_direction(paragraph, rtl=is_rtl(xml_safe(words_of(runs))))
    for block_run, text in zip(runs, texts, strict=True):
        if block_run.math:
            _add_formula(paragraph, block_run.text, formulas.get((block_run.text, False)))
            _add_citation(paragraph, block_run, references)
            continue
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
        _add_citation(paragraph, block_run, references)


def _add_citation(paragraph: DocxParagraph, run: Run, references: References) -> None:
    if run.citation is not None and run.reference is None:
        gap = "" if run.text.endswith(" ") else " "
        paragraph.add_run(f"{gap}[{references.number(run.citation)}]")


class _Numbering:
    """One numbering instance per numbered list, so two lists count independently.

    Every "List Number" paragraph in a document shares the one `w:num` its style names, so
    unbound a second numbered list would run on from the first — 4, 5, 6 where the student wrote
    1, 2, 3. A fresh `w:num` over the style's own `w:abstractNum` keeps the style's marker and
    indent, and it too counts on from the last list over that definition unless
    `w:startOverride` says where it begins. So every list says so, at 1 as at 3.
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
