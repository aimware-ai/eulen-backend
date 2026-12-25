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
how many reach a turn, and §8.4's truncation costs the rendered block live, through the
estimator — so a grounded turn's corpus contribution is roughly 2,000–3,000 tokens
regardless of whether a 900-page textbook or a two-page handout answered it. The one lever
that *reduces* it below that is furniture discard: dropping running heads, folios and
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
paying for a corrective regeneration out of Eulen's own pocket (§18.9 Group B). The text
carried forward is bounded by the overlap budget rather than by the block that ends the group,
so a boundary between two long paragraphs is covered as well as one between two short ones;
what is carried keeps the rectangle of the block it was cut from, which is true of it.

**A cut falls between words, and a chunk's text is the document's own.** A cut inside a word
puts half of it in one chunk and half in the next, so the word appears in **neither**, and a
quotation containing it — including the document's own wording — matches no chunk and fails
§10.12, at the same cost. The length cut is the *common* path rather than the rare one, not
an edge case: `_SENTENCE` needs a sentence-final mark to split on, and a dense page of Arabic
or a run-on English paragraph passes `DEFAULT_CHARACTERS` without one. Likewise a piece of a
block that is rejoined to the next is rejoined with the whitespace the document had there
rather than a blank line, because §10.12 compares a chunk's own words and a paragraph break
the document does not have is not among them.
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
later chunk. A trailing block no longer than this is carried forward whole; a longer one is
carried as its closing fragment of about this length, so the carry is bounded by the budget
rather than by the block that happens to end the group.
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

_CUT_BY_LINES: Final = frozenset({BlockKind.PREFORMATTED, BlockKind.TABLE})
"""The kinds whose line ends and spacing are part of what they say: a file's lines, and a
table's rows, where a tab that opens a row is an empty first cell."""

_THROUGH_LAST_SPACE: Final = re.compile(r".*\s", re.DOTALL)
"""A window up to and including its last whitespace character (`_last_break`)."""

_LEADING_BLANK_LINES: Final = re.compile(r"\A(?:[^\S\n]*\n)+")
"""The blank lines before a text's first real line, and nothing of that line."""


@dataclass(frozen=True, slots=True)
class Chunk:
    """One retrieval unit, ready for `corpus.add_chunk` (§10.4)."""

    text: str
    order_index: int
    page: int | None = None
    bbox: Rect | None = None
    quality_flags: tuple[QualityFlag, ...] = ()
    carried: int = 0
    """How many of `text`'s leading characters repeat the end of the chunk before it — the
    overlap (`corpus_chunks.carried_characters`).

    Recorded rather than rediscovered, because a reader putting the chunks back together
    (`chat.attachment_context.reassemble`) cannot tell a repeat from text the document
    really does say twice: a closing fragment equals no whole paragraph, and in source code
    a line like `}` or `pass` recurs everywhere. `text[carried:]` begins with exactly the
    whitespace the document had after the repeated text.
    """
    starts_at_seconds: int | None = None
    """When a recording reaches the chunk's own words, after what it repeats."""

    def __post_init__(self) -> None:
        if (self.page is None) != (self.bbox is None):
            raise ValueError("A chunk carries a page and a rectangle together or neither (§10.4).")
        if not 0 <= self.carried <= len(self.text):
            raise ValueError("A chunk's carried overlap is a prefix of its own text.")

    @property
    def flag_values(self) -> tuple[str, ...]:
        """The flags as `corpus_chunks.quality_flags` stores them."""
        return tuple(flag.value for flag in self.quality_flags)


