"""The lexical arm's language handling: which text-search configuration lexes what, and
the one normalisation §10.12's substring check is allowed (§10.5, §10.12, §22.1).

**A pipeline validated only in English is not validated for a product where both languages
are equal** (§10.5, §22.1). Lexical scoring behaves differently under Arabic morphology,
so the BM25 arm uses an Arabic-aware text-search configuration rather than stemming Arabic
with English rules — which is not a refinement but the difference between an arm that
ranks and an arm that does not. Both configurations ship with stock PostgreSQL, so neither
is an extension dependency (§32.67), and both are configuration so a deployment that
installs a better Arabic dictionary adopts it without a release.

**Language is a document property and a query property, and they are matched, not
merged.** A chunk's `search_vector` is lexed once at ingestion under its own document's
language; a query is lexed per turn under the language §10.2 detected. An Arabic query
against English-lexed chunks matches nothing, which is correct — those are different
documents — and is exactly why §10.13 scores every metric per language rather than in
aggregate.

**The normalisation in `comparable` is the narrowest one that keeps §10.12 a real check.**
§10.12 specifies a **literal substring** test, and this module does not widen it into a fuzzy
match: nothing is stemmed, nothing is case-folded but a quotation's first letter (`contains`),
no punctuation is stripped, and a paraphrase fails. What it does do is put both strings in the
same Unicode normal form, collapse runs of whitespace, drop characters that render as nothing,
and read the typographic apostrophe and hyphen as their keyboard forms — because the same Arabic
sentence has two byte encodings that render identically, because chunking replaces a line break
inside a sentence with a space that the model, quoting what it read, will not reproduce, and
because a model writes "robot's" where the page printed "robot’s". Each is the same string to a
reader, and a check that failed on them would send Eulen into a corrective regeneration (§18.9
Group B) over an encoding.

**A student's selection in their own file is checked in a wider form, `selection_form`**, and the
two are kept apart on purpose: that one answers whether text a PDF viewer's text layer produced
is in the stored text of the same file (§16.1), not whether a model quoted a source word for
word, and its tolerance — white space, line-end hyphenation, ligatures — must never reach
§10.12's check.

**Where a chunk may be cut is that same question, asked on the way in.** A cut made at a
character count lands inside a word about as often as not, and the pieces either side of it put
back with a separator invented at the seam give the chunk a word the document does not contain —
so a quotation of the text as printed fails the check this module exists to keep honest. What is
fatal is a separator invented *inside a token*; the normalisation below collapses a blank line
and a space alike, so a separator at a word boundary is survivable and one in the middle of a
word is not. So a cut lands **between words wherever the run holds one**:
`knowledge/external/boundary.py` through `word_boundaries` and its query `word_boundary` below,
and
`knowledge/ingestion/chunking.py` through its own `_last_break`, which states the same rule at
the other anchor — the index of the separating whitespace rather than the position a piece
opens at. Where a run holds no boundary inside the limit at all — a URL, a base64 payload, a
script that does not separate its words with spaces — the corpus chunker severs it mid-token and
puts the halves back with **nothing**, because they are contiguous in the document; see
`ingestion/chunking.py`'s `_Piece.separator`. Their output is ranked in one merged list (§10.5), so
the rule is one rule even where the two call sites spell it differently.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from collections.abc import Sequence
from typing import Any, Final

from sqlalchemy import Function, Text, cast, func, literal
from sqlalchemy.dialects.postgresql import REGCONFIG
from sqlalchemy.dialects.postgresql import TSQUERY as TSVECTOR_QUERY

ARABIC_SUBTAG: Final = "ar"
"""The BCP-47 primary subtag the Arabic configuration is selected by."""

_ARABIC_SCRIPT: Final = re.compile(
    r"[\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff\ufb50-\ufdff\ufe70-\ufeff]"
)
"""Arabic script, including the presentation-form blocks.

