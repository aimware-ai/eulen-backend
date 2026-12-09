"""Searching a student's own conversations: matching, in both languages, and the excerpt shown.

**What a search reads** (`GET /v1/threads/search`; `docs/design` D5 and L10 in the frontend,
resolved 2026-12-09): the titles and the visible messages of the threads the student's own list
holds — the ones they opened, archived ones included, so a conversation put away can still be
found. A hidden message (§7.4) is never matched, and a reasoning trace never is: it is not the
conversation, and in a shared thread it is its author's alone (§16.5.1).

**How it matches.** The query is split on white space into terms; a thread matches when its title
holds every term, or when one of its messages does. Each term is a substring, so a word matches
while it is still being typed, and a term in any language matches as written — no stemming,
which would make Arabic's clitics and English's suffixes disagree about what a "word" is.

**Arabic-aware folding**, the same on both sides of the comparison: letters lower-cased; the
alef forms (أ إ آ ٱ) read as bare alef, alef maqsura (ى) as yeh, teh marbuta (ة) as heh; the
short vowels and shadda and sukun (U+064B–U+0652) and the tatweel (U+0640) removed. This is the
normalisation Lucene's `ArabicNormalizer` applies for search, minus nothing: a student who
types "مدرسة" finds "مدرسه", "إحصاء" finds "احصاء", and voweled text is found unvoweled. It is
written once (`FOLD_FROM`, `FOLD_TO`) and applied by Postgres's `translate(lower(...))` for the
match and by `fold` here for the excerpt, so what matched is what is highlighted.

Postgres lower-cases by the database's character type: a UTF-8 one (CI's `C.UTF-8`, and any
`*.UTF-8` locale) lower-cases every script with case; under the plain `C` type only ASCII is, and a
search for an accented capital would then match case-sensitively. Arabic has no case, so its
matching is the same under either.

**No index**: a student's own threads are one indexed range
(`ix_threads_user_id_last_activity_at_id`) and each thread's messages another
(`ix_messages_thread_id_sequence`); the scan of their text is bounded by what one student
wrote. Measured on 2026-12-09 against Postgres 18 (`tests/eulen/chat/test_thread_search.py`,
`test_searching_a_large_history_stays_fast`): a search through 200 threads of 40 messages each,
8,000 messages of about 300 characters, answered in 285 ms over the whole request on a developer
machine. A student's history is far smaller at launch; a trigram index on the folded text is the
step if one grows towards that.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from eulen.accounts import errors

_ALEF: Final = "ا"
_FOLDED_PAIRS: Final = (
    ("أ", _ALEF),  # alef with hamza above
    ("إ", _ALEF),  # alef with hamza below
    ("آ", _ALEF),  # alef with madda
    ("ٱ", _ALEF),  # alef wasla
    ("ى", "ي"),  # alef maqsura -> yeh
    ("ة", "ه"),  # teh marbuta -> heh
)
_REMOVED: Final = "".join(chr(code) for code in range(0x064B, 0x0653)) + "ـ"
"""Fathatan to sukun, then the tatweel: marks that change no letter a student would type."""

FOLD_FROM: Final = "".join(source for source, _ in _FOLDED_PAIRS) + _REMOVED
FOLD_TO: Final = "".join(target for _, target in _FOLDED_PAIRS)
"""Postgres's `translate(text, FOLD_FROM, FOLD_TO)`: each character of `FOLD_FROM` becomes the
character at its place in `FOLD_TO`, and those past its end (`_REMOVED`) are deleted."""

_TABLE: Final = {ord(source): target for source, target in _FOLDED_PAIRS} | {
    ord(mark): None for mark in _REMOVED
}

_SIMPLE_LOWER: Final = {ord("İ"): "i"}
"""Where Python's `str.lower()` and Postgres's `lower()` disagree. Python applies Unicode's full
lower-case mapping, under which İ (U+0130) becomes two characters, "i" and a combining dot; Postgres
applies the simple mapping, under which it is "i". It is the only character whose full lower-case
mapping differs from its simple one (Unicode `SpecialCasing.txt`, unconditional mappings), so
mapping it first makes `fold` lower-case exactly as Postgres does."""

MAX_QUERY_LENGTH: Final = 200
MAX_TERMS: Final = 8
"""A query of more words than this is refused rather than cut: a search that quietly ignored
the end of what was typed would claim matches it never checked."""

EXCERPT_BEFORE: Final = 40
EXCERPT_LENGTH: Final = 160
"""Characters of context: about forty before the first match, and a line or two in all — what a
result row shows of a message."""


def fold(text: str) -> str:
    """`text` as the match compares it (lower-cased as Postgres does, Arabic folded)."""
    return text.translate(_SIMPLE_LOWER).lower().translate(_TABLE)


def _folded_with_origins(text: str) -> tuple[str, list[int]]:
    """`fold(text)`, and for each of its characters the index in `text` it came from."""
    folded: list[str] = []
    origins: list[int] = []
    for index, character in enumerate(text):
        for lowered in character.translate(_SIMPLE_LOWER).lower():
            mapped = lowered.translate(_TABLE)
            for out in mapped:
                folded.append(out)
                origins.append(index)
    return "".join(folded), origins


def terms(query: str) -> tuple[str, ...]:
    """The folded terms of `query`, in order and once each, or a `422` for one that has none or
    too many."""
    if len(query) > MAX_QUERY_LENGTH:
        raise errors.invalid_scope(f"a search is at most {MAX_QUERY_LENGTH} characters")
    found: list[str] = []
    for word in query.split():
        folded = fold(word)
        if folded and folded not in found:
            found.append(folded)
    if not found:
        raise errors.invalid_scope("a search needs at least one word")
    if len(found) > MAX_TERMS:
        raise errors.invalid_scope(f"a search is at most {MAX_TERMS} words")
    return tuple(found)


def like_pattern(term: str) -> str:
    """A `LIKE` pattern holding `term` anywhere, its wildcards escaped (escape character `\\`)."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@dataclass(frozen=True, slots=True)