@dataclass(frozen=True, slots=True)
class _Piece:
    """One block, ready to be packed — possibly a fragment of a longer one.

    `continues` says whether this piece was cut from the same block as the piece before it.
    Two blocks that were separate in the document are separated by a blank line (or by
    nothing, where the earlier one already ends its line) — `_separator` decides that from
    how the earlier piece ends, so it is not this piece's to record.

    `separator` is what stood **at the cut** that produced this piece, recorded where the
    cut was made rather than guessed later. It is `""` where the document had no break
    there — a forced cut inside an unspaced run, or a preformatted slice — and a single
    space where it had one. A run of whitespace is what `knowledge.text.comparable` also
    collapses to, so the single space is the document's own under §10.12's comparison and
    the chunk's text stays something the document wrote. Only a piece with `continues` has
    one; it is read for exactly those.

    It is recorded on the piece, rather than derived from `continues` at join time, because
    `continues` cannot say *whether* anything stood at the cut — and a packing that moves a
    piece (a carry that opens the next group, a fold that rejoins a trailing fragment) would
    otherwise re-derive a separator against a predecessor the piece never had. What stood
    between two pieces is a fact about the document and does not change when the packing
    does, so it travels with the piece.

    `carried` marks the piece a group opens with because the group before it ended on it —
    the overlap. It is the previous chunk's text, so a fold never adds it back to that chunk
    and `Chunk.carried` counts it.
    """

    block: ParsedBlock
    continues: bool
    separator: str = ""
    carried: bool = False


def union(rects: Sequence[Rect]) -> Rect | None:
    """The smallest rectangle containing all of `rects`, or `None` for none.

    A chunk's rectangle is the union of its blocks', which is what "where the claim came
    from" means for a passage that spans two paragraphs: a highlight over the union covers
    every word the chunk contains. It over-covers the gap between them, which is a rendering
    property of any multi-paragraph highlight rather than a claim about content.
    """
    if not rects:
        return None
    first = rects[0]
    if all(rect == first for rect in rects):
        # Returned unchanged rather than recomputed. The general path derives width from
        # `max(left + width) - min(left)`, and that subtraction moves the last bits of a float
        # -- so a chunk taken from one block would carry a rectangle a hair different from the
        # block's own, for no reason a reader of the two could explain. One block is the case
        # this guard is written for, and it is not the same test as a one-element list: a chunk
        # assembled from three pieces of one block, or from a fragment cut out of one and the
        # rest of it, is still a chunk from one block.
        return first
    left = min(rect.left for rect in rects)
    top = min(rect.top for rect in rects)
    right = max(rect.left + rect.width for rect in rects)
    bottom = max(rect.top + rect.height for rect in rects)
    return Rect(top=top, left=left, width=right - left, height=bottom - top)


def _last_break(window: str) -> int | None:
    """Where in `window` the last word boundary is, or `None` where it holds none.

    The index of its last whitespace, at which point everything before it ends a word and
    everything after it begins one — or `None` where the window is one unspaced run and there
    is no word boundary in it at all: a URL, a base64 payload, a script that does not separate
    its words with spaces. Length is then the only cut available, and a chunk bounded by
    nothing is better than a word severed where the document offered a boundary.

    `None` rather than `window`'s own length, because the two answers mean different things
    and a caller must be able to tell them apart: a boundary cut left whitespace between the
    two halves and a forced cut left nothing, and `_Piece.separator` has to record which. A
    caller that received a bare index could not tell a forced cut from a boundary at the last
    character, and would put a space in where the document wrote none — which is text the
    document never wrote, and §10.12 compares a chunk's words literally.

    Found by one backward regular-expression match rather than a character loop, so a window
    is scanned once in C whatever it holds.
    """
    found = _THROUGH_LAST_SPACE.match(window)
    return found.end() - 1 if found is not None else None


def _without_leading_blank_lines(text: str) -> str:
    """`text` from its first line that holds something, that line's indentation included.

    What `str.strip` does at the front of prose, and what it must not do at the front of
    code: the blank lines go, the spaces that indent the first real line stay.
    """
    return _LEADING_BLANK_LINES.sub("", text)


def _trim(text: str) -> str:
    """`text` without the blank lines before it or the whitespace after it."""
    return _without_leading_blank_lines(text).rstrip()


