"""Which paper an uploaded PDF holds, told from its own opening pages (§32.167).

Two things have to agree before a student's file is taken for a retracted paper, because either
alone is often another paper's. `stated_dois` reads every DOI the opening pages print: a comment
prints the DOI of what it comments on, and a review those of its references. `is_headed` asks
whether one paper's title stands over the file: a retraction notice has the paper's title within
its own, and a reference has it among authors and a year.

Nothing here asks anybody anything. It compares text Eulen extracted with text it has stored.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from typing import Final
from urllib.parse import quote

from eulen.knowledge.external.works import paper_at

OPENING_PAGES: Final = 2
"""How many pages are read: a library or a repository puts a sheet of its own before the first."""

MAX_STATED: Final = 100
"""The most readings of DOIs kept of one file, the first it prints. The opening pages of a paper
print one or two DOIs, each read in a few ways, and a reading list as many as it has room for."""

MIN_TITLE: Final = 20
"""The fewest letters and digits a title needs to tell one work from another. `Book reviews`,
`Editorial` and `Letter to the editor` are the titles of thousands."""

TITLE_BLOCKS: Final = 4
"""Over how many blocks a page may break one title."""

_INVISIBLE: Final = re.compile(r"[\u00ad\u0640\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
_DOI: Final = re.compile(r"10\.\d{4,9}/\s?([^\s\"<>“”«»]+)(?:\s+([^\s\"<>“”«»]+))?")
"""A DOI as a page prints it, and the word after it, which is its rest where a line ended in it."""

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

_NOTICES: Final = frozenset(
    {
        "correction",
        "corrigendum",
        "erratum",
        "expressionofconcern",
        "noticeofretraction",
        "retraction",
        "retractionnote",
        "retractionnotice",
        "retractionstatement",
        "statementofretraction",
        "withdrawalnotice",
    }
)
"""The headings, as `_key` has them, of what is published about a paper and is not the paper. Some
publishers put the paper's title alone under one."""

_NOTICE: Final = re.compile(
    r"^\W*(?:retraction|withdrawal|correction|corrigendum|erratum|expression\s+of\s+concern)"
    r"(?:\s+(?:note|notice|statement|to)\b|\s*[:\-–—])",
    re.IGNORECASE,
)
"""How the title of such a text opens. A source may flag the notice of a retraction as well as the
paper, and a student who keeps the notice has not kept a retracted paper."""

_ABOUT: Final = re.compile(
    r"(?:retraction|withdrawal|correction|corrigendum|erratum|expressionofconcern|comment"
    r"|commentary|reply|response|review)(?:note|notice|statement)?(?:to|of|on|for)?$"
)
"""What the title of such a text, or of a comment, has just before the paper's, as `_key` has it."""

_BYLINE: Final = re.compile(
    r"\W*((?:[^\W\d_][\w.'’-]*\s+){1,5}?[^\W\d_][\w.'’-]*?)\s?\d{1,2}(?:\s*,\s*\d{1,2})*(?!\d)"
    r"[\s*†‡§]*(?:[,&·;|]\s*)?(?=[^\W\d_]|$)"
)
"""An author with the numbers of their affiliations, and the next or nothing after: `V. V. Zharkova
1 , S. J. Shepherd 2`. Not the journal, volume and pages of a reference."""


def stated_dois(texts: Iterable[str]) -> list[str]:
    """Every DOI these texts print, in the order they print them, read in each way it can be.

    A page does not say where a DOI ends. A line may have broken it, a sentence's full stop may
    follow it, and a link may go on after it (`works.paper_at`). A wrong reading is harmless: it
    would have to be a retracted paper's DOI, under that paper's title (`is_headed`).
    """
    found: dict[str, None] = {}
    for text in texts:
        for match in _DOI.finditer(unicodedata.normalize("NFKC", _INVISIBLE.sub("", text))):
            prefix = match[0].partition("/")[0]
            parts = [match[1]]
            if match[2] is not None and _BROKEN.search(match[1]):
                parts = [match[1] + match[2], match[1]]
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


def blocks_of(text: str) -> list[str]:
    """`text`, as ingestion stores it, in the blocks its page had."""
    return re.split(r"\n\s*\n", text)


def is_headed(blocks: Sequence[str], title: str) -> bool:
    """Whether `title` stands by itself over the text these `blocks` open with.

    **By itself**, from the start of a block: whatever is before it, a name, a year, `Comment on`,
    makes the block another text that mentions the paper. Only a label a publisher gives a
    retracted work may stand there, and only a note's number or the authors after it. Nothing is
    headed by a title too short to tell works apart, nor is a notice about a paper the paper.

    Compared by letters and digits alone, so that case, accents, ligatures, punctuation, spacing
    and a word broken at a line's end do not count, in Arabic as in English.
    """
    plain = _INVISIBLE.sub("", title)
    if _NOTICE.match(plain):
        return False
    wanted = _key(_LABEL.sub("", _RECORD_LABEL.sub("", plain)))
    if len(wanted) < MIN_TITLE:
        return False
    texts = [_LABEL.sub("", _INVISIBLE.sub("", block)) for block in blocks]
    keys = [_key(text) for text in texts]
    before = (key.partition(wanted)[0] for key in keys if wanted in key)
    if not _NOTICES.isdisjoint(keys) or any(map(_ABOUT.search, before)):
        return False
    return any(_opens(texts[at : at + TITLE_BLOCKS], wanted) for at in range(len(texts)))


def _opens(texts: Sequence[str], wanted: str) -> bool:
    """Whether `texts` read on from one to the next are `wanted`, and then nothing or a byline."""
    for text in texts:
        key = _key(text)
        if not wanted.startswith(key):
            return key.startswith(wanted) and _is_byline(_past(text, len(wanted)))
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
    """Whether `rest`, what follows a title in its block, is the number of a note or the authors."""
    if re.fullmatch(r"\W*\d{1,2}\W*", rest):
        return True
    named = _BYLINE.match(rest)
    if named is None:
        return False
    *given, surname = named[1].split()
    # Names, and between them at most the small words some have (`de la`), not a sentence.
    return not surname.islower() and not any(word.islower() and len(word) > 3 for word in given)


def _key(text: str) -> str:
    """`text` as its letters and digits alone, without their case and accents."""
    return "".join(filter(str.isalnum, unicodedata.normalize("NFKD", text).casefold()))


__all__ = ["OPENING_PAGES", "blocks_of", "is_headed", "stated_dois"]
