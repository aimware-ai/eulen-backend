"""§16.2's structured content model: never HTML, never a rendered blob (§32.54).

Every property here is checked against `writer_content.validate`, the same boundary
`writer.py` and the Writer router both call before a write is accepted.
"""

from __future__ import annotations

import uuid

import pytest

from eulen.workspace import writer_content as content
from eulen.workspace.models import EditorKind


def test_a_doc_with_a_heading_and_a_paragraph_validates() -> None:
    parsed = content.validate(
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
    parsed = content.validate(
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
    parsed = content.validate(
        EditorKind.SHEET,
        {"sheets": [{"name": "Sheet1", "cells": {"A1": {"value": "Total"}, "B1": {"value": 42}}}]},
    )
    assert isinstance(parsed, content.SheetContent)
    assert parsed.sheets[0].cells["B1"].value == 42


def test_slides_hold_titles_bullets_and_notes() -> None:
    parsed = content.validate(
        EditorKind.SLIDES,
        {"slides": [{"title": "Overview", "bullets": ["Point one", "Point two"]}]},
    )
    assert isinstance(parsed, content.SlidesContent)
    assert parsed.slides[0].bullets == ("Point one", "Point two")


def test_a_diagram_block_carries_its_raw_specification_not_a_render() -> None:
    """§16.4.1: "a diagram-as-code artifact can be corrected by the student, diffed in
    `document_revisions`, and re-rendered — an image cannot." The block therefore stores
    text, and its validity is a separate concern (`diagrams.py`)."""
    parsed = content.validate(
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
        content.validate(EditorKind.DOC, {"sheets": []})


def test_an_unknown_block_type_is_refused() -> None:
    with pytest.raises(content.ContentValidationError):
        content.validate(EditorKind.DOC, {"blocks": [{"type": "video", "url": "x"}]})


def test_plain_text_flattens_blocks_and_skips_diagrams() -> None:
    parsed = content.validate(
        EditorKind.DOC,
        {
            "blocks": [
                {"type": "heading", "level": 1, "text": "Title"},
                {"type": "paragraph", "runs": [{"text": "Body text."}]},
                {"type": "diagram", "format": "chart", "spec": "{}"},
            ]
        },
    )
    assert isinstance(parsed, content.DocContent)
    flattened = content.plain_text(parsed)
    assert flattened == "Title\n\nBody text."


def test_a_bullet_list_requires_at_least_one_item() -> None:
    with pytest.raises(content.ContentValidationError):
        content.validate(EditorKind.DOC, {"blocks": [{"type": "bullet_list", "items": []}]})
