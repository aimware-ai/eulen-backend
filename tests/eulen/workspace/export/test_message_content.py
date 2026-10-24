"""A written report as an exportable document (§16.4): structure kept, citations lifted.

What a student hands in is the export, so the two properties that matter are that nothing
the report said is lost in conversion — headings, lists, emphasis, a code block — and that
a source is attributed only where a verified citation stands behind it.
"""

from __future__ import annotations

import uuid

import pytest

from eulen.workspace.export.message_content import (
    RUN_CHARACTERS,
    StoredCitation,
    document_from,
)
from eulen.workspace.writer_content import (
    DIAGRAM_SPEC_CHARACTERS,
    Citation,
    DiagramBlock,
    HeadingBlock,
    ListBlock,
    ParagraphBlock,
    Run,
)

CHUNK = uuid.uuid4()
VERIFIED = StoredCitation(quote="separates the chromosomes", chunk_id=CHUNK, page=41)


def test_headings_paragraphs_and_emphasis_survive() -> None:
    content = document_from("# Findings\n\n#### Deep\n\nPlain **bold** and *leaning* text.", [])

    assert content.blocks == (
        HeadingBlock(level=1, text="Findings"),
        HeadingBlock(level=3, text="Deep"),
        ParagraphBlock(
            runs=(
                Run(text="Plain "),
                Run(text="bold", bold=True),
                Run(text=" and "),
                Run(text="leaning", italic=True),
                Run(text=" text."),
            )
        ),
    )


def test_a_verified_citation_becomes_structure_on_the_words_it_follows() -> None:
    content = document_from('Mitosis "separates the chromosomes" [1, p. 41] cleanly.', [VERIFIED])

    [paragraph] = content.blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert paragraph.runs == (
        Run(
            text='Mitosis "separates the chromosomes"',
            citation=Citation(chunk_id=CHUNK, quote="separates the chromosomes", page=41),
        ),
        Run(text=" cleanly."),
    )


def test_an_unverified_marker_is_dropped_and_its_words_are_kept() -> None:
    """§10.12's degradation applied to the export: the claim of a source goes, the words
    stay — never a number pointing at nothing."""
    content = document_from('It "was never in any passage" [2].', [VERIFIED])

    [paragraph] = content.blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert "".join(run.text for run in paragraph.runs) == 'It "was never in any passage".'
    assert all(run.citation is None for run in paragraph.runs)


def test_lists_keep_their_kind_and_nested_items_are_kept_in_place() -> None:
    content = document_from(
        '1. first "separates the chromosomes" [1]\n2. second\n   - nested\n\n- other', [VERIFIED]
    )

    numbered, bullets = content.blocks
    assert isinstance(numbered, ListBlock)
    assert numbered.type == "numbered_list"
    assert ["".join(run.text for run in item) for item in numbered.items] == [
        'first "separates the chromosomes"',
        "second",
        "nested",
    ]
    assert numbered.items[0][0].citation is not None
    assert isinstance(bullets, ListBlock)
    assert bullets.type == "bullet_list"


def test_a_fenced_diagram_becomes_a_diagram_block() -> None:
    """§16.4.1: a report's diagram is exported as the drawing the student saw, recognised by
    the same rule chat uses — the fence language, compared case-insensitively."""
    chart = '{"kind": "line", "categories": ["a"], "series": [{"name": "n", "values": [1]}]}'
    text = (
        f"Before.\n\n```mermaid\nflowchart TD\n  A --> B\n```\n\n```Chart\n{chart}\n```\n\nAfter."
    )

    blocks = document_from(text, []).blocks

    assert blocks[1] == DiagramBlock(format="mermaid", spec="flowchart TD\n  A --> B")
    assert blocks[2] == DiagramBlock(format="chart", spec=chart)
    assert isinstance(blocks[0], ParagraphBlock) and isinstance(blocks[3], ParagraphBlock)


def test_a_diagram_the_answer_never_closed_stays_text() -> None:
    """Cut short — a stopped answer — it would draw as a different diagram than it meant."""
    blocks = document_from("Look:\n\n```mermaid\nflowchart TD\n  A --> B", []).blocks

    assert not any(isinstance(block, DiagramBlock) for block in blocks)
    assert "flowchart TD" in "".join(
        run.text for block in blocks if isinstance(block, ParagraphBlock) for run in block.runs
    )


@pytest.mark.parametrize(
    "separator",
    [chr(codepoint) for codepoint in (0x0B, 0x0C, 0x85, 0x2028, 0x2029)],
)
def test_a_separator_that_is_not_a_line_ending_still_draws_the_diagram(separator: str) -> None:
    """A closed block was read against `str.splitlines()`, which breaks on eight characters
    CommonMark does not; one of them above the block made the export carry a valid diagram as
    source while chat drew it."""
    text = f"Before{separator}words.\n\n```mermaid\nflowchart TD\n  A --> B\n```\n\nAfter."

    blocks = document_from(text, []).blocks

    assert DiagramBlock(format="mermaid", spec="flowchart TD\n  A --> B") in blocks


def test_a_diagram_longer_than_a_block_holds_stays_text() -> None:
    spec = "flowchart TD\n" + "  A --> B\n" * (DIAGRAM_SPEC_CHARACTERS // 10)

    blocks = document_from(f"```mermaid\n{spec}```\n", []).blocks

    assert not any(isinstance(block, DiagramBlock) for block in blocks)


def test_a_code_block_is_kept_as_its_text() -> None:
    content = document_from("```\nx = 1\n```", [])

    assert content.blocks == (ParagraphBlock(runs=(Run(text="x = 1"),)),)


def test_a_line_break_inside_a_paragraph_reads_as_a_space() -> None:
    content = document_from("one\ntwo", [])

    [paragraph] = content.blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert "".join(run.text for run in paragraph.runs) == "one two"


def test_text_longer_than_a_run_allows_is_split_not_refused() -> None:
    """`Run.text` is bounded; a long report splits across runs rather than failing the
    export. The citation stays on the last piece, where its number is printed."""
    long_words = "a" * (RUN_CHARACTERS + 10)
    content = document_from(f'{long_words} "separates the chromosomes" [1]', [VERIFIED])

    [paragraph] = content.blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert len(paragraph.runs[0].text) == RUN_CHARACTERS
    assert paragraph.runs[-1].citation is not None
    assert all(run.citation is None for run in paragraph.runs[:-1])


def test_an_empty_report_is_an_empty_document() -> None:
    assert document_from("", []).blocks == ()