Used only where a language subtag is absent — a document ingested before anything declared
its language, or a turn §10.2 could not classify. It is a fallback for the *selection of a
stemmer*, never a claim about a document: §10.7.1's mandatory language re-verification is
a different and stricter thing, and it belongs to the phase that fetches candidates whose
upstream language flags are demonstrably noisy.
"""

_WHITESPACE: Final = re.compile(r"\s+")

_INVISIBLE: Final = re.compile(r"[\u00ad\u061c\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
"""Characters that render as nothing: the soft hyphen, the bidirectional marks and controls
(ALM, LRM, RLM, the embeddings and overrides, the isolates), the zero-width space and the byte
order mark. A source can carry them between words a reader sees as adjacent. A gold abstract
held a right-to-left mark inside "الأخذ ‏بالشفعة", and a model quoting what it read cannot
reproduce what it cannot see. The zero-width joiner and non-joiner are not here: they change
how Arabic and Persian letters join, so they are visible, and dropping them would equate two
spellings."""

_TYPOGRAPHIC: Final = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u02bc": "'", "\u2010": "-", "\u2011": "-"}
)
"""The typographic forms of the apostrophe and the hyphen, each read as its keyboard form.
**[DECIDED — founder, 2026-10-22]**

A typeset source prints the right single quotation mark (U+2019) as its apostrophe and the
Unicode hyphen (U+2010) in a compound word; a model writes the keyboard apostrophe and
hyphen-minus. 21 of the gold corpus's 403 chunks hold the curly apostrophe. A gold
answer quoted one such passage word for word except the apostrophe, was shown the passage's
exact words on the retry, wrote the keyboard apostrophe again, and was released uncited. These
are one character in two typefaces, so a reader sees the same words. The dashes and the double
quotation marks are not here: an en dash and a hyphen mean different things."""

LETTER: Final = re.compile(r"[^\W\d_]", re.UNICODE)
"""Any alphabetic character of any script."""

ARABIC_LETTER: Final = re.compile(r"[؀-ۿݐ-ݿࢠ-ࣿﭐ-ﻼ]")
"""A letter of the Arabic script, presentation forms included.

The one definition: the PDF branch's script check (`ingestion/branch.py`) and the language
detector below both read it, so the two cannot disagree about what counts as Arabic."""

MINIMUM_LETTERS_FOR_DETECTION: Final = 24
"""How many letters a text needs before its script says anything about its language.

A spreadsheet of figures, a page of numbers or a three-word caption makes no claim; guessing a
language from it would put a document in the wrong lexical index for no evidence."""


def is_arabic(language: str | None, sample: str = "") -> bool:
    """Whether this text should be lexed as Arabic (§10.5).

    The subtag decides where there is one, because a declared language is a fact and a
    script heuristic is a guess — an Arabic-language document quoting an English abstract
    is still Arabic. The sample is consulted only when nothing declared anything.
    """
    if language:
        return language.strip().casefold().split("-")[0] == ARABIC_SUBTAG
    return _ARABIC_SCRIPT.search(sample) is not None


def dominant_language(text: str) -> str | None:
    """The language an upload's own text is written in, or `None` where it does not say.

    **Detected from the content, because an upload carries no declaration** (§22.1). The
    account's interface language is not the document's language: an Arabic-interface student
    reads English course material every day, and calling that document Arabic routes it to
    the Arabic stemmer, flags every one of its pages `script_mismatch` and, on a scan, sends
    a born-digital page to a billed OCR engine. The book library declares a language per
    document in its manifest and never reaches this.

    Script share, not a language model: `ar` where at least half the letters are Arabic,
    `en` otherwise — which is the honest statement of the configuration surface, whose two
    lexical configurations are exactly these two (see `configuration`).
    """
    letters = LETTER.findall(text)
    if len(letters) < MINIMUM_LETTERS_FOR_DETECTION:
        return None
    arabic = len(ARABIC_LETTER.findall(text))
    return ARABIC_SUBTAG if arabic * 2 >= len(letters) else "en"


def query_language(query: str, *, fallback: str) -> str:
    """Infer a query's language; interface preference applies only to nonlinguistic input."""
    detected = dominant_language(query)
    if detected is not None:
        return detected
    if not LETTER.search(query):
        return fallback
    return ARABIC_SUBTAG if is_arabic(None, query) else "en"


def configuration(language: str | None, *, english: str, arabic: str, sample: str = "") -> str:
    """The Postgres text-search configuration for this text (§10.5).

    Two branches and no default beyond them, deliberately. §22.1 makes English and MSA
    equal and this backend indexes both; a third language in the corpus lexes as English
    today, which is the honest state of a configuration surface that declares exactly two
    — and a `simple` fallback would silently disable stemming for it while looking like a
    decision somebody made.
    """
    return arabic if is_arabic(language, sample) else english


