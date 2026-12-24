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
import re
import unicodedata
import uuid
from collections.abc import Sequence
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from PIL import Image

if TYPE_CHECKING:
    # `pypdf` is in the `ingest` group, and this import used to be at module level, which made
    # the file uncollatable without that group — taking the HTML half down with it, though that
    # half is plain Python and this module promises it runs on every machine. The rendering
    # tests read what they rendered through pypdf and ask for it by name (`require_module`),
    # which is the difference between a skip a developer can act on and a collection error.
    from pypdf import PdfReader

from eulen.accounts.models import Language
from eulen.services import diagrams
from eulen.services.diagrams import RASTER_SCALE, RenderedDiagram
from eulen.workspace.export.pdf_export import _doc_html, _slides_html
from eulen.workspace.export.references import Source
from eulen.workspace.jobs import WorkspaceJobs, _rendered_diagrams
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
from tests.eulen.knowledge.ingestion.conftest import require_module
from tests.eulen.workspace.conftest import require_arabic_font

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

    html = _doc_html(
        content, title=ARABIC_HEADING, language=Language.AR, sources={}, diagrams={}, formulas={}
    )

    assert f'<h2 dir="rtl">{ARABIC_HEADING}</h2>' in html
    assert f'<p dir="rtl">{ARABIC_PARAGRAPH}</p>' in html
    assert f"<p>{ENGLISH_PARAGRAPH}</p>" in html
    assert f'<ol><li dir="rtl">{ARABIC_HEADING}</li></ol>' in html
    assert '[dir="rtl"] { direction: rtl;' in html


def test_a_numbered_list_keeps_the_number_it_starts_at() -> None:
    """The DOCX writes `w:startOverride` and the PDF wrote a bare `<ol>`, so the same report
    printed 3, 4 in Word and 1, 2 in the PDF — and the second block of a list split at
    `MAX_LIST_ITEMS` restarted its count in the middle."""
    content = DocContent(
        blocks=(
            ListBlock(type="numbered_list", items=((Run(text="three"),),), start=3),
            ListBlock(type="numbered_list", items=((Run(text="first"),),)),
            ListBlock(type="bullet_list", items=((Run(text="point"),),)),
        )
    )

    html = _doc_html(content, title="t", language=Language.EN, sources={}, diagrams={}, formulas={})

    assert '<ol start="3"><li>three</li></ol>' in html
    # A list that starts where a list normally starts carries no attribute, and a bullet
    # list never does.
    assert "<ol><li>first</li></ol>" in html
    assert "<ul><li>point</li></ul>" in html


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
        formulas={},
    )

    assert '<b>cited</b><span class="citation">[1]</span>' in html
    assert '<h2 dir="rtl">المراجع</h2>' in html
    assert "[1] Cell Biology, ص. 41" in html
    assert str(chunk) not in html


def test_markup_in_content_is_escaped_never_rendered() -> None:
    """Student and model text reaches the renderer as data: `<script>` is text."""
    content = DocContent(blocks=(ParagraphBlock(runs=(Run(text="<script>x</script>"),)),))

    html = _doc_html(
        content, title="<b>t</b>", language=Language.EN, sources={}, diagrams={}, formulas={}
    )

    assert "<script>" not in html
    assert "&lt;script&gt;x&lt;/script&gt;" in html
    assert "&lt;b&gt;t&lt;/b&gt;" in html


def test_a_diagram_is_carried_as_its_labelled_source() -> None:
    spec = "graph TD\n  A --> B"
    content = DocContent(blocks=(DiagramBlock(format="mermaid", spec=spec),))

    html = _doc_html(content, title="t", language=Language.EN, sources={}, diagrams={}, formulas={})

    assert "<em>Diagram, as its source text:</em>" in html
    assert '<pre dir="ltr">graph TD\n  A --&gt; B</pre>' in html
    assert "[Diagram" not in html


