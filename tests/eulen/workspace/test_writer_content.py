"""§16.2's structured content model: never HTML, never a rendered blob (§32.54).

Every property here is checked against `writer_content.validate`, the same boundary
`writer.py` and the Writer router both call before a write is accepted.
"""

from __future__ import annotations

import json
import uuid

import pytest
from pydantic import BaseModel

from eulen.workspace import writer_content as content
from eulen.workspace.models import EditorKind

DIAGRAM_BOUND = 20_000
"""`diagram_max_characters`'s default, which every write path passes."""


def _validate(kind: EditorKind, value: dict[str, object]) -> BaseModel:
    return content.validate(kind, value, diagram_max_characters=DIAGRAM_BOUND)


def test_a_doc_with_a_heading_and_a_paragraph_validates() -> None:
    parsed = _validate(
        EditorKind.DOC,
        {
            "blocks": [
                {"type": "heading", "level": 1, "text": "Introduction"},
                {"type": "paragraph", "runs": [{"text": "Hello, world."}]},
            ]
        },
    )
    assert isinstance(parsed, content.DocContent)
    assert len(parsed.blocks) == 2


def test_a_paragraph_run_may_carry_a_citation() -> None:
    chunk_id = uuid.uuid4()
    parsed = _validate(
        EditorKind.DOC,
        {
            "blocks": [
                {
                    "type": "paragraph",
                    "runs": [
                        {
                            "text": "a claim",
                            "citation": {"chunk_id": str(chunk_id), "quote": "a claim", "page": 3},
                        }
                    ],
                }
            ]
        },
    )
    assert isinstance(parsed, content.DocContent)
    found = content.citations_in(parsed)
    assert len(found) == 1
    assert found[0].chunk_id == chunk_id
    assert found[0].page == 3


def test_a_sheet_holds_a_sparse_cell_map() -> None:
    parsed = _validate(
        EditorKind.SHEET,
        {"sheets": [{"name": "Sheet1", "cells": {"A1": {"value": "Total"}, "B1": {"value": 42}}}]},
    )
    assert isinstance(parsed, content.SheetContent)
    assert parsed.sheets[0].cells["B1"].value == 42


def test_slides_hold_titles_bullets_and_notes() -> None:
    parsed = _validate(
        EditorKind.SLIDES,
        {"slides": [{"title": "Overview", "bullets": ["Point one", "Point two"]}]},
    )
    assert isinstance(parsed, content.SlidesContent)
    assert parsed.slides[0].bullets == ("Point one", "Point two")


def test_a_diagram_block_carries_its_raw_specification_not_a_render() -> None:
    """§16.4.1: "a diagram-as-code artifact can be corrected by the student, diffed in
    `document_revisions`, and re-rendered — an image cannot." The block therefore stores
    text, and its validity is a separate concern (`diagrams.py`)."""
    parsed = _validate(
        EditorKind.DOC,
        {
            "blocks": [
                {"type": "diagram", "format": "mermaid", "spec": "flowchart TD\nA-->B"},
            ]
        },
    )
    assert isinstance(parsed, content.DocContent)
    assert isinstance(parsed.blocks[0], content.DiagramBlock)
    assert parsed.blocks[0].spec == "flowchart TD\nA-->B"


def test_wrong_content_for_the_kind_is_refused() -> None:
    """A sheet's content handed to a `doc` document must not silently coerce."""
    with pytest.raises(content.ContentValidationError):
        _validate(EditorKind.DOC, {"sheets": []})


def test_an_unknown_block_type_is_refused() -> None:
    with pytest.raises(content.ContentValidationError):
        _validate(EditorKind.DOC, {"blocks": [{"type": "video", "url": "x"}]})


def test_plain_text_flattens_blocks_and_skips_diagrams() -> None:
    parsed = _validate(
        EditorKind.DOC,
        {
            "blocks": [
                {"type": "heading", "level": 1, "text": "Title"},
                {"type": "paragraph", "runs": [{"text": "Body text."}]},
                {"type": "diagram", "format": "chart", "spec": CHART},
            ]
        },
    )
    assert isinstance(parsed, content.DocContent)
    flattened = content.plain_text(parsed)
    assert flattened == "Title\n\nBody text."


