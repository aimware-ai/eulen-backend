"""PDF export via an HTML/CSS intermediate, rendered by WeasyPrint (§16.4, §32.18).

**WeasyPrint shapes text through Pango/HarfBuzz**, which is what makes correct Arabic
glyph shaping and bidi reordering achievable at all — a base-14-font PDF library has no
Arabic glyph coverage whatsoever (§32.18). Direction is set the standard, WeasyPrint-
documented way: `dir="rtl"` on the element and `direction: rtl` in its CSS, exactly the
mechanism a browser honours for the same markup.

**WeasyPrint requires Pango and HarfBuzz as system libraries, and an Arabic-capable font**
— not Python packages, and not present by default on Windows or on a bare Linux image. Each
environment declares its own. The test job in `.github/workflows/ci.yml` installs them with
`apt` and proves they load before the suite runs, so the PDF tests cannot quietly skip there.
The deployed image's Python is Nix's and cannot load what `apt` installs, so `nixpacks.toml`
takes them from Nix, and CI's `Deployed image` job renders in that image
(`tools/image_pdf_check.py`). The font matters as much as the shaper: without one carrying
Arabic glyphs, Pango shapes correctly into boxes. `_BASE_STYLE` names Noto, which both
environments install.

References are rendered exactly as `docx_export.py` renders them — the same numbering and
source lines (`references.py`). **A diagram is embedded as the picture `eulen/services/diagrams.py`
rendered** (§16.4.1): a chart as SVG WeasyPrint draws natively, since it renders in pure
Python; a Mermaid diagram, or a chart with a word written from the right, as the PNG the
deployment's renderer captured, wherever one is configured. Where there is no picture — no
renderer for a diagram that needs it, or a specification that fails validation — the diagram is
carried as its labelled specification instead, exactly as DOCX carries it.

**`rasterise` is how DOCX gets a chart drawn as SVG.** DOCX cannot hold one, so it is drawn here
as a one-page PDF and that page rendered to PNG — the chart a student sees in the DOCX is the
chart this module draws in the PDF, down to its fonts.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Mapping
from html import escape as _escape
from typing import Any, Final

from eulen.accounts.copy import EXPORT_DIAGRAM_SOURCE, EXPORT_NOTES, EXPORT_REFERENCES
from eulen.accounts.models import Language
from eulen.knowledge.ingestion.render import render_pages
from eulen.services.diagrams import RASTER_SCALE, RenderedDiagram, scale_to_fit
from eulen.services.xml_text import xml_safe
from eulen.workspace.export.bidi import is_rtl
from eulen.workspace.export.formulas import FormulaPicture, Formulas
from eulen.workspace.export.metadata import EXPORT_AUTHOR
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
    Slide,
    SlidesContent,
    TableBlock,
    words_of,
)


def escape(text: str) -> str:
    """`text` as HTML, without the characters the parser behind WeasyPrint refuses.

    The same rule the Office writers get, applied at the same boundary and for the same
    reason: a document may hold a character XML cannot represent, and `html.escape` escapes
    markup rather than removing one. Every call site in this module is text a student
    wrote or that was derived from it, so sanitising here covers all of them.
    """
    return _escape(xml_safe(text))


def _weasyprint_html() -> Any:
    """WeasyPrint's `HTML`, imported without leaving its Pillow setting behind.

    Importing `weasyprint` sets `PIL.ImageFile.LOAD_TRUNCATED_IMAGES = True` for the whole
    process (`weasyprint/images.py`). A worker that had rendered one export would from then
    on decode a truncated upload as a partial picture rather than refusing it
    (`knowledge/ingestion/render.single_image`), so the same file would be refused or half-read
    depending on whether an export had run first. The setting is put back as it was: every
    image this module hands WeasyPrint is one Eulen rendered itself, so strict decoding costs
    the export nothing.

    Imported here rather than at module level because WeasyPrint needs Pango, which the
    ingest image and a bare development machine do not have.
    """
    from PIL import ImageFile

    strict = ImageFile.LOAD_TRUNCATED_IMAGES
    try:
        from weasyprint import HTML
    finally:
        # Restored even when the import fails part-way: where Pango is missing the flag may
        # already have been set by the time the import raises.
        ImageFile.LOAD_TRUNCATED_IMAGES = strict
    return HTML


_BASE_STYLE = """
@page { margin: 2.5cm; }
body { font-family: "Noto Sans", "Noto Naskh Arabic", sans-serif; font-size: 12pt;
       white-space: pre-wrap; }
