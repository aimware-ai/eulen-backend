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

import pytest

from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion.chunking import (
    DEFAULT_CHARACTERS,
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