def test_a_rendered_diagram_is_embedded_as_its_picture_and_its_source_is_not_printed() -> None:
    """§16.4.1: where the job rendered one, the PDF carries the picture, not the text — a
    chart as its SVG, a Mermaid diagram as its PNG, each laid out at its own CSS size."""
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>'
    png = b"\x89PNG\r\n\x1a\n"
    content = DocContent(
        blocks=(
            DiagramBlock(format="chart", spec="{}"),
            DiagramBlock(format="mermaid", spec="graph TD\n  A --> B"),
            DiagramBlock(format="mermaid", spec="graph LR\n  C --> D"),
        )
    )
    rendered = {
        0: RenderedDiagram(data=svg, media_type="image/svg+xml", width=10, height=10),
        1: RenderedDiagram(data=png, media_type="image/png", width=240.5, height=80),
    }

    html = _doc_html(
        content, title="t", language=Language.EN, sources={}, diagrams=rendered, formulas={}
    )

    assert (
        '<img alt="" style="width: 10px" '
        f'src="data:image/svg+xml;base64,{base64.b64encode(svg).decode()}">'
    ) in html
    assert (
        '<img alt="" style="width: 240.5px" '
        f'src="data:image/png;base64,{base64.b64encode(png).decode()}">'
    ) in html
    # The third had no rendering (no Mermaid renderer configured): its source instead.
    assert html.count('<pre dir="ltr">') == 1
    assert "graph LR" in html
    assert "graph TD" not in html


def test_a_link_in_a_report_keeps_its_destination() -> None:
    """A PDF renders whatever the HTML says: a link exported as its text is a link the
    reader can no longer follow."""
    content = DocContent(
        blocks=(
            ParagraphBlock(
                runs=(
                    Run(text="See "),
                    Run(text="the paper", link="https://example.com/paper?q=1&r=2"),
                    Run(text=" for more."),
                )
            ),
        )
    )

    html = _doc_html(content, title="t", language=Language.EN, sources={}, diagrams={}, formulas={})

    assert '<a href="https://example.com/paper?q=1&amp;r=2">the paper</a>' in html


LINES = ("Roses are red,", "violets are blue.")


def test_a_line_break_inside_a_text_is_kept() -> None:
    """The editor and the DOCX keep it; HTML folds it into a space unless its style says not to."""
    content = DocContent(blocks=(ParagraphBlock(runs=(Run(text="\n".join(LINES)),)),))

    html = _doc_html(content, title="t", language=Language.EN, sources={}, diagrams={}, formulas={})

    assert f"<p>{LINES[0]}\n{LINES[1]}</p>" in html
    assert re.search(r"^body \{[^}]*white-space: pre-wrap;", html, re.MULTILINE)


def test_a_slide_keeps_its_speaker_notes() -> None:
    """A `slides` document is titles, bullets and speaker notes; PPTX kept all three and the
    PDF dropped the third, which is the one with no pane to open in a PDF."""
    content = SlidesContent(
        slides=(
            Slide(title="Overview", bullets=("point",), notes=ENGLISH_PARAGRAPH),
            Slide(title="Silent"),
        )
    )

    html = _slides_html(content, language=Language.EN, diagrams={})

    assert "Speaker notes:" in html
    assert f"<p>{ENGLISH_PARAGRAPH}</p>" in html
    # A slide with none adds nothing, so a note-less deck is still one page per slide.
    assert html.count('class="slide-notes"') == 1


def test_arabic_speaker_notes_are_marked_right_to_left_and_labelled_in_arabic() -> None:
    content = SlidesContent(slides=(Slide(title=ARABIC_HEADING, notes=ARABIC_PARAGRAPH),))

    html = _slides_html(content, language=Language.AR, diagrams={})

    assert "ملاحظات المتحدث:" in html
    assert '<div class="slide-notes" dir="rtl"><p><em>ملاحظات المتحدث:</em></p>' in html


def test_arabic_notes_opening_with_a_quotation_mark_are_still_right_to_left() -> None:
    """Direction was read off the HTML-escaped notes, so a leading `"` became `&quot;` and the
    entity's `q` — a Latin letter — decided the paragraph: Arabic notes were laid out left to
    right whenever they opened with a quotation mark, while the slide's title and bullets did
    not."""
    content = SlidesContent(slides=(Slide(title=ARABIC_HEADING, notes='"مرحبا بكم" هذه ملاحظة'),))

    html = _slides_html(content, language=Language.AR, diagrams={})

    assert '<div class="slide-notes" dir="rtl">' in html
    assert "&quot;مرحبا بكم&quot; هذه ملاحظة" in html


def test_an_arabic_slide_is_marked_right_to_left() -> None:
    html = _slides_html(
        SlidesContent(slides=(Slide(title=ARABIC_HEADING, bullets=(ARABIC_PARAGRAPH, "Point")),)),
        language=Language.AR,
        diagrams={},
    )

    assert f'<h1 dir="rtl">{ARABIC_HEADING}</h1>' in html
    assert f'<li dir="rtl">{ARABIC_PARAGRAPH}</li><li>Point</li>' in html
    # The body reads right to left too, so its diagram column falls on the left.
    assert '<div class="slide-body" dir="rtl">' in html


