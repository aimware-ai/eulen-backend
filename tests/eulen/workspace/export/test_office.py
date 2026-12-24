"""§16.4's Arabic export tests for DOCX, XLSX and PPTX (§29.2): correct shaping and
direction, asserted against the produced file's own markup rather than assumed.
"""

from __future__ import annotations

import csv
import io
import uuid
import zipfile
from typing import Any

import pytest
from docx import Document as DocxDocument
from docx.oxml.ns import qn
from docx.shared import Emu
from openpyxl import load_workbook
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from eulen.accounts.models import Language
from eulen.services.diagrams import RASTER_SCALE, RenderedDiagram
from eulen.workspace.export.docx_export import _text_width, render_doc_docx
from eulen.workspace.export.layout import EMU_PER_CSS_PIXEL, MONOSPACE
from eulen.workspace.export.pptx_export import render_slides_pptx
from eulen.workspace.export.references import Source
from eulen.workspace.export.xlsx_export import (
    SheetInvalidError,
    SheetTooLargeError,
    iter_sheet_csv,
    render_sheet_csv,
    render_sheet_xlsx,
)
from eulen.workspace.writer_content import (
    BibliographyBlock,
    BibliographyEntry,
    Citation,
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    ParagraphBlock,
    Run,
    SheetCell,
    SheetContent,
    SheetTab,
    Slide,
    SlidesContent,
)

SLIDE_WIDTH = 9_144_000
"""python-pptx's default template: a 10-inch slide, in EMU."""

ARABIC_HEADING = "مقدمة"
ARABIC_PARAGRAPH = "هذا مثال على نص باللغة العربية لاختبار التصدير."
ENGLISH_PARAGRAPH = "This is an English paragraph for comparison."


def _bidi_present(paragraph_xml: str) -> bool:
    return "w:bidi" in paragraph_xml


def test_docx_export_produces_a_reopenable_document() -> None:
    content = DocContent(
        blocks=(
            HeadingBlock(level=1, text="Introduction"),
            ParagraphBlock(runs=(Run(text=ENGLISH_PARAGRAPH),)),
        )
    )
    data = render_doc_docx(
        content, title="My Essay", language=Language.EN, sources={}, diagrams={}, formulas={}
    )
    reopened = DocxDocument(io.BytesIO(data))
    paragraphs = [paragraph.text for paragraph in reopened.paragraphs]
    assert "Introduction" in paragraphs
    assert any(ENGLISH_PARAGRAPH in text for text in paragraphs)


def test_docx_export_sets_bidi_on_arabic_paragraphs_and_not_on_english_ones() -> None:
    content = DocContent(
        blocks=(
            HeadingBlock(level=1, text=ARABIC_HEADING),
            ParagraphBlock(runs=(Run(text=ARABIC_PARAGRAPH),)),
            ParagraphBlock(runs=(Run(text=ENGLISH_PARAGRAPH),)),
        )
    )
    data = render_doc_docx(
        content, title="Mixed", language=Language.EN, sources={}, diagrams={}, formulas={}
    )
    reopened = DocxDocument(io.BytesIO(data))

    by_text = {paragraph.text: paragraph for paragraph in reopened.paragraphs}
    arabic_heading_xml = by_text[ARABIC_HEADING]._p.xml
    arabic_paragraph_xml = by_text[ARABIC_PARAGRAPH]._p.xml
    english_paragraph_xml = by_text[ENGLISH_PARAGRAPH]._p.xml

    assert _bidi_present(arabic_heading_xml)
    assert "w:rtl" in arabic_heading_xml
    assert _bidi_present(arabic_paragraph_xml)
    assert not _bidi_present(english_paragraph_xml)


def _presentation_forms(text: str) -> list[str]:
    """Any Arabic Presentation Form in `text` (U+FB50–U+FDFF, U+FE70–U+FEFF).

    A document must carry **logical-order Unicode** and leave shaping to the renderer. A
    pre-shaped glyph is a rendering frozen into the text: it re-shapes wrongly on the next
    renderer, cannot be searched or copied as the letter it is, and would break the moment the
    surrounding text changed. Checking for it is what makes "the Arabic is correct" about the
    content rather than about one screenshot of it (§22.1).
    """
    return [
        character
        for character in text
        if 0xFB50 <= ord(character) <= 0xFDFF or 0xFE70 <= ord(character) <= 0xFEFF
    ]


def test_docx_directs_a_latin_span_inside_an_arabic_paragraph_from_its_own_text() -> None:
    """Direction is decided **per span**: a Latin term set beside an Arabic one in the same
    paragraph is left alone, so a URL or an English name is not carried right-to-left by the
    paragraph's own direction (§16.4, §22.1)."""
    content = DocContent(
        blocks=(ParagraphBlock(runs=(Run(text=ARABIC_HEADING), Run(text=" DNA replication"))),)
    )

    data = render_doc_docx(
        content, title="t", language=Language.AR, sources={}, diagrams={}, formulas={}
    )
    paragraph = next(
        p for p in DocxDocument(io.BytesIO(data)).paragraphs if ARABIC_HEADING in p.text
    )
    arabic, latin = paragraph.runs

    assert _bidi_present(paragraph._p.xml)
    assert "w:jc" not in paragraph._p.xml, "`right` is the left margin of such a paragraph"
    assert '<w:rtl w:val="1"/>' in arabic._r.xml
    assert '<w:rtl w:val="1"/>' not in latin._r.xml


