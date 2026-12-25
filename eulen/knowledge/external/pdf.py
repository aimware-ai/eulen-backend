"""Reading a PDF's text layer locally, and saying when that is not enough (§10.9, §32.82).

**The paid parser read four pages.** A PDF fetched by the cheap rung used to go to Firecrawl's
PDF parser, which bills a credit per page on top of the scrape — so `firecrawl_pdf_max_pages`
was set to 4, and a sixty-page set of lecture notes reached the model as its first four pages
(about 10,000 characters) after a vendor round trip. Seventeen real PDFs were measured: every one
had a text layer, PDFium (already a dependency, and the renderer the ingestion pipeline uses)
read it at 1–8 ms a page, and 40,000 characters, about sixteen pages and four times what the
parser ever saw, take well under a second.

**When the text layer is not good enough, the paid parser still reads it.** `read_text_layer`
returns a verdict and not only text: a scanned document has pages with no text, a document with
a broken font map has text that is letters and no words, and a text-layer PDF in Arabic is the
case below. Anything short of "most pages read as language" is `complete=False`, and the ladder
climbs to the hosted parser (which can OCR) exactly as it did before, keeping what was read as
the fallback if that rung is refused or fails.

**Arabic is read in two readers and kept only where they agree.** PDFium returns an Arabic
line in visual order — the words of the line reversed — so *"المتطلبات الأكاديمية للمقرر
الدراسي"* comes out as *"الدراسي للمقرر األكاديمية المتطلبات"*: every word is intact and the
sentence is backwards, which a word-level check cannot see and a student reading the passage
cannot miss. `pypdf` orders Arabic lines logically (measured on the modern Arabic PDFs in the
sample) but mangles the text layers that a scanner's OCR left behind, and is five to ten times
slower. So an Arabic page is read by both, `pypdf`'s order is used where the two agree on the
words (`AGREEMENT_FLOOR`), and a page where they do not is a page this module will not vouch
for. A document of which too few pages are vouched for is `complete=False`. Numbers are kept
the way round PDFium has them (`_numbers_as_printed`): `pypdf` takes an Arabic digit for a
right-to-left letter, so the year 2005 in Arabic digits comes out of it as 5002.

**A text layer can be text and not language.** A font with no usable `/ToUnicode` map yields
letters that look like words and are not (measured: an Arabic educational-psychology syllabus
whose body decodes to Arabic letters and no Arabic words). A page of at least sixty words must
have at least one word in a hundred drawn from the language's commonest function words; clean
English runs at 18–31%, clean Arabic at 2–14%, and that page runs at none.

**Bounds**, because this parses a file somebody else chose. The caller caps the bytes
(`FetchPolicy.pdf_max_bytes`), and reading stops between pages at `MAXIMUM_CHARACTERS` and at
`BUDGET_SECONDS`. Nothing here can stop PDFium inside a page, and a page of a few kilobytes can
unpack into gigabytes, so the ladder reads a PDF where it reads markup: in a child process with a
deadline and a memory limit (`reader.MarkupReader`). PDF text can contain zero-width and
bidirectional-control characters exactly as a page can, which `boundary` strips from every document
alike; text a PDF renders invisibly (white on white, or an OCR layer) is indistinguishable from
visible text in the text layer, and is untrusted data like everything else this package returns.
"""

from __future__ import annotations

import io
import logging
import re
import statistics
import time
import unicodedata
from collections import Counter
from contextlib import closing, suppress
from dataclasses import dataclass
from itertools import zip_longest
from typing import Final

from eulen.knowledge.ingestion.branch import (
    MINIMUM_CHARACTERS_PER_PAGE,
    REPLACEMENT_CHARACTER,
    REPLACEMENT_RATIO_CEILING,
)
from eulen.knowledge.pdfium import PDFIUM_LOCK

logger = logging.getLogger(__name__)

MAXIMUM_CHARACTERS: Final = 40_000
"""The most text one PDF contributes: about sixteen pages, and about thirty chunks.

Not the whole of a long book, on purpose. Every chunk of every document a search reads is a
`corpus_chunks` row and a candidate for the reranker, so a PDF is bounded in the same range as
the longest web articles measured (25,000 characters). The cap is on text, not pages, so a deck
of near-empty slides is read further than a dense paper, and it is query-independent because
the cache that stores the document is shared between students."""

