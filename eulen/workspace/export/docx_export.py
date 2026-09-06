"""DOCX export of a Writer `doc` document (§16.2, §16.4).

Renders `writer_content.DocContent` directly rather than through `plain_text` — a citation
is written as a footnote-style bracketed reference `[n]` inline, and a bibliography of
every cited chunk's source is appended, because a DOCX export is what a student submits
and a stripped citation would silently discard the attribution the document earned.
"""

from __future__ import annotations

import io

from docx import Document as DocxDocument

from eulen.workspace.export.bidi import (
    apply_docx_paragraph_direction,
    apply_docx_run_direction,
    is_rtl,
)
from eulen.workspace.writer_content import (
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    ParagraphBlock,
)


def render_doc_docx(content: DocContent, *, title: str) -> bytes:
    document = DocxDocument()
    document.add_heading(title, level=0)

    citation_index: dict[str, int] = {}
    for block in content.blocks:
        if isinstance(block, HeadingBlock):
            heading = document.add_heading(block.text, level=block.level)
            apply_docx_paragraph_direction(heading, rtl=is_rtl(block.text))
        elif isinstance(block, ParagraphBlock):
            paragraph = document.add_paragraph()
            text = "".join(run.text for run in block.runs)
            apply_docx_paragraph_direction(paragraph, rtl=is_rtl(text))
            for block_run in block.runs:
                run = paragraph.add_run(block_run.text)
                run.bold = block_run.bold
                run.italic = block_run.italic
                apply_docx_run_direction(run, rtl=is_rtl(block_run.text))
                if block_run.citation is not None:
                    number = citation_index.setdefault(
                        str(block_run.citation.chunk_id), len(citation_index) + 1
                    )
                    paragraph.add_run(f" [{number}]")
        elif isinstance(block, ListBlock):
            style = "List Bullet" if block.type == "bullet_list" else "List Number"
            for item in block.items:
                text = "".join(run.text for run in item)
                paragraph = document.add_paragraph(text, style=style)
                apply_docx_paragraph_direction(paragraph, rtl=is_rtl(text))
        elif isinstance(block, DiagramBlock):
            document.add_paragraph(f"[Diagram: {block.format}]")

    if citation_index:
        document.add_heading("References", level=1)
        for reference, number in sorted(citation_index.items(), key=lambda pair: pair[1]):
            document.add_paragraph(f"[{number}] chunk {reference}")

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


__all__ = ["render_doc_docx"]