def test_arabic_content_is_stored_in_logical_order_and_never_pre_shaped() -> None:
    """The same invariant in every Office writer: the text is the student's own codepoints, not
    glyphs. Shaping is the renderer's job and is verified separately at the PDF boundary."""
    docx = render_doc_docx(
        DocContent(blocks=(ParagraphBlock(runs=(Run(text=ARABIC_PARAGRAPH),)),)),
        title=ARABIC_HEADING,
        language=Language.AR,
        sources={},
        diagrams={},
        formulas={},
    )
    docx_paragraphs = _text(docx)
    assert ARABIC_PARAGRAPH in docx_paragraphs
    assert not _presentation_forms("".join(docx_paragraphs))

    xlsx = load_workbook(
        io.BytesIO(
            render_sheet_xlsx(
                SheetContent(
                    sheets=(
                        SheetTab(name="Arabic", cells={"A1": SheetCell(value=ARABIC_PARAGRAPH)}),
                    )
                )
            )
        )
    )
    xlsx_value = xlsx["Arabic"]["A1"].value
    assert xlsx_value == ARABIC_PARAGRAPH
    assert not _presentation_forms(str(xlsx_value))

    pptx = Presentation(
        io.BytesIO(
            render_slides_pptx(
                SlidesContent(slides=(Slide(title=ARABIC_HEADING, bullets=(ARABIC_PARAGRAPH,)),)),
                language=Language.AR,
                diagrams={},
            )
        )
    )
    deck_text = " ".join(
        shape.text_frame.text for shape in pptx.slides[0].shapes if shape.has_text_frame
    )
    assert ARABIC_PARAGRAPH in deck_text
    assert not _presentation_forms(deck_text)


def _text(data: bytes) -> list[str]:
    return [paragraph.text for paragraph in DocxDocument(io.BytesIO(data)).paragraphs]


def test_docx_export_lists_each_cited_passage_by_its_source_and_page() -> None:
    """The regression: the reference list printed `chunk <uuid>` — a row id where the
    module promised "a bibliography of every cited chunk's source". A reference names the
    document and the page, numbered by first citation and reused for a repeat."""
    first, second = uuid.uuid4(), uuid.uuid4()
    content = DocContent(
        blocks=(
            ParagraphBlock(
                runs=(
                    Run(text="a cited claim", citation=Citation(chunk_id=first, quote="claim")),
                    Run(text=" and another", citation=Citation(chunk_id=second, quote="another")),
                )
            ),
            ParagraphBlock(
                runs=(
                    Run(text="the first again", citation=Citation(chunk_id=first, quote="again")),
                )
            ),
        )
    )

    data = render_doc_docx(
        content,
        title="Cited",
        language=Language.EN,
        sources={first: Source(title="Cell Biology", page=41), second: Source(title="Genetics")},
        diagrams={},
        formulas={},
    )

    text = _text(data)
    assert "a cited claim [1] and another [2]" in text
    assert "the first again [1]" in text
    assert text[-3:] == ["References", "[1] Cell Biology, p. 41", "[2] Genetics"]
    assert not any(str(first) in line or str(second) in line for line in text)


def test_a_citation_page_overrides_the_passages_own_and_a_lost_source_shows_its_words() -> None:
    """A passage whose document is gone — a deleted Library item — is named by its snapshot
    when one exists, and by the words quoted from it otherwise. Either way the line is marked
    as removed, because a quotation alone is not a bibliography entry (§16.4)."""
    kept, lost, unsnapshotted = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    content = DocContent(
        blocks=(
            ParagraphBlock(
                runs=(
                    Run(text="one", citation=Citation(chunk_id=kept, quote="one", page=7)),
                    Run(text=" two", citation=Citation(chunk_id=lost, quote="the quoted words")),
                    Run(text=" three", citation=Citation(chunk_id=unsnapshotted, quote="no title")),
                )
            ),
        )
    )

    data = render_doc_docx(
        content,
        title="t",
        language=Language.EN,
        sources={
            kept: Source(title="Anatomy", page=3),
            lost: Source(title="Cell Biology", page=41, removed=True),
        },
        diagrams={},
        formulas={},
    )

    assert _text(data)[-3:] == [
        "[1] Anatomy, p. 7",
        "[2] Cell Biology, p. 41 — source removed",
        "[3] “no title” — source removed",
    ]


