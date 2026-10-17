"""Parsed blocks into rectangle-addressed retrieval units (§10.3.1, §10.4, §10.12, §32.38).

## Model Experience

**Model-visible text:** none of its own — this module authors no strings. What it decides is
*how much of a document* reaches the model and in what units: every chunk of the book library
and of every student attachment is sized here, and `knowledge/passages.py` renders whatever
this produced. A module that decides how much of somebody else's text a turn reads is
contributing model-visible content whether or not it wrote any (the same reasoning
`knowledge/external/boundary.py` records).

**Token effect:** bounded by construction and shared with the external boundary. A chunk
targets `DEFAULT_CHARACTERS` (1,400 characters, ~350 English tokens), `retrieval_top_k` caps
how many reach a turn, and §8.4's truncation costs them from `corpus_chunks.token_count`
measured at ingestion — so a grounded turn's corpus contribution is roughly 2,000–3,000
tokens regardless of whether a 900-page textbook or a two-page handout answered it. The one
lever that *reduces* it below that is furniture discard: dropping running heads, folios and
index pages removes text that would otherwise be indexed, retrieved and paid for on every
turn that matched it.

**KV cache effect:** none directly. Passages enter region B's per-turn message, which sits
after the stable prefix precisely so per-turn content cannot invalidate it (§32.29). Chunk
*size* has a second-order effect worth naming: chunks far below the target would put more,
smaller passages in region B for the same token count, which changes nothing about the cache
and everything about §10.12's substring check.

---

**A chunk never spans a page, and that is what makes `(document_id, page, bbox)` mean
something** (§10.4, §32.38). §10.12's second verification requires a quoted span citing page
14 to come from a chunk whose own span contains page 14; a chunk assembled across a page
break would have to carry one page number and be partly false about it, or carry none and
forfeit the highlight. `EULEN_UX_BLUEPRINT.md` §6.2 promises "exactly where the claim came
from", and a rectangle on the wrong page is worse than no rectangle.

**§10.3.1's cleaning stage is the furniture discard, and it happens here.** The pipeline
`AIMWARE_CONCEPT.md` §4.3.1 describes ends in "chunking and filtering (discarding front
matter, indices, boilerplate, page furniture; retaining core academic content)". A running
head repeated on 900 pages is 900 near-identical chunks competing with real content in every
lexical query — so furniture is labelled by the parser, where the layout is visible, and
dropped here, where the whole document is.

**Flag rather than delete applies to *content*, never to furniture** (§10.3.3). The
distinction matters and is easy to blur: a page that OCR read badly is flagged and kept,
because it is content nobody can replace; a page number is dropped, because it is not content
at all. Every quality flag its page earned travels onto every chunk taken from it, so the
retrieval boundary sees the flag beside the text it describes.

**Overlap exists for the citation guarantee, not for recall.** A claim that straddles a chunk
boundary is quotable from neither side without it, and the model — having read two adjacent
chunks — writes the sentence it saw, which then matches no single chunk and fails §10.12,
paying for a corrective regeneration out of Eulen's own pocket (§18.9 Group B). Overlap is at
*block* granularity rather than character granularity, because a chunk's rectangle is the
union of its blocks' and half a block has no rectangle to contribute.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Final

from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion.parsers import BlockKind, ParsedBlock, ParsedDocument, ParsedPage
from eulen.knowledge.ingestion.quality import (
    DEFAULT_THRESHOLDS,
    GateThresholds,
    QualityFlag,
    flags_for_page,
)

DEFAULT_CHARACTERS: Final = 1_400
"""How long a corpus chunk aims to be, in characters.

**The same figure `knowledge/external/boundary.py` uses, and deliberately the same.** A
grounded turn ranks a textbook page against a fetched article in one merged list (§10.5), and
chunks of systematically different lengths would make that comparison a comparison of
lengths: BM25 normalises by document length and a cross-encoder reads whatever it is given.

Characters rather than tokens because the corpus is bilingual: a token budget calibrated on
English cuts Arabic chunks to a different real length, and §22.1 does not permit one
language's chunks to be systematically shorter than the other's. §10.4 makes this a tuned
parameter rather than a fixed one, which is why it is a default and not a constant at the
call site.
"""

DEFAULT_OVERLAP: Final = 150
"""How much of the previous chunk the next one repeats, in characters.

