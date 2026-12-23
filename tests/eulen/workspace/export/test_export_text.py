"""A document an XML writer refuses is exported, not failed (§16.4).

`writer_content` bounds *length* only, so a stored document can hold a character XML 1.0
cannot represent — a form feed an uploaded text file carried, a control character a PDF's
text layer embedded, anything a document stored before the write gate had its rules. Measured
2026-10-16, rendering one raised for the whole document: `ValueError: All strings must be XML
compatible` from DOCX, `IllegalCharacterError` from XLSX, and `ValueError` from PPTX for
`U+FFFE`/`U+FFFF`. Each test below asserts the property — the render succeeds and the rest of
the text is untouched — rather than the fix.
"""

from __future__ import annotations

import io

import pytest
from docx import Document as DocxDocument
from openpyxl import load_workbook
from pptx import Presentation

from eulen.accounts.models import Language
from eulen.workspace.export import render_doc_docx, render_sheet_xlsx, render_slides_pptx, xml_safe
from eulen.workspace.writer_content import (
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

# Every character class XML 1.0's `Char` production excludes, plus the two non-characters a
# reader cannot see and the control a truncated file leaves behind.
ILLEGAL_CHARACTERS = {
    "nul": "\x00",
    "start-of-heading": "\x01",
    "backspace": "\x08",
    "vertical-tab": "\x0b",
    "form-feed": "\x0c",
    "pro": "\x1b",
    "unit-separator": "\x1f",
    "noncharacter-fffe": "\ufffe",
    "noncharacter-ffff": "\uffff",
}

LEGAL_INVISIBLE = {
    "tab": "\t",
    "line-feed": "\n",
    "carriage-return": "\r",
    "arabic-zwnj": "\u200c",
    "rtl-mark": "\u200f",
    "emoji-selector": "\ufe0f",
}


def doc_with(text: str, *, title: str = "A Title") -> DocContent:
    return DocContent(
        blocks=(
            HeadingBlock(level=1, text=f"Heading{text}Here"),
            ParagraphBlock(runs=(Run(text=f"Alpha{text}Beta"),)),
        )
    )


def sheet_with(value: str) -> SheetContent:
    return SheetContent(
        sheets=(SheetTab(name="Tab", cells={"A1": SheetCell(value=f"Cell{value}Value")}),)
    )


def slides_with(text: str) -> SlidesContent:
    return SlidesContent(
        slides=(
            Slide(
                title=f"Slide{text}Title",
                bullets=(f"Bullet{text}One", "Second"),
                notes=f"Notes{text}Here",
            ),
        )
    )


@pytest.mark.parametrize("character", ILLEGAL_CHARACTERS.values(), ids=ILLEGAL_CHARACTERS)
def test_a_docx_export_keeps_a_document_whose_text_carries_an_illegal_character(
    character: str,
) -> None:
    data = render_doc_docx(
        doc_with(character, title=f"Title{character}Here"),
        title=f"Title{character}Here",
        language=Language.EN,
        sources={},
        diagrams={},
        formulas={},
    )

    reopened = DocxDocument(io.BytesIO(data))
    texts = [paragraph.text for paragraph in reopened.paragraphs]

    assert any("AlphaBeta" in text for text in texts)
    assert any("HeadingHere" in text for text in texts)
    assert "TitleHere" in texts


@pytest.mark.parametrize("character", ILLEGAL_CHARACTERS.values(), ids=ILLEGAL_CHARACTERS)
def test_an_xlsx_export_keeps_a_sheet_whose_cells_carry_an_illegal_character(
    character: str,
) -> None:
    data = render_sheet_xlsx(sheet_with(character))

    reopened = load_workbook(io.BytesIO(data))
    assert reopened["Tab"]["A1"].value == "CellValue"


@pytest.mark.parametrize("character", ILLEGAL_CHARACTERS.values(), ids=ILLEGAL_CHARACTERS)
def test_a_pptx_export_keeps_a_deck_whose_text_carries_an_illegal_character(
    character: str,
) -> None:
    """PPTX accepts the C0 controls as it writes them and refuses the two non-characters, so
    this is the one renderer where the rule is not the same set — the rule is still one."""
    data = render_slides_pptx(slides_with(character), language=Language.EN, diagrams={})

    reopened = Presentation(io.BytesIO(data))
    slide = reopened.slides[0]
    texts = [shape.text_frame.text for shape in slide.shapes if shape.has_text_frame]

    assert any("SlideTitle" in text for text in texts), texts
    assert any("BulletOne" in text for text in texts), texts


def test_an_export_does_not_touch_a_character_xml_permits() -> None:
    """The sanitizer removes only what no reader can see; everything XML can carry is the
    student's own codepoints and passes through, which is what the Arabic bidi guarantees
    (§22.1) are built on.

    Tab and line feed are compared as written, because XML keeps both. A carriage return is
    compared through the rule itself rather than through a rendered file: XML's own
    line-ending normalisation turns it into a line feed on the way into any XML document,
    which is a property of the format and not something this rule should be asserting.
    """
    data = render_doc_docx(
        doc_with("\t\u200c\u200f\ufe0f\n"),
        title="A Title",
        language=Language.EN,
        sources={},
        diagrams={},
        formulas={},
    )

    reopened = DocxDocument(io.BytesIO(data))
    paragraph = next(p for p in reopened.paragraphs if "Alpha" in p.text)
    assert paragraph.text == "Alpha\t\u200c\u200f\ufe0f\nBeta"


def test_the_rule_keeps_every_character_the_production_admits_and_drops_the_rest() -> None:
    """The unit under the renderers: tab, line feed and carriage return, the printable
    blocks, the supplementary planes and the Arabic orthographic marks are all `Char`; the C0
    controls, the two non-characters and a lone surrogate are not."""
    kept = "a\tb\nc\rd \u061c\u200c\u200f\ufb50\U0001f600"
    assert xml_safe(kept) == kept

    dropped = "".join(ILLEGAL_CHARACTERS.values()) + "\ud800"
    assert xml_safe(f"x{dropped}y") == "xy"


def test_arabic_text_survives_the_sanitizer_unchanged() -> None:
    arabic = "هذا مثال على نص باللغة العربية لاختبار التصدير."
    data = render_doc_docx(
        DocContent(blocks=(ParagraphBlock(runs=(Run(text=arabic),)),)),
        title="عنوان",
        language=Language.AR,
        sources={},
        diagrams={},
        formulas={},
    )

    reopened = DocxDocument(io.BytesIO(data))
    assert arabic in [paragraph.text for paragraph in reopened.paragraphs]


def test_a_character_class_the_rule_keeps_is_kept() -> None:
    """A combining mark, an Arabic presentation form and a supplementary-plane character are
    all inside XML's `Char` and none may be dropped by a rule written from the exclusions."""
    kept = "e\u0301" + "\ufb50" + "\U0001f600" + "\u061c"
    data = render_doc_docx(
        doc_with(kept),
        title="A Title",
        language=Language.EN,
        sources={},
        diagrams={},
        formulas={},
    )

    reopened = DocxDocument(io.BytesIO(data))
    assert any(f"Alpha{kept}Beta" in p.text for p in reopened.paragraphs)


# ----------------------------------------------------------------------------- PDF ---


def test_the_pdf_html_carries_no_character_the_parser_behind_it_refuses() -> None:
    """PDF is built through HTML rather than through a library that writes XML, but the same
    characters reach it — the parser is the one WeasyPrint drives, and it rejects an XML
    illegal character where it meets one. `pdf_export.escape` is the boundary; this reads the
    generated markup because rasterisation needs Pango, which is a CI dependency and not a
    reason for the rule to go untested."""
    from eulen.workspace.export.pdf_export import _doc_html

    markup = _doc_html(
        doc_with("\x00\x0b\uffff"),
        title="Title\x00Here",
        language=Language.EN,
        sources={},
        diagrams={},
        formulas={},
    )

    for name, character in ILLEGAL_CHARACTERS.items():
        assert character not in markup, name
    assert "AlphaBeta" in markup
    assert "TitleHere" in markup
    assert "&lt;" not in markup


def test_the_pdf_title_and_diagram_label_are_carried_through_their_own_builder() -> None:
    """Both are strings this process authors, and both land in `<head>` — the one place a
    title is read by anything other than a human."""
    from eulen.workspace.export.pdf_export import _head, escape

    assert "\x00" not in _head("A\x00Title")
    assert "ATitle" in _head("ATitle")
    assert escape("a\x1fb") == "ab"
    assert escape("<b>&") == "&lt;b&gt;&amp;"