def test_an_arabic_students_export_heads_its_sources_in_arabic() -> None:
    """§22.1: every string the student reads exists in both languages — including the
    heading over the sources in the one artifact they hand in."""
    chunk = uuid.uuid4()
    content = DocContent(
        blocks=(
            ParagraphBlock(
                runs=(Run(text=ARABIC_PARAGRAPH, citation=Citation(chunk_id=chunk, quote="مثال")),)
            ),
        )
    )

    data = render_doc_docx(
        content,
        title=ARABIC_HEADING,
        language=Language.AR,
        sources={chunk: Source(title="علم الأحياء", page=12)},
        diagrams={},
        formulas={},
    )

    reopened = DocxDocument(io.BytesIO(data))
    by_text = {paragraph.text: paragraph for paragraph in reopened.paragraphs}
    for text in (ARABIC_HEADING, "المراجع", "[1] علم الأحياء, ص. 12"):
        assert _bidi_present(by_text[text]._p.xml)
        assert "w:rtl" in by_text[text]._p.xml


def test_citations_in_a_list_are_numbered_like_any_other() -> None:
    chunk = uuid.uuid4()
    content = DocContent(
        blocks=(
            ListBlock(
                type="bullet_list",
                items=(
                    (Run(text="a listed claim", citation=Citation(chunk_id=chunk, quote="claim")),),
                    (Run(text="plain item"),),
                ),
            ),
        )
    )

    text = _text(
        render_doc_docx(
            content,
            title="t",
            language=Language.EN,
            sources={chunk: Source(title="Source")},
            diagrams={},
            formulas={},
        )
    )

    assert "a listed claim [1]" in text
    assert "plain item" in text
    assert text[-1] == "[1] Source"


def test_a_diagram_with_no_picture_is_carried_as_its_source_rather_than_a_placeholder() -> None:
    """§16.4.1: where no picture was rendered — Mermaid with no renderer configured, or a
    specification that no longer validates — the specification the student wrote is what
    the export carries, never `[Diagram: …]`."""
    spec = "graph TD\n  A[Question] --> B[Answer]"
    content = DocContent(blocks=(DiagramBlock(format="mermaid", spec=spec),))

    reopened = DocxDocument(
        io.BytesIO(
            render_doc_docx(
                content, title="t", language=Language.EN, sources={}, diagrams={}, formulas={}
            )
        )
    )

    paragraphs = reopened.paragraphs
    texts = [paragraph.text for paragraph in paragraphs]
    assert "Diagram, as its source text:" in texts
    source = paragraphs[texts.index(spec)]
    assert source.runs[0].font.name == MONOSPACE
    assert not any("[Diagram" in text for text in texts)
    assert not reopened.inline_shapes


def _png(width: int, height: int) -> bytes:
    """A PNG of `width` × `height` device pixels, as a renderer at `RASTER_SCALE` returns."""
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def test_a_rendered_diagram_is_embedded_as_its_picture_at_its_own_size() -> None:
    """§16.4.1: the DOCX carries the picture, laid out at the diagram's CSS size — not at
    the PNG's pixel count — and not its source; a diagram with no picture keeps its source."""
    spec = "graph TD\n  A --> B"
    content = DocContent(
        blocks=(
            DiagramBlock(format="chart", spec="{}"),
            DiagramBlock(format="mermaid", spec=spec),
        )
    )
    picture = RenderedDiagram(
        data=_png(320 * RASTER_SCALE, 200 * RASTER_SCALE),
        media_type="image/png",
        width=320,
        height=200,
    )

    reopened = DocxDocument(
        io.BytesIO(
            render_doc_docx(
                content,
                title="t",
                language=Language.EN,
                sources={},
                diagrams={0: picture},
                formulas={},
            )
        )
    )

    (shape,) = reopened.inline_shapes
    assert shape.width == Emu(320 * EMU_PER_CSS_PIXEL)
    assert shape.height == Emu(200 * EMU_PER_CSS_PIXEL)
    texts = [paragraph.text for paragraph in reopened.paragraphs]
    assert texts.count("Diagram, as its source text:") == 1
    assert spec in texts


def test_a_diagram_wider_than_the_page_is_scaled_to_the_text_width() -> None:
    content = DocContent(blocks=(DiagramBlock(format="mermaid", spec="graph LR\n  A --> B"),))
    picture = RenderedDiagram(
        data=_png(3000 * RASTER_SCALE, 300 * RASTER_SCALE),
        media_type="image/png",
        width=3000,
        height=300,
    )

    reopened = DocxDocument(
        io.BytesIO(
            render_doc_docx(
                content,
                title="t",
                language=Language.EN,
                sources={},
                diagrams={0: picture},
                formulas={},
            )
        )
    )

    text_width = _text_width(reopened)
    (shape,) = reopened.inline_shapes
    assert shape.width == text_width
    # Proportions kept: a tenth as tall as it is wide.
    assert abs(shape.height - text_width / 10) <= 1


