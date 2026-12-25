"""A written report as an exportable document (§16.4): structure kept, citations lifted.

What a student hands in is the export, so the two properties that matter are that nothing
the report said is lost in conversion — headings, lists, emphasis, a code block — and that
a source is attributed only where a verified citation stands behind it.
"""

from __future__ import annotations

import io
import time
import uuid

import pytest
from docx import Document as DocxDocument

from eulen.accounts.models import Language
from eulen.workspace.export.docx_export import render_doc_docx
from eulen.workspace.export.message_content import (
    RUN_CHARACTERS,
    StoredCitation,
    document_from,
    editable,
)
from eulen.workspace.export.references import collect
from eulen.workspace.models import EditorKind
from eulen.workspace.writer_content import (
    DIAGRAM_SPEC_CHARACTERS,
    MAX_CITATION_QUOTE,
    MAX_DOC_BLOCKS,
    MAX_LIST_ITEMS,
    Citation,
    CodeBlock,
    DiagramBlock,
    DocContent,
    HeadingBlock,
    ListBlock,
    MathBlock,
    ParagraphBlock,
    Run,
    TableBlock,
    citations_in,
    run_groups,
    validate,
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


def test_a_nested_list_keeps_its_place_and_the_steps_around_it_their_numbers() -> None:
    """`ListBlock` is one level deep, so a list inside a step is a list between two others."""
    content = document_from(
        '1. first "separates the chromosomes" [1]\n   - nested\n     1. deeper\n   - again\n'
        "2. second\n3. third\n\n- other",
        [VERIFIED],
    )

    assert [
        (block.type, block.start, ["".join(run.text for run in item) for item in block.items])
        for block in content.blocks
        if isinstance(block, ListBlock)
    ] == [
        ("numbered_list", 1, ['first "separates the chromosomes"']),
        ("bullet_list", 1, ["nested"]),
        ("numbered_list", 1, ["deeper"]),
        ("bullet_list", 1, ["again"]),
        ("numbered_list", 2, ["second", "third"]),
        ("bullet_list", 1, ["other"]),
    ]
    assert [citation.chunk_id for citation in citations_in(content)] == [CHUNK]


def test_a_quotation_repeated_under_one_number_names_its_source_each_time() -> None:
    """A chat turn stores the repeat once and a Deep Research report stores it every time; the
    same words under another number are another source either way."""
    text = 'A "it divides" [1], B "it divides" [1], C "it divides" [2].'
    other = uuid.uuid4()

    for chunks in ((CHUNK, other), (CHUNK, CHUNK, other)):
        stored = [StoredCitation(quote="it divides", chunk_id=chunk, page=None) for chunk in chunks]
        [paragraph] = document_from(text, stored).blocks

        assert isinstance(paragraph, ParagraphBlock)
        cited = [run.citation.chunk_id for run in paragraph.runs if run.citation]
        assert cited == [CHUNK, CHUNK, other]


def test_a_run_of_numbers_after_a_quotation_names_every_source_in_it() -> None:
    first, last = uuid.uuid4(), uuid.uuid4()
    stored = [
        StoredCitation(quote="it divides", chunk_id=chunk, page=None)
        for chunk in (first, CHUNK, last)
    ]

    content = document_from('A cell: "it divides" [2]–[4] in two.', stored)

    data = render_doc_docx(
        content, title="Cells", language=Language.EN, sources={}, diagrams={}, formulas={}
    )
    printed = [paragraph.text for paragraph in DocxDocument(io.BytesIO(data)).paragraphs]
    assert 'A cell: "it divides" [1] [2] [3] in two.' in printed
    assert [citation.chunk_id for citation in citations_in(content)] == [first, CHUNK, last]
    # Writer's editor saves no run without text.
    [paragraph] = content.blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert all(run.text for run in paragraph.runs)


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


def test_a_diagram_the_answer_never_closed_stays_source() -> None:
    """Cut short — a stopped answer — it would draw as a different diagram than it meant."""
    blocks = document_from("Look:\n\n```mermaid\nflowchart TD\n  A --> B", []).blocks

    assert not any(isinstance(block, DiagramBlock) for block in blocks)
    assert blocks[1] == CodeBlock(language="mermaid", text="flowchart TD\n  A --> B")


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


def test_a_diagram_longer_than_a_block_holds_stays_source() -> None:
    spec = "flowchart TD\n" + "  A --> B\n" * (DIAGRAM_SPEC_CHARACTERS // 10)

    blocks = document_from(f"```mermaid\n{spec}```\n", []).blocks

    assert not any(isinstance(block, DiagramBlock) for block in blocks)


def test_code_stays_code_with_its_language_and_its_spacing() -> None:
    content = document_from("```python title=a.py\nif x:\n    y = 1\n```\n\n    indented", [])

    assert content.blocks == (
        CodeBlock(language="python", text="if x:\n    y = 1"),
        CodeBlock(text="indented"),
    )


def test_code_longer_than_a_block_goes_on_in_another_without_losing_a_line() -> None:
    lines = [f"line {number}" for number in range(4_000)]

    blocks = document_from("```\n" + "\n".join(lines) + "\n```", []).blocks

    assert len(blocks) == 2
    assert "\n".join(block.text for block in blocks if isinstance(block, CodeBlock)) == "\n".join(
        lines
    )


def test_a_table_keeps_its_cells_their_formatting_and_their_citations() -> None:
    text = (
        "| Step | What happens |\n|---|:-:|\n"
        '| **One** | It "separates the chromosomes" [1, p. 41] |\n| Two | |\n\nAfter.'
    )

    table, after = document_from(text, [VERIFIED]).blocks

    assert table == TableBlock(
        rows=(
            ((Run(text="Step"),), (Run(text="What happens"),)),
            (
                (Run(text="One", bold=True),),
                (
                    Run(
                        text='It "separates the chromosomes"',
                        citation=Citation(
                            chunk_id=CHUNK, quote="separates the chromosomes", page=41
                        ),
                    ),
                ),
            ),
            ((Run(text="Two"),), ()),
        )
    )
    assert after == ParagraphBlock(runs=(Run(text="After."),))


def test_a_table_past_a_blocks_bounds_keeps_every_row_and_word() -> None:
    long = "| a | b |\n|---|---|\n" + "".join(f"| {n} | x |\n" for n in range(500))
    wide = "|" + " c |" * 30 + "\n|" + "---|" * 30 + "\n|" + " d |" * 30

    tables = document_from(long, []).blocks
    [paragraph] = document_from(wide, []).blocks

    assert all(isinstance(block, TableBlock) for block in tables)
    assert [
        row[0][0].text
        for block in tables
        if isinstance(block, TableBlock)
        for row in block.rows[1:]
    ] == [str(n) for n in range(500)]
    assert isinstance(paragraph, ParagraphBlock)
    assert paragraph.runs[0].text.count("d") == 30


@pytest.mark.parametrize(
    "text",
    [
        "$$\\int_0^1 x\\,dx$$",
        "$$\n\\int_0^1 x\\,dx\n$$",
        "\\[\\int_0^1 x\\,dx\\]",
        "\\[\n\\int_0^1 x\\,dx\n\\]",
        "\\(\\int_0^1 x\\,dx\\)",
    ],
)
def test_a_formula_on_its_own_line_is_a_formula_however_it_was_delimited(text: str) -> None:
    """Markdown read a formula's own `\\,` as an escaped comma, and `\\(` as a bracket."""
    assert document_from(text, []).blocks == (MathBlock(tex="\\int_0^1 x\\,dx"),)


def test_a_line_that_starts_and_ends_in_a_formula_is_a_sentence() -> None:
    assert document_from("\\(a\\) is at least $$b$$", []).blocks == (
        ParagraphBlock(
            runs=(Run(text="a", math=True), Run(text=" is at least "), Run(text="b", math=True))
        ),
    )


def test_a_formula_in_a_sentence_and_in_a_cell_keeps_its_tex() -> None:
    [paragraph, table] = document_from(
        "So $$a_1 * b * c$$ and \\(x\\) hold.\n\n| f |\n|---|\n| $$\\{1\\}$$ |", []
    ).blocks

    assert paragraph == ParagraphBlock(
        runs=(
            Run(text="So "),
            Run(text="a_1 * b * c", math=True),
            Run(text=" and "),
            Run(text="x", math=True),
            Run(text=" hold."),
        )
    )
    assert isinstance(table, TableBlock)
    assert table.rows[1] == ((Run(text="\\{1\\}", math=True),),)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("It costs $5 and $10.", "It costs $5 and $10."),
        ("As said \\[see note\\] and \\(2\\).", "As said [see note] and (2)."),
        ("Write `\\(x^2\\)` or `$$x$$`.", "Write \\(x^2\\) or $$x$$."),
        ("Unfinished $$x^2", "Unfinished $$x^2"),
    ],
)
def test_what_is_not_a_formula_stays_words(text: str, shown: str) -> None:
    [paragraph] = document_from(text, []).blocks

    assert isinstance(paragraph, ParagraphBlock)
    assert not any(run.math for run in paragraph.runs)
    assert "".join(run.text for run in paragraph.runs) == shown


