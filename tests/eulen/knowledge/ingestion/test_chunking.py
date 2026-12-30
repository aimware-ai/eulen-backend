"""§10.4's chunking: rectangle-addressed units that never span a page, and §10.3.1's
furniture discard.

**A chunk that spanned a page break would make `(document_id, page, bbox)` a lie.** §10.12's
second verification requires a quoted span citing page 14 to come from a chunk whose own span
contains page 14 — so a chunk assembled across a break would have to carry one page number and
be partly false about it, or carry none and forfeit the highlight `EULEN_UX_BLUEPRINT.md` §6.2
promised. That is the property most of this module asserts.

The furniture cases hold §10.3.1's cleaning stage: *"discarding front matter, indices,
boilerplate, page furniture; retaining core academic content."* A running head repeated on 900
pages is 900 near-identical chunks competing with real content in every lexical query.
"""

from __future__ import annotations

from itertools import pairwise

import pytest

from eulen.knowledge import text as text_tools
from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion.chunking import (
    DEFAULT_CHARACTERS,
    DEFAULT_OVERLAP,
    MINIMUM_CHARACTERS,
    Chunk,
    chunk,
    union,
)
from eulen.knowledge.ingestion.parsers import (
    BlockKind,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.quality import QualityFlag

SENTENCE = "The mitochondrion is the site of oxidative phosphorylation in eukaryotic cells. "

PARAGRAPH = (
    "Chloroplasts capture light energy and convert it into chemical energy stored as "
    "carbohydrate. Ribosomes assemble polypeptides from messenger RNA templates, and the "
    "endoplasmic reticulum folds them before the Golgi apparatus dispatches each one."
)
"""Prose that repeats nothing, so a repetition flag here would be the gate misfiring rather
than the fixture being repetitive."""


def _rect(top: float, height: float = 0.05) -> Rect:
    return Rect(top=top, left=0.1, width=0.8, height=height)


def _block(text: str, page: int | None = None, top: float = 0.1, **kwargs: object) -> ParsedBlock:
    return ParsedBlock(
        text=text,
        page=page,
        bbox=_rect(top) if page is not None else None,
        **kwargs,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------- the page invariant ---


def test_a_chunk_never_spans_two_pages() -> None:
    """The property §10.12's page-span check depends on.

    Two pages of short blocks would pack into one chunk if the chunker were page-blind, and
    the resulting row would carry one page number while quoting text from two.
    """
    document = ParsedDocument(
        pages=(
            ParsedPage(number=1, blocks=(_block("Alpha on page one.", page=1),)),
            ParsedPage(number=2, blocks=(_block("Beta on page two.", page=2),)),
        )
    )

    chunks = chunk(document)

    assert [piece.page for piece in chunks] == [1, 2]
    assert "Beta" not in (chunks[0].text)


def test_a_page_and_a_rectangle_travel_together() -> None:
    """`corpus_chunks`' check constraint, held one layer up.

    A bbox without a page addresses nothing; a page whose rectangle was lost cannot satisfy
    §10.12's second check.
    """
    document = ParsedDocument(pages=(ParsedPage(number=1, blocks=(_block("Body.", page=1),)),))

    piece = chunk(document)[0]

    assert piece.page == 1
    assert piece.bbox is not None


def test_an_unpaginated_source_carries_neither() -> None:
    """A DOCX has no page 3 — pagination is a property of a word processor, not of the file."""
    document = ParsedDocument(blocks=(_block("A paragraph from a Word document."),))

    piece = chunk(document)[0]

    assert piece.page is None
    assert piece.bbox is None


def test_a_chunk_cannot_be_constructed_with_a_rectangle_it_cannot_address() -> None:
    with pytest.raises(ValueError, match="together or neither"):
        Chunk(text="x", order_index=0, page=3, bbox=None)


def test_a_chunks_rectangle_is_the_union_of_its_blocks() -> None:
    """A highlight over the union covers every word the chunk contains.

    It over-covers the gap between two paragraphs, which is a property of any
    multi-paragraph highlight rather than a claim about content.
    """
    document = ParsedDocument(
        pages=(
            ParsedPage(
                number=1,
                blocks=(
                    _block("First paragraph.", page=1, top=0.1),
                    _block("Second paragraph.", page=1, top=0.3),
                ),
            ),
        )
    )

    piece = chunk(document)[0]

    assert piece.bbox is not None
    assert piece.bbox.top == pytest.approx(0.1)
    assert piece.bbox.top + piece.bbox.height == pytest.approx(0.35)


def test_the_union_of_nothing_is_nothing() -> None:
    assert union([]) is None


# ------------------------------------------------------------- §10.3.1's cleaning ---


def test_page_furniture_is_discarded() -> None:
    """§10.3.1: page furniture is discarded, core academic content retained.

    A running head repeated on 900 pages is 900 near-identical chunks competing with real
    content in every lexical query.
    """
    document = ParsedDocument(
        pages=(
            ParsedPage(
                number=1,
                blocks=(
                    _block("CHAPTER 4 — CELL BIOLOGY", page=1, kind=BlockKind.FURNITURE),
                    _block(SENTENCE * 3, page=1, top=0.2),
                    _block("214", page=1, top=0.95, kind=BlockKind.FURNITURE),
                ),
            ),
        )
    )

    body = chunk(document)[0].text

    assert "CHAPTER 4" not in body
    assert "214" not in body
    assert "mitochondrion" in body


def test_a_document_that_is_only_furniture_produces_nothing() -> None:
    """Honest rather than empty-string: a title page with a folio and nothing else has no
    content to ground on, and the pipeline reports that as `no_content`."""
    document = ParsedDocument(
        pages=(ParsedPage(number=1, blocks=(_block("77", page=1, kind=BlockKind.FURNITURE),)),)
    )

    assert chunk(document) == ()


# ---------------------------------------------------------------- size and overlap ---


def test_a_long_page_is_split_into_several_chunks() -> None:
    """A chunk that was the whole document would rank against every query equally and cite
    nothing precisely."""
    document = ParsedDocument(
        pages=(
            ParsedPage(
                number=1,
                blocks=tuple(_block(SENTENCE * 4, page=1, top=0.05 * index) for index in range(8)),
            ),
        )
    )

    chunks = chunk(document)

    assert len(chunks) > 1
    assert all(len(piece.text) <= DEFAULT_CHARACTERS * 1.5 for piece in chunks)


def test_order_index_is_the_documents_own_reading_order() -> None:
    """`corpus_chunks.order_index` is what a citation renderer reads a document back by."""
    document = ParsedDocument(
        pages=tuple(
            ParsedPage(number=number, blocks=(_block(SENTENCE * 8, page=number),))
            for number in (1, 2, 3)
        )
    )

    chunks = chunk(document)

    assert [piece.order_index for piece in chunks] == list(range(len(chunks)))
    assert [piece.page for piece in chunks] == sorted(piece.page or 0 for piece in chunks)


def test_a_single_oversized_block_keeps_its_rectangle_on_every_piece() -> None:
    """Splitting the rectangle would need per-character geometry no parser reports, and a
    narrower one that excluded part of the passage would be a highlight that misses the
    sentence it points at."""
    document = ParsedDocument(
        pages=(ParsedPage(number=1, blocks=(_block(SENTENCE * 40, page=1, top=0.2),)),)
    )

    chunks = chunk(document)

    assert len(chunks) > 1
    assert all(piece.bbox == _rect(0.2) for piece in chunks)


def test_overlap_makes_a_straddling_claim_quotable_from_one_chunk() -> None:
    """Overlap exists for the citation guarantee rather than for recall.

    Without it, a model that read two adjacent chunks writes the sentence it saw, which then
    matches no single chunk and fails §10.12 — paying for a corrective regeneration out of
    Eulen's own pocket (§18.9 Group B).
    """
    tail = "A short closing claim."
    blocks = (
        _block(SENTENCE * 16, page=1, top=0.1),
        _block(tail, page=1, top=0.6),
        _block(SENTENCE * 16, page=1, top=0.7),
    )
    document = ParsedDocument(pages=(ParsedPage(number=1, blocks=blocks),))

    chunks = chunk(document, target_characters=600, overlap_characters=120)

    assert sum(1 for piece in chunks if tail in piece.text) >= 2


def test_a_trailing_fragment_is_folded_back_rather_than_dropped() -> None:
    """It is real text from the document, and §10.3.3's discipline resolves suspect content at
    the retrieval boundary rather than discarding it at parse time."""
    document = ParsedDocument(
        pages=(
            ParsedPage(
                number=1,
                blocks=(_block(SENTENCE * 10, page=1, top=0.1), _block("Q.E.D.", page=1, top=0.9)),
            ),
        )
    )

    chunks = chunk(document, target_characters=500, overlap_characters=0)

    assert "Q.E.D." in "".join(piece.text for piece in chunks)


# ------------------------------------- §10.12: a cut falls between words, not inside one ---

LONG_PARAGRAPH = " ".join(f"clause{index}" for index in range(200))
"""One block longer than a chunk, with no sentence-final punctuation anywhere in it.

That shape is not the exception: `_SENTENCE` needs a sentence-final mark to split on, so a
dense page of Arabic and a run-on English paragraph both pass `DEFAULT_CHARACTERS` without one
and are cut on length instead. Every word here is distinct, so a word that survived is the word
that survived rather than a substring of its neighbour.
"""


def _long_paragraph() -> ParsedDocument:
    return ParsedDocument(
        pages=(ParsedPage(number=1, blocks=(_block(LONG_PARAGRAPH, page=1, top=0.2),)),)
    )


def test_a_cut_falls_between_words_and_never_inside_one() -> None:
    """A severed word is in *neither* chunk, so a quotation containing it matches no chunk.

    This is the reported Arabic case — `تطوير` cut as `ت` | `طوير` — and the English one beside
    it, `expressing` cut as `exp` | `ressing`. §10.12 reads the cited chunk's own text, so each
    becomes `Verdict.QUOTE_NOT_FOUND`: a wasted turn and a corrective regeneration charged to
    Eulen (§18.9 Group B).
    """
    chunks = chunk(_long_paragraph())

    assert len(chunks) > 1
    for piece in chunks:
        start = LONG_PARAGRAPH.index(piece.text)
        end = start + len(piece.text)
        assert start == 0 or LONG_PARAGRAPH[start - 1] == " "
        assert end == len(LONG_PARAGRAPH) or LONG_PARAGRAPH[end] == " "


def test_every_word_of_the_document_survives_in_some_chunk() -> None:
    seen: set[str] = set()
    for piece in chunk(_long_paragraph()):
        seen |= set(piece.text.split())

    assert seen == set(LONG_PARAGRAPH.split())


def test_a_cut_is_rejoined_without_inventing_a_paragraph_break() -> None:
    """The document had one block and one run of words; a chunk may not add a break to it.

    §10.12 compares a chunk's own words, so a paragraph break the document never wrote puts the
    chunk's text somewhere other than where the document's is — and it lands mid-sentence, at
    exactly the seam a quotation is most likely to straddle.
    """
    assert all("\n\n" not in piece.text for piece in chunk(_long_paragraph()))


def test_every_quotation_the_document_supports_verifies_against_some_chunk() -> None:
    """§10.12's guarantee, held across every seam the document is cut at.

    `citations.verify` runs `knowledge.text.contains` against the cited chunk's body alone, with
    no adjacent-chunk fallback, so a quotation that is in no chunk is `QUOTE_NOT_FOUND`. This
    walks the document's own words and requires every window to be quotable from somewhere —
    including the windows that straddle a boundary.
    """
    bodies = [piece.text for piece in chunk(_long_paragraph())]
    words = LONG_PARAGRAPH.split()
    windows = [" ".join(words[start : start + 8]) for start in range(len(words) - 8)]

    unverified = [
        window
        for window in windows
        if not any(text_tools.contains(body, window) >= 0 for body in bodies)
    ]

    assert bodies and unverified == []


# ------------------------- a chunk's text is the document's own, however it was cut ---


def _words(count: int, start: int = 1) -> str:
    """Distinct words, so an invented space or a duplicated run is unmistakable."""
    return " ".join(f"w{index:04d}" for index in range(start, start + count))


def _one_page(*blocks: str) -> ParsedDocument:
    return ParsedDocument(
        pages=(
            ParsedPage(
                number=1,
                blocks=tuple(_block(text, page=1, top=index) for index, text in enumerate(blocks)),
            ),
        )
    )


def test_a_forced_cut_inside_a_token_rejoins_without_a_space_the_document_never_wrote() -> None:
    """A URL, a base64 payload, an unspaced script: the limit holds no word boundary at all.

    `_last_break` falls back to the limit and severs the run mid-token. Nothing stood between
    the two halves — they are contiguous in the document — so a rejoin that puts a space there
    invents a character the document never wrote. §10.12 compares a quotation against the
    chunk's own body literally, so every quotation straddling the seam then matches nothing and
    the corrective regeneration is charged to Eulen (§18.9 Group B).

    The run is built from a counter rather than a repeated pattern on purpose: a periodic
    payload satisfies a seam-spanning window from *any* piece long enough to hold one period,
    which would leave this test passing over a seam that was never preserved. The `count`
    assertion is what makes the fixture honest — if the window is not unique here, nothing
    below can be about the seam.
    """
    token = "".join(f"{index:05d}" for index in range(60))
    assert not any(character.isspace() for character in token)
    seam = token[95:105]
    assert token.count(seam) == 1

    chunks = chunk(_one_page(token), target_characters=100, overlap_characters=20)

    assert len(chunks) > 1
    assert all(piece.text in token for piece in chunks)
    assert any(seam in piece.text for piece in chunks)


def test_a_quotation_crossing_a_group_seam_in_an_unspaced_run_is_still_quotable() -> None:
    """The carry, not the rejoin, is what makes a straddling claim findable later (§10.12).

    A forced cut and a group seam are different seams. This one is where one packed group ends
    and the next begins, and the carry is the only thing that repeats the predecessor's tail
    into the later chunk. `_closing_fragment` finds no word to begin on inside an unspaced run,
    so a carry that gave up there left every window crossing the seam in *neither* chunk — a
    pasted URL is one word longer than a whole chunk, and quoting it then fails
    `QUOTE_NOT_FOUND` for text sitting right there on the page. The raw closing span travels
    instead, contiguous with what follows, so the window is still on the page of some chunk.
    """
    run = "".join(f"{index:05d}" for index in range(100))
    chunks = chunk(_one_page(run), target_characters=200, overlap_characters=20)
    bodies = [piece.text for piece in chunks]

    assert run.count(run[195:205]) == 1
    assert len(chunks) > 1
    assert all(body in run for body in bodies)
    windows = [run[start : start + 12] for start in range(len(run) - 12)]
    unverified = [window for window in windows if not any(window in body for body in bodies)]

    assert unverified == []


def test_the_fold_does_not_write_a_carried_tail_twice() -> None:
    """`test_the_fold_keeps_every_block_of_a_repeated_tail` is the other half of this.

    That one keeps two blocks the document really did repeat, comparing by identity rather than
    equality. This is the opposite: a carry is not a block, it is the closing fragment of the
    piece the predecessor already ends on, so folding a trailing fragment back must drop that
    copy — writing it again produces a chunk that is the document's text at no offset.
    """
    left, right = _words(400), _words(3, 9000)
    chunks = chunk(_one_page(left, right), target_characters=200, overlap_characters=20)

    source = text_tools.comparable(f"{left}\n\n{right}")
    assert chunks
    assert all(text_tools.comparable(piece.text) in source for piece in chunks)


def test_every_chunk_is_the_document_s_own_text_whatever_the_split() -> None:
    """The invariant across the whole grid, not at one seam.

    Sentence cuts, length cuts at a word boundary, forced cuts mid-token, carries whole and as
    a closing fragment, and the fold that joins a trailing fragment back — every path. A chunk
    that is not the document's own text is not quotable from the document at all, which is
    §10.12's `QUOTE_NOT_FOUND`.
    """
    shapes = (
        (_words(400),),
        (_words(400), _words(3, 9000)),
        (_words(200), "Q.E.D."),
        ("x" * 500, _words(30)),
        (_words(30), "y" * 500),
        (_words(200), "§" * 3, _words(200, 500)),
        (PARAGRAPH * 4, _words(2, 7000)),
    )
    for target in (200, 400, DEFAULT_CHARACTERS):
        for overlap in (0, 20, DEFAULT_OVERLAP):
            for blocks in shapes:
                source = text_tools.comparable("\n\n".join(blocks))
                for piece in chunk(
                    _one_page(*blocks), target_characters=target, overlap_characters=overlap
                ):
                    assert text_tools.comparable(piece.text) in source


def test_a_block_longer_than_the_overlap_travels_as_its_closing_fragment() -> None:
    """The carry is bounded by the budget, not by the length of the block that ends the group.

    Carrying nothing is what left a claim straddling a boundary in neither chunk (§10.12);
    carrying the whole block is what would make the next chunk two-thirds a copy of the last.
    """
    left = " ".join(f"alpha{index}" for index in range(70))
    right = " ".join(f"beta{index}" for index in range(70))
    document = ParsedDocument(
        pages=(
            ParsedPage(
                number=1,
                blocks=(_block(left, page=1, top=0.1), _block(right, page=1, top=0.5)),
            ),
        )
    )

    chunks = chunk(document, target_characters=900, overlap_characters=DEFAULT_OVERLAP)

    assert len(chunks) == 2
    head, _, rest = chunks[1].text.partition("\n\n")
    assert left.endswith(head), "the later chunk does not open on the earlier block"
    assert 0 < len(head) <= DEFAULT_OVERLAP, "the carry is not bounded by the budget"
    assert rest == right
    seam = " ".join((*left.split()[-4:], *right.split()[:4]))
    assert text_tools.contains(chunks[1].text, seam) >= 0


def test_an_overlap_of_zero_carries_nothing() -> None:
    """`ingestion_chunk_overlap_characters` is `ge=0`, so zero has to mean zero."""
    left = " ".join(f"alpha{index}" for index in range(70))
    right = " ".join(f"beta{index}" for index in range(70))
    document = ParsedDocument(
        pages=(
            ParsedPage(
                number=1,
                blocks=(_block(left, page=1, top=0.1), _block(right, page=1, top=0.5)),
            ),
        )
    )

    chunks = chunk(document, target_characters=900, overlap_characters=0)

    assert [piece.text for piece in chunks] == [left, right]


# ------------------------------------------- the ceiling: what a chunk can at most be ---


def _largest_chunk_characters(
    target: int = DEFAULT_CHARACTERS, overlap: int = DEFAULT_OVERLAP
) -> int:
    """The longest chunk `chunk` can produce, in characters.

    `target` is what a group aims at, not what it is cut to fit, so the arithmetic has three
    terms. `target` is the longest a group can be when every append was checked against it.
    `overlap` + 2 is the one append that is not: a group opened by a carry is full before the
    carried piece's separator is paid, so it can run `overlap` plus the widest separator past
    what remains of the target. `3 * (MINIMUM_CHARACTERS - 1)` is the fold: a trailing group
    of fewer than `MINIMUM_CHARACTERS` characters joins its predecessor with a separator
    before each of its pieces.
    """
    return target + overlap + 2 + 3 * (MINIMUM_CHARACTERS - 1)


def _whole_carry_then_fold(target: int, overlap: int) -> ParsedDocument:
    """The document shape that reaches `_largest_chunk_characters` exactly.

    One block with no word boundary in its first `target` characters and a residue of
    exactly `overlap` — so its length split leaves that residue to carry **whole** into a
    full group, which is the one append `_pack` does not check against `target`. Then a
    wall with no word boundary at its tail, whose carry is therefore a raw span of
    `overlap` rather than a word-aligned fragment. Then a run of distinct one-character
    blocks worth under `MINIMUM_CHARACTERS` of their own, so the fold appends every one of
    them to that already-full group and drops the carry they open on.
    """
    residue = "y" * overlap
    oversized = f"{'y' * (2 * target)} {residue}"
    wall = "z" * target
    tinies = tuple(_block(chr(0xE00 + index)) for index in range(MINIMUM_CHARACTERS - 1))
    return ParsedDocument(
        blocks=(_block(oversized), _block(wall), *tinies),
    )


def test_the_largest_chunk_is_reached_and_never_passed() -> None:
    """The largest chunk is a ceiling the chunker's own behaviour attains.

    The arithmetic is not obvious: `target` is what a group aims at, the carry-opened group
    is the append that is never checked, and the fold is the trailing fragment that joins
    rather than becoming a chunk of its own.
    """
    chunks = chunk(_whole_carry_then_fold(DEFAULT_CHARACTERS, DEFAULT_OVERLAP))

    assert [len(piece.text) for piece in chunks][-1] == _largest_chunk_characters()
    assert all(len(piece.text) <= _largest_chunk_characters() for piece in chunks)


def test_the_ceiling_follows_the_settings_it_is_given() -> None:
    """§10.4 makes the chunker's sizes tunable against §10.13, so the bound may not be a
    number that only holds at the defaults — a tuning run that raises the target would
    silently break a bound computed from a fixed figure."""
    target, overlap = 1_000, 100

    chunks = chunk(
        _whole_carry_then_fold(target, overlap),
        target_characters=target,
        overlap_characters=overlap,
    )

    assert max(len(piece.text) for piece in chunks) == _largest_chunk_characters(target, overlap)


def test_the_fold_may_take_a_chunk_past_target_and_no_further() -> None:
    """A trailing fragment joins its predecessor rather than becoming a citable passage
    that cannot support a citation — and the predecessor it joins may already be a
    carry-opened full group, which is exactly the case a per-chunk size check at the
    `target` would fail."""
    wall = "z" * DEFAULT_CHARACTERS
    tinies = tuple(_block(chr(0xE00 + index)) for index in range(MINIMUM_CHARACTERS - 1))
    document = ParsedDocument(blocks=(_block(wall), *tinies))

    sizes = [len(piece.text) for piece in chunk(document)]

    assert len(sizes) == 1
    assert DEFAULT_CHARACTERS < sizes[0] <= _largest_chunk_characters()


def test_the_fold_keeps_every_block_of_a_repeated_tail() -> None:
    """The fold is "rather than dropped" for every block in it, not for the first of a kind.

    A trailing run of identical short blocks is real text — a column of `§` marks, a form
    of empty checkboxes — and comparing folded pieces by value against the predecessor
    would keep one of them and throw away the rest. The comparison is against the carried
    piece alone, by identity: two blocks the document really did repeat are equal as
    values and are both kept.
    """
    body = " ".join(f"clause{index}" for index in range(80))
    marks = tuple(_block("§") for _ in range(100))
    document = ParsedDocument(blocks=(_block(body), *marks))

    text = "".join(piece.text for piece in chunk(document))

    assert text.count("§") == 100


def test_a_padded_block_contributes_its_words_not_its_padding() -> None:
    """A piece is the block's words. Padding is what an extractor left around them, and a
    piece that kept it would open a chunk past the ceiling while reading as four words: the
    padding of a piece that is not the group's first survives the join as interior text, so
    it is counted and shown though nothing was said."""
    document = ParsedDocument(
        blocks=(
            _block("A first block of ordinary words."),
            _block(" " * 5_000 + "tail words here"),
        ),
    )

    chunks = chunk(document)
    text = "".join(piece.text for piece in chunks)

    assert all(len(piece.text) <= _largest_chunk_characters() for piece in chunks)
    assert "tail words here" in text
    assert "  " not in text


def test_the_fold_does_not_repeat_the_closing_words_it_carried() -> None:
    """A carried closing fragment is the predecessor's own last words, so folding it back adds
    them a second time.

    The shape: a full block whose overlap window opens inside a long word, so the carry is the
    89-character word after it — under `MINIMUM_CHARACTERS` with the two-character block that
    follows, which therefore folds back. The fold used to append the fragment too, and the
    chunk read its last word twice.
    """
    closing = "q" * 89
    full = f"{'a' * 1_200} {'p' * 109} {closing}"
    assert len(full) == DEFAULT_CHARACTERS
    document = ParsedDocument(blocks=(_block(full), _block("ok")))

    chunks = chunk(document)

    assert [piece.text for piece in chunks] == [f"{full}\n\nok"]
    assert chunks[0].carried == 0


# ------------------------------------------------- the overlap each chunk records ---


def test_each_chunk_records_the_overlap_it_opens_with() -> None:
    """`Chunk.carried` is the repeat, exactly: the end of the chunk before, followed by the
    whitespace the document had there — so a reader removes it and nothing else."""
    chunks = chunk(_long_paragraph())

    assert len(chunks) > 1 and chunks[0].carried == 0
    for before, after in pairwise(chunks):
        assert 0 < after.carried <= DEFAULT_OVERLAP
        assert before.text.endswith(after.text[: after.carried])
        assert after.text[after.carried].isspace()


def test_removing_the_recorded_overlap_gives_back_every_word_once() -> None:
    from eulen.chat.attachment_context import reassemble

    rebuilt = reassemble([(piece.text, piece.carried) for piece in chunk(_long_paragraph())])

    assert rebuilt == LONG_PARAGRAPH


def test_a_chunk_that_carries_nothing_records_nothing() -> None:
    chunks = chunk(_long_paragraph(), overlap_characters=0)

    assert len(chunks) > 1
    assert all(piece.carried == 0 for piece in chunks)


@pytest.mark.parametrize("carried", [-1, 5])
def test_a_chunk_cannot_carry_more_than_it_holds(carried: int) -> None:
    with pytest.raises(ValueError, match="prefix"):
        Chunk(text="four", order_index=1, carried=carried)


# ------------------------------------------------ preformatted text keeps its shape ---


CODE = "".join(
    f"def step_{index}(value):\n    if value > {index}:\n        return value - {index}\n\n"
    for index in range(60)
)
"""Indented source several chunks long, as one block with no blank-line division."""


def test_a_preformatted_block_is_cut_at_line_ends_and_keeps_its_indentation() -> None:
    """A Python body cut at a sentence mark and rejoined with a space is a different program;
    so is one whose continuation chunk opens at column zero."""
    document = ParsedDocument(blocks=(_block(CODE, kind=BlockKind.PREFORMATTED),))

    chunks = chunk(document)

    lines = set(CODE.splitlines())
    assert len(chunks) > 1
    # A line stripped of its indentation, or two lines joined by a space, is not a line of the
    # source — so every line of every chunk being one is the whole property.
    assert all(line in lines for piece in chunks for line in piece.text.splitlines())
    assert any(piece.text.startswith("    ") for piece in chunks[1:])


def test_preformatted_chunks_reassemble_to_the_exact_source() -> None:
    from eulen.chat.attachment_context import reassemble

    document = ParsedDocument(blocks=(_block(CODE, kind=BlockKind.PREFORMATTED),))

    rebuilt = reassemble([(piece.text, piece.carried) for piece in chunk(document)])

    assert rebuilt == CODE.rstrip()


def test_a_long_table_is_cut_between_its_rows() -> None:
    """A row in two chunks is a question in one and its answer in the other, and a row whose tabs
    have become spaces has no columns. The blank first cell is a tab the row opens with."""
    rows = [f"\tWhat is {n} squared?\t{n * n}.\tEasy. See unit {n % 7}." for n in range(120)]
    table = "Topic\tQuestion\tAnswer\tLevel\n" + "\n".join(rows)
    document = ParsedDocument(blocks=(_block(table, kind=BlockKind.TABLE),))

    chunks = chunk(document)

    assert len(chunks) > 2
    assert {line for piece in chunks for line in piece.text.split("\n")} == set(table.split("\n"))
    # Laid end to end, less what each repeats, the chunks are the table.
    assert "".join(piece.text[piece.carried :] for piece in chunks) == table


def test_a_preformatted_line_longer_than_a_chunk_is_cut_between_words() -> None:
    line = " ".join(f"token{index}" for index in range(600))
    document = ParsedDocument(blocks=(_block(line, kind=BlockKind.PREFORMATTED),))

    chunks = chunk(document)

    assert len(chunks) > 1
    assert {word for piece in chunks for word in piece.text.split()} == set(line.split())
    assert all(len(piece.text) <= _largest_chunk_characters() for piece in chunks)


@pytest.mark.parametrize("kind", [BlockKind.TEXT, BlockKind.PREFORMATTED])
def test_a_line_with_no_word_boundary_is_cut_in_linear_time(kind: BlockKind) -> None:
    """A 25 MiB upload can be one line — minified script, a base64 payload. Slicing the
    remainder off at every cut copied the rest of it each time: 35 s for 16 million
    characters, quadrupling with each doubling. Cut by index, it is a fraction of a second."""
    import time

    document = ParsedDocument(blocks=(_block("x" * 16_000_000, kind=kind),))

    started = time.perf_counter()
    chunks = chunk(document)
    elapsed = time.perf_counter() - started

    assert sum(len(piece.text) - piece.carried for piece in chunks) == 16_000_000
    assert elapsed < 10


# ------------------------------------------------------------------- quality flags ---


def test_a_pages_flags_travel_onto_every_chunk_taken_from_it() -> None:
    """The retrieval boundary sees the flag beside the text it describes."""
    document = ParsedDocument(
        pages=(
            ParsedPage(
                number=1,
                blocks=(_block(PARAGRAPH, page=1),),
                confidence=0.2,
            ),
        ),
        born_digital=False,
    )

    chunks = chunk(document, language="en")

    assert chunks
    assert all(QualityFlag.LOW_EXTRACTION_CONFIDENCE in piece.quality_flags for piece in chunks)
    assert all("low_extraction_confidence" in piece.flag_values for piece in chunks)


def test_flags_are_per_page_rather_than_per_document() -> None:
    """One bad page in a 900-page book must not flag the other 899."""
    document = ParsedDocument(
        pages=(
            ParsedPage(number=1, blocks=(_block(PARAGRAPH, page=1),), confidence=0.95),
            ParsedPage(number=2, blocks=(_block(PARAGRAPH, page=2),), confidence=0.1),
        ),
        born_digital=False,
    )

    by_page = {piece.page: piece.quality_flags for piece in chunk(document, language="en")}

    assert by_page[1] == ()
    assert QualityFlag.LOW_EXTRACTION_CONFIDENCE in by_page[2]


# --------------------------------------- the repetition gate follows the page, not the file ---

REPEATED = " ".join(["a worked example that a textbook repeats on purpose"] * 12)
"""Real repetition in a real text layer: a running example restated, which gate 2 would flag
if it were run on a page nobody recognised."""


def _repeating_page(number: int) -> ParsedPage:
    return ParsedPage(number=number, blocks=(_block(REPEATED, page=number),))


def test_the_repetition_gate_runs_only_on_the_pages_an_ocr_engine_read() -> None:
    """A mixed document is `born_digital=False` for every page, and that used to put a
    born-digital textbook's own repetition under a gate built for a decoder's."""
    document = ParsedDocument(
        pages=(_repeating_page(1), _repeating_page(2)), engine="docling+ocr", born_digital=False
    )

    by_page = {
        piece.page: piece.quality_flags for piece in chunk(document, language="en", ocr_pages={2})
    }

    assert QualityFlag.REPETITION_COLLAPSE not in by_page[1]
    assert QualityFlag.REPETITION_COLLAPSE in by_page[2]


def test_without_a_page_list_the_document_decides_for_every_page() -> None:
    scanned = ParsedDocument(pages=(_repeating_page(1),), born_digital=False)
    born_digital = ParsedDocument(pages=(_repeating_page(1),), born_digital=True)

    assert QualityFlag.REPETITION_COLLAPSE in chunk(scanned, language="en")[0].quality_flags
    assert (
        QualityFlag.REPETITION_COLLAPSE not in chunk(born_digital, language="en")[0].quality_flags
    )


def test_unpaginated_blocks_of_a_page_judged_document_are_a_text_layers() -> None:
    """An OCR engine reports pages only, so when pages are named the loose remainder is not
    OCR output."""
    document = ParsedDocument(blocks=(_block(REPEATED),), born_digital=False)

    assert QualityFlag.REPETITION_COLLAPSE in chunk(document, language="en")[0].quality_flags
    assert (
        QualityFlag.REPETITION_COLLAPSE
        not in chunk(document, language="en", ocr_pages=frozenset())[0].quality_flags
    )