def test_xlsx_export_sets_right_to_left_only_on_arabic_sheets() -> None:
    content = SheetContent(
        sheets=(
            SheetTab(name="English", cells={"A1": SheetCell(value="Total")}),
            SheetTab(name="Arabic", cells={"A1": SheetCell(value="المجموع")}),
        )
    )
    data = render_sheet_xlsx(content)
    workbook = load_workbook(io.BytesIO(data))

    assert workbook["English"].sheet_view.rightToLeft is False
    assert workbook["Arabic"].sheet_view.rightToLeft is True
    assert workbook["English"]["A1"].value == "Total"
    assert workbook["Arabic"]["A1"].value == "المجموع"


@pytest.mark.parametrize(
    ("formula", "kept"),
    [
        ("SUM(B1:B2)", "=SUM(B1:B2)"),
        ("STDEV.S(B1:B2)", "=_xlfn.STDEV.S(B1:B2)"),
        (
            "IF(B1>2,ifs (B1>1,2),T.INV.2T(B1,2))",
            "=IF(B1>2,_xlfn.IFS(B1>1,2),_xlfn.T.INV.2T(B1,2))",
        ),
        ("SUM(FILTER(B1:B9,C1:C9>1))", "=SUM(_xlfn._xlws.FILTER(B1:B9,C1:C9>1))"),
        ("_xlfn.CONCAT(B1:B2)", "=_xlfn.CONCAT(B1:B2)"),
        ("\"IFS(\"&'IFS (old)'!B1", "=\"IFS(\"&'IFS (old)'!B1"),
        ("AVERGE(B1:B2)", "=AVERGE(B1:B2)"),
    ],
)
def test_a_formula_is_written_as_a_workbook_stores_it(formula: str, kept: str) -> None:
    """A function newer than the file format opens as `#NAME?` unless it carries Excel's prefix.
    Quoted text, a tab's name and a name Excel does not know are written as they are, and a CSV,
    which holds the formula's text, never shows the prefix."""
    content = SheetContent(sheets=(SheetTab(name="S", cells={"A1": SheetCell(formula=formula)}),))

    assert load_workbook(io.BytesIO(render_sheet_xlsx(content)))["S"]["A1"].value == kept
    text = render_sheet_csv(content).decode("utf-8-sig")
    assert next(csv.reader([text])) == [f"'={formula}"]


def test_sheet_csv_export_orders_rows_and_columns() -> None:
    content = SheetContent(
        sheets=(
            SheetTab(
                name="Sheet1",
                cells={
                    "A1": SheetCell(value="Name"),
                    "B1": SheetCell(value="Score"),
                    "A2": SheetCell(value="Alice"),
                    "B2": SheetCell(value=95),
                },
            ),
        )
    )
    csv_bytes = render_sheet_csv(content)
    assert csv_bytes.startswith(b"\xef\xbb\xbf"), "Excel needs the BOM to read UTF-8 Arabic"
    text = csv_bytes.decode("utf-8-sig")
    rows = [line.split(",") for line in text.strip().splitlines()]
    assert rows[0] == ["Name", "Score"]
    assert rows[1] == ["Alice", "95"]


def test_xlsx_export_keeps_a_formula_shaped_value_as_text() -> None:
    """`openpyxl` would type a leading `=` as a formula and a spreadsheet would evaluate it
    when the file is opened. Two independent guards: the stored type is a string (so no formula
    element is written) and `quotePrefix` is Excel's own "this cell is text" flag (§16.4)."""
    content = SheetContent(
        sheets=(
            SheetTab(
                name="Sheet1",
                cells={"A1": SheetCell(value='=HYPERLINK("http://evil.test","x")')},
            ),
        )
    )
    data = render_sheet_xlsx(content)
    workbook = load_workbook(io.BytesIO(data))
    cell = workbook["Sheet1"]["A1"]
    assert cell.data_type == "s"
    assert cell.value == '=HYPERLINK("http://evil.test","x")'
    assert cell.quotePrefix is True
    # Carried by the package, not only by openpyxl's in-memory model.
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        assert 'quotePrefix="1"' in package.read("xl/styles.xml").decode()
        assert "<f>" not in package.read("xl/worksheets/sheet1.xml").decode()


def test_xlsx_export_does_not_run_a_formula_the_writer_would_have_altered() -> None:
    """A document stored before the gate can hold `WEB\\ufffeSERVICE(…)`, which is invalid XML
    and so is saved as `WEBSERVICE(…)` — a character the check never saw removed from the text
    it vetted. The export asks the same rule the write does, so the formula goes out as text."""
    content = SheetContent(
        sheets=(
            SheetTab(
                name="Sheet1",
                cells={
                    "A1": SheetCell(formula="WEB" + chr(0xFFFE) + 'SERVICE("http://evil.test")')
                },
            ),
        )
    )
    data = render_sheet_xlsx(content)
    cell = load_workbook(io.BytesIO(data))["Sheet1"]["A1"]
    assert cell.data_type == "s"
    assert cell.value == '=WEBSERVICE("http://evil.test")'
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        assert "<f>" not in package.read("xl/worksheets/sheet1.xml").decode()