[dir="rtl"] { direction: rtl; text-align: right; }
h1, h2, h3 { margin-top: 1em; }
@page slide { size: 10in 7.5in; margin: 0.5in; }
.slide { page: slide; break-after: page; }
.slide:last-child { break-after: auto; }
.slide-body { display: flex; gap: 0.25in; align-items: flex-start; }
.slide-body > * { flex: 1 1 0; min-width: 0; margin: 0; }
.slide-notes { font-size: 0.75em; border-top: 1px solid #ccc; margin-top: 0.25em;
               padding-top: 0.15em; }
.slide-notes p { margin: 0; }
.slide-body figure.diagram { text-align: center; }
.citation { font-size: 0.8em; vertical-align: super; }
.bibliography p { padding-inline-start: 2em; text-indent: -2em; }
.references { font-size: 0.9em; margin-top: 2em; border-top: 1px solid #ccc; }
pre { font-family: "Noto Sans Mono", monospace; font-size: 0.85em; white-space: pre-wrap; }
table { border-collapse: collapse; margin: 1em 0; width: 100%; }
thead { display: table-header-group; }
tr { break-inside: avoid; }
th, td { border: 1px solid #999; padding: 0.3em 0.5em; text-align: start; vertical-align: top; }
p.formula { text-align: center; }
p.formula img { max-width: 100%; }
code { font-family: "Noto Sans Mono", monospace; font-size: 0.85em; }
figure.diagram { margin: 1em 0; }
figure.diagram img { max-width: 100%; }
"""
"""`pre-wrap` on the body: a line break inside a paragraph, an item, a cell or a slide's notes is
the student's own, and HTML folds one into a space unless its style keeps it. The markup below is
joined with no white space of its own, so nothing else is kept."""


def _direction_attr(text: str) -> str:
    return ' dir="rtl"' if is_rtl(text) else ""


def _head(title: str | None = None) -> str:
    """The document head: the metadata WeasyPrint writes into the PDF, and the stylesheet.

    WeasyPrint takes the PDF's title from `<title>` and its author from `<meta name="author">`;
    without them the file's properties are the renderer's own defaults, which name a library
    rather than the product (§26.3). The title is a student's own text and is escaped for it.
    """
    author = escape(EXPORT_AUTHOR)
    title_tag = f"<title>{escape(title)}</title>" if title else ""
    metadata = f'<meta name="author" content="{author}"><meta name="generator" content="{author}">'
    return f"{title_tag}{metadata}<style>{_BASE_STYLE}</style>"


def _doc_html(
    content: DocContent,
    *,
    title: str,
    language: Language,
    sources: Mapping[uuid.UUID, Source],
    diagrams: Mapping[int, RenderedDiagram],
    formulas: Formulas,
) -> str:
    """`diagrams` maps a diagram block's index in `content.blocks` to its rendered picture."""
    parts: list[str] = [f"<h1{_direction_attr(title)}>{escape(title)}</h1>"]
    references = collect(content, sources=sources, language=language)

    for index, block in enumerate(content.blocks):
        if isinstance(block, HeadingBlock):
            level = min(block.level + 1, 6)
            parts.append(f"<h{level}{_direction_attr(block.text)}>{escape(block.text)}</h{level}>")
        elif isinstance(block, ParagraphBlock):
            parts.append(_runs_html("p", block.runs, references, formulas))
        elif isinstance(block, ListBlock):
            tag = "ul" if block.type == "bullet_list" else "ol"
            items = "".join(_runs_html("li", item, references, formulas) for item in block.items)
            # A numbered list keeps the number it starts at — the guarantee DOCX makes with
            # `w:startOverride`. Without it a report's list written from 3 prints 1, 2, and
            # the second block of a split list restarts at 1 in the middle of the count.
            start = f' start="{block.start}"' if tag == "ol" and block.start != 1 else ""
            parts.append(f"<{tag}{start}>{items}</{tag}>")
        elif isinstance(block, TableBlock):
            parts.append(_table_html(block, references, formulas))
        elif isinstance(block, CodeBlock):
            parts.append(f'<pre dir="ltr">{escape(block.text)}</pre>')
        elif isinstance(block, MathBlock):
            shown = _formula_html(block.tex, formulas.get((block.tex, True)), inline=False)
            parts.append(f'<p class="formula" dir="ltr">{shown}</p>')
        elif isinstance(block, BibliographyBlock):
            entries = "".join(
                _runs_html("p", entry.runs, references, formulas) for entry in block.entries
            )
            parts.append(f'<div class="bibliography">{entries}</div>')
        elif isinstance(block, DiagramBlock):
            rendered = diagrams.get(index)
            if rendered is not None:
                parts.append(f'<figure class="diagram">{_image_html(rendered)}</figure>')
            else:
                label = EXPORT_DIAGRAM_SOURCE.resolve(language)
                parts.append(f"<p{_direction_attr(label)}><em>{escape(label)}</em></p>")
                parts.append(f'<pre dir="ltr">{escape(block.spec)}</pre>')

    if references.lines:
        heading = EXPORT_REFERENCES.resolve(language)
        lines = "".join(
            f"<p{_direction_attr(line)}>{escape(line)}</p>" for line in references.lines
        )
        parts.append(
            f'<div class="references"><h2{_direction_attr(heading)}>{escape(heading)}</h2>'
            f"{lines}</div>"
        )

    return f"<html><head>{_head(title)}</head><body>{''.join(parts)}</body></html>"


def _image_html(rendered: RenderedDiagram, *, width: float | None = None) -> str:
    """An `<img>` laid out at `width` — the diagram's own size unless a box needs another —
    however many pixels its PNG holds.

    Without the width a `RASTER_SCALE` PNG would be laid out at twice its size; with it,
    and `max-width: 100%` from `_BASE_STYLE`, a diagram wider than the page is scaled to
    fit, keeping its proportions.
    """
    encoded = base64.b64encode(rendered.data).decode("ascii")
    laid_out = rendered.width if width is None else width
    return (
        f'<img alt="" style="width: {laid_out:g}px" '
        f'src="data:{rendered.media_type};base64,{encoded}">'
    )


def _table_html(block: TableBlock, references: References, formulas: Formulas) -> str:
    """A table whose header repeats on every page it runs over, its columns from the right where
    its words run from the right."""
    words = words_of(run for row in block.rows for cell in row for run in cell)

    def row_html(row: tuple[tuple[Run, ...], ...], tag: str) -> str:
        return f"<tr>{''.join(_runs_html(tag, cell, references, formulas) for cell in row)}</tr>"

    head = f"<thead>{row_html(block.rows[0], 'th')}</thead>" if block.header else ""
    body = "".join(row_html(row, "td") for row in block.rows[1 if block.header else 0 :])
    return f"<table{_direction_attr(words)}>{head}<tbody>{body}</tbody></table>"


def _formula_html(tex: str, formula: FormulaPicture | None, *, inline: bool) -> str:
    """A formula's picture on the text's own baseline, or its TeX where it has none."""
    if formula is None:
        return f'<code dir="ltr">{escape(tex)}</code>'
    encoded = base64.b64encode(formula.picture.data).decode("ascii")
    place = f"; vertical-align: {-formula.descent:g}px" if inline else ""
    return (
        f'<img alt="{escape(tex)}" style="width: {formula.picture.width:g}px{place}" '
        f'src="data:{formula.picture.media_type};base64,{encoded}">'
    )


def _runs_html(tag: str, runs: tuple[Run, ...], references: References, formulas: Formulas) -> str:
    """One paragraph's, list item's or cell's runs: direction, emphasis, formulas, and each
    citation's number."""
    text = words_of(runs)
    spans: list[str] = []
    for run in runs:
        run_html = (
            _formula_html(run.text, formulas.get((run.text, False)), inline=True)
            if run.math
            else escape(run.text)
        )
        if run.bold:
            run_html = f"<b>{run_html}</b>"
        if run.italic:
            run_html = f"<i>{run_html}</i>"
        if run.link is not None:
            # `Run.link` only ever holds a scheme a destination may use (`writer_content`
            # validates it), so this cannot carry markup — it is still escaped as an
            # attribute, because the text beside it is.
            run_html = f'<a href="{escape(run.link)}">{run_html}</a>'
        if run.citation is not None and run.reference is None:
            run_html += f'<span class="citation">[{references.number(run.citation)}]</span>'
        spans.append(run_html)
    return f"<{tag}{_direction_attr(text)}>{''.join(spans)}</{tag}>"


def render_doc_pdf(
    content: DocContent,
    *,
    title: str,
    language: Language,
    sources: Mapping[uuid.UUID, Source],
    diagrams: Mapping[int, RenderedDiagram],
    formulas: Formulas,
) -> bytes:
    html = _doc_html(
        content,
        title=title,
        language=language,
        sources=sources,
        diagrams=diagrams,
        formulas=formulas,
    )
    return bytes(_weasyprint_html()(string=html).write_pdf())


SLIDE_BODY: Final = (864.0, 480.0)
"""The CSS-pixel box beneath a slide's title: a 10 × 7.5 in page — PPTX's own slide — less
half-inch margins and the title's band. A diagram alone is fitted to it; beside bullets, to
half of it less the gutter."""

_SLIDE_GUTTER: Final = 24.0
"""A quarter inch, as in PPTX."""


def _slides_html(
    content: SlidesContent, *, language: Language, diagrams: Mapping[int, RenderedDiagram]
) -> str:
    """`diagrams` maps a slide's index in `content.slides` to its diagram's rendered picture.

    Laid out as the PPTX deck is (`pptx_export.py`): one slide per 10 × 7.5 in page, the
    diagram beside the bullets — after them in the slide's reading direction, which a
    right-to-left flex row reverses on its own — or in their place, fitted by
    `diagrams.scale_to_fit`.
    """
    parts: list[str] = []
    for index, slide in enumerate(content.slides):
        parts.append(_slide_html(slide, language=language, picture=diagrams.get(index)))
    title = content.slides[0].title
    return f"<html><head>{_head(title)}</head><body>{''.join(parts)}</body></html>"


def _slide_html(slide: Slide, *, language: Language, picture: RenderedDiagram | None) -> str:
    body: list[str] = []
    if slide.bullets:
        bullets = "".join(
            f"<li{_direction_attr(bullet)}>{escape(bullet)}</li>" for bullet in slide.bullets
        )
        body.append(f"<ul>{bullets}</ul>")
    if slide.diagram is not None:
        width, height = SLIDE_BODY
        if slide.bullets:
            width = (width - _SLIDE_GUTTER) / 2
        if picture is not None:
            scale = scale_to_fit(picture, width=width, height=height)
            body.append(
                '<figure class="diagram">'
                f"{_image_html(picture, width=picture.width * scale)}</figure>"
            )
        else:
            label = EXPORT_DIAGRAM_SOURCE.resolve(language)
            body.append(
                f'<div class="diagram-source"><p{_direction_attr(label)}><em>{escape(label)}'
                f'</em></p><pre dir="ltr">{escape(slide.diagram.spec)}</pre></div>'
            )
    direction = _direction_attr(" ".join((slide.title, *slide.bullets)))
    notes = _notes_html(slide, language)
    return (
        f'<div class="slide">'
        f"<h1{_direction_attr(slide.title)}>{escape(slide.title)}</h1>"
        f'<div class="slide-body"{direction}>{"".join(body)}</div>'
        f"{notes}"
        f"</div>"
    )


def _notes_html(slide: Slide, language: Language) -> str:
    """The slide's speaker notes, set apart beneath its body on the same page.

    **PPTX keeps a slide's notes; the PDF dropped them.** A `slides` document is titles,
    bullets and speaker notes (`writer_content.Slide`), so a deck exported to PDF lost one of
    the three things it is made of — and nothing in the PDF could stand in for it, because a
    PDF has no notes pane to open. They are set on the slide's own page, under a rule, in a
    smaller face and labelled, so the slide itself still reads as the slide and the notes
    still reach the student (§16.4). A slide with no notes adds nothing, so a deck of
    note-less slides is still exactly one page each.
    """
    if not slide.notes:
        return ""
    label = EXPORT_NOTES.resolve(language)
    text = escape(slide.notes)
    # Direction from the notes as written, not from their HTML: escaping turns a leading
    # quote into `&quot;`, whose first strong character is the Latin `q` — and an Arabic
    # note opening with a quotation mark was laid out left to right.
    return (
        f'<div class="slide-notes"{_direction_attr(slide.notes)}>'
        f"<p><em>{escape(label)}</em></p><p>{text}</p></div>"
    )


def render_slides_pdf(
    content: SlidesContent, *, language: Language, diagrams: Mapping[int, RenderedDiagram]
) -> bytes:
    html = _slides_html(content, language=language, diagrams=diagrams)
    return bytes(_weasyprint_html()(string=html).write_pdf())


_CSS_PIXELS_PER_INCH: Final = 96
"""CSS fixes an inch at 96 pixels, so a page rendered at `RASTER_SCALE` × 96 dpi holds
`RASTER_SCALE` device pixels per CSS pixel."""


def rasterise(rendered: RenderedDiagram) -> RenderedDiagram:
    """`rendered` as a PNG at `RASTER_SCALE`, drawn by WeasyPrint on a page its own size.

    A PNG is returned unchanged. An SVG is laid out exactly as `_doc_html` lays it out, on a
    page with no margin, and that page is rendered by `render_pages` — the rasteriser the
    ingestion path already uses for PDF pages — at `RASTER_SCALE` pixels per CSS pixel.
    """
    if rendered.media_type == "image/png":
        return rendered
    html = (
        "<html><head><style>"
        f"@page {{ size: {rendered.width:g}px {rendered.height:g}px; margin: 0; }}"
        "html, body { margin: 0; } img { display: block; }"
        f"</style></head><body>{_image_html(rendered)}</body></html>"
    )
    pdf = bytes(_weasyprint_html()(string=html).write_pdf())
    (page,) = render_pages(pdf, pages=(1,), dpi=RASTER_SCALE * _CSS_PIXELS_PER_INCH)
    return RenderedDiagram(
        data=page.content, media_type="image/png", width=rendered.width, height=rendered.height
    )


__all__ = ["rasterise", "render_doc_pdf", "render_slides_pdf"]
