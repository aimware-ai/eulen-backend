"""EndNote import — `.ris`, `.bib` and `.xml`, because EndNote exposes no comparable
public sync API (§16.1, §32.53).

**These three formats are read-only here, and hand-written serialisation is what writes
them back out** (`eulen/workspace/bibliography.py`). Nothing exported by Eulen needs to
round-trip through a library's writer: the field set is small, entirely under Eulen's
own control, and there is no untrusted input on that side of the boundary to justify one.

**`.xml` is parsed through `defusedxml`, deliberately, not `lxml` directly.** `lxml`,
already a dependency for §21.4's hidden-content sanitiser, resolves external entities and
expands DTDs by default — the exact XXE and entity-expansion surface a hostile upload
could target through a file format nobody in this backend has parsed before this phase.
`defusedxml` wraps the standard library's `ElementTree` API with every such
construct disabled, so a malformed or hostile `.xml` fails to parse rather than reading
a local file or exhausting memory.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from xml.etree.ElementTree import Element  # the shared type only; parsing goes through defusedxml

import bibtexparser
import rispy
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from eulen.workspace.reference_manager.entries import Author, ImportedEntry

logger = logging.getLogger(__name__)


class UnrecognisedReferenceFileError(ValueError):
    """The uploaded bytes are not a `.ris`, `.bib` or EndNote `.xml` export this module
    can read."""


def parse_ris(data: bytes) -> tuple[ImportedEntry, ...]:
    """A `.ris` export — EndNote's, or any vendor's RIS interchange (§16.1)."""
    try:
        # `utf-8-sig`: EndNote writes RIS with a byte-order mark, and a mark left in front of
        # the first `TY` tag makes `rispy` read a valid export as one with no entries.
        records = rispy.loads(data.decode("utf-8-sig", errors="replace"))
    except Exception as error:
        raise UnrecognisedReferenceFileError(f"not a readable RIS file: {error}") from error
    if not records:
        raise UnrecognisedReferenceFileError("the RIS file contains no entries")
    return tuple(_from_ris(record) for record in records)


def _from_ris(record: dict[str, object]) -> ImportedEntry:
    # An empty `AU  -` line is no author, as it already is in the BibTeX and EndNote paths.
    authors = tuple(
        Author(literal=str(name).strip())
        for name in _as_list(record.get("authors"))
        if str(name).strip()
    )
    year_raw = record.get("year") or record.get("publication_year")
    return ImportedEntry(
        title=str(record.get("title") or record.get("primary_title") or "Untitled"),
        authors=authors,
        year=_parse_year(str(year_raw) if year_raw is not None else None),
        doi=str(record["doi"]) if record.get("doi") else None,
        venue=str(record.get("journal_name") or record.get("secondary_title") or "") or None,
        url=str(record["url"]) if record.get("url") else None,
        abstract=str(record["abstract"]) if record.get("abstract") else None,
        item_type=str(record.get("type_of_reference") or "") or None,
        raw=dict(record.items()),
    )


def parse_bibtex(data: bytes) -> tuple[ImportedEntry, ...]:
    """A `.bib` export (§16.1)."""
    try:
        library = bibtexparser.loads(data.decode("utf-8", errors="replace"))
    except Exception as error:
        raise UnrecognisedReferenceFileError(f"not a readable BibTeX file: {error}") from error
    if not library.entries:
        raise UnrecognisedReferenceFileError("the BibTeX file contains no entries")
    return tuple(_from_bibtex(entry) for entry in library.entries)


def _from_bibtex(entry: dict[str, str]) -> ImportedEntry:
    author_field = entry.get("author", "")
    authors = tuple(
        Author(literal=name.strip()) for name in author_field.split(" and ") if name.strip()
    )
    return ImportedEntry(
        title=entry.get("title", "Untitled").strip("{}"),
        authors=authors,
        year=_parse_year(entry.get("year")),
        doi=entry.get("doi") or None,
        venue=entry.get("journal") or entry.get("booktitle") or entry.get("publisher") or None,
        url=entry.get("url") or None,
        abstract=entry.get("abstract") or None,
        item_type=entry.get("ENTRYTYPE") or None,
        vendor_item_id=entry.get("ID") or None,
        raw=dict(entry),
    )


def parse_endnote_xml(data: bytes) -> tuple[ImportedEntry, ...]:
    """EndNote's own `.xml` export (§16.1). Parsed through `defusedxml` — see this
    module's docstring for why."""
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, DefusedXmlException) as error:
        # A rejected external entity or an oversized entity expansion lands here too —
        # `DefusedXmlException` is what `defusedxml` raises for both, and either is
        # exactly as unreadable as a file that does not parse at all (§16.1's file-import
        # boundary makes no distinction a caller needs between the two).
        raise UnrecognisedReferenceFileError(f"not a readable EndNote XML file: {error}") from error
    records = root.findall(".//record")
    if not records:
        raise UnrecognisedReferenceFileError("the EndNote XML file contains no <record> entries")
    return tuple(_from_endnote_record(record) for record in records)