def test_xlsx_export_still_writes_a_vetted_formula_and_a_plain_number() -> None:
    """The defence is narrow: a formula the schema vetted is a formula, and a number is a
    number — a control that broke the spreadsheet would be a different bug (§16.2, §16.4)."""
    content = SheetContent(
        sheets=(
            SheetTab(
                name="Sheet1",
                cells={
                    "A1": SheetCell(formula="SUM(B1:B2)"),
                    "A2": SheetCell(value=-5),
                    "A3": SheetCell(value="100%"),
                },
            ),
        )
    )
    sheet = load_workbook(io.BytesIO(render_sheet_xlsx(content)))["Sheet1"]

    assert sheet["A1"].value == "=SUM(B1:B2)"
    assert sheet["A1"].data_type == "f"
    assert sheet["A2"].value == -5
    assert sheet["A3"].value == "100%"


def test_sheet_csv_neutralises_a_formula_and_keeps_a_number() -> None:
    content = SheetContent(
        sheets=(
            SheetTab(
                name="Sheet1",
                cells={"A1": SheetCell(value="=1+1"), "A2": SheetCell(value=-5)},
            ),
        )
    )
    rows = render_sheet_csv(content).decode("utf-8-sig").strip().splitlines()
    assert rows == ["'=1+1", "-5"]


def test_a_sparse_far_cell_cannot_expand_the_csv_without_bound() -> None:
    """A handful of bytes naming one distant cell used to expand to a table of millions of
    empties; the bound turns that into a refusal rather than an out-of-memory."""
    cells = {f"A{row}": SheetCell(value="x") for row in range(1, 2001)}
    cells["XFD1"] = SheetCell(value="far")
    content = SheetContent(sheets=(SheetTab(name="Sheet1", cells=cells),))
    with pytest.raises(SheetTooLargeError):
        render_sheet_csv(content)


def test_pptx_export_produces_a_reopenable_presentation() -> None:
    content = SlidesContent(
        slides=(Slide(title="Overview", bullets=("Point one", "Point two"), notes="speaker notes"),)
    )
    data = render_slides_pptx(content, language=Language.EN, diagrams={})
    reopened = Presentation(io.BytesIO(data))
    assert len(reopened.slides) == 1
    slide = reopened.slides[0]
    assert slide.shapes.title.text == "Overview"


def test_pptx_export_sets_rtl_on_an_arabic_slide_title() -> None:
    content = SlidesContent(
        slides=(Slide(title=ARABIC_HEADING, bullets=(ARABIC_PARAGRAPH,), notes=ARABIC_PARAGRAPH),)
    )
    data = render_slides_pptx(content, language=Language.AR, diagrams={})
    reopened = Presentation(io.BytesIO(data))
    title_paragraph = reopened.slides[0].shapes.title.text_frame.paragraphs[0]
    assert title_paragraph._p.get_or_add_pPr().get("rtl") == "1"
    notes = reopened.slides[0].notes_slide.notes_text_frame.paragraphs[0]
    assert notes._p.get_or_add_pPr().get("rtl") == "1"


def test_pptx_directs_each_bullet_from_its_own_text() -> None:
    """A mixed deck sets each paragraph by its own script, so an English bullet in an Arabic
    deck is not forced right-to-left (§16.4, §22.1)."""
    content = SlidesContent(
        slides=(Slide(title=ARABIC_HEADING, bullets=(ARABIC_PARAGRAPH, ENGLISH_PARAGRAPH)),)
    )
    deck = Presentation(io.BytesIO(render_slides_pptx(content, language=Language.AR, diagrams={})))

    body = next(
        shape
        for shape in deck.slides[0].shapes
        if shape.has_text_frame and ARABIC_PARAGRAPH in shape.text_frame.text
    )
    arabic, english = body.text_frame.paragraphs

    assert arabic._p.get_or_add_pPr().get("rtl") == "1"
    assert english._p.get_or_add_pPr().get("rtl") == "0"


# --------------------------------------------------------------- a slide's diagram ---

SLIDE_DIAGRAM = DiagramBlock(format="mermaid", spec="flowchart TD\n  A --> B")


def _picture(width: int, height: int) -> RenderedDiagram:
    return RenderedDiagram(
        data=_png(width * RASTER_SCALE, height * RASTER_SCALE),
        media_type="image/png",
        width=width,
        height=height,
    )


def _deck(
    *slides: Slide, diagrams: dict[int, RenderedDiagram], language: Language = Language.EN
) -> Any:
    return Presentation(
        io.BytesIO(
            render_slides_pptx(SlidesContent(slides=slides), language=language, diagrams=diagrams)
        )
    )


def _body_shapes(slide: Any) -> list[Any]:
    return [shape for shape in slide.shapes if shape.shape_id != slide.shapes.title.shape_id]