MAXIMUM_PAGES: Final = 120
"""The most pages examined for text, however sparse; a bound on work, not on content."""

BUDGET_SECONDS: Final = 4.0
"""The wall-clock budget for the whole read, checked between pages. The reading phase of a
search is a few seconds inside an eight-second descent, and a PDF that cannot be read in four is
better handed on."""

BAD_PAGE_CEILING: Final = 0.5
"""The share of examined pages that may be empty, garbled, implausible as language or
unvouched-for before the document is `complete=False`: a majority. The hosted parser reads four
pages, so climbing to it for a document that is mostly readable buys at most four pages in
exchange for a vendor round trip and their credits; it is for the document that is mostly a
scan."""

EMPTY_PAGE_CHARACTERS: Final = 20
"""Fewer characters than this and a page has no text layer worth the name: a scanned page, a
full-page figure. (The ingestion triage's 100-character floor is a *branch* threshold for a
whole upload; a slide with a title and nothing else is a page of a deck, not a scan.)"""

AGREEMENT_FLOOR: Final = 0.75
"""The share of one reader's words the other must also have for an Arabic page to be vouched
for. Measured on eight Arabic PDFs: 0.79–1.00 on 31 of 32 born-digital pages (the other 0.67),
and 0.33–0.73 on the pages of a scanned book whose OCR layer one reader orders differently."""

PLAUSIBLE_PAGE_WORDS: Final = 60
"""Below this many words a page is too short to judge as language (a title page, a heading)."""

FUNCTION_WORD_FLOOR: Final = 0.01
"""The share of a page's words that must be function words for it to read as language."""

_ENGLISH_FUNCTION_WORDS: Final = frozenset(
    [
        "the",
        "of",
        "and",
        "to",
        "in",
        "is",
        "for",
        "that",
        "with",
        "as",
        "are",
        "on",
        "by",
        "this",
        "be",
        "or",
        "from",
        "an",
        "at",
        "it",
        "not",
        "which",
        "can",
        "was",
        "has",
        "have",
        "been",
        "were",
        "their",
        "these",
        "will",
        "also",
    ]
)
_ARABIC_FUNCTION_WORDS: Final = frozenset(
    [
        "في",
        "من",
        "على",
        "إلى",
        "التي",
        "الذي",
        "هذا",
        "هذه",
        "أن",
        "ما",
        "عن",
        "مع",
        "كان",
        "لا",
        "هو",
        "هي",
        "الى",
        "او",
        "كل",
        "بين",
        "تم",
        "قد",
        "لم",
        "ذلك",
        "كما",
        "حيث",
        "عند",
        "بعد",
    ]
)
_FUNCTION_WORDS: Final = _ENGLISH_FUNCTION_WORDS | _ARABIC_FUNCTION_WORDS


def _character_class(*ranges: tuple[int, int]) -> re.Pattern[str]:
    """A character class from code-point ranges, so the source holds numbers a reviewer can
    read and not invisible characters they cannot."""
    return re.compile("[" + "".join(f"{chr(low)}-{chr(high)}" for low, high in ranges) + "]")


_WORD: Final = re.compile(r"[^\W\d_]{2,}")
_ARABIC_LETTER: Final = _character_class((0x0600, 0x06FF), (0x0750, 0x077F), (0x08A0, 0x08FF))
_FOLDED_BLOCKS: Final = _character_class((0xFB00, 0xFB06), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF))
"""Latin ligatures and Arabic presentation forms, which a PDF's text layer often holds instead of
the letters: stored that way they would never match a student's query or a model's quotation
(`text.comparable` is NFC on purpose, so it will not fold them later)."""
_ARABIC_NUMBER: Final = re.compile(
    r"[\u0660-\u0669\u06f0-\u06f9]"
    r"(?:[\u0660-\u0669\u06f0-\u06f9.,/:\u066b\u066c]*[\u0660-\u0669\u06f0-\u06f9])?"
)
"""A number in Arabic digits, with the separators inside it: a decimal, a date, a time."""
_TITLE_REJECT: Final = re.compile(
    r"^(untitled|microsoft word.*|.*\.(docx?|pdf|tex|indd|pptx?|rtf|odt))$", re.IGNORECASE
)
_SENTENCE_END: Final = ".!?:؟…"