@pytest.mark.parametrize(
    "text",
    ["\\(x " * 15_000, "\\[x " * 15_000, '"a b" [1]\n\n' + "[1] a\n" * 15_000],
    ids=["unfinished-inline", "unfinished-display", "reference-list"],
)
def test_a_long_answer_is_read_in_one_pass(text: str) -> None:
    started = time.thread_time()

    document_from(text, [StoredCitation(quote="a b", chunk_id=uuid.uuid4(), page=None)])

    assert time.thread_time() - started < 10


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


def test_a_quotation_wrapped_differently_still_finds_its_source() -> None:
    """A stored quote carries the source's own line wrapping; the answer quotes it on one
    line. Verification compared the two with whitespace collapsed (`knowledge.text.comparable`)
    and found them the same, so the export has to as well — an exact string key matched
    neither, and the answer was exported with an orphaned marker and no reference behind it.
    """
    stored = StoredCitation(quote="separates the\nchromosomes", chunk_id=CHUNK, page=None)

    content = document_from('It "separates the chromosomes" [1].', [stored])

    [paragraph] = content.blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert paragraph.runs[0].citation == Citation(
        chunk_id=CHUNK, quote="separates the\nchromosomes"
    )


def test_two_markers_quoting_one_passage_keep_their_own_sources() -> None:
    """Two ingested copies of one paper carry the same sentence.

    Keying the stored rows by their quote gave both markers whichever row was written last —
    one source silently standing in for another. Each row belongs to one marker, in the order
    the answer stated them.
    """
    first, second = uuid.uuid4(), uuid.uuid4()
    stored = [
        StoredCitation(quote="separates the chromosomes", chunk_id=first, page=None),
        StoredCitation(quote="separates the chromosomes", chunk_id=second, page=3),
    ]

    content = document_from(
        'One "separates the chromosomes" [1] and two "separates the chromosomes" [2].', stored
    )

    [paragraph] = content.blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert [run.citation.chunk_id for run in paragraph.runs if run.citation] == [first, second]