def test_a_diagram_sits_beside_the_bullets_after_them_in_reading_order() -> None:
    """Left to right: bullets, then the diagram. Right to left: mirrored, so an Arabic slide's
    bullets are read first, from the right."""
    english = _deck(
        Slide(title="Cycle", bullets=("one",), diagram=SLIDE_DIAGRAM),
        diagrams={0: _picture(400, 300)},
    ).slides[0]
    arabic = _deck(
        Slide(title=ARABIC_HEADING, bullets=(ARABIC_PARAGRAPH,), diagram=SLIDE_DIAGRAM),
        diagrams={0: _picture(400, 300)},
        language=Language.AR,
    ).slides[0]

    for slide, bullets_first in ((english, True), (arabic, False)):
        bullets, picture = sorted(
            _body_shapes(slide), key=lambda shape: shape.shape_type == MSO_SHAPE_TYPE.PICTURE
        )
        assert picture.shape_type == MSO_SHAPE_TYPE.PICTURE
        assert (bullets.left < picture.left) is bullets_first
        assert bullets.width < SLIDE_WIDTH // 2


def test_a_diagram_alone_takes_the_body_and_leaves_no_empty_placeholder() -> None:
    deck = _deck(
        Slide(title="Only a diagram", diagram=SLIDE_DIAGRAM), diagrams={0: _picture(900, 300)}
    )

    (picture,) = _body_shapes(deck.slides[0])

    assert picture.shape_type == MSO_SHAPE_TYPE.PICTURE
    # Wider than half the slide: it was given the whole body, fitted to its width.
    assert picture.width > SLIDE_WIDTH // 2
    assert abs(picture.width / picture.height - 3) < 0.01


def test_a_small_diagram_is_enlarged_no_further_than_it_was_drawn() -> None:
    deck = _deck(Slide(title="Tiny", diagram=SLIDE_DIAGRAM), diagrams={0: _picture(100, 50)})

    (picture,) = _body_shapes(deck.slides[0])

    assert picture.width == 100 * RASTER_SCALE * EMU_PER_CSS_PIXEL


def test_a_slide_diagram_with_no_picture_carries_its_labelled_source() -> None:
    deck = _deck(Slide(title="Source", bullets=("x",), diagram=SLIDE_DIAGRAM), diagrams={})

    bullets, source = _body_shapes(deck.slides[0])

    assert bullets.text_frame.text == "x"
    label, spec = source.text_frame.paragraphs[:2]
    assert label.text == "Diagram, as its source text:"
    assert spec.text == "flowchart TD\v  A --> B"
    assert all(run.font.name == MONOSPACE for run in spec.runs)


def test_a_slide_with_nothing_in_its_body_leaves_no_empty_placeholder() -> None:
    """PowerPoint shows an empty body placeholder as "Click to add text" to the student."""
    deck = _deck(Slide(title="Section break"), diagrams={})

    assert _body_shapes(deck.slides[0]) == []


# --------------------------------------------------------------- file metadata ---


def test_docx_export_names_eulen_and_not_its_library() -> None:
    data = render_doc_docx(
        DocContent(blocks=(ParagraphBlock(runs=(Run(text="Hello."),)),)),
        title="My Essay",
        language=Language.EN,
        sources={},
        diagrams={},
        formulas={},
    )
    properties = DocxDocument(io.BytesIO(data)).core_properties
    assert properties.title == "My Essay"
    assert properties.author == "Eulen"
    assert properties.last_modified_by == "Eulen"
    assert "python-docx" not in (properties.comments or "")
    assert properties.created is not None and properties.created.year > 2013


def test_a_long_title_is_whole_on_the_page_and_cut_in_the_file_properties() -> None:
    """A report's title is its question, which may be longer than a core property holds."""
    title = "س" * 256

    document = DocxDocument(
        io.BytesIO(
            render_doc_docx(
                DocContent(blocks=()),
                title=title,
                language=Language.AR,
                sources={},
                diagrams={},
                formulas={},
            )
        )
    )

    assert document.paragraphs[0].text == title
    assert document.core_properties.title == title[:255]


def test_pptx_export_names_eulen_and_not_its_library() -> None:
    data = render_slides_pptx(
        SlidesContent(slides=(Slide(title="Overview"),)), language=Language.EN, diagrams={}
    )
    properties = Presentation(io.BytesIO(data)).core_properties
    assert properties.author == "Eulen"
    assert properties.last_modified_by == "Eulen"
    # The core properties are a different part from `docProps/app.xml`, which kept naming the
    # template's own authoring application (§26.3).
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        application = package.read("docProps/app.xml").decode()
    assert "<Application>Eulen</Application>" in application
    assert "Microsoft" not in application


def test_xlsx_export_names_eulen_and_not_its_library() -> None:
    data = render_sheet_xlsx(
        SheetContent(sheets=(SheetTab(name="S", cells={"A1": SheetCell(value="x")}),))
    )
    workbook = load_workbook(io.BytesIO(data))
    assert workbook.properties.creator == "Eulen"
    assert workbook.properties.lastModifiedBy == "Eulen"
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        application = package.read("docProps/app.xml").decode()
    assert "openpyxl" not in application.lower()
    assert "<Application>Eulen</Application>" in application


