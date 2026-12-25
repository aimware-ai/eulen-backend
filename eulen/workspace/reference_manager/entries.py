"""The one shape every reference-manager source produces (§16.1, §32.53).

Zotero's item JSON, Mendeley's document JSON, and a parsed RIS/BibTeX/EndNote-XML record
are three different wire shapes describing the same handful of bibliographic facts. This
module is where they become one `ImportedEntry`, so `service.py`'s dedup and persistence
logic reads one shape regardless of which adapter produced it.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import Any, Final

from eulen.knowledge.external.credibility import normalise_doi as canonical_doi


class ItemType(StrEnum):
    """A record's kind, in Eulen's own vocabulary (§16.1, §32.53).

    Three vendors answer "what is this" in three vocabularies — Zotero's `journalArticle`,
    Mendeley's `journal`, RIS's `JOUR`, BibTeX's `article`, EndNote's `Journal Article`. The
    raw string is kept on `ReferenceImportRecord.item_type` and in `raw` for fidelity;
    `canonical_type` is the one place they are reduced to this common set, so BibTeX and RIS
    export can type an entry by what it *is* rather than by which vendor supplied it — the
    defect that exported every Mendeley, RIS, BibTeX and EndNote article as `@misc`/`GEN`.
    """

    ARTICLE = "article"
    BOOK = "book"
    CHAPTER = "chapter"
    CONFERENCE = "conference"
    THESIS = "thesis"
    REPORT = "report"
    DATASET = "dataset"
    WEBPAGE = "webpage"
    MISC = "misc"


_TYPE_ALIASES: Final[dict[str, ItemType]] = {
    # Article, in every vendor's spelling.
    "article": ItemType.ARTICLE,
    "journalarticle": ItemType.ARTICLE,
    "journal": ItemType.ARTICLE,
    "jour": ItemType.ARTICLE,
    "ejour": ItemType.ARTICLE,
    "electronicarticle": ItemType.ARTICLE,
    "magazinearticle": ItemType.ARTICLE,
    "mgzn": ItemType.ARTICLE,
    "newspaperarticle": ItemType.ARTICLE,
    "news": ItemType.ARTICLE,
    "pressarticle": ItemType.ARTICLE,
    "preprint": ItemType.ARTICLE,
    # Book.
    "book": ItemType.BOOK,
    "ebook": ItemType.BOOK,
    "electronicbook": ItemType.BOOK,
    "edbook": ItemType.BOOK,
    "editedbook": ItemType.BOOK,
    "collection": ItemType.BOOK,
    "mvbook": ItemType.BOOK,
    "monograph": ItemType.BOOK,
    "manual": ItemType.BOOK,
    "booklet": ItemType.BOOK,
    # A part of a book.
    "booksection": ItemType.CHAPTER,
    "inbook": ItemType.CHAPTER,
    "incollection": ItemType.CHAPTER,
    "chap": ItemType.CHAPTER,
    "chapter": ItemType.CHAPTER,
    "echap": ItemType.CHAPTER,
    "electronicbooksection": ItemType.CHAPTER,
    # An entry in a reference work, by the name of the work in RIS and EndNote.
    "encyc": ItemType.CHAPTER,
    "encyclopedia": ItemType.CHAPTER,
    "encyclopediaarticle": ItemType.CHAPTER,
    "dict": ItemType.CHAPTER,
    "dictionary": ItemType.CHAPTER,
    "dictionaryentry": ItemType.CHAPTER,
    "inreference": ItemType.CHAPTER,
    # A conference paper.
    "conferencepaper": ItemType.CONFERENCE,
    "conferenceproceedings": ItemType.CONFERENCE,
    "inproceedings": ItemType.CONFERENCE,
    "conference": ItemType.CONFERENCE,
    "proceedings": ItemType.CONFERENCE,
    "conf": ItemType.CONFERENCE,
    "cpaper": ItemType.CONFERENCE,
    # A thesis or dissertation.
    "thesis": ItemType.THESIS,
    "phdthesis": ItemType.THESIS,
    "mastersthesis": ItemType.THESIS,
    "thes": ItemType.THESIS,
    "dissertation": ItemType.THESIS,
    # A report.
    "report": ItemType.REPORT,
    "techreport": ItemType.REPORT,
    "rprt": ItemType.REPORT,
    "govdoc": ItemType.REPORT,
    "governmentdocument": ItemType.REPORT,
    "workingpaper": ItemType.REPORT,
    # A dataset.
    "dataset": ItemType.DATASET,
    "data": ItemType.DATASET,
    # A web page.
    "webpage": ItemType.WEBPAGE,
    "website": ItemType.WEBPAGE,
    "web": ItemType.WEBPAGE,
    "blog": ItemType.WEBPAGE,
    "blogpost": ItemType.WEBPAGE,
    "online": ItemType.WEBPAGE,
    "electronic": ItemType.WEBPAGE,
    "elec": ItemType.WEBPAGE,
}

_TYPE_NORMALISER: Final = re.compile(r"[^a-z0-9]")


def canonical_type(raw: str | None) -> ItemType:
    """`raw`, a vendor's own type string or Eulen's, reduced to `ItemType`.

    Matched case- and punctuation-insensitively (so `bookSection`, `book_section` and
    `Book Section` are one), and defaulting to `MISC`, which is what an unknown or absent
    type honestly is — the same "invent nothing to fill a field" rule `bibliography.py`
    keeps for every export.
    """
    if not raw:
        return ItemType.MISC
    return _TYPE_ALIASES.get(_TYPE_NORMALISER.sub("", raw.casefold()), ItemType.MISC)


_YEAR_PATTERN: Final = re.compile(r"(?<!\d)(\d{4})(?:\d{4})?(?!\d)")


def year_from_date(value: str | None) -> int | None:
    """The year a vendor's date field states, or `None` where it states none.

    The first run of exactly four digits, whatever surrounds it — so `2019`, `2019-05-01`,
    `5/1/2019`, `May 1, 2019` and `12 March 2020` all give their year — or the first four of a
    compact eight-digit date (`20190501`). Taking the first four digits of the whole string
    instead read `5/1/2019` as 5120 and `May 1, 2019` as 1201, and a wrong year is not only
    shown: it is half of §16.1's title+year dedup key.
    """
    if not value:
        return None
    found = _YEAR_PATTERN.search(value)
    return (int(found.group(1)) or None) if found else None


_ISO_DATE: Final = re.compile(r"(\d{4})(?:[-/](\d{1,2})(?:[-/](\d{1,2}))?)?(?!\d)")


def iso_date(value: object) -> str | None:
    """A date written year first, as `2024`, `2024-05` or `2024-05-17`, as far as it is stated.

    Any other order is `None`: `5/1/2019` is May in one country and January in another."""
    found = _ISO_DATE.match(stated(value) or "")
    if found is None or not (year := int(found[1])):
        return None
    written = f"{year:04d}"
    for part, highest in ((found[2], 12), (found[3], 31)):
        if part is None or not 0 < int(part) <= highest:
            break
        written += f"-{int(part):02d}"
    return written


def whole_date(value: object) -> date | None:
    """A date stated to its day, or `None`."""
    try:
        return date.fromisoformat(iso_date(value) or "")
    except ValueError:
        return None


UNTITLED: Final = "Untitled"
"""What a record that arrived with no title is called.

