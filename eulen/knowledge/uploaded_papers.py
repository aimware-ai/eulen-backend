"""Which paper an uploaded PDF holds, told from its own opening pages (§32.167).

Two things have to agree before a student's file is taken for a retracted paper, because either
alone is often another paper's. `stated_dois` reads every DOI the opening pages print, and
`states_only` asks whether they are one work's: a comment prints the DOI of what it comments on
beside its own, and a reading list those of all it lists. `Opening.is_headed_by` asks whether the
paper's title stands over the file with nothing above it that says the file is about the paper.

**Silence is the safe mistake.** A retracted paper that says nothing is where every file was before
this; a sound handout called retracted is a false statement about a student's own work. Each rule
here prefers the first.

Nothing here asks anybody anything. It compares text Eulen extracted with text it has stored. **What
it reads is a stranger's, and is bounded before it is worked on**: a kilobyte of PDF unpacks to
megabytes of text.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from typing import Final
from urllib.parse import quote

from eulen.knowledge.external.credibility import NAME_LENGTH
from eulen.knowledge.external.works import paper_at

OPENING_PAGES: Final = 2
"""How many pages are read: a library or a repository puts a sheet of its own before the first."""

PAGE_CHARACTERS: Final = 50_000
"""How much of a page is read for DOIs. A full page of a journal holds under ten thousand."""

OPENING_CHARACTERS: Final = 6_000
"""How much of a page is read for a title and what follows it."""

MAX_STATED: Final = 20
"""The most readings of DOIs kept of one file, the first it prints. A paper prints its own, read in
a few ways; a file that prints more is not one paper's (`states_only`)."""

MIN_TITLE: Final = 20
"""The fewest letters and digits a title needs to tell one work from another. `Book reviews`,
`Editorial` and `Letter to the editor` are the titles of thousands."""

TITLE_BLOCKS: Final = 4
"""Over how many blocks a page may break one title."""

TOP_BLOCKS: Final = 30
"""Among how many of a page's first blocks its title begins. Some journals set a column of dates,
editors and addresses beside it, which is read before it: 20 blocks in the longest measured."""

PROSE_BLOCK: Final = 200
"""The fewest characters of a block that is a paragraph, not an entry, a name or an address."""

MIN_PROSE: Final = 600
"""The fewest characters of paragraphs the opening pages of a paper hold, its abstract alone being
more. The entries of a reading list or a table of contents are none."""

