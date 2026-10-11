"""The born-digital versus scanned branch, taken before any OCR second is spent (§10.3.2,
§10.3.3 gate 1, §32.37).

**`AIMWARE_CONCEPT.md` §4.3.1 describes the pipeline linearly — scan, OCR, clean, chunk —
and the branch is what that description omits.** A born-digital PDF already carries its
text, exactly, at no inference cost; spending VLM compute on it is pure waste, and at the
scale of a whole scanned corpus it is the largest single item on §18.9's platform-cost
register. So the pipeline asks one question first: does this file carry a usable text
layer?

**"Usable" is five near-free signals, not one** (§10.3.3 gate 1), because each of them is
true on its own for a document that is not what it looks like:

- **Replacement-character ratio.** A text layer that exists and is broken — a bad
  `/ToUnicode` CMap decodes every glyph to U+FFFD. §10.3.3 routes at `>= 0.3`.
- **Characters per page.** A scan with a thin OCR layer somebody else added, or a page that
  is genuinely an image.
- **Glyph coverage against the declared script.** The Arabic case, and the reason this is
  not an English-only heuristic: a page declared `ar` whose text layer decodes to Latin
  punctuation is garbage that a character count reads as content.
- **Image area ratio.** A page that is one full-bleed photograph with a caption — plenty of
  characters, none of them the page.
- **Tagged structure.** A tagged PDF is authored rather than scanned. A positive signal,
  never a negative one: most born-digital PDFs are untagged.

**The measurement is taken through `docling-parse`, the backend `docling` itself reads a
PDF's text layer with** (§27's primary structural parser). That is not an incidental choice:
a branch that measures with a different library than the parser it gates will eventually
disagree with it, and when it does, the disagreement is invisible — a page the parser could
have read exactly is paid for twice, in OCR money and in OCR error. Nothing here extracts
text *for retrieval*: it counts characters, measures image area and reads glyph coverage to
decide which engine gets the document. `pypdf` reads the catalog for the tagged-structure
flag, which is object-level manipulation and likewise not its text extraction (§27's own
emphasis).

**The triage publishes its own precision and recall** (§10.3.3), and `quality.score_triage`
is where. That ratio *is* the ingestion cost model: a triage running at 42% precision means
over half its expensive backend calls are provably wasted, and a number nobody measures is
a cost nobody can argue about.

**A page routed to OCR is not a page discarded.** The branch decides which engine reads a
page; §10.3.3's flag-rather-than-delete discipline decides what happens to what comes back.
"""

from __future__ import annotations

import io
import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import Final

from eulen.knowledge.text import ARABIC_LETTER, ARABIC_SUBTAG, LETTER

logger = logging.getLogger(__name__)

REPLACEMENT_CHARACTER: Final = "�"

REPLACEMENT_RATIO_CEILING: Final = 0.3
"""§10.3.3's stated threshold: at or above this share of replacement characters, the page
routes to OCR fallback. Quoted from the architecture rather than tuned, because it is the
one number §10.3.3 fixes."""

MINIMUM_CHARACTERS_PER_PAGE: Final = 100
"""The characters-per-page floor beneath which a text layer is not a text layer.

A hundred characters is under two lines of body text. A page of a textbook carries several
hundred to a couple of thousand; a scanned page with no layer carries zero; a scan someone
ran a cheap OCR over carries a handful of confident nonsense. Set low deliberately — the
floor exists to catch *absence*, and a genuinely sparse page (a chapter opener, a full-page
figure with a caption) is caught by the image-area signal instead, which is the signal that
knows why it is sparse.
"""

TAGGED_MINIMUM_CHARACTERS: Final = 20
"""The characters-per-page floor on a page of a **tagged** PDF.

A tagged document (`/MarkInfo /Marked true`) was authored with a logical structure — it came out
of a word processor or a typesetter, not a scanner — and its sparse pages are sparse on
purpose: a chapter opener, a part title, a full-page figure with a caption. The ordinary floor
exists to catch the *absence* of a text layer, and on a tagged document a few real words is not
absence. Lowering it here is the one thing the signal does, and it only ever lowers: an
untagged document is judged exactly as before, so most of the corpus is unaffected and the
signal can save an OCR page but never cost one. The image-area, replacement and script signals
still apply in full, which is what stops an OCR'd scan that merely carries the tag from
passing on a thin layer. Twenty is a line of text; zero is still a page with nothing on it."""

