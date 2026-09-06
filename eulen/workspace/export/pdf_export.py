"""PDF export via an HTML/CSS intermediate, rendered by WeasyPrint (§16.4, §32.18).

**WeasyPrint shapes text through Pango/HarfBuzz**, which is what makes correct Arabic
glyph shaping and bidi reordering achievable at all — a base-14-font PDF library has no
Arabic glyph coverage whatsoever (§32.18). Direction is set the standard, WeasyPrint-
documented way: `dir="rtl"` on the element and `direction: rtl` in its CSS, exactly the
mechanism a browser honours for the same markup.

**WeasyPrint requires Pango, HarfBuzz, cairo and GDK-Pixbuf as system libraries** — not
Python packages, and not present by default on Windows or on a bare Linux image. A
deployment installs them the way it installs Grobid's JVM: as a platform dependency
declared once, not a `pip install`. See `pyproject.toml`'s own note beside the
`weasyprint` dependency.
"""

from __future__ import annotations

from html import escape

from eulen.workspace.export.bidi import is_rtl
from eulen.workspace.writer_content import (
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    ParagraphBlock,
    Slide,
    SlidesContent,
)

_BASE_STYLE = """
@page { margin: 2.5cm; }
body { font-family: "Noto Sans", "Noto Naskh Arabic", sans-serif; font-size: 12pt; }
[dir="rtl"] { direction: rtl; text-align: right; }
h1, h2, h3 { margin-top: 1em; }
.slide { page-break-after: always; padding: 1cm; }
.slide:last-child { page-break-after: avoid; }
.citation { font-size: 0.8em; vertical-align: super; }
.references { font-size: 0.9em; margin-top: 2em; border-top: 1px solid #ccc; }
"""


def _direction_attr(text: str) -> str:
    return ' dir="rtl"' if is_rtl(text) else ""


def _doc_html(content: DocContent, *, title: str) -> str:
    parts: list[str] = [f"<h1{_direction_attr(title)}>{escape(title)}</h1>"]
    citation_index: dict[str, int] = {}

    for block in content.blocks:
        if isinstance(block, HeadingBlock):
            level = min(block.level + 1, 6)
            parts.append(f"<h{level}{_direction_attr(block.text)}>{escape(block.text)}</h{level}>")
        elif isinstance(block, ParagraphBlock):
            text = "".join(run.text for run in block.runs)
            spans: list[str] = []
            for run in block.runs:
                run_html = escape(run.text)
                if run.bold:
                    run_html = f"<b>{run_html}</b>"
                if run.italic:
                    run_html = f"<i>{run_html}</i>"
                if run.citation is not None:
                    number = citation_index.setdefault(
                        str(run.citation.chunk_id), len(citation_index) + 1
                    )
                    run_html += f'<span class="citation">[{number}]</span>'
                spans.append(run_html)
            parts.append(f"<p{_direction_attr(text)}>{''.join(spans)}</p>")
        elif isinstance(block, ListBlock):
            tag = "ul" if block.type == "bullet_list" else "ol"
            items = []
            for item in block.items:
                text = "".join(run.text for run in item)
                items.append(f"<li{_direction_attr(text)}>{escape(text)}</li>")
            parts.append(f"<{tag}>{''.join(items)}</{tag}>")
        elif isinstance(block, DiagramBlock):
            parts.append(f"<p><em>[Diagram: {escape(block.format)}]</em></p>")

    if citation_index:
        references = "".join(
            f"<p>[{number}] chunk {reference}</p>"
            for reference, number in sorted(citation_index.items(), key=lambda pair: pair[1])
        )
        parts.append(f'<div class="references"><h2>References</h2>{references}</div>')

    return f"<html><head><style>{_BASE_STYLE}</style></head><body>{''.join(parts)}</body></html>"


def render_doc_pdf(content: DocContent, *, title: str) -> bytes:
    from weasyprint import HTML

    html = _doc_html(content, title=title)
    return bytes(HTML(string=html).write_pdf())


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
    from weasyprint import HTML

    html = _slides_html(content)
    return bytes(HTML(string=html).write_pdf())


__all__ = ["render_doc_pdf", "render_slides_pdf"]