def _configuration_name(configuration: str) -> Any:
    """A text-search configuration name, as Postgres will accept it.

    **Cast to `regconfig`, and that cast is not decoration.** `to_tsvector` and
    `plainto_tsquery` are overloaded: the one-argument form uses the session's
    `default_text_search_config` and the two-argument form takes a `regconfig` first. A
    bound parameter arrives as `varchar`, which matches neither overload — Postgres refuses
    the call outright rather than falling back, so the cast is what makes the configuration
    a parameter at all.

    A parameter rather than an interpolated literal because the value is configuration a
    deployment sets (§30.3), and configuration that reaches SQL by string formatting is
    configuration that can reach SQL as something else (§21.7's "every ORM query
    parameterised").
    """
    return cast(literal(configuration), REGCONFIG)


def to_tsvector(configuration: str, body: str | Any) -> Function[Any]:
    """`body`, lexed under `configuration` — the write half of §10.5's lexical arm.

    Computed by Postgres rather than in Python, because the configuration that lexes a
    chunk at write time must be the same one that parses a query at read time — the same
    dictionary, the same stop-word list, the same stemmer — and there is exactly one
    implementation of that: the database's own.
    """
    return func.to_tsvector(_configuration_name(configuration), body)


def to_tsquery(configuration: str, query: str | Any) -> Any:
    """`query` as a `tsquery` that matches **any** of its terms (§10.5).

    `plainto_tsquery` lexes a student's sentence safely — it takes plain text, needs no
    operator syntax, and does not raise on a bare apostrophe, which `to_tsquery` does. But
    it joins every lexeme with `&`, and that is the wrong semantics for retrieval by a
    wide margin: a question is not a phrase, and requiring a passage to contain *every*
    word a student wrote means the lexical arm returns nothing for almost every real
    question. Measured on §10.13's gold set, `&` semantics found the labelled passage for
    7 of 106 English pairs; `|` finds it for the great majority.

    So the lexemes are rejoined with `|`, and the ranking rather than the filter decides
    which passage wins: `ts_rank_cd` scores how many of the terms a passage carries and how
    close together they sit, which is exactly the judgement `&` throws away by refusing to
    return the passage at all.

    **The rewrite is on `plainto_tsquery`'s own output, not on the student's text**, and
    that is what keeps it safe. What is cast back to `tsquery` has already been lexed,
    stemmed and escaped by Postgres; the student's string never reaches the parser that
    interprets operators, so `to_tsquery`'s injection surface is not opened by taking this
    route (§21.7).
    """
    lexemes = func.plainto_tsquery(_configuration_name(configuration), query)
    return cast(func.replace(cast(lexemes, Text), literal("&"), literal("|")), TSVECTOR_QUERY)


def comparable(value: str) -> str:
    """One string, in the form §10.12's substring check compares (§10.12, §32.38).

    NFC, collapsed whitespace and no invisible characters (`_INVISIBLE`), and **nothing
    else**. See this module's docstring: the guarantee is a literal substring, so widening this
    function is widening the guarantee, and a fuzzy match here would make
    `message_citations.verified` a record of something weaker than what §6.2 promised.

    NFC rather than NFKC — the direction matters. NFKC folds compatibility characters, so
    a ligature or a presentation form would compare equal to its decomposition and a
    quotation would pass against text that does not literally contain it. NFC only
    composes what is canonically the same character, which is what "the same string" means.

    **An invisible character is dropped for the reason whitespace is collapsed** (2026-10-22).
    Two strings that differ only by a character that renders as nothing are the same string to
    every reader. One of the 2026-10-22 generation's uncited Arabic answers had quoted its
    passage exactly, except for a right-to-left mark the source held between two words.

    **The one visible equation is typographic** (`_TYPOGRAPHIC`, founder decision 2026-10-22):
    a curly apostrophe reads as the keyboard one and a Unicode hyphen as the keyboard hyphen.
    Each mapping is one character to one, so an offset into this form is an offset into a
    string of the same length.
    """
    folded = unicodedata.normalize("NFC", value).translate(_TYPOGRAPHIC)
    return _WHITESPACE.sub(" ", _INVISIBLE.sub("", folded)).strip()


