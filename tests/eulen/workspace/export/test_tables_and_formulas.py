"""Tables, code and formulas in the files a student hands in (§16.4).

The formulas are drawn for real; DOCX is handed a small PNG in place of a rasterised one, because
rasterising needs Pango, which is a CI dependency and not a developer machine's
(`test_pdf.py` covers it).
"""

from __future__ import annotations

import io
import uuid

import pytest
from docx import Document as DocxDocument
from PIL import Image

from eulen.accounts.models import Language
from eulen.services.diagrams import RenderedDiagram
from eulen.workspace.export import pdf_export
from eulen.workspace.export.docx_export import render_doc_docx
from eulen.workspace.export.formulas import Formulas, draw, draw_all, with_picture
from eulen.workspace.export.references import Source
from eulen.workspace.writer_content import (
    Citation,
    CodeBlock,
    DocContent,
    MathBlock,
    ParagraphBlock,
    Run,
    TableBlock,
)

CHUNK = uuid.uuid4()
QUADRATIC = r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}"


def _document(*, arabic: bool = False) -> DocContent:
    head = ("الخطوة", "الكلفة") if arabic else ("Step", "Cost")
    return DocContent(
        blocks=(
            TableBlock(
                rows=(
                    tuple((Run(text=word),) for word in head),
                    (
                        (Run(text="1"),),
                        (Run(text="12", citation=Citation(chunk_id=CHUNK, quote="twelve")),),
                    ),
                )
            ),
            CodeBlock(language="python", text="if a < b:\n    c = 1"),
            MathBlock(tex=QUADRATIC),
            ParagraphBlock(runs=(Run(text="المساحة" if arabic else "Area "), _formula(r"x_1"))),
            MathBlock(tex=r"\unknown{x}"),
        )
    )


def _formula(tex: str) -> Run:
    return Run(text=tex, math=True)


def _as_png(content: DocContent) -> Formulas:
    buffer = io.BytesIO()
    Image.new("RGBA", (4, 4)).save(buffer, format="PNG")
    return {
        key: with_picture(
            formula,
            RenderedDiagram(
                data=buffer.getvalue(),
                media_type="image/png",
                width=formula.picture.width,
                height=formula.picture.height,
            ),
        )
        for key, formula in draw_all(content).items()
    }


def _html(content: DocContent) -> str:
    return pdf_export._doc_html(
        content,
        title="Report",
        language=Language.EN,
        sources={CHUNK: Source(title="Notes")},
        diagrams={},
        formulas=draw_all(content),
    )


def test_a_pdf_sets_a_table_code_and_formulas() -> None:
    html = _html(_document())

    assert "<thead><tr><th>Step</th><th>Cost</th></tr></thead>" in html
    assert '<td>12<span class="citation">[1]</span></td>' in html
    assert '<pre dir="ltr">if a &lt; b:\n    c = 1</pre>' in html
    assert html.count('<img alt="x') == 2
    assert "vertical-align: -" in html
    # A formula that cannot be set is its TeX, never a wrong formula.
    assert r'<code dir="ltr">\unknown{x}</code>' in html


def test_a_table_and_a_sentence_run_from_the_right_where_their_words_do() -> None:
    """A formula's TeX is Latin letters in every language, so it never decides a direction."""
    html = _html(_document(arabic=True))

    assert '<table dir="rtl">' in html
    assert '<p dir="rtl">المساحة<img' in html
    assert '<table dir="rtl">' not in _html(_document())


@pytest.mark.parametrize("arabic", [False, True])
def test_a_word_file_holds_the_table_the_code_and_the_formulas(arabic: bool) -> None:
    content = _document(arabic=arabic)

    data = render_doc_docx(
        content,
        title="Report",
        language=Language.EN,
        sources={CHUNK: Source(title="Notes")},
        diagrams={},
        formulas=_as_png(content),
    )

    document = DocxDocument(io.BytesIO(data))
    [table] = document.tables
    assert [cell.text for cell in table.rows[1].cells] == ["1", "12 [1]"]
    assert "w:tblHeader" in table.rows[0]._tr.xml
    assert all(run.bold for cell in table.rows[0].cells for run in cell.paragraphs[0].runs)
    assert ("w:bidiVisual" in table._tbl.xml) is arabic
    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert "if a < b:\n    c = 1" in text
    assert r"\unknown{x}" in text
    assert len(document.inline_shapes) == 2
    assert f'descr="{QUADRATIC}"' in document.element.body.xml
    assert '<w:position w:val="-' in document.element.body.xml


@pytest.mark.parametrize(
    "tex",
    [
        "",
        r"\frac{1}{",
        r"\unknown x",
        r"\ce{H2O}",
        r"\text{السرعة} = v",
        r"\rule{900em}{900em}",
        "{" * 1_500,
    ],
)
def test_a_formula_that_cannot_be_set_as_written_is_not_drawn(tex: str) -> None:
    assert draw(tex, display=True) is None


@pytest.mark.parametrize(
    "tex",
    [
        QUADRATIC,
        r"\int_0^1 x\,dx",
        r"\begin{pmatrix}a&b\\c&d\end{pmatrix}",
        r"\begin{cases}1&x>0\\0&x\le 0\end{cases}",
        r"\begin{aligned}a&=b\\c&=d\end{aligned}",
        r"\vec{F} = m\vec{a}",
        r"\mathbb{R} \to \mathcal{L}",
        r"\text{if } x < 1",
    ],
)
def test_the_formulas_students_write_are_drawn(tex: str) -> None:
    formula = draw(tex, display=True)

    assert formula is not None
    assert formula.picture.data.startswith(b"<svg")
    assert formula.picture.width > 0
