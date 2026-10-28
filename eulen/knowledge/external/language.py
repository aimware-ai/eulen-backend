"""The language a candidate is actually written in, resolved from its own text (§10.7.1, C4).

**A candidate's language is a property of its text, not of the question that found it.** The
student's language decides what Eulen understands and how it answers; it does not decide what
language the strongest scholarship is written in. Most of it is English, so an Arabic question is
answered from English papers whenever those are the best evidence, and the answer — not the
retrieval — is what is written in the student's language. Nothing here may therefore drop a
candidate for being in a different language from the question.

**What this replaces, and why.** §10.7.1 originally *verified* a candidate's declared language and
dropped an Arabic-labelled candidate whose text was not Arabic. That check was built to suppress
false positives from the two Arabic-scoped surfaces, and both upstream flags really are noisy
(2026-08-21):

- **OpenAlex's `language` field is auto-detected** — `langdetect` over the abstract, or the title
  where there is no abstract. Both records sampled at random from `filter=language:ar` were English
  works ("ggplot2", and a 2006 paper on electrical impedance tomography).
- **DOAJ's article-level filter is the *journal's* declared language, not the article's.** The
  first article sampled from an Arabic-designated journal was written in Indonesian.

But the check could not tell a mislabelled English *work* from an English *work that was never
labelled*: PubMed and arXiv publish no per-record language, and Crossref and Springer omit it on
most records, so the providers stamped the turn's language onto them — and on an Arabic turn every
such English abstract failed a test it had no way to pass. The held-out evaluation measured what
that cost (`eval/papers/FREE_STACK_LANGUAGE_AGNOSTIC_PREREGISTRATION.md`): on Arabic questions
3 401 of 3 401 PubMed works, 177 of 177 arXiv works and 839 of 855 Crossref works were dropped, so
the English providers were structurally unable to contribute and every conclusion about their
value for Arabic questions was a conclusion about the gate.

**So the label is resolved, not policed.** `LanguageResolver.resolve` reads a candidate's own title
and abstract and returns the language they are written in. A wrong upstream label is corrected and
the candidate is kept; the corrected label is what selects the text-search configuration the
candidate is chunked and lexed under (`knowledge/text.py`), which is the one place a wrong label
still matters.

**Script, not a detection library.** The distinction that matters is Arabic script against Latin
script, and script is exact where a probabilistic detector would be another noisy flag stacked on
the first two. It does not tell English from Indonesian or Arabic from Persian, and does not need
to: a Latin-script text is labelled `en` and an Arabic-script one `ar`, and a text in any other
script keeps its declared label because there is nothing to correct it with.

**The ratio ignores everything that is not a letter, and that is what makes the threshold sane.**
A genuine Arabic abstract routinely carries Latin script — an English title beside the Arabic one,
transliterated names, a DOI, a formula, a citation — while an English text carries essentially no
Arabic. Counting digits, punctuation and whitespace would make the measurement mostly about
formatting. The threshold is configuration (`ARABIC_VERIFICATION_RATIO`, §33.1 item 8); this
module supplies the measurement.

**This module is `knowledge`'s, not just `external`'s.** §10.3.3's third quality gate is the same
script check over an ingested page, and Phase 9 calls `script_ratio` for it.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Final

from eulen.knowledge.text import ARABIC_SUBTAG

ENGLISH_SUBTAG: Final = "en"
"""The label a Latin-script text resolves to."""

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
be messy.
"""

_LATIN_BLOCKS: Final[tuple[tuple[int, int], ...]] = (
    (0x0041, 0x005A),  # Basic Latin, upper case
    (0x0061, 0x007A),  # Basic Latin, lower case
    (0x00C0, 0x024F),  # Latin-1 Supplement letters through Latin Extended-B
    (0x1E00, 0x1EFF),  # Latin Extended Additional
)
"""The Unicode blocks counted as Latin script — the letters an English label rests on.

**Narrower than `inference.tokens.LATIN_BLOCKS` on purpose.** That table also holds Latin
Extended-C and -D, because pricing a letter at the measured Latin end is the cheaper error
there; here a letter outside the table only lowers the Latin share, and a sample that falls
below `LATIN_MAJORITY` keeps its declared label rather than being relabelled — the
abstention this resolver already makes for any script it cannot judge. Those blocks hold
phonetic, Africanist and medievalist letters rather than the scholarly English this label
exists for, so widening the table would change only a sample made mostly of them — and
would turn that abstention into an English label. A ligature (`ﬁ`) or a fullwidth letter is
outside this table too, and costs the share only its own letters.
"""

MINIMUM_SAMPLE_LETTERS: Final = 12
"""The fewest letters a sample must hold before its ratio means anything.

A three-word title is not evidence: one transliterated author name would swing the ratio from one
to zero. Below this the resolver abstains and the declared label stands.
"""

