"""§10.7.1's mandatory local language re-verification (§10.3.3, §10.7.1, §22.1, §33.1
item 8).

**Both upstream Arabic flags are demonstrably noisy, and §10.7.1 says so with evidence
rather than as a caution.** The verification carried out on 2026-08-21 found:

- **OpenAlex's `language` field is auto-detected** — `langdetect` over the abstract, or the
  title where there is no abstract. **Both records sampled at random from
  `filter=language:ar` were English-language false positives**: one titled "ggplot2", one a
  2006 paper on electrical impedance tomography. A peer-reviewed assessment of OpenAlex's
  linguistic metadata (arXiv:2409.10633, manual validation of 6,836 articles) concludes it
  "is not always accurate."
- **DOAJ's article-level filter is the *journal's* declared language, not the article's.**
  The first sampled article from an Arabic-designated journal was written in Indonesian. The
  journal-level signal is reliable; the article-level one is a proxy.

So §10.7.1's mitigation is *"cheap and mandatory: Eulen re-verifies language itself."* Every
candidate returned by an Arabic-scoped query is checked against **its own title and
abstract** before it can ground an answer, and one that fails is dropped from the Arabic
result set rather than surfaced. That converts a noisy upstream flag into a usable signal at
the cost of a local check.

**Why script rather than a language-detection library.** §10.3.3 specifies a *script* check
— "a page whose detected script does not match the document's declared language is flagged"
— and §27's dependency manifest names no language-detection package. It is also the check
that actually discriminates here: the false positives §10.7.1 documents are English text
mislabelled Arabic, and Arabic and Latin are different scripts, so the measurement is exact
where a probabilistic detector would be another noisy flag stacked on the first two. It
would not distinguish Arabic from Persian or Urdu, which share the script — and it does not
need to, because neither is what OpenAlex's mislabelling produces.

**The ratio ignores everything that is not a letter, and that is what makes the threshold
sane.** A genuine Arabic abstract routinely carries Latin script — an English title beside
the Arabic one, transliterated author names, a DOI, a chemical formula, a citation — while
an English false positive carries essentially no Arabic. Counting digits, punctuation and
whitespace would make the measurement mostly about formatting.

**The threshold is configuration because §33.1 item 8 is a standing instruction to tune
it**: *"tune the detector's accept threshold against the gold set until Arabic false
positives from OpenAlex and DOAJ are suppressed without dropping genuine Arabic results."*
This module supplies the measurement; `ARABIC_VERIFICATION_RATIO` in the settings supplies
the number.

**This module is `knowledge`'s, not just `external`'s.** §10.3.3's third quality gate is the
same check over an ingested page, and Phase 9 calls `script_ratio` for it. Building a second
detector there would mean an Arabic page could pass ingestion and fail retrieval, or the
reverse, for reasons nobody could reconcile.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Final

from eulen.knowledge.text import ARABIC_SUBTAG

_ARABIC_BLOCKS: Final[tuple[tuple[int, int], ...]] = (
    (0x0600, 0x06FF),  # Arabic
    (0x0750, 0x077F),  # Arabic Supplement
    (0x0870, 0x089F),  # Arabic Extended-B
    (0x08A0, 0x08FF),  # Arabic Extended-A
    (0xFB50, 0xFDFF),  # Arabic Presentation Forms-A
    (0xFE70, 0xFEFF),  # Arabic Presentation Forms-B
)
"""The Unicode blocks that carry Arabic script.

The presentation-form blocks are included because plenty of scraped and OCR'd Arabic arrives
as presentation forms rather than as the canonical letters — a detector that knew only
`U+0600`–`U+06FF` would score genuine Arabic at zero on exactly the sources most likely to
be messy, and drop it.
"""

MINIMUM_SAMPLE_LETTERS: Final = 12
"""The fewest letters a sample must hold before its ratio means anything.

A three-word title is not evidence: one transliterated author name would swing the ratio
from one to zero. Below this the verifier abstains rather than guessing, and abstention is
resolved in favour of keeping the candidate — see `verify`.
"""


def script_ratio(text: str) -> float:
    """The share of `text`'s letters that are Arabic script.

    Letters only: `unicodedata.category` starting with `L` admits letters in every script
    and excludes digits, punctuation, symbols and whitespace. A DOI, a year and a set of
    parentheses say nothing about what language a passage is in, and counting them would
    make the measurement mostly about formatting.

    Returns `0.0` for text with no letters at all, which is the honest answer: a string of
    digits is not Arabic, and it is not English either.
    """
    arabic = 0
    letters = 0
    for character in text:
        if not unicodedata.category(character).startswith("L"):
            continue
        letters += 1
        codepoint = ord(character)
        if any(start <= codepoint <= end for start, end in _ARABIC_BLOCKS):
            arabic += 1
    return arabic / letters if letters else 0.0


def letter_count(text: str) -> int:
    """How many letters `text` holds, in any script."""
    return sum(1 for character in text if unicodedata.category(character).startswith("L"))


@dataclass(frozen=True, slots=True)
class LanguageVerdict:
    """The outcome of checking a candidate's declared language against its own text."""

    verified: bool
    ratio: float
    checked: bool
    """Whether there was enough text to measure at all.

    Separate from `verified` deliberately, and it is §32.44's honesty applied one more time:
    "we checked and it is Arabic", "we checked and it is not", and "there was not enough text
    to check" are three different facts, and a boolean would collapse the third into one of
    the first two. Which one it collapsed into would decide whether Eulen silently drops
    short-abstract Arabic papers or silently admits English ones.
    """


class LanguageVerifier:
    """§10.7.1's re-verification, with the threshold §33.1 item 8 tunes.

    Stateless apart from the threshold, so one instance serves every turn.
    """

    def __init__(self, *, arabic_ratio: float) -> None:
        self._arabic_ratio = arabic_ratio

    def verify(self, language: str, *, title: str = "", abstract: str = "") -> LanguageVerdict:
        """Whether a candidate's own text supports its declared language (§10.7.1).

        **Title and abstract together**, exactly as §10.7.1 specifies. Either alone is worse:
        a title is often too short to measure and is the field OpenAlex falls back to when
        detecting, so checking only the title would re-run the same flawed measurement that
        produced the flag; an abstract alone is missing for a large share of records.

        **A sample too short to measure is admitted, not dropped**, and that direction is
        chosen rather than defaulted. §10.7.1's stated aim is to suppress false positives
        *"without dropping genuine Arabic results"*, and a short-abstract Arabic paper is
        exactly the genuine result a strict abstention would discard. The cost of the other
        direction is one mislabelled English record surviving into a result set where the
        reranker scores it against an Arabic query and it ranks last anyway.

        Only Arabic is verified against a ratio. A declared language this module has no
        script test for is returned unchecked rather than guessed at — an unverifiable claim
        is not a false one, and §10.7.1's mandate is specific to the two Arabic surfaces
        whose flags were measured and found noisy.
        """
        if language.strip().casefold().split("-")[0] != ARABIC_SUBTAG:
            return LanguageVerdict(verified=True, ratio=0.0, checked=False)

        sample = f"{title} {abstract}".strip()
        if letter_count(sample) < MINIMUM_SAMPLE_LETTERS:
            return LanguageVerdict(verified=True, ratio=0.0, checked=False)

        ratio = script_ratio(sample)
        return LanguageVerdict(verified=ratio >= self._arabic_ratio, ratio=ratio, checked=True)


__all__ = [
    "MINIMUM_SAMPLE_LETTERS",
    "LanguageVerdict",
    "LanguageVerifier",
    "letter_count",
    "script_ratio",
]
