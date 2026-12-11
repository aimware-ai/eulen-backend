"""How much a piece of text bears on a question, judged by the words they share (§8.4, §8.6).

Retrieval ranks the corpus in Postgres, with an index and a vector arm. This is for the other
case: a few hundred short texts a turn already holds in memory — earlier messages of one
conversation, passages an earlier answer cited — where the question is which of them, if any,
belong back in front of the model. It makes no call, so it costs a turn a few milliseconds and no
money, and it has two outputs because the two decisions are different: a **score**, which orders
the texts, and a **share**, which says whether the best of them is worth showing at all.

**The share is what lets the answer be "none".** A score is relative: something always ranks
first, whatever was asked. The share is the part of the question's own weight a text accounts for,
from 0 to 1, where a word counts for more the fewer texts hold it and a word no text holds counts
most of all. A question about something never discussed therefore scores a low share against
everything, and nothing is shown.

**Words are compared by a short stem, in both languages.** Arabic and English are folded the way
`external.query` folds them, the Arabic article and its attached conjunction are dropped, an
English plural is, and what is left is cut to its opening letters. Cutting to a fixed opening is
crude beside a real stemmer and needs no dictionary, no language detection and no dependency; it
makes `classified` and `classification`, or two forms of one Arabic noun, the same word, which is
all this comparison needs. Numbers are kept whole, because `1967` is often the only word that
finds the right text.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from eulen.knowledge.external.query import FUNCTION_WORDS, SCAFFOLDING, fold

ENGLISH_STEM: Final = 6
ARABIC_STEM: Final = 4
"""How many opening letters of a word are compared. Arabic roots are three or four letters and
its words are shorter for it, so its stem is."""

_ARABIC: Final = re.compile("[ء-ي]")
_ARABIC_ARTICLE: Final = re.compile("^(?:[وفبك]?ال|لل)")
"""`al-`, alone or behind an attached `wa-`, `fa-`, `bi-` or `ka-`, and `lil-`."""

SATURATION: Final = 1.2
LENGTH_WEIGHT: Final = 0.75
"""BM25's two constants, at the values the literature settled on. Nothing here is measured
finely enough to justify others."""

SMALLEST_COLLECTION: Final = 10
"""How many texts a word's rarity is judged against, at least. Beside one or two texts every word
they hold looks common and every word they lack looks rare, so a question that plainly names the
only source there is would score nothing for it. Measured in `eval/context`, on short threads."""

_IGNORED: Final[frozenset[str]] = frozenset(
    fold(word).casefold() for word in FUNCTION_WORDS | SCAFFOLDING
)


def _stem(word: str) -> str:
    if word.isdigit():
        return word
    if _ARABIC.search(word):
        bare = _ARABIC_ARTICLE.sub("", word)
        return (bare if len(bare) > 2 else word)[:ARABIC_STEM]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return word[:ENGLISH_STEM]


def stems(text: str) -> tuple[str, ...]:
    """The words of `text` that name something, as they are compared, in order and repeated as
    often as they occur. Grammar and question scaffolding are gone, and so is a lone letter."""
    return tuple(
        _stem(word)
        for word in fold(text).casefold().split()
        if word not in _IGNORED and (len(word) > 1 or word.isdigit())
    )


@dataclass(frozen=True, slots=True)
class Match:
    """What one text has to do with the question."""

    score: float
    """For ordering the texts against each other, and nothing else."""

    share: float
    """The part of the question's weight this text accounts for, from 0 to 1."""


def match(question: Sequence[str], texts: Sequence[Sequence[str]]) -> tuple[Match, ...]:
    """Each of `texts` against `question`, both already as `stems`, in the order given."""
    asked = tuple(dict.fromkeys(question))
    if not asked or not texts:
        return tuple(Match(0.0, 0.0) for _ in texts)
    counts = [Counter(text) for text in texts]
    size = max(len(texts), SMALLEST_COLLECTION)
    weights = {
        word: math.log(1 + (size - held + 0.5) / (held + 0.5))
        for word in asked
        for held in (sum(1 for count in counts if word in count),)
    }
    total = sum(weights.values())
    average = sum(len(text) for text in texts) / len(texts) or 1.0
    found: list[Match] = []
    for text, count in zip(texts, counts, strict=True):
        norm = SATURATION * (1 - LENGTH_WEIGHT + LENGTH_WEIGHT * len(text) / average)
        held = [word for word in asked if word in count]
        found.append(
            Match(
                score=sum(
                    weights[word] * count[word] * (SATURATION + 1) / (count[word] + norm)
                    for word in held
                ),
                share=sum(weights[word] for word in held) / total,
            )
        )
    return tuple(found)


__all__ = ["Match", "match", "stems"]