LATIN_MAJORITY: Final = 0.5
"""The share of letters that must be Latin for a text that is not Arabic to be labelled English."""


def _in(codepoint: int, blocks: tuple[tuple[int, int], ...]) -> bool:
    return any(start <= codepoint <= end for start, end in blocks)


def script_ratio(text: str) -> float:
    """The share of `text`'s letters that are Arabic script.

    Letters only: `unicodedata.category` starting with `L` admits letters in every script
    and excludes digits, punctuation, symbols and whitespace. A DOI, a year and a set of
    parentheses say nothing about what language a passage is in, and counting them would
    make the measurement mostly about formatting.

    Returns `0.0` for text with no letters at all, which is the honest answer: a string of
    digits is not Arabic, and it is not English either.
    """
    return _share(text, _ARABIC_BLOCKS)


def latin_ratio(text: str) -> float:
    """The share of `text`'s letters that are Latin script, on the same terms as `script_ratio`."""
    return _share(text, _LATIN_BLOCKS)


def _share(text: str, blocks: tuple[tuple[int, int], ...]) -> float:
    """The share of `text`'s letters, in any script, that fall inside `blocks`."""
    inside = 0
    letters = 0
    for character in text:
        if not unicodedata.category(character).startswith("L"):
            continue
        letters += 1
        if _in(ord(character), blocks):
            inside += 1
    return inside / letters if letters else 0.0


def letter_count(text: str) -> int:
    """How many letters `text` holds, in any script."""
    return sum(1 for character in text if unicodedata.category(character).startswith("L"))


def primary(language: str) -> str:
    """A BCP-47 tag's primary subtag, lower-cased: `ar-JO` is `ar`."""
    return language.strip().casefold().split("-")[0]


@dataclass(frozen=True, slots=True)
class LanguageResolution:
    """The language a candidate's own text is written in, beside what it was declared as."""

    language: str
    """The label to use from here on: the text's own language where it could be measured, else the
    declared one."""

    declared: str
    """What the provider (or the turn, for a provider that says nothing) claimed."""

    ratio: float
    """The Arabic-script share of the sample's letters; `0.0` where nothing was measured."""

    checked: bool
    """Whether there was enough text in a script this module can name to measure at all.

    Separate from `language` deliberately: "we measured and it is Arabic", "we measured and it is
    English" and "there was not enough text to say" are three facts, and the third must not be
    mistaken for either of the others.
    """

    @property
    def relabelled(self) -> bool:
        """Whether resolving changed the label — the count worth watching per provider."""
        return primary(self.language) != primary(self.declared)


class LanguageResolver:
    """§10.7.1's language handling, with the threshold §33.1 item 8 tunes.

    Stateless apart from the threshold, so one instance serves every turn.
    """

    def __init__(self, *, arabic_ratio: float) -> None:
        self._arabic_ratio = arabic_ratio

    @property
    def arabic_ratio(self) -> float:
        """The share of letters that must be Arabic script for a text to be labelled Arabic."""
        return self._arabic_ratio

    def resolve(self, declared: str, *, title: str = "", abstract: str = "") -> LanguageResolution:
        """The language `title` and `abstract` are written in, or `declared` where they cannot say.

        **Title and abstract together.** Either alone is worse: a title is often too short to
        measure and is the field OpenAlex falls back to when detecting, so checking only the title
        would re-run the flawed measurement that produced the flag; an abstract alone is missing
        for a large share of records.

        **A sample too short to measure keeps its declared label**, and nothing is dropped
        either way. A text in neither Arabic nor Latin script (there is nothing to correct it
        with) does the same.
        """
        sample = f"{title} {abstract}".strip()
        if letter_count(sample) < MINIMUM_SAMPLE_LETTERS:
            return LanguageResolution(
                language=declared, declared=declared, ratio=0.0, checked=False
            )

        arabic = script_ratio(sample)
        if arabic >= self._arabic_ratio:
            return LanguageResolution(
                language=ARABIC_SUBTAG, declared=declared, ratio=arabic, checked=True
            )
        if latin_ratio(sample) >= LATIN_MAJORITY:
            return LanguageResolution(
                language=ENGLISH_SUBTAG, declared=declared, ratio=arabic, checked=True
            )
        return LanguageResolution(language=declared, declared=declared, ratio=arabic, checked=False)

    def detect(self, text: str) -> str | None:
        """The language a student's own message is written in, or `None` where it cannot be told.

        Deterministic and free: the same script measurement, with no model in the loop. A message
        too short to measure returns `None`, and the caller keeps whatever it already knew.
        """
        resolution = self.resolve("", abstract=text)
        return resolution.language if resolution.checked else None


__all__ = [
    "ENGLISH_SUBTAG",
    "LATIN_MAJORITY",
    "MINIMUM_SAMPLE_LETTERS",
    "LanguageResolution",
    "LanguageResolver",
    "latin_ratio",
    "letter_count",
    "primary",
    "script_ratio",
]