def contains(haystack: str, needle: str) -> int:
    """Where `needle` starts inside `haystack`, or `-1` (§10.12 check 1).

    An offset rather than a boolean, because `message_citations` records `char_start` and
    `char_end` so a client can highlight the passage rather than only be told it exists
    (§6.2's "the passage, not just a title"). The offset is into the **comparable** form of
    the chunk, which is what the check ran against — an offset into the raw text would be
    wrong by however many collapsed spaces preceded it, and silently so.

    **The quotation's first letter may differ in case** (founder decision, 2026-10-22), and no
    other character may. A writer lowercases a sentence's capital to fit the quotation into a
    sentence of their own ("[T]he" in scholarly practice). Three of the four answers the
    2026-10-22 generation released uncited quoted "bureaucracy is a notion…" for "Bureaucracy
    is a notion…" or the like. A letter whose other case is not one character (`ß`) gets no
    second try, so the offset stays exact.
    """
    quote = comparable(needle)
    if not quote:
        # An empty quotation is not a quotation, and nor is one that is empty once compared
        # (only whitespace or invisible marks). Returning a match at zero would make it
        # verifiable against every chunk in the corpus, which is the cheapest possible way to
        # defeat §10.12.
        return -1
    source = comparable(haystack)
    found = source.find(quote)
    if found < 0:
        first = quote[0]
        other = first.lower() if first.isupper() else first.upper()
        if len(other) == 1 and other != first:
            found = source.find(other + quote[1:])
    return found


_SELECTION_QUOTES: Final = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u02bc": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
    }
)
"""The typographic single and double quotation marks, each read as its keyboard form."""

_SELECTION_DROPPED: Final = frozenset("-\u2010\u2011\u0640")
"""The hyphen-minus, the Unicode hyphen and non-breaking hyphen, and the Arabic tatweel: what a
selection is compared without besides white space and the characters `_INVISIBLE` names."""


def _selection_folded(value: str) -> tuple[str, tuple[int, ...]]:
    """`value` in `selection_form`, and for each of its characters the index in `value` it
    came from — so a match found in the folded form is a span of the original."""
    folded: list[str] = []
    origins: list[int] = []
    for index, character in enumerate(value):
        for piece in unicodedata.normalize("NFKD", character).translate(_SELECTION_QUOTES):
            if not (piece.isspace() or piece in _SELECTION_DROPPED or _INVISIBLE.match(piece)):
                folded.append(piece)
                origins.append(index)
    # Marks on one letter in canonical order: written in either order, they are the same text.
    start = 0
    while start < len(folded):
        end = start
        while end < len(folded) and unicodedata.combining(folded[end]):
            end += 1
        if end - start > 1:
            folded[start:end] = sorted(folded[start:end], key=unicodedata.combining)
        start = end + 1
    return "".join(folded), tuple(origins)


def selection_form(value: str) -> str:
    """One string, in the form a reader's selection is compared to a file's stored text in.

    **A different question from `comparable`'s, so a different and wider form.** `comparable`
    checks that a model quoted a source word for word, and widening it would weaken what a
    verified citation promises. This checks that text a student selected in their own file
    really is in that file, when the selection comes from a PDF viewer's text layer rather
    than from what ingestion stored: the two are the same words drawn from the same page by
    two different extractors, and they disagree in exactly the ways a printed page is
    ambiguous about —

    - **white space**: a line break against a space, a space the layer put between two glyph
      runs inside a word, or none where the layout implied one;
    - **hyphenation at a line end**: `exam-` / `ple` in the layer against `example` stored, or
      the reverse, and a compound's own hyphen kept by one and not the other;
    - **ligatures and presentation forms**: `ﬁ` against `fi`, an Arabic presentation form
      against its letter, a full-width form against the ordinary one (compatibility
      decomposition, applied to both sides);
    - **quotation marks**: a curly quotation mark against the keyboard one;
    - **the tatweel and the invisible characters** a layout inserts and a reader cannot see.

    So the form drops every white-space character, every hyphen (`-`, U+2010, U+2011, the soft
    hyphen) and those invisible marks, decomposes each character by NFKD, puts the marks on one
    letter in their canonical order and reads the curly quotation marks as straight ones.
    **Nothing else is equated**: letters, digits, case, the dashes and every other punctuation
    mark must agree, so what matches is the same characters in the same order — the selection
    is in the file, which is the whole claim.
    """
    return _selection_folded(value)[0]