def _closing_fragment(text: str, overlap: int, *, preformatted: bool = False) -> str:
    """`text`'s longest suffix no longer than `overlap` that begins a word.

    `_last_break`'s mirror at the other end of the cut, for the same reason: a fragment that
    began inside a word would put half of that word in the chunk that already has it whole and
    half in the chunk that only borrows it, which is the defect this module's docstring opens
    with. `overlap` at or above `len(text)` keeps the text whole.

    For `preformatted` text the suffix begins a *line* where one begins inside the budget, and
    keeps that line's indentation and every line end after it: a carried `return` repeated
    at column zero is a line of the next chunk that is not the line the document wrote.

    **Where the document offers no word to begin on, the raw closing span travels anyway.** A
    tail that is one unspaced run longer than the budget — a URL, a base64 payload, a script
    that separates no words — has no word boundary to start at, so every suffix of it begins
    inside a word and the rule above would carry nothing. That is the worse of the two: a
    claim crossing the group seam is then in neither chunk and §10.12 cannot verify a
    quotation of text sitting right there on the page. The closing `overlap` characters go
    instead, contiguous with what follows, and `Chunk.carried` records the repeat exactly, so
    `attachment_context.reassemble` puts the run back whole and the later chunk still holds
    every window the budget can reach. The severing is a property of the document, not of the
    cut: where it did offer a boundary, the rule above still keeps every word whole.
    """
    if overlap <= 0:
        return ""
    if len(text) <= overlap:
        return _trim(text) if preformatted else text.strip()
    start = len(text) - overlap
    if preformatted:
        line_end = text.find("\n", start - 1)
        if line_end != -1 and text[line_end + 1 :].strip():
            return _without_leading_blank_lines(text[line_end + 1 :])
    if not text[start - 1].isspace():
        # The window opens inside a word, and that word belongs to the chunk that has it whole
        # -- so the fragment begins at the next word where the document has one to offer.
        boundary = next((index for index in range(start, len(text)) if text[index].isspace()), None)
        if boundary is not None:
            start = boundary + 1
    if preformatted:
        # Inside one line: what precedes the first word is the space between two words, not
        # an indentation, and what follows the last is the line end the next piece needs.
        fragment = text[start:].lstrip(" \t")
        return fragment if fragment.strip() else ""
    return text[start:]


def _cut(
    source: ParsedBlock, text: str, *, continues: bool, separator: str = "", carried: bool = False
) -> _Piece:
    """`text` as a piece, keeping the rectangle of the block it was cut from."""
    return _Piece(
        block=ParsedBlock(
            text=text,
            kind=source.kind,
            page=source.page,
            bbox=source.bbox,
            confidence=source.confidence,
            starts_at_seconds=source.starts_at_seconds,
        ),
        continues=continues,
        separator=separator,
        carried=carried,
    )


def _carried_forward(tail: _Piece, overlap: int) -> _Piece | None:
    """What the next group opens with, or `None` where nothing is carried.

    The tail piece itself where it fits the overlap budget; otherwise its closing fragment. The
    carry is what makes a claim straddling a chunk boundary quotable from the later chunk
    (§10.12); carrying nothing is what left such a claim in neither, and carrying the whole
    block is what would make the next chunk two-thirds a copy of the last.
    """
    if len(tail.block.text) <= overlap:
        return _Piece(block=tail.block, continues=tail.continues, carried=True)
    fragment = _closing_fragment(
        tail.block.text, overlap, preformatted=tail.block.kind in _CUT_BY_LINES
    )
    if not fragment:
        return None
    return _cut(tail.block, fragment, continues=True, carried=True)


def _separator(previous: _Piece, piece: _Piece) -> str:
    """What stands between two adjacent pieces of one group: what the document had there.

    A piece cut from the same block as its predecessor carries what stood at that cut on
    itself (`_Piece.separator`) — nothing between two halves of an unspaced run, a single
    space where the cut fell on whitespace, and nothing between two preformatted slices,
    which are exact, contiguous slices already holding the document's own line ends and
    indentation.

    Two blocks that were separate in the document are not a cut, so there is nothing on the
    later piece to read: a blank line, unless the earlier one already ends its own line and
    the break is already in the text. That half is a function of `previous`, and so it stays.
    """
    if piece.continues:
        return piece.separator
    return "" if previous.block.text.endswith("\n") else "\n\n"