def test_a_marker_with_no_source_left_is_dropped_rather_than_borrowing_one() -> None:
    """Surplus markers are the unverified spans §10.12 strips: their words stay, their
    number goes — never a citation copied from a neighbouring marker."""
    stored = [StoredCitation(quote="separates the chromosomes", chunk_id=CHUNK, page=None)]

    content = document_from(
        'One "separates the chromosomes" [1] two "separates the chromosomes" [2].', stored
    )

    [paragraph] = content.blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert sum(1 for run in paragraph.runs if run.citation) == 1
    assert "two" in "".join(run.text for run in paragraph.runs)


def test_what_stands_inside_a_step_keeps_its_place_and_the_steps_their_numbers() -> None:
    """A step list with a diagram, a table or code in it is the ordinary shape of a study plan."""
    text = (
        "1. draw it\n\n   ```mermaid\n   flowchart TD\n     A --> B\n   ```\n\n   as shown\n"
        "2. ```python\n   x = 1\n   ```\n"
        "3. compare\n\n   | a |\n   |---|\n   | b |\n\n"
        "4. label it\n"
    )

    assert document_from(text, []).blocks == (
        ListBlock(type="numbered_list", items=((Run(text="draw it"),),)),
        DiagramBlock(format="mermaid", spec="flowchart TD\n  A --> B"),
        ParagraphBlock(runs=(Run(text="as shown"),)),
        ListBlock(type="numbered_list", items=((),), start=2),
        CodeBlock(language="python", text="x = 1"),
        ListBlock(type="numbered_list", items=((Run(text="compare"),),), start=3),
        TableBlock(rows=(((Run(text="a"),),), ((Run(text="b"),),))),
        ListBlock(type="numbered_list", items=((Run(text="label it"),),), start=4),
    )