def test_a_bold_arabic_run_carries_complex_script_emphasis() -> None:
    """Word applies `w:bCs`/`w:iCs` to Arabic text, not `w:b`/`w:i` (§16.4)."""
    data = render_doc_docx(
        DocContent(
            blocks=(ParagraphBlock(runs=(Run(text=ARABIC_PARAGRAPH, bold=True, italic=True),)),)
        ),
        title=ARABIC_HEADING,
        language=Language.AR,
        sources={},
        diagrams={},
        formulas={},
    )
    reopened = DocxDocument(io.BytesIO(data))
    paragraph = next(p for p in reopened.paragraphs if p.text == ARABIC_PARAGRAPH)
    assert "w:bCs" in paragraph._p.xml
    assert "w:iCs" in paragraph._p.xml


# ---------------------------------------------------- one Arabic word is not a direction ---


def test_a_latin_sentence_holding_one_arabic_word_is_not_reversed() -> None:
    """A paragraph is written in one language and quotes another (§22.1).

    Direction used to be decided by "does any of this text contain Arabic", so one Arabic
    word inside an English sentence reversed the whole paragraph — and one Arabic comment in
    an English workbook turned every cell on the sheet right-to-left. It is now the first
    strong character's direction, which is the rule HTML's `dir="auto"` applies.
    """
    mixed = f"The word {ARABIC_HEADING} appears in an English sentence."
    content = DocContent(blocks=(ParagraphBlock(runs=(Run(text=mixed),)),))

    data = render_doc_docx(
        content, title="t", language=Language.EN, sources={}, diagrams={}, formulas={}
    )
    paragraph = DocxDocument(io.BytesIO(data)).paragraphs[1]

    assert not _bidi_present(paragraph._p.xml)

    workbook = load_workbook(
        io.BytesIO(
            render_sheet_xlsx(
                SheetContent(
                    sheets=(
                        SheetTab(name="Mixed", cells={"A1": SheetCell(value=mixed)}),
                        SheetTab(name="Arabic", cells={"A1": SheetCell(value=ARABIC_PARAGRAPH)}),
                    )
                )
            )
        )
    )

    assert workbook["Mixed"].sheet_view.rightToLeft is False
    assert workbook["Arabic"].sheet_view.rightToLeft is True


# ------------------------------------------------------------ numbered list isolation ---


def _number_id(paragraph: Any) -> str | None:
    properties = paragraph._p.pPr
    numbering = properties.find(qn("w:numPr")) if properties is not None else None
    if numbering is None:
        return None
    instance = numbering.find(qn("w:numId"))
    return instance.get(qn("w:val")) if instance is not None else None


def test_two_numbered_lists_count_independently() -> None:
    """Every "List Number" paragraph shares the one numbering instance its style names, and a new
    instance over the same definition counts on unless it says where it begins (§16.4)."""
    content = DocContent(
        blocks=(
            ListBlock(type="numbered_list", items=((Run(text="first"),), (Run(text="second"),))),
            ParagraphBlock(runs=(Run(text="A break."),)),
            ListBlock(type="numbered_list", items=((Run(text="again"),),)),
            ListBlock(type="numbered_list", items=((Run(text="third"),),), start=3),
        )
    )

    reopened = DocxDocument(
        io.BytesIO(
            render_doc_docx(
                content, title="t", language=Language.EN, sources={}, diagrams={}, formulas={}
            )
        )
    )
    by_text = {paragraph.text: paragraph for paragraph in reopened.paragraphs}

    first, second = (_number_id(by_text[text]) for text in ("first", "second"))
    assert first is not None and first == second, "one list is one numbering instance"

    begins = {
        number.get(qn("w:numId")): override.get(qn("w:val"))
        for number in reopened.part.numbering_part.element.findall(qn("w:num"))
        for override in number.findall(f"{qn('w:lvlOverride')}/{qn('w:startOverride')}")
    }
    lists = [_number_id(by_text[text]) for text in ("first", "again", "third")]
    assert len(set(lists)) == 3, "each list is its own instance"
    assert [begins.get(number) for number in lists] == ["1", "1", "3"]


# ------------------------------------------------------------- spreadsheet safety ---


def test_a_tab_name_xml_cannot_carry_is_repaired_not_refused() -> None:
    """`U+FFFE` is not a character an XLSX may hold. It named the tab, so `openpyxl` raised
    for the whole workbook — a failure the student could never get past, over a character
    that renders as nothing."""
    content = SheetContent(sheets=(SheetTab(name="A￾B", cells={"A1": SheetCell(value="x")}),))

    workbook = load_workbook(io.BytesIO(render_sheet_xlsx(content)))

    assert workbook.sheetnames == ["AB"]


def test_a_tab_named_only_by_an_impossible_character_still_gets_a_name() -> None:
    content = SheetContent(sheets=(SheetTab(name="￾", cells={"A1": SheetCell(value="x")}),))

    assert load_workbook(io.BytesIO(render_sheet_xlsx(content))).sheetnames == ["Sheet"]