MAXIMUM_IMAGE_AREA_RATIO: Final = 0.85
"""Above this share of the page covered by images, the page is a picture with words on it.

Not 1.0, because a scan's single full-page image rarely covers the trimmed page exactly, and
not lower, because a legitimate full-width diagram with two paragraphs beneath it must not
be sent to OCR — the text under it is real and exact.
"""

SCRIPT_COVERAGE_FLOOR: Final = 0.2
"""The share of a page's letters that must belong to the declared script.

A fifth rather than a half, and the asymmetry with `text.py`'s Arabic re-verification ratio
is deliberate: that one decides whether a *retrieved candidate* is genuinely Arabic and can
afford to be strict, while this one decides whether to spend OCR money on a page and must
not misfire on a legitimately mixed page — an Arabic textbook's glossary, a page of
chemical formulae, a bilingual table.
"""

_GLYPH_PLACEHOLDER: Final = re.compile(r"GLYPH<[^>]*>")
"""What `docling-parse` emits for a glyph it cannot map to a character.

Folded into `REPLACEMENT_CHARACTER` before the ratio is taken, because it is exactly the
condition §10.3.3's first gate names — a text layer that exists and does not decode — and a
placeholder left as literal text would read as eight legible characters instead of one
broken glyph.
"""

_LATIN_LETTER: Final = re.compile(r"[A-Za-zÀ-ɏ]")


@dataclass(frozen=True, slots=True)
class PageProbe:
    """What one page's text layer looks like, before anything has parsed it."""

    number: int
    character_count: int
    replacement_ratio: float
    script_coverage: float
    """The share of this page's letters in the document's declared script, or `1.0` where
    no language was declared — an undeclared language makes no claim, and a signal that
    fired on the absence of a claim would route every unlabelled document to OCR."""

    image_area_ratio: float
    tagged: bool = False
    """Whether the document this page belongs to is tagged (see `Triage.tagged`)."""

    @property
    def carries_text(self) -> bool:
        """Whether this page's text layer is usable (§10.3.2, §10.3.3 gate 1).

        All five signals in one place and joined by `and` on the positive side: a page is
        born-digital only if every signal agrees, because each of them is individually
        sufficient to make a text layer worthless and none of them is individually
        sufficient to make one good. The fifth, tagged structure, is the exception that
        proves the rule: it relaxes one threshold and decides nothing alone.
        """
        floor = TAGGED_MINIMUM_CHARACTERS if self.tagged else MINIMUM_CHARACTERS_PER_PAGE
        return (
            self.character_count >= floor
            and self.replacement_ratio < REPLACEMENT_RATIO_CEILING
            and self.script_coverage >= SCRIPT_COVERAGE_FLOOR
            and self.image_area_ratio <= MAXIMUM_IMAGE_AREA_RATIO
        )


@dataclass(frozen=True, slots=True)
class Triage:
    """The branch's verdict for one document (§10.3.2)."""

    born_digital: bool
    pages: tuple[PageProbe, ...]
    tagged: bool
    """Whether the file declares `/MarkInfo /Marked true`.

    A **positive** signal only. Most born-digital PDFs are untagged, so treating its absence
    as evidence of a scan would route the majority of the corpus to OCR — which is why it
    can raise confidence in `born_digital` and can never lower it.
    """

    @property
    def page_count(self) -> int:
        return len(self.pages)

    @property
    def scanned_pages(self) -> tuple[int, ...]:
        """The pages that must be read by OCR even in a mostly born-digital document.

        A real scanned corpus is not uniform: a born-digital textbook routinely carries a
        photographed appendix, and a scan sometimes carries a born-digital cover. Routing
        per page rather than per document is what stops one page's failure costing a whole
        book's OCR bill, or one page's text layer hiding a hundred unreadable ones.
        """
        return tuple(page.number for page in self.pages if not page.carries_text)


def script_coverage(text: str, language: str | None) -> float:
    """The share of `text`'s letters that belong to `language`'s script (§10.3.3 gate 3).

    `1.0` where nothing was declared or there are no letters to judge: an undeclared
    language makes no claim, and a signal that fired on the absence of a claim would route
    every unlabelled document to OCR and flag every page of it.
    """
    letters = LETTER.findall(text)
    if not letters or not language:
        return 1.0
    subtag = language.strip().casefold().split("-")[0]
    pattern = ARABIC_LETTER if subtag == ARABIC_SUBTAG else _LATIN_LETTER
    return len(pattern.findall(text)) / len(letters)


