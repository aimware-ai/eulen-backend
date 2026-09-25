"""DOCX export of a Writer `doc` document (§16.2, §16.4).

Renders `writer_content.DocContent` directly rather than through `plain_text` — a citation
is written as a footnote-style bracketed reference `[n]` inline, and a bibliography of
every cited passage's source is appended (`references.py`), because a DOCX export is what a
student submits and a stripped citation would silently discard the attribution the document
earned.

**A diagram is carried as its specification** (§16.4.1), labelled as such and set in a
monospaced face, until rendering diagrams to images for export is decided (an open item in
`EULEN_BACKEND_IMPLEMENTATION_PLAN.md`). Writing a placeholder in its place would drop what
the student wrote from the one copy they hand in.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Mapping

from docx import Document as DocxDocument
from docx.text.paragraph import Paragraph as DocxParagraph

from eulen.accounts.copy import EXPORT_DIAGRAM_SOURCE, EXPORT_REFERENCES
from eulen.accounts.models import Language
from eulen.workspace.export.bidi import (
    apply_docx_paragraph_direction,
    apply_docx_run_direction,
    is_rtl,
)
from eulen.workspace.export.references import References, Source, collect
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


def render_doc_docx(
    content: DocContent,
    *,
    title: str,
    language: Language,
    sources: Mapping[uuid.UUID, Source],
) -> bytes:
    document = DocxDocument()
    heading = document.add_heading(title, level=0)
    apply_docx_paragraph_direction(heading, rtl=is_rtl(title))
    references = collect(content, sources=sources, language=language)

    for block in content.blocks:
        if isinstance(block, HeadingBlock):
            heading = document.add_heading(block.text, level=block.level)
            apply_docx_paragraph_direction(heading, rtl=is_rtl(block.text))
        elif isinstance(block, ParagraphBlock):
            _add_runs(document.add_paragraph(), block.runs, references)
        elif isinstance(block, ListBlock):
            style = "List Bullet" if block.type == "bullet_list" else "List Number"
            for item in block.items:
                _add_runs(document.add_paragraph(style=style), item, references)
        elif isinstance(block, DiagramBlock):
            label = EXPORT_DIAGRAM_SOURCE.resolve(language)
            labelled = document.add_paragraph(label)
            apply_docx_paragraph_direction(labelled, rtl=is_rtl(label))
            source = document.add_paragraph()
            source.add_run(block.spec).font.name = MONOSPACE

    if references.lines:
        heading_text = EXPORT_REFERENCES.resolve(language)
        heading = document.add_heading(heading_text, level=1)
        apply_docx_paragraph_direction(heading, rtl=is_rtl(heading_text))
        for line in references.lines:
            paragraph = document.add_paragraph(line)
            apply_docx_paragraph_direction(paragraph, rtl=is_rtl(line))

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _add_runs(paragraph: DocxParagraph, runs: tuple[Run, ...], references: References) -> None:
    """One paragraph's or list item's runs: direction, emphasis, and each citation's number."""
    apply_docx_paragraph_direction(paragraph, rtl=is_rtl("".join(run.text for run in runs)))
    for block_run in runs:
        run = paragraph.add_run(block_run.text)
        run.bold = block_run.bold
        run.italic = block_run.italic
        apply_docx_run_direction(run, rtl=is_rtl(block_run.text))
        if block_run.citation is not None:
            paragraph.add_run(f" [{references.number(block_run.citation)}]")


__all__ = ["render_doc_docx"]
