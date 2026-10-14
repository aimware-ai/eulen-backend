"""Deep Research stopping statistics over source evidence (§12.3, §32.47).

Coverage can be measured from the mean cosine of the question and the best distinct
sources. Consistency is lexical corroboration across sources; saturation is the
reduction in new-term rate across searched batches. Arabic terms use light stemming.
Scaffolding and tool notices are never evidence. Source-count and searched-batch
minimums apply before a threshold can stop a run.

A semantic calibration requires a valid current semantic measurement. An absent,
failed or invalid measurement cannot reuse an older score or a lexical threshold.
The caller normalises passage vectors before pooling, meters their provider receipts,
and checkpoints the measurements for recovery.

The committed calibration is development evidence, not a held-out safety proof.
Topical similarity and repeated vocabulary do not establish clause sufficiency or
agreement. The requested premature-stop bound still requires independent validation.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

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


_ARABIC_FOLDS: dict[int, str | None] = {
    ord("\u0623"): "\u0627",  # alef with hamza above
    ord("\u0625"): "\u0627",  # alef with hamza below
    ord("\u0622"): "\u0627",  # alef with madda
    ord("\u0649"): "\u064a",  # alef maqsura
    ord("\u0629"): "\u0647",  # teh marbuta
    ord("\u0640"): None,  # tatweel
}
"""The spelling variants Arabic writes one word with, folded to one form before any term is
cut — so a word spelled with either alef, or with a stretched letter, is one term."""

_ARABIC_PREFIX: re.Pattern[str] = re.compile(
    "^(?:\u0648|\u0628|\u0643|\u0641)?(?:\u0627\u0644|\u0644\u0644)"
)
"""The definite article, with the one-letter conjunction or preposition that attaches to it
(wa-, bi-, ka-, fa-). The article is on most Arabic nouns, so left in it gives every text a
term in common with every other and is the largest single source of chance overlap between
unrelated documents."""

_ARABIC_SUFFIX: re.Pattern[str] = re.compile(
    "(?:\u0627\u062a|\u0648\u0646|\u064a\u0646|\u0647\u0627|\u0647\u0645|\u0647\u0646"
    "|\u0643\u0645|\u0643\u0646|\u064a\u0647)$"
)
"""The inflectional endings Arabic writes the same stem with: the feminine plural `-at`, the
masculine plural `-un`/`-in`, and the attached possessive pronouns `-ha`/`-hum`/`-hun`/
`-kum`/`-kun`/`-yah`. Stripped after the article, so one concept's forms collapse to one
term. Applied only to words long enough that the ending is an ending rather than the word."""

_ARABIC_STEM_MINIMUM: Final = 4
"""How long a word must be to lose its article: below this the leading letters are the word
(`بيت`, `يوم`), not an article plus a stem, and stripping them would invent a term."""

_STOPWORDS_AR: frozenset[str] = frozenset(
    word.translate(_ARABIC_FOLDS)
    for word in {
        "على",
        "الى",
        "التي",
        "الذي",
        "الذين",
        "هذا",
        "هذه",
        "ذلك",
        "تلك",
        "كان",
        "كانت",
        "بعد",
        "قبل",
        "منذ",
        "حول",
        "بين",
        "عند",
        "لكن",
        "ايضا",
        "كما",
        "حتى",
        "انه",
        "انها",
        "هناك",
    }
)
"""Arabic's counterpart of `_STOPWORDS_EN`: the highest-frequency function words, in their
folded spelling, and nothing more."""


def _terms(text: str, *, arabic: bool) -> list[str]:
    """The term units one passage contributes (§12.3).

    Word tokens for English and everything else: letters only, at least three of them, so
    single letters and numerals do not dominate the vocabulary. For Arabic, the same word
    unit after **light stemming** — spelling variants folded, the definite article and an
    attached conjunction stripped, and a common inflectional ending removed — which is what
    stays a coverage proxy across inflected forms a plain word split would count as unrelated
    tokens.

    Light stemming rather than character trigrams. Trigrams were the first unit tried, and
    the calibration measured them over-crediting unrelated Arabic text: a trigram is a
    property of three adjacent letters, and Arabic's high-frequency letter sequences (the
    article, the inflectional endings, the root patterns) recur across words that share no
    meaning, so two unrelated passages scored coverage by chance. That inflated the whole
    signal, which is why Arabic's threshold had to be pushed to 0.90 and only 9% of the
    simulated runs ever stopped (`tools/stop_calibration.py`). Stemming to the word removes
    that chance overlap, and the same calibration measures the result: at the same 1-in-400
    premature tolerance, roughly twice as many runs stop.
    """
    if not arabic:
        return [word for word in _WORD.findall(text.casefold()) if word not in _STOPWORDS_EN]

    normalised = unicodedata.normalize("NFC", text)
    normalised = _DIACRITICS.sub("", normalised).translate(_ARABIC_FOLDS)
    normalised = _NON_ARABIC_LETTER.sub(" ", normalised)
    terms: list[str] = []
    for word in normalised.split():
        stem = _ARABIC_PREFIX.sub("", word)
        if len(stem) < _ARABIC_STEM_MINIMUM:
            stem = word
        stem = _ARABIC_SUFFIX.sub("", stem)
        if len(stem) < 3 or stem in _STOPWORDS_AR:
            continue
        terms.append(stem)
    return terms


@dataclass(frozen=True, slots=True)
class Evidence:
    """One retrieved passage's own words, keyed by the source it came from.

    `source` identifies the document, not the passage: two passages of one paper are not
    independent corroboration of each other (§12.3).
    """

    source: str
    text: str


@dataclass(frozen=True, slots=True)
class StopWeights:
    """The formula's weights and one language's calibration of it (see the module docs)."""

    coverage: float
    consistency: float
    saturation: float
    threshold: float
    min_sources: int = 1
    """The fewest distinct sources a run reads before it may be judged saturated."""

    min_batches: int = 2
    """The fewest batches that searched, starting from the first that brought evidence, before
    a run may be judged saturated."""

    semantic: bool = False
    """Whether this calibration's coverage term is the semantic one.

    Set by the language's calibration (§32.47). A run whose coverage is not semantic — no embedder
    configured, or the embedder failed — does not stop at all under a semantic calibration: the
    ceiling bounds the run, which is the safe answer, whereas reusing a threshold calibrated for a
    different signal is not."""


def unit(vector: Sequence[float]) -> tuple[float, ...]:
    """A finite, nonzero vector scaled to length one."""
    if not vector or not all(math.isfinite(value) for value in vector):
        raise ValueError("An embedding must be nonempty and finite.")
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or norm == 0:
        raise ValueError("An embedding must have a finite, positive norm.")
    return tuple(value / norm for value in vector)


def semantic_coverage(
    query_vector: Sequence[float], source_vectors: Sequence[Sequence[float]], min_sources: int
) -> float:
    """The mean cosine between the question and a run's best `min_sources` sources (§32.47).

    One vector per **source** — the caller pools a source's passages the way the calibration
    pools them — so a document that arrived in two passages counts once, which is what the
    consistency term already means by a source. It is the hybrid arm's coverage term: the
    question's meaning in the evidence rather than its spelling.
    """
    if not query_vector or len(source_vectors) < max(1, min_sources):
        return 0.0
    asked = unit(query_vector)
    scored = sorted((cosine(asked, unit(source)) for source in source_vectors), reverse=True)
    best = scored[: max(1, min_sources)]
    return max(0.0, min(1.0, sum(best) / len(best)))


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    """The cosine of two vectors already scaled to length one, or zero if either is empty."""
    if not left or not right:
        return 0.0
    return sum(a * b for a, b in zip(left, right, strict=True))


@dataclass(slots=True)
class RunTermStatistics:
    """One run's accumulated vocabulary, updated one batch at a time (§12.3).

    Mutable and per-run: the whole point of the saturation term is comparing *this*
    run's first batch against its most recent one, which a stateless function cannot
    do without the caller re-supplying the entire history on every call. It is also
    **rebuildable**: it is a pure function of the batches observed, in order, so a run
    resumed from a checkpoint replays its stored evidence through `observe_batch` and
    arrives at exactly the state it left.
    """

    query_terms: frozenset[str]
    arabic: bool
    seen_terms: set[str] = field(default_factory=set)
    source_terms: dict[str, set[str]] = field(default_factory=dict)
    """Which terms each distinct source has contributed — what the consistency measure
    checks corroboration across."""

    rates: list[float] = field(default_factory=list)
    """The new-term rate of each batch that searched, in order, starting with the first
    batch that brought evidence."""

    semantic_coverage: float | None = None
    """The meaning-based coverage the caller measured for what has been gathered, or None when
    no embedder supplied one. See `StopWeights.semantic`."""

    def observe_batch(
        self, evidence: Sequence[Evidence], *, searched: bool = True, coverage: float | None = None
    ) -> None:
        """Fold one batch's newly gathered evidence into the running statistics.

        `evidence` is the batch's *new* passages — what the model was shown for the first
        time. `searched` is whether the batch actually ran searches: a batch that could not
        (the run's allowance was already spent) says nothing about the sources and is not
        observed. A batch that searched and brought nothing new, after evidence had been
        read, is the diminishing-returns signal itself and records a zero rate.

        `coverage` is the caller's semantic coverage over everything gathered so far, when it
        has an embedder to measure one with. It replaces the term overlap the coverage term would
        otherwise be (`StopWeights.semantic`), and is recorded before the early returns because a
        batch that brought no new terms may still have gathered the passages that cover the
        question.
        """
        # A failed measurement invalidates the earlier score: it no longer describes
        # the current evidence. Never retain it through an embedding outage.
        self.semantic_coverage = (
            coverage
            if coverage is not None and math.isfinite(coverage) and 0.0 <= coverage <= 1.0
            else None
        )
        if not searched:
            return
        tokens: list[str] = []
        for item in evidence:
            terms = _terms(item.text, arabic=self.arabic)
            tokens.extend(terms)
            self.source_terms.setdefault(item.source, set()).update(terms)

        if not tokens:
            if self.rates:
                self.rates.append(0.0)
            return

        fresh = set(tokens) - self.seen_terms
        self.rates.append(len(fresh) / len(tokens))
        self.seen_terms |= set(tokens)

    @property
    def source_count(self) -> int:
        return len(self.source_terms)

    def confidence(self, weights: StopWeights) -> float:
        """§12.3's formula, from whatever has been observed so far.

        Zero for every term before the first batch — a run that has read nothing
        cannot be confident it has read enough, and the caller's hard batch ceiling is
        what stops that being read as "start empty, therefore stop immediately"."""
        return (
            weights.coverage * self._coverage()
            + weights.consistency * self._consistency()
            + weights.saturation * self._saturation()
        )

    def satisfied(self, weights: StopWeights) -> bool:
        """Whether this run has read enough to stop: the signal crossed the threshold *and*
        was computed from enough evidence to mean something.

        Under a semantic calibration a run with no semantic coverage never stops. An absent or
        failed embedder must not fall back to a threshold calibrated for a different signal: not
        stopping costs the run its early exit, which the batch ceiling bounds, and that is the
        only answer that cannot be premature.
        """
        if weights.semantic and self.semantic_coverage is None:
            return False
        return (
            self.source_count >= weights.min_sources
            and len(self.rates) >= weights.min_batches
            and self.confidence(weights) >= weights.threshold
        )

    def components(self) -> tuple[float, float, float]:
        """Coverage, consistency and saturation as they stand — the terms the formula blends.

        Public so a measurement can pair them with another coverage term rather than reimplement
        the two it is keeping, which would be a second source of truth for the same statistic.
        """
        return self._coverage(), self._consistency(), self._saturation()

    def _coverage(self) -> float:
        """What fraction of the original query's own significant terms have been
        touched by anything gathered so far — "are we finding what was asked for".

        When the caller measured a semantic coverage, that is the term instead: the question's
        meaning in the evidence rather than its spelling, which is what the Arabic calibration
        needs and what §32.47 records the measurement of."""
        if self.semantic_coverage is not None:
            return self.semantic_coverage
        if not self.query_terms:
            return 1.0
        return len(self.query_terms & self.seen_terms) / len(self.query_terms)

    def _consistency(self) -> float:
        """What fraction of the question's terms two or more independent sources use —
        "do separate sources agree on what was asked", rather than one source dominating
        the run's whole picture."""
        if not self.query_terms:
            # Multiple sources cannot corroborate a question whose terms this lexical
            # unit cannot represent (for example, "AI"). Semantic coverage remains
            # usable, but an absent lexical signal must not become perfect agreement.
            return 0.0
        if self.source_count < 2:
            return 0.0
        corroborated = sum(
            1
            for term in self.query_terms
            if sum(1 for terms in self.source_terms.values() if term in terms) >= 2
        )
        return corroborated / len(self.query_terms)

    def _saturation(self) -> float:
        """`1 - (recent_new_term_rate / initial_new_term_rate)` (§12.3).

        Zero until two batches have searched: one batch has nothing to be compared with,
        and the hard batch ceiling rather than this signal is what bounds a run that has
        not yet been able to show diminishing returns."""
        if len(self.rates) < 2 or self.rates[0] <= 0.0:
            return 0.0
        return max(0.0, min(1.0, 1.0 - self.rates[-1] / self.rates[0]))


def new_statistics(query: str, *, language: str | None) -> RunTermStatistics:
    """Open the term-statistics tracker for one run, seeded with the query's own
    significant terms (§12.3)."""
    arabic = is_arabic(language, query)
    return RunTermStatistics(query_terms=frozenset(_terms(query, arabic=arabic)), arabic=arabic)


__all__ = ["Evidence", "RunTermStatistics", "StopWeights", "new_statistics"]
