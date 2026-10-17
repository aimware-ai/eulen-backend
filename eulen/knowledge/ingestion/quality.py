"""§10.3.3's three quality gates, and the discipline that governs all of them: **flag
rather than delete** (§10.3.3, §32.37).

Three gates, each cheap, each closing one named silent-failure mode. What makes them worth
building is stated in §32.37 rather than assumed here: *none of them throws an error*. A
garbage page indexed as if it were content, a repetition-collapsed paragraph, an Arabic page
decoded as noise — every one of them parses successfully, stores successfully, and degrades
every later answer. They are only visible if something measures them.

- **Per-page extraction confidence** — a page whose text layer is present and worthless,
  indexed as content.
- **Repetition / degeneracy on OCR output** — dense-page VLM OCR silently duplicating a
  paragraph, poisoning the index invisibly.
- **Script / language mismatch** — an Arabic page decoded as garbage, which this is the
  cheapest available detector for.

**Flag rather than delete, and the reason is where the context is.** A suspect chunk is
marked and resolved at the *retrieval* boundary, where the query, the student's language and
the competing candidates are all visible. Dropping it at parse time throws that away and
does so invisibly: nothing downstream can distinguish a page that was never scanned from a
page that was scanned and discarded, and re-ingesting the corpus is the only way to find
out. `corpus_chunks.quality_flags` is where the mark lives; an empty array is a chunk
nothing objected to.

**The triage publishes its own precision and recall, and `score_triage` is that
publication** (§10.3.3). The routing decision *is* the ingestion cost model: precision is
the share of pages sent to OCR that genuinely needed it, so `1 - precision` is money
provably wasted, and recall is the share of pages that needed OCR and got it, so
`1 - recall` is pages silently indexed as garbage. A triage at 42% precision is not a
detail; it means over half the largest item on §18.9's platform-cost register bought
nothing. Measured against a held-out labelled sample by `bakeoff.py`, and reproducible
because the function is deterministic.

**Repetition is measured on OCR output only.** Running it on a structural parse would flag
the legitimate repetition a textbook is full of — a running header, a repeated worked
example, a table whose rows share a stem — and the failure mode it exists for is a
generative decoder's, which a text layer does not have.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from eulen.knowledge.ingestion.branch import (
    MINIMUM_CHARACTERS_PER_PAGE,
    REPLACEMENT_RATIO_CEILING,
    SCRIPT_COVERAGE_FLOOR,
    PageProbe,
    script_coverage,
)
from eulen.knowledge.ingestion.parsers import ParsedPage


class QualityFlag(StrEnum):
    """The values written to `corpus_chunks.quality_flags` (§10.3.3).

    A closed enum because the array is read at the retrieval boundary and a flag nobody can
    branch on is a string nobody reads. Values are stable: a flag written a year ago must
    still mean what the query that reads it thinks it means.
    """

    REPLACEMENT_CHARACTERS = "replacement_characters"
    """Gate 1. The page's text layer decoded a significant share of its glyphs to U+FFFD —
    present and broken, which is a different fact from absent."""

    SPARSE_PAGE = "sparse_page"
    """Gate 1. The page yielded less text than a page of prose carries, so whatever ranks
    against it is ranking against a fragment."""

    LOW_EXTRACTION_CONFIDENCE = "low_extraction_confidence"
    """Gate 1. The engine's own confidence in this page fell below the floor. Written only
    where an engine reported one — a structural parser reports none, and an absent
    confidence is not a low one."""

    REPETITION_COLLAPSE = "repetition_collapse"
    """Gate 2. An n-gram repetition check found the page repeating itself far beyond what
    prose does. **The one flag that catches a failure with no error**: a duplicated
    paragraph throws nothing and degrades every later answer."""

    SCRIPT_MISMATCH = "script_mismatch"
    """Gate 3. The page's detected script does not match the document's declared
    language."""


MASKED_REPEAT_MINIMUM: Final = 100
"""How many times a phrase must recur, with its numbers masked, before the recurrence counts.

**A decoder loop that carries a counter hides from an exact n-gram count.** "Figure 1 shows the
result. Figure 2 shows the result." repeated a hundred times has no repeated eight-word window
at all, because the number inside every window changes — and the shipped check, which compared
windows verbatim, scored such a loop 0.00. So the check also counts the windows again with every
run of digits read as one placeholder.