def _preformatted_cuts(text: str, limit: int) -> list[str]:
    """`text` as contiguous slices of at most `limit` characters, each cut at a line end.

    Where a single line is longer than `limit` it is cut after the last whitespace inside the
    limit, and where it holds none, at the limit — `_last_break`'s rule. Laid end to end the
    slices are `text`, so a reader who joins them gets the file back; a slice that is only
    whitespace is dropped, since it holds nothing to read or quote.

    Each cut looks back from the limit only, and nothing is copied but the slice it keeps, so
    the whole is linear in the length of `text`.
    """
    pieces: list[str] = []
    start = 0
    while len(text) - start > limit:
        end = start + limit
        line_end = text.rfind("\n", start, end)
        if line_end != -1:
            cut = line_end + 1
        else:
            boundary = _last_break(text[start:end])
            cut = end if boundary is None else start + boundary + 1
        pieces.append(text[start:cut])
        start = cut
    pieces.append(text[start:])
    return [piece for piece in pieces if piece.strip()]


def _split_oversized(block: ParsedBlock, limit: int) -> tuple[_Piece, ...]:
    """A block longer than one chunk, split on sentence boundaries and then on word ones.

    **Every piece keeps the whole block's rectangle**, and that is correct rather than
    approximate: the rectangle addresses the region the text was read from, and each piece
    genuinely came from inside it. Splitting the rectangle would require per-character
    geometry no parser reports, and a narrower rectangle that excluded part of the passage
    would be a highlight that misses the sentence it is pointing at.

    **No piece begins or ends inside a word where the document offers a boundary**, for the
    reason this module's docstring records: a severed word is quotable from nothing, so a
    model that read it and wrote it fails §10.12 and costs a corrective regeneration. A run
    with no boundary inside the limit is cut at the limit anyway — there is no other cut —
    and the two halves are recorded as contiguous, so the rejoin does not invent a space
    between them.

    **A piece is the block's words without their outer whitespace**, on both paths. Padding
    is not part of the block's words, it is what the extractor left around them — and a piece
    that kept it would be counted at its padded length while reading as its words, which is
    how a block whose words fit the limit could still open a chunk past the size
    `largest_chunk_characters` promises.

    **A preformatted block and a table are the exception to both of those**, and on purpose:
    each is cut at line ends into exact slices and keeps its indentation, because its
    whitespace is part of what it says (`_CUT_BY_LINES`).

    Each piece records what stood at the cut that produced it (`_Piece.separator`), at the
    moment the cut is made, while the fact is still in hand.
    """
    if block.kind in _CUT_BY_LINES:
        if not block.text.strip():
            return ()
        if len(block.text) <= limit:
            return (_cut(block, block.text, continues=False),)
        slices = _preformatted_cuts(block.text, limit)
        return tuple(
            _cut(block, piece, continues=index > 0, separator="")
            for index, piece in enumerate(slices)
        )

    body = block.text.strip()
    if not body:
        return ()
    if len(body) <= limit:
        return (_cut(block, body, continues=False),)

    # `separators[n]` is what stood between `pieces[n - 1]` and `pieces[n]` in the document:
    # `""` where nothing did, a single space where the cut fell on whitespace (or where two
    # sentences met, which the packing above fuses with a single space). `separators[0]` is
    # never read — a block's first piece is separated from whatever precedes it by a blank
    # line, which is `_separator`'s business and not this cut's.
    pieces: list[str] = []
    separators: list[str] = []
    current = ""
    before = ""
    for sentence in _SENTENCE.split(body):
        candidate = f"{current} {sentence}".strip() if current else sentence
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            pieces.append(current)
            separators.append(before)
            before = " "
        # A single sentence longer than a whole chunk is a wall of text — common in extracted
        # slides and in OCR of a dense page — and is cut on length, because a chunk that is
        # the whole document ranks against every query equally and cites nothing precisely.
        # It is cut at the last word boundary inside the limit, and that is what keeps the
        # word that straddles it whole in the piece that carries it. The cut advances an
        # index and copies only the window it inspects: slicing the remainder off at every
        # cut copied the rest of the sentence each time, which is quadratic in its length —
        # 35 s of a worker's CPU for one 16-million-character line.
        sentence = sentence.strip()
        start = 0
        while len(sentence) - start > limit:
            window = sentence[start : start + limit]
            boundary = _last_break(window)
            if boundary is None:
                # Nothing stood here: the halves are contiguous in the document and the
                # separator must say so, or the rejoin writes a space the document never did.
                if window:
                    pieces.append(window)
                    separators.append(before)
                before = ""
                start += limit
                continue
            head = window[:boundary].strip()
            if head:
                pieces.append(head)
                separators.append(before)
            # Whether or not the window opened on whitespace, the cut stood on some: that is
            # what `boundary` is. It is recorded even where the head it separated was empty,
            # so a run of blanks never collapses a real break into no break at all.
            before = " "
            # `boundary` indexes `window`, which opens at `start`, so the advance is relative:
            # assigning it outright would rewind `start` to the same offset every iteration and
            # the loop would append pieces without ever moving — an unbounded allocation on any
            # block that needs this cut, not a wrong chunk.
            start += boundary + 1
            while start < len(sentence) and sentence[start].isspace():
                start += 1
        current = sentence[start:]
    if current:
        pieces.append(current)
        separators.append(before)

    return tuple(
        _cut(block, piece, continues=index > 0, separator=separators[index])
        for index, piece in enumerate(pieces)
    )


