"""PPTX export of a Writer `slides` document (§16.2, §16.4).

**A slide's diagram sits beside its bullets, or in their place** (§16.4.1). With both, the
body splits into two columns — bullets first in the slide's reading direction, so an Arabic
slide puts them on the right and the diagram on the left. With a diagram alone, it takes the
whole body. The picture is the PNG the export job rendered — a chart rasterised to match the
PDF, a Mermaid diagram or a chart with Arabic in it as the diagram browser drew it — scaled to
fit its column and never enlarged past the resolution it was drawn at. **Where there is no
picture** — no browser reachable for one that needs it, or a specification that fails
validation — the column carries the diagram's labelled source, exactly as DOCX and PDF do.

**No empty placeholder is left behind.** A slide with nothing in its body — no bullets and
no diagram, or a diagram alone — has the layout's body placeholder removed rather than left
empty, which PowerPoint shows as "Click to add text" to the student who opens the file.
"""

from __future__ import annotations

import io
from collections.abc import Mapping
from dataclasses import dataclass

from pptx import Presentation
from pptx.enum.text import MSO_AUTO_SIZE
from pptx.shapes.base import BaseShape
from pptx.shapes.placeholder import SlidePlaceholder
from pptx.slide import Slide as PptxSlide
from pptx.util import Emu, Pt

from eulen.accounts.copy import EXPORT_DIAGRAM_SOURCE
from eulen.accounts.models import Language
from eulen.services.diagrams import RenderedDiagram, scale_to_fit
from eulen.services.xml_text import xml_safe
from eulen.workspace.export.bidi import apply_pptx_paragraph_direction, is_rtl
from eulen.workspace.export.layout import EMU_PER_CSS_PIXEL, MONOSPACE
from eulen.workspace.export.metadata import rewrite_application, stamp_pptx
from eulen.workspace.writer_content import DiagramBlock, Slide, SlidesContent

_TITLE_AND_CONTENT_LAYOUT_INDEX = 1

GUTTER = Emu(228_600)
"""A quarter inch between the bullets and the diagram."""

SOURCE_POINTS = Pt(10)
"""A diagram's source, set small enough that a typical specification fits its column."""


@dataclass(frozen=True, slots=True)
class Box:
    """A rectangle on the slide, in EMU."""

    left: int
    top: int
    width: int
    height: int


def render_slides_pptx(
    content: SlidesContent,
    *,
    language: Language,
    diagrams: Mapping[int, RenderedDiagram],
) -> bytes:
    """`diagrams` maps a slide's index in `content.slides` to its diagram's rendered PNG."""
    presentation = Presentation()
    stamp_pptx(presentation)
    layout = presentation.slide_layouts[_TITLE_AND_CONTENT_LAYOUT_INDEX]

    for index, slide_content in enumerate(content.slides):
        slide = presentation.slides.add_slide(layout)
        title = xml_safe(slide_content.title)
        slide.shapes.title.text = title
        for paragraph in slide.shapes.title.text_frame.paragraphs:
            apply_pptx_paragraph_direction(paragraph, rtl=is_rtl(title))

        body = slide.placeholders[1]
        area = Box(body.left, body.top, body.width, body.height)
        diagram = slide_content.diagram
        diagram_box = area
        if slide_content.bullets:
            if diagram is not None:
                bullets_box, diagram_box = columns(area, rtl=_reads_right_to_left(slide_content))
                _move(body, bullets_box)
            _fill_bullets(body, tuple(xml_safe(bullet) for bullet in slide_content.bullets))
        else:
            _remove(body)

        if diagram is not None:
            picture = diagrams.get(index)
            if picture is not None:
                _place_picture(slide, picture, diagram_box)
            else:
                _place_source(slide, diagram, diagram_box, language)

        if slide_content.notes:
            notes = slide.notes_slide.notes_text_frame
            notes.text = xml_safe(slide_content.notes)
            for paragraph in notes.paragraphs:
                apply_pptx_paragraph_direction(paragraph, rtl=is_rtl(paragraph.text))

    buffer = io.BytesIO()
    presentation.save(buffer)
    # `docProps/app.xml` still names the template's authoring application; the package is
    # rewritten so it says Eulen did (§26.3), as the DOCX and XLSX writers are. Core
    # properties alone do not cover it — that part is `docProps/core.xml`.
    return rewrite_application(buffer.getvalue())