def test_a_step_that_is_a_formula_is_a_step() -> None:
    assert document_from("1. $$a^2$$\n2. $$b^2$$\n\n   as shown\n", []).blocks == (
        ListBlock(
            type="numbered_list",
            items=((Run(text="a^2", math=True),), (Run(text="b^2", math=True),)),
        ),
        ParagraphBlock(runs=(Run(text="as shown"),)),
    )


def test_a_list_item_written_as_two_paragraphs_stays_one_item() -> None:
    """A blank line inside an item makes it loose, not a second bullet."""
    blocks = document_from("1. first paragraph\n\n   second paragraph\n2. next\n", []).blocks

    [items] = blocks
    assert isinstance(items, ListBlock)
    assert ["".join(run.text for run in item) for item in items.items] == [
        "first paragraph\nsecond paragraph",
        "next",
    ]


def test_an_image_survives_as_its_alternative_text() -> None:
    """The picture is not in the document model; the words a reader without it needs are."""
    blocks = document_from("Before ![a water cycle](https://example.com/w.png) after.", []).blocks

    [paragraph] = blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert "".join(run.text for run in paragraph.runs) == "Before a water cycle after."
    assert paragraph.runs[1].link == "https://example.com/w.png"


def test_an_image_with_no_alternative_text_keeps_its_address() -> None:
    """An image-only paragraph used to vanish outright. Its address is the fallback — and
    only an address a link may point at, so a `data:` URI is not pasted into the report."""
    content = document_from("![](https://example.com/x.png)", [])

    [paragraph] = content.blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert paragraph.runs[0].text == "https://example.com/x.png"
    assert paragraph.runs[0].link == "https://example.com/x.png"

    assert document_from("![](data:image/png;base64,AAAA)", []).blocks == ()


def test_a_link_keeps_its_text_and_its_destination() -> None:
    content = document_from("See [the paper](https://example.com/paper) for more.", [])

    [paragraph] = content.blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert [(run.text, run.link) for run in paragraph.runs] == [
        ("See ", None),
        ("the paper", "https://example.com/paper"),
        (" for more.", None),
    ]


def test_a_link_showing_no_text_does_not_erase_its_paragraph() -> None:
    """`[](https://…)` has no words to show, and the paragraph it sat in was dropped for
    being empty — taking whatever else was written there with it."""
    blocks = document_from(
        "Sources: [](https://example.com/a) [](https://example.com/b)", []
    ).blocks

    [paragraph] = blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert "".join(run.text for run in paragraph.runs) == (
        "Sources: https://example.com/a https://example.com/b"
    )


