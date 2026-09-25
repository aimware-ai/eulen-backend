"""§16.4's Arabic export test for PDF (§29.2), and the HTML intermediate PDF is rendered from.

**Two layers, asserted separately.** The intermediate is what decides direction — `dir="rtl"`
on an Arabic block is the WeasyPrint-documented mechanism (§32.18) — and it is plain Python,
checked on every machine. The rendered PDF is what proves shaping: that the text reached the
file in Arabic letters, through a font that has them, rather than as missing glyphs.

**The rendering half needs WeasyPrint's system libraries** (Pango, HarfBuzz) and an Arabic
font, which a developer's Windows machine usually lacks. There it skips, saying why. It
cannot skip in CI: `.github/workflows/ci.yml` installs them and imports WeasyPrint as its own
step before the suite runs, so a missing library fails the build instead of quietly dropping
§29.2's PDF test.
"""

from __future__ import annotations

import base64
import contextlib
import io
import unicodedata
import uuid
from typing import Any

import pytest
from pypdf import PdfReader

from eulen.accounts.models import Language
from eulen.workspace.export.pdf_export import _doc_html, _slides_html
from eulen.workspace.export.references import Source
from eulen.workspace.writer_content import (
    Citation,
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    ParagraphBlock,
    Run,
    Slide,
    SlidesContent,
)

ARABIC_HEADING = "مقدمة"
ARABIC_PARAGRAPH = "هذا مثال على نص باللغة العربية لاختبار التصدير."
ENGLISH_PARAGRAPH = "This is an English paragraph for comparison."


def _weasyprint_loads() -> tuple[bool, str]:
    """Probed through the exporter's own import, which puts back the Pillow setting that
    importing WeasyPrint changes for the whole process — a bare `import weasyprint` here,
    at collection time, changed it for every test in the session."""
    from eulen.workspace.export.pdf_export import _weasyprint_html

    try:
        _weasyprint_html()
    except OSError as error:
        return False, f"WeasyPrint's system libraries are not installed here: {error}"
    return True, ""


LOADS, WHY_NOT = _weasyprint_loads()
renders = pytest.mark.skipif(not LOADS, reason=WHY_NOT)


# ------------------------------------------------------------- the HTML intermediate ---


def test_arabic_blocks_are_marked_right_to_left_and_english_ones_are_not() -> None:
    content = DocContent(
        blocks=(
            HeadingBlock(level=1, text=ARABIC_HEADING),
            ParagraphBlock(runs=(Run(text=ARABIC_PARAGRAPH),)),
            ParagraphBlock(runs=(Run(text=ENGLISH_PARAGRAPH),)),
            ListBlock(type="numbered_list", items=((Run(text=ARABIC_HEADING),),)),
        )
    )

    html = _doc_html(content, title=ARABIC_HEADING, language=Language.AR, sources={}, diagrams={})

    assert f'<h2 dir="rtl">{ARABIC_HEADING}</h2>' in html
    assert f'<p dir="rtl">{ARABIC_PARAGRAPH}</p>' in html
    assert f"<p>{ENGLISH_PARAGRAPH}</p>" in html
    assert f'<ol><li dir="rtl">{ARABIC_HEADING}</li></ol>' in html
    assert '[dir="rtl"] { direction: rtl;' in html


def test_references_name_their_sources_in_the_students_language() -> None:
    chunk = uuid.uuid4()
    content = DocContent(
        blocks=(
            ParagraphBlock(
                runs=(Run(text="cited", bold=True, citation=Citation(chunk_id=chunk, quote="q")),)
            ),
        )
    )

    html = _doc_html(
        content,
        title="t",
        language=Language.AR,
        sources={chunk: Source(title="Cell Biology", page=41)},
        diagrams={},
    )

    assert '<b>cited</b><span class="citation">[1]</span>' in html
    assert '<h2 dir="rtl">المراجع</h2>' in html
    assert "[1] Cell Biology, ص. 41" in html
    assert str(chunk) not in html


def test_markup_in_content_is_escaped_never_rendered() -> None:
    """Student and model text reaches the renderer as data: `<script>` is text."""
    content = DocContent(blocks=(ParagraphBlock(runs=(Run(text="<script>x</script>"),)),))

    html = _doc_html(content, title="<b>t</b>", language=Language.EN, sources={}, diagrams={})

    assert "<script>" not in html
    assert "&lt;script&gt;x&lt;/script&gt;" in html
    assert "&lt;b&gt;t&lt;/b&gt;" in html


def test_a_diagram_is_carried_as_its_labelled_source() -> None:
    spec = "graph TD\n  A --> B"
    content = DocContent(blocks=(DiagramBlock(format="mermaid", spec=spec),))

    html = _doc_html(content, title="t", language=Language.EN, sources={}, diagrams={})

    assert "<em>Diagram, as its source text:</em>" in html
    assert '<pre dir="ltr">graph TD\n  A --&gt; B</pre>' in html
    assert "[Diagram" not in html