**Masking is only safe behind two guards, and each is measured rather than chosen.** Masking
alone treats every templated page as a loop: a worksheet whose items differ only in their
numbers, a bibliography, a table of figures. Over this repository's own documentation as it
stood when this was measured (1,828 pages of 400 words, tables and numbered lists included)
masking everything flagged 14.4% of pages against 6.6% unmasked; a window must therefore be
*mostly words* (a numeric table or an answer key repeats its numeric shape by design, and is
skipped), and must recur this many times. A page physically carries about a hundred lines, so
a line repeated that often with only its numbers changing is not a worksheet or a table — it
is a decoder that has not stopped. At this value no documentation page was flagged that the
unmasked check did not already flag. Below it the false positives return: 0.66% of pages at 20
and 1.91% at 10.

The cost is stated plainly: a looping page that stops before this many repeats, and whose
repeats all carry a changing number, is not flagged by this half of the check — an exact loop
still is, at any length. The flag is a ranking input and never a deletion (§10.3.3).
"""

_NUMBER: Final = "#"
"""What a run of digits is read as when numbers are masked. Punctuation, so no word can be
mistaken for it."""


@dataclass(frozen=True, slots=True)
class GateThresholds:
    """What each gate fires at.

    Configuration rather than constants, because §10.13's harness is what tunes them and a
    threshold nobody can move without a release is a threshold that stops being tuned.
    Defaults are §10.3.3's own numbers where it states one, and measured floors where it
    does not.
    """

    replacement_ratio: float = REPLACEMENT_RATIO_CEILING
    minimum_characters: int = MINIMUM_CHARACTERS_PER_PAGE
    confidence_floor: float = 0.6
    """Beneath this, an engine's own per-page confidence is a warning about the page.

    0.6 rather than something higher, because a recognition score is a per-line average and
    a page carrying one difficult figure caption drags it down without being a bad page. The
    flag is a ranking input, not a gate, so a false positive costs a mark and not a page.
    """

    repetition_ngram: int = 8
    """The window the repetition check counts over, in words.

    Eight words is long enough that ordinary prose almost never repeats one verbatim, and
    short enough that a collapsed paragraph repeats it many times. A shorter window flags
    stock phrases; a longer one misses a decoder that loops mid-sentence.
    """

    repetition_ratio: float = 0.35
    """The share of a page's n-grams that may be repeats before the page is flagged.

    Real prose on a dense page repeats a few percent. A decoder in a repetition loop repeats
    most of them. A third is comfortably between the two and well clear of a page that is
    legitimately a list.
    """

    repetition_masked_minimum: int = MASKED_REPEAT_MINIMUM
    """How many times a phrase must recur, ignoring the numbers in it, to count as a repeat
    that a changing counter was hiding. See `MASKED_REPEAT_MINIMUM`."""

    script_coverage: float = SCRIPT_COVERAGE_FLOOR


DEFAULT_THRESHOLDS: Final = GateThresholds()

_WORD: Final = re.compile(r"\w+", re.UNICODE)
_DIGITS: Final = re.compile(r"\d+")


def _windows(words: Sequence[str], size: int) -> list[tuple[str, ...]]:
    return [tuple(words[index : index + size]) for index in range(len(words) - size + 1)]


def repetition_ratio(text: str, *, size: int, masked_minimum: int = MASKED_REPEAT_MINIMUM) -> float:
    """The share of `text`'s word n-grams that are repeats (§10.3.3 gate 2).

    The larger of two counts over the same windows: verbatim repeats, and repeats once every
    number is masked — the second only for windows that are mostly words and recur at least
    `masked_minimum` times (see `MASKED_REPEAT_MINIMUM` for why each guard is there).

    Zero for a page too short to hold one window, which is the honest answer: a caption is
    not evidence of a decoder loop, and reporting a ratio over two n-grams would make the
    flag fire on the shortest pages in the corpus.
    """
    words = _WORD.findall(text.casefold())
    grams = _windows(words, size)
    if not grams:
        return 0.0
    verbatim = sum(count - 1 for count in Counter(grams).values() if count > 1)
    masked = Counter(
        gram
        for gram in _windows([_DIGITS.sub(_NUMBER, word) for word in words], size)
        if sum(token != _NUMBER for token in gram) * 2 > size
    )
    masked_repeats = sum(count - 1 for count in masked.values() if count >= masked_minimum)
    return max(verbatim, masked_repeats) / len(grams)


def flags_for_page(
    page: ParsedPage,
    *,
    language: str | None,
    from_ocr: bool,
    thresholds: GateThresholds = DEFAULT_THRESHOLDS,
) -> tuple[QualityFlag, ...]:
    """Every gate's verdict on one page, as flags (§10.3.3).

    Ordered by gate so a reader of a `quality_flags` array meets them in the order §10.3.3
    describes. Nothing is dropped, nothing raises, and a page that satisfies every gate
    returns an empty tuple — which is what the schema's empty-array default already means.
    """
    found: list[QualityFlag] = []
    text = page.text

    if page.replacement_ratio >= thresholds.replacement_ratio:
        found.append(QualityFlag.REPLACEMENT_CHARACTERS)
    if page.character_count < thresholds.minimum_characters:
        found.append(QualityFlag.SPARSE_PAGE)
    if page.confidence is not None and page.confidence < thresholds.confidence_floor:
        found.append(QualityFlag.LOW_EXTRACTION_CONFIDENCE)

    # Gate 2 runs on OCR output alone. A textbook's running headers and repeated worked
    # examples are real repetition in a real text layer; a decoder loop is not.
    if from_ocr and (
        repetition_ratio(
            text,
            size=thresholds.repetition_ngram,
            masked_minimum=thresholds.repetition_masked_minimum,
        )
        >= thresholds.repetition_ratio
    ):
        found.append(QualityFlag.REPETITION_COLLAPSE)

    # Gate 3 needs letters to have an opinion about. An empty or numeric page makes no
    # script claim, and flagging it would mark every table of figures in the corpus.
    if language and text.strip() and script_coverage(text, language) < thresholds.script_coverage:
        found.append(QualityFlag.SCRIPT_MISMATCH)

    return tuple(found)


@dataclass(frozen=True, slots=True)
class TriageScore:
    """The triage's precision and recall — §10.3.3's published ratio.

    **This is the ingestion cost model, stated as two numbers.** `precision` is the share of
    pages routed to OCR that genuinely needed it, so `1 - precision` is spend that bought
    nothing. `recall` is the share of pages that needed OCR and were sent there, so
    `1 - recall` is pages indexed as garbage without an error anywhere.
    """

    routed_to_ocr: int
    needed_ocr: int
    correctly_routed: int
    total: int

    @property
    def precision(self) -> float:
        """Of the pages sent to OCR, how many needed it. `1.0` where none was sent —
        a triage that spent nothing wasted nothing."""
        return self.correctly_routed / self.routed_to_ocr if self.routed_to_ocr else 1.0

    @property
    def recall(self) -> float:
        """Of the pages that needed OCR, how many were sent. `1.0` where none needed it."""
        return self.correctly_routed / self.needed_ocr if self.needed_ocr else 1.0

    @property
    def wasted_calls(self) -> int:
        """Pages sent to OCR that did not need it — the number §10.3.3's precision is about,
        in the unit that is actually billed."""
        return self.routed_to_ocr - self.correctly_routed

    @property
    def missed_pages(self) -> int:
        """Pages that needed OCR and were indexed from a broken text layer instead."""
        return self.needed_ocr - self.correctly_routed


def score_triage(probes: Sequence[PageProbe], labels: Sequence[bool]) -> TriageScore:
    """Score the branch against a held-out labelled sample (§10.3.3).

    `labels[i]` is whether page `i` genuinely required OCR, as a human recorded it. Refuses
    a mismatched pair rather than truncating: a score computed over a misaligned sample is a
    number that looks like evidence and is not, which is the one thing a published ratio must
    never be.
    """
    if len(probes) != len(labels):
        raise ValueError(
            f"{len(probes)} probed pages against {len(labels)} labels: a triage score over "
            "a misaligned sample is not a measurement."
        )
    routed = [not probe.carries_text for probe in probes]
    return TriageScore(
        routed_to_ocr=sum(routed),
        needed_ocr=sum(labels),
        correctly_routed=sum(
            1 for sent, needed in zip(routed, labels, strict=True) if sent and needed
        ),
        total=len(probes),
    )


__all__ = [
    "DEFAULT_THRESHOLDS",
    "GateThresholds",
    "QualityFlag",
    "TriageScore",
    "flags_for_page",
    "repetition_ratio",
    "score_triage",
]