def test_a_slide_diagram_is_fitted_beside_its_bullets_or_alone() -> None:
    """The PPTX deck's rule (`diagrams.scale_to_fit`): half the body beside bullets, the
    whole body alone, never enlarged past the resolution it was drawn at."""
    diagram = DiagramBlock(format="mermaid", spec="flowchart LR\n  A --> B")
    wide = RenderedDiagram(data=b"png", media_type="image/png", width=2_000, height=100)
    content = SlidesContent(
        slides=(
            Slide(title="Beside", bullets=("a",), diagram=diagram),
            Slide(title="Alone", diagram=diagram),
            Slide(title="No picture", diagram=diagram),
        )
    )

    html = _slides_html(content, language=Language.EN, diagrams={0: wide, 1: wide})

    assert '<img alt="" style="width: 420px"' in html  # (864 - 24) / 2, beside the bullets
    assert '<img alt="" style="width: 864px"' in html  # the whole body, alone
    assert html.count("<em>Diagram, as its source text:</em>") == 1
    assert '<pre dir="ltr">flowchart LR\n  A --&gt; B</pre>' in html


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
    require_module("pypdf")
    require_arabic_font()

    from pypdf import PdfReader

    from eulen.workspace.export.pdf_export import render_doc_pdf

    content = DocContent(
        blocks=(
            HeadingBlock(level=1, text=ARABIC_HEADING),
            ParagraphBlock(runs=(Run(text=ARABIC_PARAGRAPH),)),
            ParagraphBlock(runs=(Run(text=ENGLISH_PARAGRAPH),)),
        )
    )

    data = render_doc_pdf(
        content, title="Mixed", language=Language.AR, sources={}, diagrams={}, formulas={}
    )

    assert data.startswith(b"%PDF")
    reader = PdfReader(io.BytesIO(data))
    text = "\n".join(page.extract_text() for page in reader.pages)
    extracted = _arabic_letters(text)
    assert set(_arabic_letters(ARABIC_PARAGRAPH)) <= set(extracted)
    assert len(extracted) >= len(_arabic_letters(ARABIC_HEADING + ARABIC_PARAGRAPH))
    assert "English paragraph" in text
    assert any("Arabic" in name or "Naskh" in name for name in _fonts(reader)), _fonts(reader)


def _arabic_sequence(text: str) -> str:
    """Arabic letters in `text` **in the order they appear**, presentation forms folded back.

    `_arabic_letters` answers "is every letter there"; this answers "are they in the order they
    were written", which is what a bidi reordering bug breaks — a reversed or reordered line
    still contains every letter, so membership alone cannot see it.
    """
    return "".join(
        character for character in unicodedata.normalize("NFKC", text) if "ء" <= character <= "ي"
    )


def test_a_mixed_block_is_marked_right_to_left_with_its_latin_left_alone() -> None:
    """Direction is per block, and the Latin inside it is the student's own text — the HTML
    intermediate WeasyPrint reorders is where that decision is made and can be asserted without
    a PDF engine (§22.1)."""
    mixed = f"{ARABIC_PARAGRAPH} DNA replication"
    content = DocContent(blocks=(ParagraphBlock(runs=(Run(text=mixed),)),))

    html = _doc_html(content, title="m", language=Language.AR, sources={}, diagrams={}, formulas={})

    assert f'<p dir="rtl">{mixed}</p>' in html


@renders
def test_a_mixed_arabic_and_latin_line_keeps_its_order_and_its_latin_text() -> None:
    """§22.1's PDF half, on the case naive shaping gets wrong: an English term inside an Arabic
    sentence. The Arabic letters reach the file in logical order, and the Latin survives."""
    require_module("pypdf")

    from pypdf import PdfReader

    from eulen.workspace.export.pdf_export import render_doc_pdf

    mixed = f"{ARABIC_HEADING} DNA replication"
    content = DocContent(blocks=(ParagraphBlock(runs=(Run(text=mixed),)),))

    data = render_doc_pdf(
        content, title="m", language=Language.AR, sources={}, diagrams={}, formulas={}
    )
    text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(data)).pages)

    assert _arabic_sequence(ARABIC_HEADING) in _arabic_sequence(text)
    assert "DNA replication" in text


@renders
def test_a_line_break_inside_a_text_is_printed() -> None:
    require_module("pypdf")

    from pypdf import PdfReader

    from eulen.workspace.export.pdf_export import render_doc_pdf

    content = DocContent(blocks=(ParagraphBlock(runs=(Run(text="\n".join(LINES)),)),))

    data = render_doc_pdf(
        content, title="t", language=Language.EN, sources={}, diagrams={}, formulas={}
    )

    (page,) = PdfReader(io.BytesIO(data)).pages
    assert {line.strip() for line in page.extract_text().splitlines()} >= set(LINES)