CHART = '{"kind": "bar", "categories": ["a", "b"], "series": [{"name": "n", "values": [1, 2]}]}'


@pytest.mark.parametrize(
    ("diagram", "reason"),
    [
        (
            {"format": "mermaid", "spec": 'flowchart TD\nA-->B\nclick A "https://evil.test"'},
            "disallowed construct",
        ),
        ({"format": "mermaid", "spec": "pie title Not a supported family"}, "directive"),
        ({"format": "chart", "spec": "{not json"}, "not valid JSON"),
        (
            {"format": "chart", "spec": '{"kind": "pie", "categories": ["a"], "series": []}'},
            "series",
        ),
    ],
)
def test_a_diagram_that_fails_validation_is_refused_with_its_position(
    diagram: dict[str, str], reason: str
) -> None:
    """§16.4.1: a malformed or unsafe specification never reaches a client — refused at the
    one boundary every write passes, naming which block failed and why."""
    with pytest.raises(content.ContentValidationError) as refused:
        _validate(
            EditorKind.DOC,
            {
                "blocks": [
                    {"type": "paragraph", "runs": [{"text": "before"}]},
                    {"type": "diagram", **diagram},
                ]
            },
        )
    assert str(refused.value).startswith("block 2:")
    assert reason in str(refused.value)


def test_the_configured_bound_is_the_one_applied() -> None:
    spec = "flowchart TD\n" + "A-->B\n" * 50
    with pytest.raises(content.ContentValidationError, match="bound"):
        content.validate(
            EditorKind.DOC,
            {"blocks": [{"type": "diagram", "format": "mermaid", "spec": spec}]},
            diagram_max_characters=100,
        )


def test_a_slide_may_carry_one_diagram() -> None:
    parsed = _validate(
        EditorKind.SLIDES,
        {
            "slides": [
                {
                    "title": "Cycle",
                    "bullets": ["G1", "S"],
                    "diagram": {"format": "chart", "spec": CHART},
                },
                {"title": "No diagram"},
            ]
        },
    )

    assert isinstance(parsed, content.SlidesContent)
    assert parsed.slides[0].diagram == content.DiagramBlock(format="chart", spec=CHART)
    assert content.diagram_blocks(parsed) == {0: parsed.slides[0].diagram}


def test_a_slide_diagram_that_fails_validation_is_refused_with_its_slide() -> None:
    """The same boundary a document's diagrams pass, naming the slide that failed."""
    with pytest.raises(content.ContentValidationError) as refused:
        _validate(
            EditorKind.SLIDES,
            {
                "slides": [
                    {"title": "Fine"},
                    {
                        "title": "Unsafe",
                        "diagram": {"format": "mermaid", "spec": "graph TD\nclick A cb"},
                    },
                ]
            },
        )

    assert str(refused.value).startswith("slide 2:")


def test_every_documents_diagrams_are_found_by_position() -> None:
    doc = _validate(
        EditorKind.DOC,
        {
            "blocks": [
                {"type": "paragraph", "runs": [{"text": "x"}]},
                {"type": "diagram", "format": "chart", "spec": CHART},
            ]
        },
    )
    sheet = _validate(EditorKind.SHEET, {"sheets": [{"name": "S", "cells": {}}]})

    assert list(content.diagram_blocks(doc)) == [1]
    assert content.diagram_blocks(sheet) == {}


def test_a_bullet_list_requires_at_least_one_item() -> None:
    with pytest.raises(content.ContentValidationError):
        _validate(EditorKind.DOC, {"blocks": [{"type": "bullet_list", "items": []}]})