def test_a_link_the_model_will_not_keep_still_keeps_its_words() -> None:
    """The report can name a scheme a run may not point at; the text is the document."""
    blocks = document_from("[click](ftp://example.com/paper)", []).blocks

    [paragraph] = blocks
    assert isinstance(paragraph, ParagraphBlock)
    assert paragraph.runs[0].text == "click"
    assert paragraph.runs[0].link is None


def test_a_form_feed_or_line_separator_does_not_hide_a_diagram() -> None:
    """`str.splitlines` splits on `\\x0c` and `U+2028`; CommonMark splits on `\\r\\n`, `\\r`
    and `\\n` only. Counting lines by the wrong rule left `fence_closed` reading the wrong
    line, so a diagram the answer closed was exported as its source text.
    """
    for separator in (chr(0x0C), chr(0x2028), chr(0x85)):
        blocks = document_from(
            f"Note.{separator}\n\n```mermaid\nflowchart TD\n  A --> B\n```\n", []
        ).blocks

        assert DiagramBlock(format="mermaid", spec="flowchart TD\n  A --> B") in blocks, (
            f"a {separator!r} before the fence hid the diagram"
        )


def test_a_report_longer_than_the_document_holds_is_split_not_refused() -> None:
    """A report that crossed `DocContent`'s bound failed its export outright, and the same
    text produced the same refusal — a permanent failure the student could not get past."""
    paragraphs = [f"paragraph {index}" for index in range(MAX_DOC_BLOCKS + 500)]

    blocks = document_from("\n\n".join(paragraphs), []).blocks

    assert len(blocks) <= MAX_DOC_BLOCKS
    text = "\n".join(run.text for block in blocks if hasattr(block, "runs") for run in block.runs)
    assert "paragraph 0" in text
    assert f"paragraph {MAX_DOC_BLOCKS + 499}" in text


def test_a_list_longer_than_a_block_holds_splits_and_its_numbering_continues() -> None:
    """Two lists, not one list of two hundred and a fresh list starting at 1."""
    items = "\n".join(f"{number}. step {number}" for number in range(1, MAX_LIST_ITEMS + 51))

    blocks = document_from(items, []).blocks

    numbered = [block for block in blocks if isinstance(block, ListBlock)]
    assert len(numbered) == len(blocks)
    assert [(block.type, block.start, len(block.items)) for block in numbered] == [
        ("numbered_list", 1, MAX_LIST_ITEMS),
        ("numbered_list", MAX_LIST_ITEMS + 1, 50),
    ]


def test_an_ordered_list_keeps_the_number_it_starts_at() -> None:
    """`3.` is where the report's list begins; renumbering it from 1 changes what it says."""
    [block] = document_from("3. three\n4. four\n", []).blocks

    assert isinstance(block, ListBlock)
    assert block.start == 3


def test_a_list_beginning_at_zero_keeps_its_zero() -> None:
    """`0.` is where the report's list begins and CommonMark renders it as `<ol start="0">`;
    reading the parser's attribute as `start or 1` turned a real start of 0 into 1."""
    [block] = document_from("0. zero\n1. one\n", []).blocks

    assert isinstance(block, ListBlock)
    assert block.start == 0
    assert ["".join(run.text for run in item) for item in block.items] == ["zero", "one"]


def test_a_heading_longer_than_a_heading_can_be_is_the_paragraph_it_is() -> None:
    [block] = document_from("# " + "x" * 600, []).blocks

    assert isinstance(block, ParagraphBlock)
    assert "".join(run.text for run in block.runs) == "x" * 600


def test_a_quote_too_long_to_cite_keeps_its_words_and_loses_its_number() -> None:
    """A passage pasted whole rather than quoted: refusing the export for it would cost the
    student the report over one citation."""
    quote = "q" * (MAX_CITATION_QUOTE + 1)
    stored = StoredCitation(quote=quote, chunk_id=CHUNK, page=None)

    [paragraph] = document_from(f'"{quote}" [1] after.', [stored]).blocks

    assert isinstance(paragraph, ParagraphBlock)
    assert paragraph.runs[0].citation is None
    assert "after." in "".join(run.text for run in paragraph.runs)


