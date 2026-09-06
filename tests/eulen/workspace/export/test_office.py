"""§16.4's Arabic export tests for DOCX, XLSX and PPTX (§29.2): correct shaping and
direction, asserted against the produced file's own markup rather than assumed.
"""

from __future__ import annotations

import io

from docx import Document as DocxDocument
from openpyxl import load_workbook
from pptx import Presentation

from eulen.workspace.export.docx_export import render_doc_docx
from eulen.workspace.export.pptx_export import render_slides_pptx
from eulen.workspace.export.xlsx_export import render_sheet_csv, render_sheet_xlsx
from eulen.workspace.writer_content import (
    Citation,
    DocContent,
    HeadingBlock,
    ParagraphBlock,
    Run,
    SheetCell,
    SheetContent,
    SheetTab,
    Slide,
    SlidesContent,
)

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
    data = render_doc_docx(content, title="My Essay")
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
    data = render_doc_docx(content, title="Mixed")
    reopened = DocxDocument(io.BytesIO(data))

    by_text = {paragraph.text: paragraph for paragraph in reopened.paragraphs}
    arabic_heading_xml = by_text[ARABIC_HEADING]._p.xml
    arabic_paragraph_xml = by_text[ARABIC_PARAGRAPH]._p.xml
    english_paragraph_xml = by_text[ENGLISH_PARAGRAPH]._p.xml

    assert _bidi_present(arabic_heading_xml)
    assert _bidi_present(arabic_paragraph_xml)
    assert not _bidi_present(english_paragraph_xml)


def test_docx_export_appends_a_reference_list_for_cited_runs() -> None:
    import uuid

    chunk_id = uuid.uuid4()
    content = DocContent(
        blocks=(
            ParagraphBlock(
                runs=(
                    Run(
                        text="a cited claim",
                        citation=Citation(chunk_id=chunk_id, quote="a cited claim"),
                    ),
                )
            ),
        )
    )
    data = render_doc_docx(content, title="Cited")
    reopened = DocxDocument(io.BytesIO(data))
    full_text = "\n".join(paragraph.text for paragraph in reopened.paragraphs)
    assert "[1]" in full_text
    assert "References" in full_text
    assert str(chunk_id) in full_text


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


def test_xlsx_export_writes_formulas_with_a_leading_equals_sign() -> None:
    content = SheetContent(
        sheets=(SheetTab(name="Sheet1", cells={"A1": SheetCell(formula="SUM(B1:B2)")}),)
    )
    data = render_sheet_xlsx(content)
    workbook = load_workbook(io.BytesIO(data))
    assert workbook["Sheet1"]["A1"].value == "=SUM(B1:B2)"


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
    text = csv_bytes.decode("utf-8")
    rows = [line.split(",") for line in text.strip().splitlines()]
    assert rows[0] == ["Name", "Score"]
    assert rows[1] == ["Alice", "95"]


def test_pptx_export_produces_a_reopenable_presentation() -> None:
    content = SlidesContent(
        slides=(Slide(title="Overview", bullets=("Point one", "Point two"), notes="speaker notes"),)
    )
    data = render_slides_pptx(content)
    reopened = Presentation(io.BytesIO(data))
    assert len(reopened.slides) == 1
    slide = reopened.slides[0]
    assert slide.shapes.title.text == "Overview"


def test_pptx_export_sets_rtl_on_an_arabic_slide_title() -> None:
    content = SlidesContent(slides=(Slide(title=ARABIC_HEADING, bullets=(ARABIC_PARAGRAPH,)),))
    data = render_slides_pptx(content)
    reopened = Presentation(io.BytesIO(data))
    title_paragraph = reopened.slides[0].shapes.title.text_frame.paragraphs[0]
    assert title_paragraph._p.get_or_add_pPr().get("rtl") == "1"
