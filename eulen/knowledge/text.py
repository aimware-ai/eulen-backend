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
§10.12 specifies a **literal substring** test, and this module does not widen it into a
fuzzy match: nothing is stemmed, nothing is case-folded, no punctuation is stripped, and a
paraphrase fails. What it does do is put both strings in the same Unicode normal form and
collapse runs of whitespace — because the same Arabic sentence has two byte encodings that
render identically, and because chunking replaces a line break inside a sentence with a
space that the model, quoting what it read, will not reproduce. Both are the same string
by every standard except bytes, and a check that failed on them would send Eulen into a
corrective regeneration (§18.9 Group B) over an encoding.

**Where a chunk may be cut is that same question, asked on the way in.** A cut made at a
character count lands inside a word about as often as not, and the pieces either side of it are
joined with a blank line — which the normalisation below reads as a space. So the chunk holds a
word the document does not contain, and a quotation of the text as printed fails the check this
module exists to keep honest. **A cut lands between words or not at all**, in both chunkers:
`knowledge/external/boundary.py` through `word_boundaries` and its query `word_boundary` below,
and
`knowledge/ingestion/chunking.py` through its own `_last_break`, which states the same rule at
the other anchor — the index of the separating whitespace rather than the position a piece
opens at. Their output is ranked in one merged list (§10.5), so the rule is one rule even where
the two call sites spell it differently.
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

_ARABIC_SCRIPT: Final = re.compile(r"[؀-ۿݐ-ݿࢠ-ࣿﭐ-﷿ﹰ-﻿]")
"""Arabic script, including the presentation-form blocks.

Used only where a language subtag is absent — a document ingested before anything declared
its language, or a turn §10.2 could not classify. It is a fallback for the *selection of a
stemmer*, never a claim about a document: §10.7.1's mandatory language re-verification is
a different and stricter thing, and it belongs to the phase that fetches candidates whose
upstream language flags are demonstrably noisy.
"""

_WHITESPACE: Final = re.compile(r"\s+")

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

    NFC and collapsed whitespace, and **nothing else**. See this module's docstring: the
    guarantee is a literal substring, so widening this function is widening the guarantee,
    and a fuzzy match here would make `message_citations.verified` a record of something
    weaker than what §6.2 promised.

    NFC rather than NFKC — the direction matters. NFKC folds compatibility characters, so
    a ligature or a presentation form would compare equal to its decomposition and a
    quotation would pass against text that does not literally contain it. NFC only
    composes what is canonically the same character, which is what "the same string" means.
    """
    return _WHITESPACE.sub(" ", unicodedata.normalize("NFC", value)).strip()


def contains(haystack: str, needle: str) -> int:
    """Where `needle` starts inside `haystack`, or `-1` (§10.12 check 1).

    An offset rather than a boolean, because `message_citations` records `char_start` and
    `char_end` so a client can highlight the passage rather than only be told it exists
    (§6.2's "the passage, not just a title"). The offset is into the **comparable** form of
    the chunk, which is what the check ran against — an offset into the raw text would be
    wrong by however many collapsed spaces preceded it, and silently so.
    """
    if not needle:
        # An empty quotation is not a quotation. Returning a match at zero would make
        # `""` verifiable against every chunk in the corpus, which is the cheapest
        # possible way to defeat §10.12.
        return -1
    return comparable(haystack).find(comparable(needle))


def word_boundaries(value: str) -> tuple[int, ...]:
    """Where `value` may be cut: the end of every run of whitespace, in order.

    **A cut anywhere else leaves a word the document does not contain.** The pieces either side
    of it are joined with a blank line (`ingestion/chunking.py`) or repeated as a unit overlap
    (`external/boundary.py`), and `comparable` above reads a blank line as a space — so the
    chunk carries a word nobody wrote, and a model quoting the text as it is printed fails
    §10.12's substring check and costs Eulen the corrective regeneration that pays for
    (§18.9 Group B). This is that rule for this module's own caller; the corpus chunker states
    the same one at the other anchor (`ingestion/chunking.py`'s `_last_break`, the index of the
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


def word_boundary(value: str, boundaries: Sequence[int], position: int) -> int:
    """The last word boundary at or before `position` — `word_boundaries` asked after one cut.

    `value` is the string `boundaries` was collected from. A cut that does not advance is a
    loop that does not end, so `position` itself is returned where no boundary stands before
    it — one word longer than a whole chunk, which a pasted URL or an unbroken code line
    really is — and `len(value)` where `position` runs past the text.
    """
    if position >= len(value):
        return len(value)
    if position > 0 and _WHITESPACE.match(value, position - 1):
        # A run of whitespace stands just before `position`, so the cut there is between words
        # whatever the run's own end turns out to be — which may lie past `position`, where a
        # window opens inside the run.
        return position
    index = bisect_right(boundaries, position) - 1
    return boundaries[index] if index >= 0 else position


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
    "to_tsquery",
    "to_tsvector",
    "word_boundaries",
    "word_boundary",
]