_INVISIBLE: Final = re.compile(r"[\u00ad\u0640\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
_IN_DOI: Final = r"[^\s\"<>“”«»\x00-\x1f\x7f-\x9f\ud800-\udfff]"
"""What a printed DOI is made of. Neither a control character nor half of a surrogate pair, which a
broken font gives: no DOI has one, and the second cannot be written down at all."""

_DOI: Final = re.compile(
    rf"(?=(10\.\d{{4,9}})/\s?({_IN_DOI}{{1,{NAME_LENGTH}}})(?:\s+({_IN_DOI}{{1,{NAME_LENGTH}}}))?)"
)
"""A DOI as a page prints it, and the word after it, which is its rest where a line ended in it.
Neither is longer than any DOI that is kept (`credibility.normalise_doi`). Looked ahead at and not
taken, so that the next one is found in that word, and where nothing parts it from this."""

_BROKEN: Final = re.compile(r"[-./_:]$")
"""How a DOI's first part ends where a line was broken in it: at a mark, as a typesetter does."""

_CLOSING: Final = " .,;:!?'’،؛…*†‡-–"
"""What stands after a DOI in a sentence and is no part of it."""

_LABEL: Final = re.compile(
    r"^\W*(?:retracted|withdrawn)(?:\s+(?:article|chapter|paper))?(?:\s+on\s+[\w\s,]{6,25})?"
    r"\s*[:\]\-–—]\W*",
    re.IGNORECASE,
)
"""What a publisher writes before the title of a work once it is retracted, on its pages and in its
record: `RETRACTED ARTICLE: `, `[Retracted] `, `WITHDRAWN: `. Never `Retraction: `, which is a
notice about it."""

_RECORD_LABEL: Final = re.compile(r"^\W*notice\s+of\s+retraction\s*[:\-–—]\W*", re.IGNORECASE)
"""What some publishers write before it in the work's record alone."""

_ABOUT: Final = re.compile(
    r"(?:(?:the|an?|authors?|publishers?|editors?|editorial|open|formal|notice|statement|of) )*"
    r"(?:retraction|withdrawal|removal|correction|corrigend|errat|addend|expression of concern"
    r"|concern|comment|repl(?:y|ies)\b|respon[sd]|rebuttal|letter|refers to|regarding|re\b"
    r"|reviewer|referee|peer review|review (?:of|on)\b|critique|critical|appraisal|discussion"
    r"|summary|notes?\b|notice\b|editorial|reading|references|bibliograph|(?:table of )?contents"
    r"|index\b|in this issue|syllabus|handout|week\b|lecture|seminar|journal club|assignment)"
    r"|(?:و?ال)?(?:تعليق|تعقيب|رد(?:ود|ا)?\b|تصحيح|تصويب|استدراك|سحب|اشعار|تنويه|ملاحظ|مراجع"
    r"|تحكيم|تقرير|نقد|عرض\b|مناقش|رسالة الى|خطاب|قايمة|قراء|محتويات|فهرس|اسبوع|محاضر)"
)
"""How a block opens, as `_words` has it, that says the text under it is about a paper, or lists
several: a comment, a notice, a review, a reading list. `REVIEW` and `ORIGINAL ARTICLE` alone are
what a journal prints over a paper of its own."""

_BYLINE: Final = re.compile(
    r"\W*((?:[^\W\d_][\w.'’-]*\s+){1,5}?[^\W\d_][\w.'’-]*?)\s?\d{1,2}(?:\s*,\s*\d{1,2})*(?!\d)"
    r"[\s*†‡§]*(?:[,&·;|]\s*)?(?=[^\W\d_]|$)"
)
"""An author with the numbers of their affiliations, and the next or nothing after: `V. V. Zharkova
1 , S. J. Shepherd 2`. Not the journal, volume and pages of a reference."""


def stated_dois(pages: Iterable[str]) -> list[str]:
    """Every DOI these pages print, in the order they print them, read in each way it can be.

    A page does not say where a DOI ends. A line may have broken it, a sentence's full stop may
    follow it, and a link may go on after it (`works.paper_at`). A wrong reading is harmless: it
    would have to be a retracted paper's DOI, under that paper's title (`Opening.is_headed_by`).
    """
    found: dict[str, None] = {}
    for page in pages:
        # Cut again once it is unfolded: one character can stand for eighteen.
        text = unicodedata.normalize("NFKC", _INVISIBLE.sub("", page[:PAGE_CHARACTERS]))
        for match in _DOI.finditer(text[:PAGE_CHARACTERS]):
            prefix, first, then = match.groups()
            parts = [first]
            if then is not None and _BROKEN.search(first):
                parts = [first + then, first]
            for part in parts:
                for end in (part, part.partition("(")[0]):
                    printed = f"{prefix}/{_closed(end)}"
                    for reading in paper_at(f"https://doi.org/{quote(printed)}"):
                        if reading.doi is not None:
                            found.setdefault(reading.doi)
            if len(found) >= MAX_STATED:
                return [*found][:MAX_STATED]
    return [*found]


def _closed(doi: str) -> str:
    """`doi` without the marks that follow it, and without a bracket it did not open."""
    while True:
        doi = doi.rstrip(_CLOSING)
        opened = {")": "(", "]": "[", "}": "{"}.get(doi[-1:])
        if opened is None or doi.count(opened) >= doi.count(doi[-1]):
            return doi
        doi = doi[:-1]


def states_only(stated: Iterable[str], doi: str) -> bool:
    """Whether every one of these readings (`stated_dois`) can be of `doi`, so that the pages print
    no other work's: each is the beginning of the other."""
    return all(each.startswith(doi) or doi.startswith(each) for each in stated)


class Opening:
    """What the opening pages of a file hold, made ready once to be compared with any title."""

    def __init__(self, pages: Sequence[str]) -> None:
        blocks = [
            [block for block in re.split(r"\n\s*\n", page[:OPENING_CHARACTERS]) if block.strip()]
            for page in pages
        ]
        prose = sum(len(block) for page in blocks for block in page if len(block) >= PROSE_BLOCK)
        self._tops: list[list[tuple[str, str]]] = []
        """Of each page whose title may be a paper's, its first blocks and the key of each."""
        if prose < MIN_PROSE:
            return
        for page in blocks:
            texts = [_LABEL.sub("", _INVISIBLE.sub("", block)) for block in page[:TOP_BLOCKS]]
            self._tops.append([(text, _key(text)) for text in texts])

    def is_headed_by(self, title: str) -> bool:
        """Whether `title` stands by itself over the text, and nothing above it says that the text
        is about the paper (`_ABOUT`).

        **By itself**, from the start of a block to its end: whatever is before it, a name, a year,
        `Comment on`, makes the block another text that mentions the paper, and a number after it
        the entry of a list. Only a label a publisher gives a retracted work may stand there, and
        only the authors after it. Nothing is headed by a title too short to tell works apart, nor
        is a notice about a paper the paper.

        Compared by letters and digits alone, so that case, accents, ligatures, punctuation,
        spacing and a word broken at a line's end do not count, in Arabic as in English.
        """
        plain = _RECORD_LABEL.sub("", _INVISIBLE.sub("", title))
        wanted = _key(_LABEL.sub("", plain))
        if len(wanted) < MIN_TITLE or _ABOUT.match(_words(plain)):
            return False
        for top in self._tops:
            for at, (text, _) in enumerate(top):
                if _opens(top[at : at + TITLE_BLOCKS], wanted):
                    return not (at and top[at - 1][0].rstrip().endswith(":"))
                if _ABOUT.match(_words(text)):
                    return False
        return False


def _opens(blocks: Sequence[tuple[str, str]], wanted: str) -> bool:
    """Whether `blocks` read on from one to the next are `wanted`, and then nothing, the authors or
    a publisher's label, which the reader may find after the title it is printed over."""
    for text, key in blocks:
        if not key:
            return False
        if not wanted.startswith(key):
            return key.startswith(wanted) and (
                key[len(wanted) :] in ("retracted", "retractedarticle")
                or _is_byline(_past(text, len(wanted)))
            )
        wanted = wanted[len(key) :]
        if not wanted:
            return True
    return False


def _past(text: str, length: int) -> str:
    """What is left of `text` after the characters that give the first `length` of its key."""
    at = 0
    while length > 0:
        length -= len(_key(text[at]))
        at += 1
    return text[at:]


def _is_byline(rest: str) -> bool:
    """Whether `rest`, what follows a title in its block, is the authors."""
    named = _BYLINE.match(rest[:200])
    if named is None:
        return False
    *given, surname = named[1].split()
    # Names, and between them at most the small words some have (`de la`), not a sentence.
    return not surname.islower() and not any(word.islower() and len(word) > 3 for word in given)


def _key(text: str) -> str:
    """`text` as its letters and digits alone, without their case and accents."""
    return "".join(filter(str.isalnum, unicodedata.normalize("NFKD", text).casefold()))


def _words(text: str) -> str:
    """The first words of `text`, each as `_key` has it: what a heading opens with."""
    return " ".join(filter(None, map(_key, text[:200].split())))


__all__ = [
    "OPENING_CHARACTERS",
    "OPENING_PAGES",
    "PAGE_CHARACTERS",
    "Opening",
    "stated_dois",
    "states_only",
]