A placeholder for display, not a title: every adapter writes it for the same reason, so it is
the one string that all of a student's untitled records share. `service.import_entries` therefore
never treats it as a dedup key (§16.1) — matching on it would merge every untitled record into
the first."""


@dataclass(frozen=True, slots=True)
class Author:
    given: str = ""
    family: str = ""
    literal: str = ""
    """The whole name as one string, where it does not come in two parts: an organisation, or a
    person whose source does not say which part is which. Non-empty exactly when `given` and
    `family` are both empty."""

    def display(self) -> str:
        if self.literal:
            return self.literal
        return f"{self.given} {self.family}".strip()

    def family_key(self) -> str:
        """The family name in its comparable form, or empty where none can be read.

        One source gives an author in two parts and another whole, as `Kuhn, Thomas S.` or
        `Thomas S. Kuhn`. Before the first comma (the Arabic one too), or else the last word, is
        the family name in each — which also holds for an Arabic name, so no list of particles or
        honorifics is needed and none favours a script. A suffix is no part of it: one source
        writes `King Jr.` and another `King`.
        """
        written = SUFFIX.sub("", self.family or self.literal)
        if self.family:
            name = written
        elif NAME_SEPARATOR.search(written):
            name = NAME_SEPARATOR.split(written, maxsplit=1)[0]
        else:
            words = written.split()
            name = words[-1] if words else ""
        return normalise_title(name)


def stored_names(names: Iterable[Mapping[str, str]]) -> tuple[Author, ...]:
    """The names a record holds (`ReferenceImportRecord.authors`), without an empty one."""
    read = (
        Author(
            given=name.get("given", ""),
            family=name.get("family", ""),
            literal=name.get("literal", ""),
        )
        for name in names
    )
    return tuple(name for name in read if name.display())


@dataclass(frozen=True, slots=True)
class ImportedEntry:
    """One bibliographic record, from whichever vendor produced it."""

    title: str
    authors: tuple[Author, ...] = ()
    year: int | None = None
    doi: str | None = None
    venue: str | None = None
    url: str | None = None
    abstract: str | None = None
    """The record's abstract, where the vendor supplied one — carried onto
    `ReferenceImportRecord.abstract` and into BibTeX/RIS export (§16.4)."""
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    """Where in its venue the work is: one page or a range, as `page_range` writes it."""
    publisher: str | None = None
    """Who published it, where the source says so apart from `venue`: a book's `venue` already is
    its publisher, and a chapter has both."""
    place: str | None = None
    edition: str | None = None
    editors: tuple[Author, ...] = ()
    published_on: str | None = None
    """The date as far as it is stated, as `iso_date` writes it."""
    accessed_on: date | None = None
    item_type: str | None = None
    vendor_item_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    """The source record as the vendor gave it, kept whole for faithful BibTeX/RIS
    export (`eulen/workspace/bibliography.py`)."""


_PAGE_DASH: Final = re.compile(r"\s*(?:-+|[\N{EN DASH}\N{EM DASH}\N{MINUS SIGN}])\s*")


def page_range(value: object) -> str | None:
    """A source's pages in one written form, or `None` where it states none.

    BibTeX writes a range `29--40`, publishers write an en dash, and Zotero a hyphen. Every one is
    kept here with a single hyphen, and each export writes the dash its own format uses.
    """
    text = _PAGE_DASH.sub("-", stated(value) or "").strip("-")
    return text or None


def stated(value: object) -> str | None:
    """A field a source gave, as text on one line, or `None` where it is absent or blank."""
    text = " ".join(str(value).split()) if value is not None else ""
    return text or None


NAME_SEPARATOR: Final = re.compile(r"[,\N{ARABIC COMMA}]")
"""What ends a family name in a name written family-first: the comma, and the Arabic comma."""

SUFFIX: Final = re.compile(r"[, ] ?(?:[JS]r\.?|I{2,3}|IV)\Z")
"""`Jr.` or `III` at the end of a name. `JR` is not one: it is how a file writes two initials."""

_PUNCTUATION_PATTERN = re.compile(r"[^\w\s]", re.UNICODE)
_WHITESPACE_PATTERN = re.compile(r"\s+")


def normalise_title(title: str) -> str:
    """A title reduced to its comparable form — §16.1's second dedup key.

    Case-folded, accents stripped, punctuation removed and whitespace collapsed, so "The
    Structure of Scientific Revolutions" and "the structure of scientific revolutions:"
    (a colon a different export happened to keep) compare equal. Titles are compared
    after this normalisation and never before it — the raw string stays in `raw` for
    display and export.
    """
    decomposed = unicodedata.normalize("NFKD", title)
    without_accents = "".join(char for char in decomposed if not unicodedata.combining(char))
    stripped = _PUNCTUATION_PATTERN.sub(" ", without_accents)
    return _WHITESPACE_PATTERN.sub(" ", stripped).strip().casefold()


def normalise_doi(doi: str | None) -> str | None:
    """A DOI as §16.1's first dedup key reads it.

    **The product's canonical form, not a second spelling of it.** This was its own prefix
    loop and it had drifted from `credibility.normalise_doi`: it stripped `https://doi.org/`,
    `http://doi.org/` and `doi:` and left a legacy `dx.doi.org` link whole, so one work
    arriving under the old resolver host and the same work arriving bare stayed two records.
    That is the failure `credibility.normalise_doi` enumerates every prefix to prevent, and
    here it was worse than a missed comparison — this value is also what
    `reference_import_records.doi` stores, so the duplicate outlived the import that made it.
    """
    return canonical_doi(doi)


__all__ = [
    "NAME_SEPARATOR",
    "SUFFIX",
    "UNTITLED",
    "Author",
    "ImportedEntry",
    "ItemType",
    "canonical_type",
    "iso_date",
    "normalise_doi",
    "normalise_title",
    "page_range",
    "stated",
    "stored_names",
    "whole_date",
    "year_from_date",
]
