"""Deep Research's stop condition — a statistical signal from term statistics alone,
with no LLM and no embeddings (§12.3, §32.47).

**Why not ask the model "do we have enough yet?" after every batch.** That is exactly
the token-burning pattern the economic discipline exists to prevent, and it scales
linearly with crawl depth — the more a run has already read, the more it costs to ask
whether to read more. This module computes the same judgement from term frequencies
over the gathered text, which costs nothing beyond string processing already paid for
by having the text in hand.

```
confidence = 0.4*coverage + 0.3*consistency + 0.3*saturation
saturation = 1 - (recent_new_term_rate / initial_new_term_rate)
```

The weights and the 0.7 default threshold are unvalidated defaults, held in
configuration rather than as constants here precisely so they can move without a
release once measured against Eulen's own corpora (§12.3).

**Calibrated separately per language, because the coverage term is purely lexical and
surface term-frequency is a poor coverage proxy under Arabic morphology** (§12.3).
Rather than a stemmer or an embedding fallback, the term unit itself changes: English
(and everything else) tokenises on whitespace-delimited words, while Arabic tokenises
on character trigrams over normalised text — a standard, dependency-free technique for
morphology-robust lexical matching that stays "term statistics... no LLM and no
embeddings" rather than adding a new NLP dependency or the embedding fallback §12.3
names as the alternative. `deep_research_stop_threshold_ar` is a separate configuration
value for exactly this reason: the two term units are not directly comparable, so
nothing requires their thresholds to be the same number.

**Ported as a small strategy, not vendored.** This module is under 150 lines including
its docstrings, deliberately — §12.3 names this exact trade against a ~1,900-line
module doing the same job.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field

from eulen.knowledge.text import is_arabic

_WORD: re.Pattern[str] = re.compile(r"[^\W\d_]{3,}", re.UNICODE)
"""A whitespace-delimited term, English and other non-Arabic scripts: letters only,
at least three of them, so single letters and numerals do not dominate the vocabulary."""

_STOPWORDS_EN: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "this",
        "with",
        "from",
        "have",
        "has",
        "are",
        "was",
        "were",
        "not",
        "but",
        "you",
        "your",
        "they",
        "their",
        "its",
        "into",
        "about",
        "which",
        "what",
        "when",
        "where",
        "who",
        "how",
        "can",
        "will",
        "would",
        "should",
        "could",
        "than",
        "then",
        "there",
        "here",
        "also",
        "such",
        "these",
        "those",
        "been",
        "being",
        "over",
        "more",
        "most",
        "some",
        "any",
        "all",
        "each",
        "other",
        "between",
        "both",
        "only",
        "very",
        "may",
    }
)
"""A short, deliberately minimal stopword list — not linguistic completeness, just
enough that the highest-frequency function words do not crowd out the terms a coverage
or consistency measure actually cares about."""

_DIACRITICS: re.Pattern[str] = re.compile(r"[ؐ-ًؚ-ٟۖ-ۜ۟-۪ۨ-ۭ]")
_NON_ARABIC_LETTER: re.Pattern[str] = re.compile(r"[^ء-ي\s]")


def _terms(text: str, *, arabic: bool) -> list[str]:
    """The term units one passage contributes (§12.3).

    Word tokens for English and everything else; character trigrams over normalised
    text for Arabic, which is what stays a coverage proxy across inflected forms a
    plain word split would count as unrelated tokens.
    """
    if not arabic:
        return [word for word in _WORD.findall(text.casefold()) if word not in _STOPWORDS_EN]

    normalised = unicodedata.normalize("NFC", text)
    normalised = _DIACRITICS.sub("", normalised)
    normalised = _NON_ARABIC_LETTER.sub(" ", normalised)
    letters = re.sub(r"\s+", "", normalised)
    if len(letters) < 3:
        return []
    return [letters[index : index + 3] for index in range(len(letters) - 2)]


@dataclass(frozen=True, slots=True)
class StopWeights:
    coverage: float
    consistency: float
    saturation: float
    threshold: float


@dataclass(slots=True)
class RunTermStatistics:
    """One run's accumulated vocabulary, updated one batch at a time (§12.3).

    Mutable and per-run: the whole point of the saturation term is comparing *this*
    run's first batch against its most recent one, which a stateless function cannot
    do without the caller re-supplying the entire history on every call.
    """

    query_terms: frozenset[str]
    arabic: bool
    seen_terms: set[str] = field(default_factory=set)
    document_terms: list[set[str]] = field(default_factory=list)
    """Which terms each distinct document contributed, in arrival order — what the
    consistency measure checks corroboration across."""

    initial_new_term_rate: int | None = None
    last_new_term_rate: int = 0

    def observe_batch(self, documents: Sequence[str]) -> None:
        """Fold one batch's newly gathered documents into the running statistics.

        `documents` is one string per distinct source document gathered this batch —
        not per passage, because §12.3's consistency question is "do independent
        *sources* agree", and two passages from one document are not independent
        corroboration of each other.
        """
        new_terms_this_batch: set[str] = set()
        for document in documents:
            terms = set(_terms(document, arabic=self.arabic))
            self.document_terms.append(terms)
            new_terms_this_batch |= terms - self.seen_terms
            self.seen_terms |= terms

        rate = len(new_terms_this_batch)
        if self.initial_new_term_rate is None:
            self.initial_new_term_rate = rate
        self.last_new_term_rate = rate

    def confidence(self, weights: StopWeights) -> float:
        """§12.3's formula, from whatever has been observed so far.

        Zero for every term before the first batch — a run that has read nothing
        cannot be confident it has read enough, and the caller's hard batch ceiling is
        what stops that being read as "start empty, therefore stop immediately"."""
        coverage = self._coverage()
        consistency = self._consistency()
        saturation = self._saturation()
        return (
            weights.coverage * coverage
            + weights.consistency * consistency
            + weights.saturation * saturation
        )

    def _coverage(self) -> float:
        """What fraction of the original query's own significant terms have been
        touched by anything gathered so far — "are we finding what was asked for"."""
        if not self.query_terms:
            return 1.0
        return len(self.query_terms & self.seen_terms) / len(self.query_terms)

    def _consistency(self) -> float:
        """What fraction of the vocabulary's most frequent terms are corroborated by
        more than one independent document — a lexical proxy for "do sources agree"
        rather than one source dominating the run's whole picture."""
        if len(self.document_terms) < 2:
            return 0.0
        counts: dict[str, int] = {}
        for terms in self.document_terms:
            for term in terms:
                counts[term] = counts.get(term, 0) + 1
        if not counts:
            return 0.0
        prominent = sorted(counts, key=lambda term: counts[term], reverse=True)[:20]
        corroborated = sum(1 for term in prominent if counts[term] > 1)
        return corroborated / len(prominent)

    def _saturation(self) -> float:
        """`1 - (recent_new_term_rate / initial_new_term_rate)` (§12.3), verbatim.

        Zero before any batch has been observed at all — a run that has not started
        cannot be "already saturated", and the hard batch ceiling rather than this
        signal is what bounds an empty run (§12.3). A run whose first batch *did* run
        and introduced no new terms at all is a different fact and is saturated in the
        ordinary sense — there was nothing to learn from it — rather than a division by
        zero.
        """
        if self.initial_new_term_rate is None:
            return 0.0
        if self.initial_new_term_rate == 0:
            return 1.0
        ratio = self.last_new_term_rate / self.initial_new_term_rate
        return max(0.0, min(1.0, 1.0 - ratio))


def new_statistics(query: str, *, language: str | None) -> RunTermStatistics:
    """Open the term-statistics tracker for one run, seeded with the query's own
    significant terms (§12.3)."""
    arabic = is_arabic(language, query)
    return RunTermStatistics(query_terms=frozenset(_terms(query, arabic=arabic)), arabic=arabic)


__all__ = ["RunTermStatistics", "StopWeights", "new_statistics"]