def test_a_rendered_diagram_is_embedded_as_its_svg_and_its_source_is_not_printed() -> None:
    """§16.4.1: where the job rendered one, the PDF carries the picture, not the text."""
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>'
    content = DocContent(
        blocks=(
            DiagramBlock(format="chart", spec="{}"),
            DiagramBlock(format="mermaid", spec="graph TD\n  A --> B"),
        )
    )

    html = _doc_html(content, title="t", language=Language.EN, sources={}, diagrams={0: svg})

    assert f"data:image/svg+xml;base64,{base64.b64encode(svg).decode()}" in html
    # The second had no rendering (no Mermaid renderer configured): its source instead.
    assert html.count('<pre dir="ltr">') == 1
    assert "graph TD" in html


def test_an_arabic_slide_is_marked_right_to_left() -> None:
    html = _slides_html(
        SlidesContent(slides=(Slide(title=ARABIC_HEADING, bullets=(ARABIC_PARAGRAPH, "Point")),))
    )

    assert f'<h1 dir="rtl">{ARABIC_HEADING}</h1>' in html
    assert f'<li dir="rtl">{ARABIC_PARAGRAPH}</li><li>Point</li>' in html


# ------------------------------------------------------------------- the rendered PDF ---


def _arabic_letters(text: str) -> list[str]:
    """Arabic letters in `text`, presentation forms folded back to the base letter.

    A shaped PDF stores contextual glyph forms and may extract them either way, so what is
    compared is the letters, not their positional variants.
    """
    folded = unicodedata.normalize("NFKC", text)
    return sorted(char for char in folded if "ء" <= char <= "ي")


def _fonts(reader: PdfReader) -> set[str]:
    names: set[str] = set()
    for page in reader.pages:
        resources: Any = page["/Resources"].get_object()
        fonts: Any = resources.get("/Font")
        if fonts is None:
            continue
        for reference in fonts.get_object().values():
            names.add(str(reference.get_object()["/BaseFont"]))
    return names


@renders
def test_an_arabic_document_renders_its_letters_through_an_arabic_font() -> None:
    """§29.2's PDF acceptance test: the Arabic reached the file as Arabic letters, set in a
    font that carries them — not as missing-glyph boxes from a font that does not."""
    from eulen.workspace.export.pdf_export import render_doc_pdf

    content = DocContent(
        blocks=(
            HeadingBlock(level=1, text=ARABIC_HEADING),
            ParagraphBlock(runs=(Run(text=ARABIC_PARAGRAPH),)),
            ParagraphBlock(runs=(Run(text=ENGLISH_PARAGRAPH),)),
        )
    )

    data = render_doc_pdf(content, title="Mixed", language=Language.AR, sources={}, diagrams={})

    assert data.startswith(b"%PDF")
    reader = PdfReader(io.BytesIO(data))
    text = "\n".join(page.extract_text() for page in reader.pages)
    extracted = _arabic_letters(text)
    assert set(_arabic_letters(ARABIC_PARAGRAPH)) <= set(extracted)
    assert len(extracted) >= len(_arabic_letters(ARABIC_HEADING + ARABIC_PARAGRAPH))
    assert "English paragraph" in text
    assert any("Arabic" in name or "Naskh" in name for name in _fonts(reader)), _fonts(reader)


@renders
def test_a_slide_deck_renders_one_page_per_slide() -> None:
    from eulen.workspace.export.pdf_export import render_slides_pdf

    data = render_slides_pdf(
        SlidesContent(
            slides=(
                Slide(title="Overview", bullets=("Point one",)),
                Slide(title=ARABIC_HEADING, bullets=(ARABIC_PARAGRAPH,)),
            )
        )
    )

    reader = PdfReader(io.BytesIO(data))
    assert len(reader.pages) == 2
    assert "Overview" in reader.pages[0].extract_text()
    assert set(_arabic_letters(ARABIC_HEADING)) <= set(
        _arabic_letters(reader.pages[1].extract_text())
    )


def test_loading_the_exporter_leaves_pillows_decoding_strict() -> None:
    """Importing WeasyPrint sets `PIL.ImageFile.LOAD_TRUNCATED_IMAGES` process-wide, which
    would make every later image ingestion in the worker accept a truncated upload as a
    partial picture. Whether or not WeasyPrint loads here, the setting is left as it was."""
    from PIL import ImageFile

    from eulen.workspace.export.pdf_export import _weasyprint_html

    assert ImageFile.LOAD_TRUNCATED_IMAGES is False
    # Where Pango is absent the import fails, and must still have restored the setting.
    with contextlib.suppress(OSError):
        _weasyprint_html()
    assert ImageFile.LOAD_TRUNCATED_IMAGES is False


@renders
def test_rendering_a_pdf_leaves_pillows_decoding_strict() -> None:
    from PIL import ImageFile

    from eulen.workspace.export.pdf_export import render_doc_pdf

    render_doc_pdf(
        DocContent(blocks=(ParagraphBlock(runs=(Run(text=ENGLISH_PARAGRAPH),)),)),
        title="t",
        language=Language.EN,
        sources={},
        diagrams={},
    )

    assert ImageFile.LOAD_TRUNCATED_IMAGES is False
