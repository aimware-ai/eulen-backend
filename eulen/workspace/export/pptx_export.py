"""PPTX export of a Writer `slides` document (§16.2, §16.4)."""

from __future__ import annotations

import io

from pptx import Presentation

from eulen.workspace.export.bidi import apply_pptx_paragraph_direction, is_rtl
from eulen.workspace.writer_content import SlidesContent

_TITLE_AND_CONTENT_LAYOUT_INDEX = 1


def render_slides_pptx(content: SlidesContent) -> bytes:
    presentation = Presentation()
    layout = presentation.slide_layouts[_TITLE_AND_CONTENT_LAYOUT_INDEX]

    for slide_content in content.slides:
        slide = presentation.slides.add_slide(layout)
        slide.shapes.title.text = slide_content.title
        for paragraph in slide.shapes.title.text_frame.paragraphs:
            apply_pptx_paragraph_direction(paragraph, rtl=is_rtl(slide_content.title))

        if slide_content.bullets:
            body = slide.placeholders[1]
            text_frame = body.text_frame
            text_frame.text = slide_content.bullets[0]
            apply_pptx_paragraph_direction(
                text_frame.paragraphs[0], rtl=is_rtl(slide_content.bullets[0])
            )
            for bullet in slide_content.bullets[1:]:
                paragraph = text_frame.add_paragraph()
                paragraph.text = bullet
                apply_pptx_paragraph_direction(paragraph, rtl=is_rtl(bullet))

        if slide_content.notes:
            slide.notes_slide.notes_text_frame.text = slide_content.notes

    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


__all__ = ["render_slides_pptx"]