# ------------------------------------------------- a reference list's own labels ---

CELLS = uuid.uuid4()
GENES = uuid.uuid4()
CITED = [
    StoredCitation(quote="separates the chromosomes", chunk_id=CELLS, page=None),
    StoredCitation(quote="genes are inherited", chunk_id=GENES, page=None),
]
BODY = 'Mitosis "separates the chromosomes" [4]. Also "genes are inherited" [2].'
"""Passage 4 is cited first and passage 2 second, so the export prints them as [1] and [2]."""


def _lines(content: DocContent) -> list[str]:
    """The document as a reader meets it: one string per paragraph and per list item."""
    return ["".join(run.text for run in runs) for runs in run_groups(content)]


def _printed(content: DocContent) -> dict[uuid.UUID, int]:
    """The number each source is printed with — the renderers' own numbering."""
    return collect(content, sources={}, language=Language.EN).numbers


def test_a_reference_lists_labels_take_the_numbers_the_export_prints() -> None:
    """The answer's labels are its passage numbers and the export numbers by first citation.
    Left as written, the source the body cites as [1] was listed as [4]."""
    content = document_from(
        f'{BODY}\n\nReferences\n[2] B. Author, "Genetics today."\n[4] A. Author, "Cell biology."',
        CITED,
    )

    assert _printed(content) == {CELLS: 1, GENES: 2}
    assert _lines(content)[1] == (
        'References [2] B. Author, "Genetics today." [1] A. Author, "Cell biology."'
    )


@pytest.mark.parametrize("marker", ["- ", "* ", "+ ", "1. ", "1) ", "  - "])
def test_a_label_in_a_list_item_is_renumbered_too(marker: str) -> None:
    content = document_from(
        f'{BODY}\n\n## References\n\n{marker}[4] A. Author, "Cell biology."\n'
        f'{marker}[2] B. Author, "Genetics today."',
        CITED,
    )

    assert _lines(content)[1:] == [
        '[1] A. Author, "Cell biology."',
        '[2] B. Author, "Genetics today."',
    ]


def test_an_entry_ending_in_a_quoted_title_keeps_the_next_entrys_label() -> None:
    """Read across the line break, `"Genetics today."` and the next line's `[4]` were a marker
    with nothing verified behind it — dropped, and the next entry left without its number."""
    content = document_from(
        f'{BODY}\n\n[2] B. Author, "Genetics today."\n[4] A. Author, "Cell biology."', CITED
    )

    assert _lines(content)[1] == '[2] B. Author, "Genetics today." [1] A. Author, "Cell biology."'


def test_a_label_whose_source_the_export_does_not_number_is_dropped() -> None:
    """Its in-text marker lost its number here — nothing verified stands behind it — so the
    label would name a source the body does not cite, under a number that is another's."""
    content = document_from(
        'Mitosis "separates the chromosomes" [4]. It "was never in any passage" [3].\n\n'
        "[4] A. Author.\n[3] C. Author.",
        CITED,
    )

    assert _lines(content)[1] == "[1] A. Author. C. Author."


def test_a_number_no_quotation_carries_is_the_reports_own_and_stays() -> None:
    content = document_from(f"{BODY}\n\n[9] A note the report numbered itself.", CITED)

    assert _lines(content)[1] == "[9] A note the report numbered itself."


def test_a_report_with_no_verified_citation_keeps_its_own_numbering() -> None:
    text = "As Smith argues [1], cells divide.\n\n[1] J. Smith, Cells, 2020."

    assert _lines(document_from(text, [])) == text.split("\n\n")


def test_a_number_inside_inline_code_is_the_codes() -> None:
    content = document_from(f"{BODY}\n\n`[4] = first` and then prose.", CITED)

    assert _lines(content)[1] == "[4] = first and then prose."

    content = document_from(f'{BODY}\n\nTake `"separates the chromosomes"[4]` in code.', CITED)

    assert _lines(content)[1] == 'Take "separates the chromosomes"[4] in code.'


