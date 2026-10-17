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

from docx import Document as DocxDocument
from docx.document import Document as DocxDocumentType
from docx.shared import Emu
from docx.text.paragraph import Paragraph as DocxParagraph

from eulen.accounts.copy import EXPORT_DIAGRAM_SOURCE, EXPORT_REFERENCES
from eulen.accounts.models import Language
from eulen.workspace.diagrams import RenderedDiagram
from eulen.workspace.export.bidi import (
    apply_docx_paragraph_direction,
    apply_docx_run_direction,
    is_rtl,
)
from eulen.workspace.export.metadata import stamp_docx
from eulen.workspace.export.references import References, Source, collect
from eulen.workspace.export.text import xml_safe
from eulen.workspace.writer_content import (
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    ParagraphBlock,
    Run,
)

MONOSPACE = "Courier New"
"""A face every Office install carries, so a diagram's source keeps its alignment."""

EMU_PER_CSS_PIXEL = 9_525
"""914,400 EMU to the inch over CSS's 96 pixels to the inch."""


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
            for item in block.items:
                _add_runs(document.add_paragraph(style=style), item, references)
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
    return buffer.getvalue()


def _text_width(document: DocxDocumentType) -> int:
    """The width between the margins, which no picture is laid out wider than."""
    section = document.sections[-1]
    page, left, right = section.page_width, section.left_margin, section.right_margin
    assert page is not None and left is not None and right is not None, (
        "python-docx's default template sets the page size and both margins"
    )
    return page - left - right


def _add_runs(paragraph: DocxParagraph, runs: tuple[Run, ...], references: References) -> None:
    """One paragraph's or list item's runs: direction, emphasis, and each citation's number."""
    texts = tuple(xml_safe(block_run.text) for block_run in runs)
    apply_docx_paragraph_direction(paragraph, rtl=is_rtl("".join(texts)))
    for block_run, text in zip(runs, texts, strict=True):
        run = paragraph.add_run(text)
        run.bold = block_run.bold
        run.italic = block_run.italic
        apply_docx_run_direction(
            run, rtl=is_rtl(text), bold=block_run.bold, italic=block_run.italic
        )
        if block_run.citation is not None:
            paragraph.add_run(f" [{references.number(block_run.citation)}]")


__all__ = ["render_doc_docx"]