@renders
def test_a_slide_deck_renders_one_page_per_slide() -> None:
    require_module("pypdf")

    from pypdf import PdfReader

    from eulen.workspace.export.pdf_export import render_slides_pdf

    data = render_slides_pdf(
        SlidesContent(
            slides=(
                Slide(title="Overview", bullets=("Point one",)),
                Slide(title=ARABIC_HEADING, bullets=(ARABIC_PARAGRAPH,)),
            )
        ),
        language=Language.EN,
        diagrams={},
    )

    reader = PdfReader(io.BytesIO(data))
    assert len(reader.pages) == 2
    # A slide's page is PPTX's own 10 x 7.5 inches, not a portrait sheet of paper.
    assert [float(value) for value in reader.pages[0].mediabox[2:]] == [720.0, 540.0]
    assert "Overview" in reader.pages[0].extract_text()
    assert set(_arabic_letters(ARABIC_HEADING)) <= set(
        _arabic_letters(reader.pages[1].extract_text())
    )


@renders
def test_a_rendered_deck_carries_a_slides_speaker_notes_on_its_page() -> None:
    """The notes reached the file, on the slide's own page — not dropped as they were, and
    not spilled onto a page of their own."""
    require_module("pypdf")

    from pypdf import PdfReader

    from eulen.workspace.export.pdf_export import render_slides_pdf

    data = render_slides_pdf(
        SlidesContent(
            slides=(Slide(title="Overview", bullets=("Point one",), notes="Say this slowly."),)
        ),
        language=Language.EN,
        diagrams={},
    )

    reader = PdfReader(io.BytesIO(data))
    assert len(reader.pages) == 1
    assert "Say this slowly." in reader.pages[0].extract_text()


def _chart(title: str) -> diagrams.ChartSpec:
    return diagrams.validate_chart(
        {
            "kind": "bar",
            "title": title,
            "categories": ["1", "2"],
            "series": [{"name": "2026", "values": [3.0, 5.0]}],
        }
    )


async def test_a_chart_with_arabic_in_it_is_drawn_where_its_letters_join() -> None:
    """§16.4.1's RTL obligation for a chart. WeasyPrint sets an SVG's text a letter at a time from
    the left, so this chart is drawn where Mermaid is, and carries its source where that cannot be
    had. A chart in English needs no browser."""
    drawn = RenderedDiagram(data=b"png", media_type="image/png", width=1, height=1)

    class Browser:
        async def render(self, specs: Sequence[object]) -> list[RenderedDiagram | None]:
            return [drawn] * len(specs)

    blocks = {
        0: DiagramBlock(format="chart", spec=_chart("Marks").model_dump_json()),
        1: DiagramBlock(format="chart", spec=_chart("درجات الطلاب").model_dump_json()),
        2: DiagramBlock(format="mermaid", spec="flowchart TD\n  A --> B"),
    }
    vectors = diagrams.render_chart(_chart("Marks"))
    for browser, expected in (
        (Browser(), {0: vectors, 1: drawn, 2: drawn}),
        (None, {0: vectors}),
    ):
        jobs = SimpleNamespace(diagrams=browser, diagram_max_characters=20_000)
        assert await _rendered_diagrams(cast(WorkspaceJobs, jobs), blocks) == expected


@renders
def test_a_chart_rasterises_to_a_png_at_the_raster_scale_with_its_labels_drawn() -> None:
    """DOCX's chart: a PNG `RASTER_SCALE` times the chart's layout size, with ink where the
    title is — a missing font draws a chart with no words at all, and nothing else would
    notice."""
    from eulen.workspace.export.pdf_export import rasterise

    chart = diagrams.render_chart(_chart("Marks"))
    rasterised = rasterise(chart)

    assert rasterised.media_type == "image/png"
    assert (rasterised.width, rasterised.height) == (chart.width, chart.height)
    image = Image.open(io.BytesIO(rasterised.data)).convert("L")
    # Within a pixel: PDFium rounds a page's point size up to whole pixels.
    assert abs(image.width - chart.width * RASTER_SCALE) <= 1
    assert abs(image.height - chart.height * RASTER_SCALE) <= 1
    title_band = image.crop((0, 0, image.width, 36 * RASTER_SCALE))
    assert min(title_band.tobytes()) < 128, "the title drew no ink"


_BAR = re.compile(r'<rect x="([\d.]+)" y="([\d.]+)" width="([\d.]+)" height="([\d.]+)" fill=')
"""A drawn bar: its box, then its paint — a slot's color, or a texture past the sixth series."""