def columns(area: Box, *, rtl: bool) -> tuple[Box, Box]:
    """`area` as a bullets column and a diagram column, bullets first in reading order."""
    width = (area.width - GUTTER) // 2
    first = Box(area.left, area.top, width, area.height)
    second = Box(area.left + width + GUTTER, area.top, area.width - width - GUTTER, area.height)
    return (second, first) if rtl else (first, second)


def fitted(picture: RenderedDiagram, box: Box) -> Box:
    """`picture` scaled to fit `box`, centred in it, proportions kept.

    `diagrams.scale_to_fit`'s rule, which the PDF deck applies too.
    """
    scale = scale_to_fit(
        picture, width=box.width / EMU_PER_CSS_PIXEL, height=box.height / EMU_PER_CSS_PIXEL
    )
    width = round(picture.width * scale * EMU_PER_CSS_PIXEL)
    height = round(picture.height * scale * EMU_PER_CSS_PIXEL)
    return Box(
        box.left + (box.width - width) // 2,
        box.top + (box.height - height) // 2,
        width,
        height,
    )


def _reads_right_to_left(slide: Slide) -> bool:
    return is_rtl(" ".join((slide.title, *slide.bullets)))


def _move(shape: BaseShape, box: Box) -> None:
    shape.left, shape.top, shape.width, shape.height = (
        Emu(box.left),
        Emu(box.top),
        Emu(box.width),
        Emu(box.height),
    )


def _remove(shape: BaseShape) -> None:
    element = shape._element
    parent = element.getparent()
    assert parent is not None, "a slide's placeholder always sits in its shape tree"
    parent.remove(element)


def _fill_bullets(body: SlidePlaceholder, bullets: tuple[str, ...]) -> None:
    """One paragraph per bullet, each with its own direction.

    `TextFrame.text` splits on a newline into *separate paragraphs* — so a bullet the report
    wrote across two lines arrived as two paragraphs, and only the first was given a
    direction: an Arabic continuation line was laid out left-to-right beside its
    right-to-left opening line. A paragraph's own `.text` keeps the newline inside the one
    paragraph as a line break, which is what a wrapped bullet is.
    """
    text_frame = body.text_frame
    text_frame.paragraphs[0].text = bullets[0]
    apply_pptx_paragraph_direction(text_frame.paragraphs[0], rtl=is_rtl(bullets[0]))
    for bullet in bullets[1:]:
        paragraph = text_frame.add_paragraph()
        paragraph.text = bullet
        apply_pptx_paragraph_direction(paragraph, rtl=is_rtl(bullet))


def _place_picture(slide: PptxSlide, picture: RenderedDiagram, box: Box) -> None:
    placed = fitted(picture, box)
    slide.shapes.add_picture(
        io.BytesIO(picture.data),
        Emu(placed.left),
        Emu(placed.top),
        Emu(placed.width),
        Emu(placed.height),
    )


def _place_source(slide: PptxSlide, diagram: DiagramBlock, box: Box, language: Language) -> None:
    """The diagram's labelled specification, in the column its picture would have taken."""
    text_box = slide.shapes.add_textbox(
        Emu(box.left), Emu(box.top), Emu(box.width), Emu(box.height)
    )
    text_frame = text_box.text_frame
    text_frame.word_wrap = True
    text_frame.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE

    label = xml_safe(EXPORT_DIAGRAM_SOURCE.resolve(language))
    heading = text_frame.paragraphs[0]
    heading.text = label
    for run in heading.runs:
        run.font.italic = True
    apply_pptx_paragraph_direction(heading, rtl=is_rtl(label))

    source = text_frame.add_paragraph()
    source.text = xml_safe(diagram.spec)
    for run in source.runs:
        run.font.name = MONOSPACE
        run.font.size = SOURCE_POINTS


__all__ = ["Box", "columns", "fitted", "render_slides_pptx"]