def selection_spans(haystack: str, needle: str) -> tuple[tuple[int, int], ...]:
    """Every place `needle` occurs in `haystack` compared in `selection_form`, as `[start, end)`
    spans of `haystack` itself, in order.

    A span of the original rather than of the folded form, so a caller can keep the text the
    file actually holds there. It runs from the first character that matched to the last, so
    it never opens or closes on white space or a hyphen the comparison skipped. An empty
    needle — or one that is only white space and hyphens — occurs nowhere: a match at every
    position would make anything "in the file".
    """
    return SelectionIndex(haystack).spans(needle)


class SelectionIndex:
    """One text folded to `selection_form` once, for looking several strings up in it
    (`selection_spans`): folding is a walk of the whole text, and a set of cards looks up fifty."""

    __slots__ = ("_folded", "_origins")

    def __init__(self, text: str) -> None:
        self._folded, self._origins = _selection_folded(text)

    def spans(self, needle: str) -> tuple[tuple[int, int], ...]:
        """`selection_spans` of `needle` in this text."""
        target = selection_form(needle)
        if not target:
            return ()
        spans: list[tuple[int, int]] = []
        found = self._folded.find(target)
        while found >= 0:
            spans.append((self._origins[found], self._origins[found + len(target) - 1] + 1))
            found = self._folded.find(target, found + 1)
        return tuple(spans)


def word_boundaries(value: str) -> tuple[int, ...]:
    """Where `value` may be cut: the end of every run of whitespace, in order.

    **A cut anywhere else splits a word the document has whole.** Each half then travels in a
    different unit, so neither holds the word as the page printed it and a model quoting that
    word fails §10.12's substring check — which costs Eulen the corrective regeneration that
    pays for (§18.9 Group B). The two chunkers avoid it the same way and differ only in what
    they do with the pieces: `external/boundary.py` never rejoins, each unit being a contiguous
    span with the overlap repeated rather than joined, while `ingestion/chunking.py` rejoins
    with **what stood at the cut** (`_Piece.separator`) — nothing at all where the cut had to fall
    mid-token, because inventing a separator there is what makes the chunk hold a word nobody
    wrote. This is that rule for this module's own caller; the corpus chunker states the same
    one at the other anchor (`ingestion/chunking.py`'s `_last_break`, the index of the
    separating whitespace), because the two chunkers' output is ranked in one merged list
    (§10.5) and a cut is either between words in both or the two disagree about where a word
    ends.

    Collected once per string because a chunker asks for many cuts over the same text: a walk
    of the whole text, then `word_boundary` below answers each question from what this returns.

    **Both languages, one rule** (§22.1). Arabic prose has the same words and the same spaces;
    what it does not have is a Latin word's width, so a character cut lands inside an Arabic
    word for a different residue rather than less often.
    """
    return tuple(match.end() for match in _WHITESPACE.finditer(value))


def word_boundary(value: str, boundaries: Sequence[int], position: int, *, after: int = 0) -> int:
    """The last word boundary in the window `(after, position]` — `position` where it holds none.

    `value` is the string `boundaries` was collected from, and `after` is how far the cut may
    reach back. **The window is the point.** A boundary standing at or before `after` is not
    the cut being asked for, and returning it moves the cut backwards past where the caller
    already is: the unit opens before the stride reached it and closes at the same place it
    opened, and the text between that pair of cuts is then dropped without ever being emitted.
    A window that holds no boundary at all is one word longer than a whole chunk — a pasted
    URL, a base64 payload, a script that does not separate its words with spaces — and
    `position` itself is the answer there, which is `_last_break`'s within-window rule at the
    other chunker. `len(value)` where `position` runs past the text.

    `after` defaults to `0`, which is the unwindowed question: the last boundary at or before
    `position`, anywhere in the string.
    """
    if position >= len(value):
        return len(value)
    if position > 0 and _WHITESPACE.match(value, position - 1):
        # A run of whitespace stands just before `position`, so the cut there is between words
        # whatever the run's own end turns out to be — which may lie past `position`, where a
        # window opens inside the run.
        return position
    index = bisect_right(boundaries, position) - 1
    if index < 0 or boundaries[index] <= after:
        return position
    return boundaries[index]


__all__ = [
    "ARABIC_LETTER",
    "ARABIC_SUBTAG",
    "LETTER",
    "MINIMUM_LETTERS_FOR_DETECTION",
    "comparable",
    "configuration",
    "contains",
    "dominant_language",
    "is_arabic",
    "query_language",
    "selection_form",
    "selection_spans",
    "to_tsquery",
    "to_tsvector",
    "word_boundaries",
    "word_boundary",
]