def _pack(blocks: Sequence[ParsedBlock], *, target: int, overlap: int) -> list[list[_Piece]]:
    """Blocks into groups of about `target` characters, with `overlap` carried forward.

    **`target` is what a chunk aims at, not a ceiling it is cut to fit.** A group can run past
    it by the overlap it carries: the tail of a full group opens the next, and that repetition
    is the whole point rather than slop in the arithmetic — a claim straddling the boundary is
    quotable from one chunk only because of it
    (`test_overlap_makes_a_straddling_claim_quotable_from_one_chunk`). A hard ceiling would have
    to drop the carried text to hold it, which trades §10.12's citation guarantee for a length
    nobody promised.

    **The carry is bounded by `overlap`, not by the length of the block that ends the group.**
    A tail no longer than the budget travels whole; a longer one travels as its closing
    fragment, so the next chunk opens with the last words the previous one ended on — which are
    exactly the words a straddling claim needs — without a 900-character block making the next
    chunk two-thirds a copy of the last. The fragment keeps its block's rectangle, which is
    true of it: the text was cut from inside that rectangle.
    """
    prepared: list[_Piece] = []
    for block in blocks:
        prepared.extend(_split_oversized(block, target))

    groups: list[list[_Piece]] = []
    current: list[_Piece] = []
    length = 0
    for piece in prepared:
        # The separator a group will join this piece by: what the document had between it and
        # the piece before (`_separator`).
        addition = len(piece.block.text) + (len(_separator(current[-1], piece)) if current else 0)
        if current and length + addition > target:
            groups.append(current)
            carried = _carried_forward(current[-1], overlap)
            current = [] if carried is None else [carried]
            length = 0 if carried is None else len(carried.block.text)
            addition = len(piece.block.text) + (
                len(_separator(carried, piece)) if carried is not None else 0
            )
        current.append(piece)
        length += addition
    if current:
        groups.append(current)

    if (
        len(groups) > 1
        and sum(len(piece.block.text) for piece in groups[-1] if not piece.carried)
        < MINIMUM_CHARACTERS
    ):
        # A trailing fragment is folded back rather than dropped: it is real text from the
        # document, and §10.3.3's flag-rather-than-delete discipline resolves suspect content
        # at the retrieval boundary rather than discarding it at parse time.
        #
        # What is measured is the fragment's **own** text. A group that opens on a carry is
        # mostly a copy of the group before it, and counting that copy made a fragment of ten
        # real characters look like a group of two hundred — so it stood alone as a chunk
        # whose body is the previous chunk's tail with a sentence attached, which is the
        # smallest and least quotable thing this module can produce. The carry is the
        # predecessor's text and says nothing about whether what follows it can stand alone.
        fragment = groups.pop()
        # The fragment may open on what it carried from the predecessor — the predecessor's
        # own tail, whole or as its closing words — which the predecessor already holds, so
        # it is not added twice. Only the carry is left out: two blocks the document really
        # did repeat are both kept, since dropping one is the discarding this fold prevents.
        groups[-1].extend(piece for piece in fragment if not piece.carried)
    return groups


def _content(blocks: Iterable[ParsedBlock]) -> list[ParsedBlock]:
    """Everything but page furniture (§10.3.1's cleaning stage)."""
    return [
        block for block in blocks if block.kind is not BlockKind.FURNITURE and block.text.strip()
    ]