class Span:
    """A highlighted run of an excerpt or a title, in UTF-16 code units — what a browser's
    strings index by, as `citation_markers` are."""

    start: int
    end: int


@dataclass(frozen=True, slots=True)
class Excerpt:
    text: str
    highlights: tuple[Span, ...]
    truncated_start: bool
    truncated_end: bool


def _utf16(text: str, index: int) -> int:
    return len(text[:index].encode("utf-16-le")) // 2


def highlights(text: str, folded_terms: tuple[str, ...]) -> tuple[Span, ...]:
    """Every place in `text` a term occurs, merged where they touch, in UTF-16 units."""
    folded, origins = _folded_with_origins(text)
    runs: list[tuple[int, int]] = []
    for term in folded_terms:
        start = folded.find(term)
        while start != -1:
            end = origins[start + len(term) - 1] + 1
            # A vowel mark or tatweel after the match belongs to its last letter: a highlight
            # that ended before it would split the mark from the letter it is drawn on.
            while end < len(text) and text[end] in _REMOVED:
                end += 1
            runs.append((origins[start], end))
            start = folded.find(term, start + len(term))
    runs.sort()
    merged: list[tuple[int, int]] = []
    for start, end in runs:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(Span(start=_utf16(text, start), end=_utf16(text, end)) for start, end in merged)


def excerpt(content: str, folded_terms: tuple[str, ...]) -> Excerpt:
    """A line of `content` around its first match, white space collapsed, at word boundaries.

    Where the match cannot be placed (a character Postgres lower-cases differently from Python,
    which the match itself still found), the excerpt is the message's opening, unhighlighted
    rather than wrongly highlighted.
    """
    text = " ".join(content.split())
    folded, origins = _folded_with_origins(text)
    positions = [found for term in folded_terms if (found := folded.find(term)) != -1]
    first = origins[min(positions)] if positions else 0
    start = max(0, first - EXCERPT_BEFORE)
    if start > 0:
        space = text.find(" ", start, first)
        start = space + 1 if space != -1 else start
    end = min(len(text), start + EXCERPT_LENGTH)
    if end < len(text):
        space = text.rfind(" ", max(first + 1, start), end)
        end = space if space > first else end
    window = text[start:end]
    return Excerpt(
        text=window,
        highlights=highlights(window, folded_terms),
        truncated_start=start > 0,
        truncated_end=end < len(text),
    )
