"""A written report as an exportable document (§16.4): structure kept, citations lifted.

What a student hands in is the export, so the two properties that matter are that nothing
the report said is lost in conversion — headings, lists, emphasis, a code block — and that
a source is attributed only where a verified citation stands behind it.
"""

from __future__ import annotations

import uuid

from eulen.workspace.export.message_content import (
    RUN_CHARACTERS,
    StoredCitation,
    document_from,
)
from eulen.workspace.writer_content import (
    Citation,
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
