"""What a card set is made from, and where in it each card's answer is written (§16.3).

**A card's page is found, never claimed.** The model gives the words an answer rests on;
`Material.evidence` looks for them in the material it was given, and the page is the one the words
are on. Words that are not there give no evidence, so a card never names a page the student would
open and not find them on (§10.12's rule, applied to cards).

Compared in `knowledge.text.selection_form` — white space, line-end hyphens, ligatures and curly
quotation marks aside, the same characters in the same order — because a quotation has to survive
being copied out of a page and later being looked for in a viewer's own text layer.
"""

from __future__ import annotations

import uuid
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from eulen.chat.attachment_context import reassemble
from eulen.knowledge import text as knowledge_text
from eulen.knowledge.passages import Passage

MIN_QUOTE_CHARACTERS: Final = 12
"""The shortest quotation, in `selection_form`, that says where a card came from. A word or two
occurs on many pages, so finding it proves nothing about which one the card was written from."""


@dataclass(frozen=True, slots=True)
class Pages:
    """A range of a file's pages, both ends included, counted from 1."""

    first: int
    last: int


@dataclass(frozen=True, slots=True)
class Piece:
    """One stretch of a source in document order: a stored chunk, a passage, or a whole text."""

    text: str
    carried: int = 0
    """How many of its leading characters repeat the piece before it (`CorpusChunk`)."""
    page: int | None = None
    title: str | None = None
    document_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class Evidence:
    """The words a card rests on, as the material holds them, and where they are."""

    quote: str
    page: int | None = None
    title: str | None = None
    document_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class Material:
    """What one generation reads."""

    pieces: tuple[Piece, ...]
    continuous: bool = True
    """Whether the pieces are one text in order, so that words may run from one into the next.
    Retrieved passages are not: what ends one and what opens another were never one sentence."""

    @property
    def text(self) -> str:
        return reassemble([(piece.text, piece.carried) for piece in self.pieces])

    def _starts(self) -> list[int]:
        """Where each piece's own part of `text` starts. What a piece adds depends only on the
        one before it, so each is measured against that one, by the rule that joins them all."""
        starts = [0]
        size = 0
        before: Piece | None = None
        for piece in self.pieces:
            if before is None:
                size = len(piece.text)
            else:
                pair = [(before.text, 0), (piece.text, piece.carried)]
                starts.append(size)
                size += len(reassemble(pair)) - len(before.text)
            before = piece
        return starts

    def evidence(self, quotes: Sequence[str | None]) -> list[Evidence | None]:
        """Where each of `quotes` is in this material — `None` for one that is not there, or is
        too short to say.

        The piece the words open in gives their page, read off the same rule that joined the
        pieces. **Words on more than one page name none of them**: a heading is in the contents
        list as well as over its section, and only one of the two is where the answer is. The same
        holds for the source, where the words are in more than one. Walks the whole text once,
        which for a book is a second of CPU: call it off the event loop."""
        text, starts = self.text, self._starts()
        index = knowledge_text.SelectionIndex(text)

        def holds(position: int) -> int:
            return bisect_right(starts, position) - 1

        found: list[Evidence | None] = []
        for quote in quotes:
            spans = (
                [
                    (start, end)
                    for start, end in index.spans(quote)
                    if self.continuous or holds(start) == holds(end - 1)
                ]
                if quote is not None
                and len(knowledge_text.selection_form(quote)) >= MIN_QUOTE_CHARACTERS
                else []
            )
            if not spans:
                found.append(None)
                continue
            start, end = spans[0]
            places = [self.pieces[holds(at)] for at, _ in spans]
            piece = places[0]
            one_source = len({(place.document_id, place.title) for place in places}) == 1
            one_page = one_source and len({place.page for place in places}) == 1
            found.append(
                Evidence(
                    quote=text[start:end],
                    page=piece.page if one_page else None,
                    title=piece.title if one_source else None,
                    document_id=piece.document_id if one_source else None,
                )
            )
        return found


def whole(text: str, *, title: str | None = None) -> Material:
    """A text with no pages of its own: a Writer document or an answer."""
    return Material(pieces=(Piece(text=text, title=title),))


def retrieved(passages: Sequence[Passage]) -> Material:
    """The passages a run retrieved, each its own piece, so a card says which one it is from."""
    return Material(
        pieces=tuple(
            Piece(
                text=passage.text,
                page=passage.page,
                title=passage.document_title,
                document_id=passage.document_id,
            )
            for passage in passages
        ),
        continuous=False,
    )


__all__ = [
    "MIN_QUOTE_CHARACTERS",
    "Evidence",
    "Material",
    "Pages",
    "Piece",
    "retrieved",
    "whole",
]