def _seven_series() -> diagrams.ChartSpec:
    """One more series than there are slots, so the last bar is the first slot under a
    texture."""
    return diagrams.validate_chart(
        {
            "kind": "bar",
            "title": "",
            "categories": ["a"],
            "series": [{"name": f"s{i}", "values": [6]} for i in range(7)],
        }
    )


def _bar_boxes(rendered: RenderedDiagram) -> list[tuple[float, ...]]:
    """Each bar's box in the rasterised picture's pixels, in series order."""
    svg = rendered.data.decode().partition('width="10" height="10"')[0]
    return [tuple(float(value) * RASTER_SCALE for value in bar) for bar in _BAR.findall(svg)]


def _close(pixel: tuple[int, ...], colour: str) -> bool:
    """Within two levels a channel: the color a PDF carries, read back through PDFium."""
    want = tuple(int(colour[i : i + 2], 16) for i in (1, 3, 5))
    return all(abs(a - b) <= 2 for a, b in zip(pixel[:3], want, strict=True))


@renders
def test_an_exported_chart_is_drawn_in_the_light_palette_on_the_documents_own_page() -> None:
    """§5.5 of `06-color.md`: an export is drawn in the light palette, deliberately, and on no
    ground of its own — each bar is its slot's light color and the chart's corner is the
    page's white, through WeasyPrint and PDFium exactly as DOCX's picture is made."""
    from eulen.workspace.export.pdf_export import rasterise

    chart = diagrams.render_chart(_seven_series())
    image = Image.open(io.BytesIO(rasterise(chart).data)).convert("RGB")

    light = diagrams.CHART_COLORS["light"].series
    for slot, (x, y, width, height) in enumerate(_bar_boxes(chart)[:6]):
        centre = image.getpixel((round(x + width / 2), round(y + height / 2)))
        assert isinstance(centre, tuple) and _close(centre, light[slot]), (slot, centre)
    corner = image.getpixel((2, image.height - 3))
    assert isinstance(corner, tuple) and _close(corner, "#FFFFFF")


@renders
def test_a_texture_reaches_the_export() -> None:
    """The seventh series is the first slot again, told apart by its stripes: WeasyPrint draws
    the pattern, so the bar holds both Royal Blue and the stripes' surface color."""
    from eulen.workspace.export.pdf_export import rasterise

    chart = diagrams.render_chart(_seven_series())
    image = Image.open(io.BytesIO(rasterise(chart).data)).convert("RGB")
    x, y, width, height = _bar_boxes(chart)[6]

    patch = [
        pixel
        for dx in range(2, int(width) - 2)
        for dy in range(int(height / 3), int(height / 3) + 24)
        if isinstance(pixel := image.getpixel((round(x + dx), round(y + dy))), tuple)
    ]
    light = diagrams.CHART_COLORS["light"]
    assert any(_close(pixel, light.series[0]) for pixel in patch)
    assert any(_close(pixel, light.surface) for pixel in patch)


def test_rasterising_a_png_returns_it_unchanged() -> None:
    from eulen.workspace.export.pdf_export import rasterise

    png = RenderedDiagram(data=b"png", media_type="image/png", width=1, height=1)

    assert rasterise(png) is png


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
        formulas={},
    )

    assert ImageFile.LOAD_TRUNCATED_IMAGES is False


def test_the_pdf_head_names_eulen_and_the_documents_title() -> None:
    """The HTML intermediate carries the metadata WeasyPrint writes into the PDF (§26.3)."""
    content = DocContent(blocks=(ParagraphBlock(runs=(Run(text=ENGLISH_PARAGRAPH),)),))

    html = _doc_html(
        content, title="Essay", language=Language.EN, sources={}, diagrams={}, formulas={}
    )

    assert "<title>Essay</title>" in html
    assert '<meta name="author" content="Eulen">' in html
    assert '<meta name="generator" content="Eulen">' in html


@renders
def test_a_rendered_pdf_carries_eulen_and_the_documents_title() -> None:
    require_module("pypdf")

    from pypdf import PdfReader

    from eulen.workspace.export.pdf_export import render_doc_pdf

    data = render_doc_pdf(
        DocContent(blocks=(ParagraphBlock(runs=(Run(text=ENGLISH_PARAGRAPH),)),)),
        title="Essay",
        language=Language.EN,
        sources={},
        diagrams={},
        formulas={},
    )

    information = PdfReader(io.BytesIO(data)).metadata
    assert information is not None
    assert information.title == "Essay"
    assert information.author == "Eulen"