def test_a_citation_in_a_list_item_is_found() -> None:
    """A list item carries runs like a paragraph, and the export numbers its citations — so
    the verification path must see them too (§10.12, §16.2)."""
    chunk_id = uuid.uuid4()
    parsed = _validate(
        EditorKind.DOC,
        {
            "blocks": [
                {
                    "type": "bullet_list",
                    "items": [
                        [
                            {
                                "text": "a claim",
                                "citation": {"chunk_id": str(chunk_id), "quote": "a claim"},
                            }
                        ]
                    ],
                }
            ]
        },
    )
    assert isinstance(parsed, content.DocContent)
    found = content.citations_in(parsed)
    assert len(found) == 1
    assert found[0].chunk_id == chunk_id


def test_validation_stores_only_what_the_schema_knows() -> None:
    """An unknown key the model dropped must not reach the database or a later export."""
    parsed = _validate(
        EditorKind.DOC,
        {"blocks": [{"type": "paragraph", "runs": [{"text": "x"}], "zzz": 1}], "top": 2},
    )
    stored = content.serialise(parsed)
    assert "top" not in stored
    assert "zzz" not in stored["blocks"][0]


def test_serialise_normalises_references_and_size_is_utf8_bytes() -> None:
    parsed = _validate(
        EditorKind.SHEET, {"sheets": [{"name": "S", "cells": {"a1": {"value": "مرحبا"}}}]}
    )
    stored = content.serialise(parsed)
    assert stored["sheets"][0]["cells"]["A1"]["value"] == "مرحبا"
    assert content.size_of(stored) == len(
        json.dumps(stored, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


@pytest.mark.parametrize(
    "name",
    ["Q1/Q2", "a:b", "a[b]", "a*b", "a?b", "a\\b", "x" * 32, " leading", "trailing ", "'quote"],
)
def test_a_tab_name_office_forbids_is_refused(name: str) -> None:
    with pytest.raises(content.ContentValidationError):
        _validate(EditorKind.SHEET, {"sheets": [{"name": name, "cells": {}}]})


def test_two_tabs_may_not_share_a_name() -> None:
    with pytest.raises(content.ContentValidationError):
        _validate(
            EditorKind.SHEET,
            {"sheets": [{"name": "Data", "cells": {}}, {"name": "data", "cells": {}}]},
        )


def test_a_cell_reference_is_normalised_and_bounded() -> None:
    parsed = _validate(EditorKind.SHEET, {"sheets": [{"name": "S", "cells": {"b2": {"value": 1}}}]})
    assert isinstance(parsed, content.SheetContent)
    assert "B2" in parsed.sheets[0].cells


@pytest.mark.parametrize("reference", ["foo", "A0", "XFE1", "A1048577", "1A", "", "A"])
def test_a_cell_reference_outside_the_grid_is_refused(reference: str) -> None:
    with pytest.raises(content.ContentValidationError):
        _validate(EditorKind.SHEET, {"sheets": [{"name": "S", "cells": {reference: {"value": 1}}}]})


def test_a_cell_value_may_not_carry_a_control_character() -> None:
    with pytest.raises(content.ContentValidationError):
        _validate(
            EditorKind.SHEET, {"sheets": [{"name": "S", "cells": {"A1": {"value": "a\x00b"}}}]}
        )


@pytest.mark.parametrize(
    "formula",
    [
        'WEBSERVICE("http://evil.test")',
        'HYPERLINK("http://evil.test","x")',
        "cmd|' /C calc'!A0",
        "[book.xlsx]Sheet1!A1",
        'IMPORTXML("http://evil.test","//x")',
    ],
)
def test_a_formula_using_a_dangerous_construct_is_refused(formula: str) -> None:
    with pytest.raises(content.ContentValidationError):
        _validate(
            EditorKind.SHEET, {"sheets": [{"name": "S", "cells": {"A1": {"formula": formula}}}]}
        )


def test_an_ordinary_formula_is_accepted() -> None:
    parsed = _validate(
        EditorKind.SHEET, {"sheets": [{"name": "S", "cells": {"A1": {"formula": "SUM(B1:B9)"}}}]}
    )
    assert isinstance(parsed, content.SheetContent)
    assert parsed.sheets[0].cells["A1"].formula == "SUM(B1:B9)"