def _text(element: Element | None) -> str:
    if element is None:
        return ""
    return "".join(element.itertext()).strip()


def _from_endnote_record(record: Element) -> ImportedEntry:
    title = _text(record.find("./titles/title/style")) or _text(record.find("./titles/title"))
    venue = _text(record.find("./titles/secondary-title/style")) or _text(
        record.find("./titles/secondary-title")
    )
    year = _text(record.find("./dates/year/style")) or _text(record.find("./dates/year"))
    doi = _text(record.find("./electronic-resource-num/style")) or _text(
        record.find("./electronic-resource-num")
    )
    url = _text(record.find("./urls/related-urls/url/style")) or _text(
        record.find("./urls/related-urls/url")
    )
    abstract = _text(record.find("./abstract/style")) or _text(record.find("./abstract"))
    item_type_element = record.find("./ref-type")
    item_type = item_type_element.get("name") if item_type_element is not None else None
    rec_number = _text(record.find("./rec-number"))

    authors: list[Author] = []
    for author_element in record.findall("./contributors/authors/author"):
        name = _text(author_element.find("./style")) or _text(author_element)
        if name:
            authors.append(Author(literal=name))

    return ImportedEntry(
        title=title or "Untitled",
        authors=tuple(authors),
        year=_parse_year(year),
        doi=doi or None,
        venue=venue or None,
        url=url or None,
        abstract=abstract or None,
        item_type=item_type,
        vendor_item_id=rec_number or None,
        raw={
            "rec_number": rec_number,
            "title": title,
            "venue": venue,
            "year": year,
            "abstract": abstract,
        },
    )


def parse(filename: str, data: bytes) -> tuple[ImportedEntry, ...]:
    """Dispatch on the uploaded file's extension (§16.1).

    By extension rather than by sniffing content, because the three formats this module
    reads are all plain text and none carries a reliable magic byte — the declared
    extension is the only signal a file-import endpoint has, and each parser refuses
    outright if what follows does not match what the extension promised.
    """
    lowered = filename.lower()
    if lowered.endswith(".ris"):
        return parse_ris(data)
    if lowered.endswith(".bib"):
        return parse_bibtex(data)
    if lowered.endswith(".xml"):
        return parse_endnote_xml(data)
    raise UnrecognisedReferenceFileError(
        f"{filename!r} is not a .ris, .bib or .xml reference export"
    )


def _as_list(value: object) -> Sequence[str]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence):
        return tuple(str(item) for item in value)
    return ()


def _parse_year(value: str | None) -> int | None:
    if not value:
        return None
    digits = "".join(character for character in value if character.isdigit())[:4]
    if len(digits) != 4:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


__all__ = [
    "UnrecognisedReferenceFileError",
    "parse",
    "parse_bibtex",
    "parse_endnote_xml",
    "parse_ris",
]
