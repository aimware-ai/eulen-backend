"""A document's own bibliography in its exports (§16.2, §16.4)."""

from __future__ import annotations

import io
import uuid

from docx import Document as DocxDocument

from eulen.accounts.models import Language
from eulen.workspace.export.docx_export import HANGING_INDENT, render_doc_docx
from eulen.workspace.export.pdf_export import _doc_html
from eulen.workspace.export.references import Source, collect
from eulen.workspace.writer_content import DocContent, citations_in, plain_text, references_in

ITEM, LISTED, CHUNK, QUOTED = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


def _content(style: str) -> DocContent:
    passage = {"chunk_id": str(CHUNK), "quote": "Cells divide.", "page": 3}
    quoted = {"chunk_id": str(QUOTED), "quote": "Cells grow.", "page": 4}
    return DocContent.model_validate(
        {
            "citation_style": style,
            "blocks": [
                {
                    "type": "paragraph",
                    "runs": [
                        {"text": "Cells divide "},
                        {"text": "(Haddad, 2024)", "reference": str(ITEM), "citation": passage},
                        {"text": ". They grow.", "citation": quoted},
                    ],
                },
                {
                    "type": "bibliography",
                    "entries": [
                        {
                            "reference": str(ITEM),
                            "runs": [
                                {"text": "Haddad, L. (2024). "},
                                {"text": "Cells", "italic": True},
                            ],
                        },
                        {
                            "reference": str(LISTED),
                            "listed": True,
                            "runs": [{"text": "الخطيب، س. (2023). الخلية."}],
                        },
                    ],
                },
            ],
        }
    )


SOURCES = {QUOTED: Source(title="Growth"), CHUNK: Source(title="Cells")}


def test_the_references_are_found_wherever_they_stand() -> None:
    content = _content("apa")

    assert references_in(content) == {ITEM, LISTED}
    assert "Haddad, L. (2024). Cells\n\nالخطيب، س. (2023). الخلية." in plain_text(content)


def test_a_run_that_cites_a_reference_carries_no_second_mark() -> None:
    lines = collect(_content("apa"), sources=SOURCES, language=Language.EN).lines

    assert len(lines) == 1 and lines[0].startswith("[1]") and "Growth" in lines[0]


def test_quoted_passages_are_numbered_after_a_numbered_bibliography() -> None:
    [line] = collect(_content("ieee"), sources=SOURCES, language=Language.EN).lines

    assert line.startswith("[3]")


def test_a_passage_cited_inside_an_entry_is_checked_and_numbered_like_any_other() -> None:
    """It was neither, and an export that met its mark had no number to print and failed."""
    entry = {
        "reference": str(LISTED),
        "runs": [
            {"text": "Cells, a study", "citation": {"chunk_id": str(CHUNK), "quote": "Cells."}},
            {"text": "x^2", "math": True},
        ],
    }
    content = DocContent.model_validate({"blocks": [{"type": "bibliography", "entries": [entry]}]})

    assert [citation.chunk_id for citation in citations_in(content)] == [CHUNK]
    html = _doc_html(
        content,
        title="Notes",
        language=Language.EN,
        sources=SOURCES,
        diagrams={},
        formulas={},
    )
    assert 'Cells, a study<span class="citation">[1]</span>' in html


def test_the_pdf_lists_each_entry_in_its_own_direction() -> None:
    html = _doc_html(
        _content("apa"),
        title="Essay",
        language=Language.EN,
        sources=SOURCES,
        diagrams={},
        formulas={},
    )

    listed = html.split('<div class="bibliography">')[1].split("</div>")[0]
    assert "<i>Cells</i>" in listed
    assert '<p dir="rtl">' in listed


def test_the_word_file_hangs_each_entry() -> None:
    data = render_doc_docx(
        _content("apa"),
        title="Essay",
        language=Language.EN,
        sources=SOURCES,
        diagrams={},
        formulas={},
    )
    hanging = [
        paragraph
        for paragraph in DocxDocument(io.BytesIO(data)).paragraphs
        if paragraph.paragraph_format.left_indent == HANGING_INDENT
    ]

    assert [paragraph.text for paragraph in hanging] == [
        "Haddad, L. (2024). Cells",
        "الخطيب، س. (2023). الخلية.",
    ]
    assert hanging[0].runs[1].italic
    assert all(
        paragraph.paragraph_format.first_line_indent == -HANGING_INDENT for paragraph in hanging
    )