def _replacement_ratio(text: str) -> float:
    return text.count(REPLACEMENT_CHARACTER) / len(text) if text else 0.0


def printable_characters(text: str) -> int:
    """How many of `text`'s characters a reader could read: letters, digits, punctuation
    and symbols — not whitespace, control or format characters.

    **The count the floor is applied to.** A text layer that cannot be decoded still yields
    characters — control codes, spaces — and counting them would call an unreadable page
    born-digital and index the garbage. A decodable page carries thousands of printable
    characters; an undecodable one carries a handful.
    """
    return sum(1 for character in text if unicodedata.category(character)[0] in "LNPS")


def probe_pdf(data: bytes, *, language: str | None = None) -> Triage:
    """Measure a PDF's text layer, page by page (§10.3.2).

    **Measured through `docling-parse`, the backend Docling reads a PDF's text layer with**,
    so the branch and the parser it gates cannot disagree about whether a page has text.
    They did when this used `pdfplumber`: pdfminer cannot decode a Type0 font whose encoding
    is an embedded CMap and which carries no `/ToUnicode` — how Prince, which typesets
    OpenStax and a great many publishers' books, writes one — so 941 of the 945 pages of a
    born-digital OpenStax textbook read as empty and went to OCR, pages Docling reads in full
    (`eval/launch/pixel_retrieval.json`). A glyph the backend cannot decode arrives as a
    `GLYPH<…>` placeholder and is counted as U+FFFD, which is what §10.3.3's first gate is.

    Never raises for a malformed page. A page that cannot be probed is recorded as carrying
    no text, which routes it to OCR — the safe direction, because the alternative is a page
    silently indexed as empty. A file that cannot be opened at all is a different failure
    and belongs to the parser that is about to be handed it.
    """
    from docling_parse.pdf_parser import DoclingPdfParser
    from pypdf import PdfReader

    tagged = False
    try:
        catalogue = PdfReader(io.BytesIO(data)).trailer["/Root"]
        mark_info = catalogue.get("/MarkInfo") if hasattr(catalogue, "get") else None
        tagged = bool(mark_info and mark_info.get("/Marked"))
    except Exception:
        # An unreadable catalog says nothing about the text layer, and this signal is
        # positive-only, so its absence changes no decision.
        logger.debug("The document's structure flag could not be read", exc_info=True)

    probes: list[PageProbe] = []
    document = DoclingPdfParser().load(io.BytesIO(data), lazy=True)
    try:
        for number in range(1, document.number_of_pages() + 1):
            try:
                page = document.get_page(number)
                text = _GLYPH_PLACEHOLDER.sub(
                    REPLACEMENT_CHARACTER, "".join(cell.text for cell in page.char_cells)
                )
                box = page.dimension.crop_bbox
                area = abs(box.r - box.l) * abs(box.t - box.b)
                covered = sum(
                    resource.rect.to_bounding_box().area() for resource in page.bitmap_resources
                )
            except Exception:
                logger.warning(
                    "A page could not be probed; it routes to OCR",
                    exc_info=True,
                    extra={"ingestion_page": number},
                )
                probes.append(
                    PageProbe(
                        number=number,
                        character_count=0,
                        replacement_ratio=0.0,
                        script_coverage=0.0,
                        image_area_ratio=1.0,
                        tagged=tagged,
                    )
                )
                continue
            finally:
                # The backend caches every decoded page; on a 900-page textbook that is a
                # corpus's worth of memory held for a measurement that is already finished.
                document.unload_pages((number, number + 1))

            probes.append(
                PageProbe(
                    number=number,
                    character_count=printable_characters(text),
                    replacement_ratio=_replacement_ratio(text),
                    script_coverage=script_coverage(text, language),
                    image_area_ratio=min(1.0, covered / area) if area > 0 else 1.0,
                    tagged=tagged,
                )
            )
    finally:
        document.unload()

    return Triage(
        born_digital=bool(probes) and all(page.carries_text for page in probes),
        pages=tuple(probes),
        tagged=tagged,
    )


__all__ = [
    "MAXIMUM_IMAGE_AREA_RATIO",
    "MINIMUM_CHARACTERS_PER_PAGE",
    "REPLACEMENT_CHARACTER",
    "REPLACEMENT_RATIO_CEILING",
    "SCRIPT_COVERAGE_FLOOR",
    "TAGGED_MINIMUM_CHARACTERS",
    "PageProbe",
    "Triage",
    "printable_characters",
    "probe_pdf",
    "script_coverage",
]