@dataclass(frozen=True, slots=True)
class TextLayer:
    """What a PDF's text layer yielded, and whether it can be relied on."""

    text: str
    title: str | None
    pages: int
    """The document's page count."""
    examined: int
    """How many pages were read."""
    vouched: int
    """How many of those pages read as language."""
    truncated: bool
    """Whether reading stopped at `MAXIMUM_CHARACTERS`, the page bound or the time budget."""

    @property
    def complete(self) -> bool:
        """Whether enough of the document read as language for the paid parser to be unneeded."""
        if self.examined == 0 or len(self.text) < MINIMUM_CHARACTERS_PER_PAGE:
            return False
        return (self.examined - self.vouched) / self.examined <= BAD_PAGE_CEILING


def _fold(text: str) -> str:
    return _FOLDED_BLOCKS.sub(lambda m: unicodedata.normalize("NFKC", m.group()), text)


def _words(text: str) -> list[str]:
    return _WORD.findall(_fold(text).casefold())


def _is_arabic(text: str) -> bool:
    letters = sum(len(word) for word in _words(text))
    return letters > 0 and len(_ARABIC_LETTER.findall(_fold(text))) > 0.3 * letters


def _agreement(reference: str, other: str) -> float:
    """The share of `reference`'s words that `other` also has, counting repeats."""
    have = Counter(_words(other))
    ours = Counter(_words(reference))
    total = sum(ours.values())
    if not total:
        return 0.0
    return sum(min(count, have[word]) for word, count in ours.items()) / total


def _numbers_as_printed(logical: str, raw: str) -> str:
    """`logical`, with its Arabic numbers the way round `raw` has them.

    `pypdf` turns every one of them round or none, so one number that is on the page only in
    reverse says it of all, 12 and 21 on the same page included. A number `raw` has neither way
    round is left as it is."""
    printed = frozenset(_ARABIC_NUMBER.findall(raw))
    numbers = _ARABIC_NUMBER.findall(logical)
    if not any(number not in printed and number[::-1] in printed for number in numbers):
        return logical
    return _ARABIC_NUMBER.sub(
        lambda found: found[0][::-1] if found[0][::-1] in printed else found[0], logical
    )


def _reads_as_language(text: str) -> bool:
    words = _words(text)
    if len(words) < PLAUSIBLE_PAGE_WORDS:
        return True
    return sum(1 for word in words if word in _FUNCTION_WORDS) / len(words) >= FUNCTION_WORD_FLOOR


def _garbled(text: str) -> bool:
    return bool(text) and text.count(REPLACEMENT_CHARACTER) / len(text) >= REPLACEMENT_RATIO_CEILING


def _paragraphs(page: str) -> str:
    """A page's lines as paragraphs: lines joined with a space, a hyphen at a line end
    rejoined, and a paragraph break after a line that ends a sentence and is clearly shorter
    than the page's lines, which is how a paragraph ends in typeset text."""
    lines = [line.strip() for line in re.split(r"\r?\n", page) if line.strip()]
    if not lines:
        return ""
    typical = statistics.median(len(line) for line in lines)
    out: list[str] = []
    for line, following in zip_longest(lines, lines[1:]):
        if following is None:
            out.append(line)
        elif line[-1] in _SENTENCE_END and len(line) < 0.7 * typical:
            out.append(f"{line}\n\n")
        elif line[-1] == "-" and following[0].islower():
            out.append(line[:-1])
        else:
            out.append(f"{line} ")
    return "".join(out)