def test_a_heading_takes_no_number_the_export_does_not_print() -> None:
    """A heading has nowhere to carry a source, so its marker goes and its words stay."""
    content = document_from(
        f'## How it "separates the chromosomes" [4]\n\n{BODY}\n\n### [4] A. Author', CITED
    )

    first, _, last = content.blocks
    assert first == HeadingBlock(level=2, text='How it "separates the chromosomes"')
    assert _printed(content) == {CELLS: 1, GENES: 2}
    assert last == HeadingBlock(level=3, text="[1] A. Author")


def test_a_number_inside_a_sentence_is_not_a_label() -> None:
    content = document_from(f"{BODY}\n\nSee entry [4] A. Author.", CITED)

    assert _lines(content)[1] == "See entry [4] A. Author."


def test_a_label_keeps_the_emphasis_it_was_written_in() -> None:
    content = document_from(f"{BODY}\n\n**[4] A. Author**, Cell biology.", CITED)

    [first, second] = content.blocks[1].runs  # type: ignore[union-attr]
    assert (first.text, first.bold) == ("[1] A. Author", True)
    assert (second.text, second.bold) == (", Cell biology.", False)


def test_labels_survive_a_report_longer_than_the_document_holds() -> None:
    """The bounding that folds a long report's tail splits text wherever a run ends; a label is
    written before it, so none is cut and nothing but its number is ever printed."""
    filler = "\n\n".join(f"paragraph {index}" for index in range(MAX_DOC_BLOCKS + 500))
    entries = "\n".join(f'[4] A. Author, "Cell biology," copy {index}.' for index in range(200))

    content = document_from(f"{BODY}\n\n{filler}\n\n{entries}", CITED)

    text = "\n".join(_lines(content))
    assert len(content.blocks) <= MAX_DOC_BLOCKS
    assert _printed(content) == {CELLS: 1, GENES: 2}
    assert "\x00" not in text
    assert "[4]" not in text
    assert text.count('[1] A. Author, "Cell biology,"') == 200


def _accepted(content: DocContent) -> DocContent:
    """`content` as Writer holds it once its own check has read what `editable` hands it."""
    accepted = validate(
        EditorKind.DOC,
        editable(content, diagram_max_characters=20_000),
        diagram_max_characters=20_000,
    )
    assert isinstance(accepted, DocContent)
    return accepted


def test_writer_accepts_every_part_of_an_answer_unchanged() -> None:
    text = (
        '# Findings\n\nMitosis "separates the chromosomes" [1, p. 41], with **bold**, '
        "*leaning* and [a link](https://example.com).\n\n- one\n- two\n\n3. three\n\n"
        "```mermaid\ngraph TD; A-->B\n```\n\n| a | b |\n|---|---|\n| $$x$$ | |\n\n$$y$$\n\n"
        "```\nz\n```"
    )
    content = document_from(text, [VERIFIED])
    assert {block.type for block in content.blocks} == {
        "heading",
        "paragraph",
        "bullet_list",
        "numbered_list",
        "diagram",
        "table",
        "math",
        "code",
    }

    assert _accepted(content) == content


def test_a_document_keeps_a_diagram_that_does_not_parse_as_its_source() -> None:
    """Writer refuses a write holding an invalid diagram, and an answer the student wants to keep
    must not be refused for one: the conversation showed its source, and so does the document."""
    text = "Before\n\n```mermaid\nnonsense\n```\n\n```mermaid\ngraph TD; A-->B\n```\n\nAfter"

    content = _accepted(document_from(text, ()))

    assert [block.type for block in content.blocks] == [
        "paragraph",
        "code",
        "diagram",
        "paragraph",
    ]
    assert content.blocks[1] == CodeBlock(language="mermaid", text="nonsense")