def test_a_formula_only_cell_reaches_the_csv_as_its_text() -> None:
    """CSV has no formula cells, so a formula was read as nothing and exported as an empty
    field — the student's own formula, gone. Its text is what it says, and `neutralise` makes
    it text rather than an instruction (§16.4)."""
    content = SheetContent(
        sheets=(
            SheetTab(
                name="Sheet1",
                cells={
                    "A1": SheetCell(formula="SUM(B1:B2)"),
                    "A2": SheetCell(value="=1+1"),
                },
            ),
        )
    )

    rows = render_sheet_csv(content).decode("utf-8-sig").strip().splitlines()

    assert rows == ["'=SUM(B1:B2)", "'=1+1"]


def test_both_formats_refuse_one_address_given_twice() -> None:
    """`A1` and `a1` are the same cell. XLSX refused it while CSV silently kept whichever
    came last, so one document exported two different sheets depending on the format."""
    content = SheetContent(
        sheets=(
            SheetTab(
                name="Sheet1",
                cells={"A1": SheetCell(value="first"), "a1": SheetCell(value="second")},
            ),
        )
    )

    with pytest.raises(SheetInvalidError, match="given twice"):
        render_sheet_xlsx(content)
    with pytest.raises(SheetInvalidError, match="given twice"):
        # Nothing is emitted first: the stream carries no rows when the tab is refused.
        next(iter_sheet_csv(content))


# --------------------------------------------------------------------- links ---

ADDRESS = "https://example.com/paper"


def test_a_link_in_a_report_is_a_link_in_the_docx() -> None:
    """Word follows the relationship a `w:hyperlink` names and ignores a URL left in the text,
    so a link exported as plain text is a link that no longer works."""
    content = DocContent(
        blocks=(
            ParagraphBlock(
                runs=(
                    Run(text="See "),
                    Run(text="the paper", link=ADDRESS),
                )
            ),
        )
    )

    data = render_doc_docx(
        content, title="t", language=Language.EN, sources={}, diagrams={}, formulas={}
    )
    reopened = DocxDocument(io.BytesIO(data))
    paragraph = next(p for p in reopened.paragraphs if "the paper" in p.text)

    (element,) = paragraph._p.findall(qn("w:hyperlink"))
    relationship = element.get(qn("r:id"))
    assert relationship is not None
    assert reopened.part.rels[relationship].target_ref == ADDRESS
    run = element.find(qn("w:r"))
    assert run is not None
    text = run.find(qn("w:t"))
    assert text is not None
    assert text.text == "the paper"


def test_run_properties_are_written_in_the_order_their_schema_declares() -> None:
    """`w:rPr` and `w:pPr` are sequences: `w:bCs` after `w:rtl`, or `w:bidi` after `w:ind`, is a
    part out of the order its schema declares, which Word may refuse to open."""
    entry = "الخطيب، س. (2023). الخلية."
    content = DocContent(
        blocks=(
            ParagraphBlock(runs=(Run(text=ARABIC_PARAGRAPH, bold=True, italic=True),)),
            ListBlock(type="numbered_list", items=((Run(text=ARABIC_HEADING),),)),
            BibliographyBlock(
                entries=(BibliographyEntry(reference=uuid.uuid4(), runs=(Run(text=entry),)),)
            ),
        )
    )

    reopened = DocxDocument(
        io.BytesIO(
            render_doc_docx(
                content, title="t", language=Language.AR, sources={}, diagrams={}, formulas={}
            )
        )
    )
    by_text = {paragraph.text: paragraph for paragraph in reopened.paragraphs}

    def _tags(properties: Any) -> list[str]:
        return [child.tag.split("}")[1] for child in properties]

    run_properties = by_text[ARABIC_PARAGRAPH].runs[0]._r.rPr
    assert _tags(run_properties) == ["b", "bCs", "i", "iCs", "rtl"]
    assert _tags(by_text[ARABIC_HEADING]._p.pPr) == ["pStyle", "numPr", "bidi"]
    assert _tags(by_text[entry]._p.pPr) == ["bidi", "ind"]


# ------------------------------------------------------- a multiline bullet in PPTX ---


def test_a_multiline_bullet_is_one_paragraph_in_one_direction() -> None:
    """`TextFrame.text` splits a newline into *separate paragraphs*, and only the first was
    given a direction — so an Arabic bullet's second line was laid out left-to-right."""
    bullet = f"{ARABIC_PARAGRAPH}\n{ARABIC_HEADING}"

    deck = Presentation(
        io.BytesIO(
            render_slides_pptx(
                SlidesContent(slides=(Slide(title="T", bullets=(bullet,)),)),
                language=Language.AR,
                diagrams={},
            )
        )
    )
    body = next(
        shape
        for shape in deck.slides[0].shapes
        if shape.has_text_frame and shape.text_frame.text.startswith(ARABIC_PARAGRAPH)
    )

    (paragraph,) = body.text_frame.paragraphs
    assert paragraph._p.get_or_add_pPr().get("rtl") == "1"
    # One paragraph, one direction: the newline is a line break inside it, not a second
    # paragraph (`LineBreak` renders as a vertical tab in `paragraph.text`).
    assert paragraph.text.split("\v") == bullet.split("\n")