A little over a sentence — enough that a claim straddling a boundary is quotable from the
later chunk. Expressed in characters and honoured at block granularity: a trailing block is
carried forward only if it is no longer than this.
"""

MINIMUM_CHARACTERS: Final = 120
"""Below this, a trailing fragment is folded into its predecessor rather than kept.

A forty-character chunk is a heading or a caption. It ranks badly, grounds nothing, and as a
`corpus_chunks` row it is a citable passage that cannot support a citation.
"""

_SENTENCE: Final = re.compile(r"(?<=[.!?۔؟])\s+")
"""Where an oversized block is split.

Includes the Arabic full stop and question mark for the reason `transcribe.py` does: §22.1
makes the two languages equal, and splitting Arabic prose on Latin punctuation alone cuts it
wherever a Latin character happened to appear.
"""


@dataclass(frozen=True, slots=True)
class Chunk:
    """One retrieval unit, ready for `corpus.add_chunk` (§10.4)."""

    text: str
    order_index: int
    page: int | None = None
    bbox: Rect | None = None
    quality_flags: tuple[QualityFlag, ...] = ()

    def __post_init__(self) -> None:
        if (self.page is None) != (self.bbox is None):
            raise ValueError("A chunk carries a page and a rectangle together or neither (§10.4).")

    @property
    def flag_values(self) -> tuple[str, ...]:
        """The flags as `corpus_chunks.quality_flags` stores them."""
        return tuple(flag.value for flag in self.quality_flags)


def union(rects: Sequence[Rect]) -> Rect | None:
    """The smallest rectangle containing all of `rects`, or `None` for none.

    A chunk's rectangle is the union of its blocks', which is what "where the claim came
    from" means for a passage that spans two paragraphs: a highlight over the union covers
    every word the chunk contains. It over-covers the gap between them, which is a rendering
    property of any multi-paragraph highlight rather than a claim about content.
    """
    if not rects:
        return None
    if len(rects) == 1:
        # Returned unchanged rather than recomputed. The general path derives width from
        # `max(left + width) - min(left)`, and that subtraction moves the last bits of a float
        # -- so a chunk taken from one block would carry a rectangle a hair different from the
        # block's own, for no reason a reader of the two could explain.
        return rects[0]
    left = min(rect.left for rect in rects)
    top = min(rect.top for rect in rects)
    right = max(rect.left + rect.width for rect in rects)
    bottom = max(rect.top + rect.height for rect in rects)
    return Rect(top=top, left=left, width=right - left, height=bottom - top)


def _split_oversized(block: ParsedBlock, limit: int) -> tuple[ParsedBlock, ...]:
    """A block longer than one chunk, split on sentence boundaries.

    **Every piece keeps the whole block's rectangle**, and that is correct rather than
    approximate: the rectangle addresses the region the text was read from, and each piece
    genuinely came from inside it. Splitting the rectangle would require per-character
    geometry no parser reports, and a narrower rectangle that excluded part of the passage
    would be a highlight that misses the sentence it is pointing at.
    """
    body = block.text.strip()
    if len(body) <= limit:
        return (block,) if body else ()

    pieces: list[str] = []
    current = ""
    for sentence in _SENTENCE.split(body):
        candidate = f"{current} {sentence}".strip() if current else sentence
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            pieces.append(current)
        # A single sentence longer than a whole chunk is a wall of text — common in extracted
        # slides and in OCR of a dense page — and is cut on length, because a chunk that is
        # the whole document ranks against every query equally and cites nothing precisely.
        while len(sentence) > limit:
            pieces.append(sentence[:limit].strip())
            sentence = sentence[limit:]
        current = sentence.strip()
    if current:
        pieces.append(current)

    return tuple(
        ParsedBlock(
            text=piece,
            kind=block.kind,
            page=block.page,
            bbox=block.bbox,
            confidence=block.confidence,
        )
        for piece in pieces
        if piece
    )


def _pack(blocks: Sequence[ParsedBlock], *, target: int, overlap: int) -> list[list[ParsedBlock]]:
    """Blocks into groups no longer than `target`, with `overlap` carried forward."""
    prepared: list[ParsedBlock] = []
    for block in blocks:
        prepared.extend(_split_oversized(block, target))

    groups: list[list[ParsedBlock]] = []
    current: list[ParsedBlock] = []
    length = 0
    for block in prepared:
        addition = len(block.text) + (2 if current else 0)
        if current and length + addition > target:
            groups.append(current)
            tail = current[-1]
            # Carried forward only where it fits inside the overlap budget: repeating a
            # 900-character block would make the next chunk two-thirds a copy of the last.
            current = [tail] if len(tail.text) <= overlap else []
            length = len(tail.text) if current else 0
            addition = len(block.text) + (2 if current else 0)
        current.append(block)
        length += addition
    if current:
        groups.append(current)

    if len(groups) > 1 and sum(len(block.text) for block in groups[-1]) < MINIMUM_CHARACTERS:
        # A trailing fragment is folded back rather than dropped: it is real text from the
        # document, and §10.3.3's flag-rather-than-delete discipline resolves suspect content
        # at the retrieval boundary rather than discarding it at parse time.
        fragment = groups.pop()
        groups[-1].extend(block for block in fragment if block not in groups[-1])
    return groups


def _content(blocks: Iterable[ParsedBlock]) -> list[ParsedBlock]:
    """Everything but page furniture (§10.3.1's cleaning stage)."""
    return [
        block for block in blocks if block.kind is not BlockKind.FURNITURE and block.text.strip()
    ]


def _chunks_from(
    blocks: Sequence[ParsedBlock],
    *,
    page: int | None,
    flags: tuple[QualityFlag, ...],
    start_index: int,
    target: int,
    overlap: int,
) -> list[Chunk]:
    chunks: list[Chunk] = []
    for group in _pack(blocks, target=target, overlap=overlap):
        body = "\n\n".join(block.text for block in group).strip()
        if not body:
            continue
        rect = union([block.bbox for block in group if block.bbox is not None])
        chunks.append(
            Chunk(
                text=body,
                order_index=start_index + len(chunks),
                # A page without a rectangle cannot be highlighted, and a rectangle without a
                # page addresses nothing — so the pair travels or neither does, which is the
                # same rule `corpus_chunks`' check constraint enforces one layer down.
                page=page if rect is not None else None,
                bbox=rect if page is not None else None,
                quality_flags=flags,
            )
        )
    return chunks


def chunk(
    document: ParsedDocument,
    *,
    language: str | None = None,
    target_characters: int = DEFAULT_CHARACTERS,
    overlap_characters: int = DEFAULT_OVERLAP,
    thresholds: GateThresholds = DEFAULT_THRESHOLDS,
    ocr_pages: Collection[int] | None = None,
) -> tuple[Chunk, ...]:
    """A parsed document as the rows `corpus.add_chunk` writes (§10.3.1, §10.4, §10.3.3).

    Pages first and in order, then whatever had no page — which is the reading order of the
    document and therefore the order `corpus_chunks.order_index` must record, because a
    citation renderer reads a document back by it.

    §10.3.3's repetition gate exists for a generative decoder's silent repetition collapse, and
    a textbook's running headers and repeated worked examples are real repetition in a real
    text layer — so it runs on a page only if an OCR engine read that page. `ocr_pages` names
    them for a document read by two engines (§10.3.2's mixed case, whose `born_digital` is
    `False` for every page, the structural ones included); without it, `document.born_digital`
    decides, for every page alike.
    """
    chunks: list[Chunk] = []

    for page in document.pages:
        from_ocr = (not document.born_digital) if ocr_pages is None else page.number in ocr_pages
        flags = flags_for_page(page, language=language, from_ocr=from_ocr, thresholds=thresholds)
        chunks.extend(
            _chunks_from(
                _content(page.blocks),
                page=page.number,
                flags=flags,
                start_index=len(chunks),
                target=target_characters,
                overlap=overlap_characters,
            )
        )

    loose = _content(document.blocks)
    if loose:
        # The unpaginated remainder is judged as one page for the gates' purposes, because
        # the gates are per page and a DOCX has exactly one thing to judge: itself. An OCR
        # engine reports pages only, so where `ocr_pages` is given these blocks are a text
        # layer's.
        from_ocr = (not document.born_digital) if ocr_pages is None else False
        surrogate = ParsedPage(number=1, blocks=tuple(loose))
        chunks.extend(
            _chunks_from(
                loose,
                page=None,
                flags=flags_for_page(
                    surrogate, language=language, from_ocr=from_ocr, thresholds=thresholds
                ),
                start_index=len(chunks),
                target=target_characters,
                overlap=overlap_characters,
            )
        )

    return tuple(chunks)


__all__ = [
    "DEFAULT_CHARACTERS",
    "DEFAULT_OVERLAP",
    "MINIMUM_CHARACTERS",
    "Chunk",
    "chunk",
    "union",
]