def _title(metadata: str | None, first_page: str | None) -> str | None:
    """The document's own title, or `None` (the citation then names the URL, which is honest).

    The metadata title where it is one; otherwise the first line of the first page that was
    vouched for *in logical order*, if it is short, has more than one word and is not a
    sentence. Never the first line of PDFium's raw text, which for Arabic is backwards."""
    candidate = (metadata or "").strip()
    if 4 <= len(candidate) <= 300 and not _TITLE_REJECT.match(candidate):
        return " ".join(candidate.split())
    for line in (first_page or "").splitlines():
        line = line.strip()
        if not line:
            continue
        words = line.split()
        if 8 <= len(line) <= 120 and len(words) >= 2 and line[-1] not in _SENTENCE_END:
            return " ".join(words)
        break
    return None


def _read_with_pdfium(data: bytes, started: float) -> tuple[list[str], int, str | None] | None:
    """Every page's text from PDFium, the document's page count and its metadata title, or
    `None` where PDFium cannot open the file. A page it cannot load is a page with no text.
    Under the lock, and between pages it stops at the character bound and at half the budget."""
    import pypdfium2 as pdfium

    with PDFIUM_LOCK:
        try:
            document = pdfium.PdfDocument(data)
        except Exception:
            return None
        try:
            pages: list[str] = []
            characters = 0
            count = len(document)
            for index in range(min(count, MAXIMUM_PAGES)):
                text = ""
                with (
                    suppress(pdfium.PdfiumError),
                    closing(document[index]) as page,
                    closing(page.get_textpage()) as text_page,
                ):
                    # U+FFFE is PDFium's mark for a hyphen that breaks a word at a line end.
                    text = text_page.get_text_range().replace("\ufffe", "-\n")
                pages.append(text)
                characters += len(text)
                if characters >= MAXIMUM_CHARACTERS * 1.5:
                    break
                if time.monotonic() - started > BUDGET_SECONDS / 2:
                    break
            metadata = document.get_metadata_dict().get("Title")
            return pages, count, metadata
        finally:
            document.close()


def read_text_layer(data: bytes) -> TextLayer | None:
    """The text layer of a PDF, or `None` where the file cannot be opened at all.

    CPU-bound, and unbounded inside a page: call it through `reader.MarkupReader`.
    """
    started = time.monotonic()
    read = _read_with_pdfium(data, started)
    if read is None:
        return None
    raw_pages, count, metadata = read

    reader = None
    chosen: list[str | None] = []
    for index, raw in enumerate(raw_pages):
        raw = _fold(raw)
        if _garbled(raw) or len(raw.strip()) < EMPTY_PAGE_CHARACTERS:
            chosen.append(None)
            continue
        text: str | None = raw
        if _is_arabic(raw):
            text = None
            if time.monotonic() - started < BUDGET_SECONDS:
                reader = reader or _open_pypdf(data)
                logical = _pypdf_page(reader, index)
                if logical is not None and _agreement(raw, logical) >= AGREEMENT_FLOOR:
                    text = _numbers_as_printed(_fold(logical), raw)
        chosen.append(text if text is not None and _reads_as_language(text) else None)

    kept: list[str] = []
    characters = 0
    vouched = 0
    examined = 0
    truncated = len(raw_pages) < count
    for page in chosen:
        examined += 1
        if page is not None:
            vouched += 1
            paragraphs = _paragraphs(page)
            kept.append(paragraphs)
            characters += len(paragraphs)
            if characters >= MAXIMUM_CHARACTERS:
                truncated = truncated or examined < len(chosen)
                break
    text = "\n\n".join(kept)[:MAXIMUM_CHARACTERS].strip()
    first = next((page for page in chosen if page is not None), None)
    return TextLayer(
        text=text,
        title=_title(metadata, first),
        pages=count,
        examined=examined,
        vouched=vouched,
        truncated=truncated,
    )


def _open_pypdf(data: bytes) -> object | None:
    import pypdf

    try:
        return pypdf.PdfReader(io.BytesIO(data), strict=False)
    except Exception:
        return None


def _pypdf_page(reader: object | None, index: int) -> str | None:
    if reader is None:
        return None
    try:
        return str(reader.pages[index].extract_text() or "")  # type: ignore[attr-defined]
    except Exception:
        return None


__all__ = [
    "AGREEMENT_FLOOR",
    "BUDGET_SECONDS",
    "MAXIMUM_CHARACTERS",
    "TextLayer",
    "read_text_layer",
]
