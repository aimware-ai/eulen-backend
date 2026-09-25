"""PDF export via an HTML/CSS intermediate, rendered by WeasyPrint (§16.4, §32.18).

**WeasyPrint shapes text through Pango/HarfBuzz**, which is what makes correct Arabic
glyph shaping and bidi reordering achievable at all — a base-14-font PDF library has no
Arabic glyph coverage whatsoever (§32.18). Direction is set the standard, WeasyPrint-
documented way: `dir="rtl"` on the element and `direction: rtl` in its CSS, exactly the
mechanism a browser honours for the same markup.

**WeasyPrint requires Pango and HarfBuzz as system libraries, and an Arabic-capable font**
— not Python packages, and not present by default on Windows or on a bare Linux image. They
are declared where each environment installs its system packages: `nixpacks.toml` for the
deployed image and the test job in `.github/workflows/ci.yml`, which also proves the
library loads before the suite runs, so the PDF tests cannot quietly skip there. The font
matters as much as the shaper: without one carrying Arabic glyphs, Pango shapes correctly
into boxes. `_BASE_STYLE` names Noto, which both environments install.

References are rendered exactly as `docx_export.py` renders them — the same numbering and
source lines (`references.py`). **A diagram is embedded as the SVG `eulen/workspace/diagrams.py`
rendered** (§16.4.1), which WeasyPrint draws natively: a chart always, since it renders in pure
Python, and a Mermaid diagram wherever the deployment configured the renderer. Where there is
no SVG — Mermaid with no renderer, or a specification that fails validation — the diagram is
carried as its labelled specification instead, exactly as DOCX carries every diagram.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Mapping
from html import escape
from typing import Any

from eulen.accounts.copy import EXPORT_DIAGRAM_SOURCE, EXPORT_REFERENCES
from eulen.accounts.models import Language
from eulen.workspace.export.bidi import is_rtl
from eulen.workspace.export.references import References, Source, collect
from eulen.workspace.writer_content import (
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    ParagraphBlock,
    Run,
    Slide,
    SlidesContent,
)


def _weasyprint_html() -> Any:
    """WeasyPrint's `HTML`, imported without leaving its Pillow setting behind.

    Importing `weasyprint` sets `PIL.ImageFile.LOAD_TRUNCATED_IMAGES = True` for the whole
    process (`weasyprint/images.py`). A worker that had rendered one export would from then
    on decode a truncated upload as a partial picture rather than refusing it
    (`knowledge/ingestion/ocr.single_image`), so the same file would be refused or half-read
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
body { font-family: "Noto Sans", "Noto Naskh Arabic", sans-serif; font-size: 12pt; }
[dir="rtl"] { direction: rtl; text-align: right; }
h1, h2, h3 { margin-top: 1em; }
.slide { page-break-after: always; padding: 1cm; }
.slide:last-child { page-break-after: avoid; }
.citation { font-size: 0.8em; vertical-align: super; }
.references { font-size: 0.9em; margin-top: 2em; border-top: 1px solid #ccc; }
pre { font-family: "Noto Sans Mono", monospace; font-size: 0.85em; white-space: pre-wrap; }
figure.diagram { margin: 1em 0; }
figure.diagram img { max-width: 100%; }
"""


def _direction_attr(text: str) -> str:
    return ' dir="rtl"' if is_rtl(text) else ""


def _doc_html(
    content: DocContent,
    *,
    title: str,
    language: Language,
    sources: Mapping[uuid.UUID, Source],
    diagrams: Mapping[int, bytes],
) -> str:
    """`diagrams` maps a diagram block's index in `content.blocks` to its rendered SVG."""
    parts: list[str] = [f"<h1{_direction_attr(title)}>{escape(title)}</h1>"]
    references = collect(content, sources=sources, language=language)

    for index, block in enumerate(content.blocks):
        if isinstance(block, HeadingBlock):
            level = min(block.level + 1, 6)
            parts.append(f"<h{level}{_direction_attr(block.text)}>{escape(block.text)}</h{level}>")
        elif isinstance(block, ParagraphBlock):
            parts.append(_runs_html("p", block.runs, references))
        elif isinstance(block, ListBlock):
            tag = "ul" if block.type == "bullet_list" else "ol"
            items = "".join(_runs_html("li", item, references) for item in block.items)
            parts.append(f"<{tag}>{items}</{tag}>")
        elif isinstance(block, DiagramBlock):
            rendered = diagrams.get(index)
            if rendered is not None:
                encoded = base64.b64encode(rendered).decode("ascii")
                parts.append(
                    '<figure class="diagram">'
                    f'<img alt="" src="data:image/svg+xml;base64,{encoded}"></figure>'
                )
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

    return f"<html><head><style>{_BASE_STYLE}</style></head><body>{''.join(parts)}</body></html>"


def _runs_html(tag: str, runs: tuple[Run, ...], references: References) -> str:
    """One paragraph's or list item's runs: direction, emphasis, and each citation's number."""
    text = "".join(run.text for run in runs)
    spans: list[str] = []
    for run in runs:
        run_html = escape(run.text)
        if run.bold:
            run_html = f"<b>{run_html}</b>"
        if run.italic:
            run_html = f"<i>{run_html}</i>"
        if run.citation is not None:
            run_html += f'<span class="citation">[{references.number(run.citation)}]</span>'
        spans.append(run_html)
    return f"<{tag}{_direction_attr(text)}>{''.join(spans)}</{tag}>"


def render_doc_pdf(
    content: DocContent,
    *,
    title: str,
    language: Language,
    sources: Mapping[uuid.UUID, Source],
    diagrams: Mapping[int, bytes],
) -> bytes:
    html = _doc_html(content, title=title, language=language, sources=sources, diagrams=diagrams)
    return bytes(_weasyprint_html()(string=html).write_pdf())


def _slides_html(content: SlidesContent) -> str:
    parts: list[str] = []
    for slide in content.slides:
        parts.append(_slide_html(slide))
    return f"<html><head><style>{_BASE_STYLE}</style></head><body>{''.join(parts)}</body></html>"


def _slide_html(slide: Slide) -> str:
    bullets = "".join(
        f"<li{_direction_attr(bullet)}>{escape(bullet)}</li>" for bullet in slide.bullets
    )
    return (
        f'<div class="slide">'
        f"<h1{_direction_attr(slide.title)}>{escape(slide.title)}</h1>"
        f"<ul>{bullets}</ul>"
        f"</div>"
    )


def render_slides_pdf(content: SlidesContent) -> bytes:
    html = _slides_html(content)
    return bytes(_weasyprint_html()(string=html).write_pdf())


__all__ = ["render_doc_pdf", "render_slides_pdf"]