def _joined(group: Sequence[_Piece]) -> str:
    """One chunk's text: the document's own words, joined the way the document had them.

    Two blocks that were separate in the document are separated by a blank line, or by nothing
    where the earlier one already ends its own line. Two pieces cut from one block are
    separated by **exactly what stood at the cut** (`_Piece.separator`, which `_separator`
    reads back): nothing where the document had no break there — a forced cut inside an
    unspaced run, or two contiguous preformatted slices — and a single space where the cut
    fell on whitespace. That single space is what `knowledge.text.comparable` collapses any
    run of whitespace to anyway, so the chunk's words compare equal to the document's under
    §10.12's check while the join stays something the document wrote.

    Putting a space in where nothing stood is not cosmetic: it makes the chunk's text a string
    the document never held, and a quotation crossing that seam then matches nothing at all —
    `QUOTE_NOT_FOUND` for text sitting right there on the page, with the corrective
    regeneration charged to Eulen (§18.9 Group B). The same is true in reverse of dropping a
    break that was there, which is why the separator is recorded at the cut rather than
    guessed from `continues` afterwards.

    Preformatted pieces are joined with nothing, because each already ends with the line end
    the document had, and the chunk keeps the indentation its first line opens with. Their
    slices are contiguous, so the join is the file back — byte for byte, not merely equal
    under `comparable`.
    """
    parts: list[str] = []
    for index, piece in enumerate(group):
        if index:
            parts.append(_separator(group[index - 1], piece))
        parts.append(piece.block.text)
    return _trim("".join(parts))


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
        body = _joined(group)
        if not body:
            continue
        rect = union([piece.block.bbox for piece in group if piece.block.bbox is not None])
        chunks.append(
            Chunk(
                text=body,
                # The group's first piece is the repeat where it was carried, and `_joined`
                # trims the chunk exactly as `_trim` trims that piece, so the chunk opens with it.
                carried=len(_trim(group[0].block.text)) if group[0].carried else 0,
                order_index=start_index + len(chunks),
                # A page without a rectangle cannot be highlighted, and a rectangle without a
                # page addresses nothing — so the pair travels or neither does, which is the
                # same rule `corpus_chunks`' check constraint enforces one layer down.
                page=page if rect is not None else None,
                bbox=rect if page is not None else None,
                quality_flags=flags,
                starts_at_seconds=next(
                    (piece.block.starts_at_seconds for piece in group if not piece.carried), None
                ),
            )
        )
    return chunks


def largest_chunk_characters(
    target: int = DEFAULT_CHARACTERS, overlap: int = DEFAULT_OVERLAP
) -> int:
    """The longest chunk `chunk` can produce, in characters — a true ceiling.

    `target` is what a group aims at, not what it is cut to fit (`_pack`), so the arithmetic
    has three terms. **`target`** is the longest a group can be when every append was checked
    against it. **`overlap` + 2** is the one append that is not: a group opened by a carry is
    full before the carried piece's separator is paid, so it can run `overlap` (the carry is
    never longer, whole tail or closing fragment) plus the widest separator past what remains
    of the target. **`3 * (MINIMUM_CHARACTERS - 1)`** is the fold: a trailing group of fewer
    than `MINIMUM_CHARACTERS` characters joins its predecessor with a separator before each
    of its pieces, and `n` pieces carrying under `MINIMUM_CHARACTERS` characters between them
    add at most `2n + (MINIMUM_CHARACTERS - 1)` with `n <= MINIMUM_CHARACTERS - 1`.

    At the shipped defaults that is 1,909 characters, and a document can reach it: a block
    whose residue splits out at exactly `overlap` characters carries whole into a full group,
    and a trailing run of distinct one-character blocks folds into it.

    The caller that bounds a prompt with this number must not treat it as a token count.
    Characters and tokens are not the same unit, and the setting is named
    `ingestion_chunk_characters` for a reason; `passages.token_ceiling` is what turns a
    character bound into the token bound a hold needs.
    """
    return target + max(overlap, 0) + 2 + 3 * (MINIMUM_CHARACTERS - 1)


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
    "largest_chunk_characters",
    "union",
]
