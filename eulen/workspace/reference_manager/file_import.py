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
import re
from collections.abc import Sequence
from typing import Final
from xml.etree.ElementTree import Element  # the shared type only; parsing goes through defusedxml

import bibtexparser
import rispy
from bibtexparser.bparser import BibTexParser
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from rispy.parser import RisParser

from eulen.workspace.reference_manager.entries import (
    UNTITLED,
    Author,
    ImportedEntry,
    ItemType,
    canonical_type,
    iso_date,
    normalise_doi,
    page_range,
    stated,
    whole_date,
    year_from_date,
)

logger = logging.getLogger(__name__)

EXTENSIONS: Final = (".ris", ".bib", ".xml")
"""The file extensions `parse` reads, in the order it tries them — what a client offers in its
file picker (`GET /v1/capabilities/library`)."""

MAX_FILE_BYTES: Final = 20_000_000
"""The largest reference file `POST /v1/reference-managers/endnote/import` accepts."""


class UnrecognisedReferenceFileError(ValueError):
    """The uploaded bytes are not a `.ris`, `.bib` or EndNote `.xml` export this module
    can read."""


def parse_ris(data: bytes) -> tuple[ImportedEntry, ...]:
    """A `.ris` export — EndNote's, or any vendor's RIS interchange (§16.1)."""
    # `utf-8-sig`: EndNote writes RIS with a byte-order mark, and a mark left in front of
    # the first `TY` tag makes `rispy` read a valid export as one with no entries.
    text = data.decode("utf-8-sig", errors="replace")
    try:
        records = rispy.loads(text)
    except Exception as error:
        raise UnrecognisedReferenceFileError(f"not a readable RIS file: {error}") from error
    # `rispy` keeps a record only once its `ER` line is read, so a file cut short loses its last
    # record without a word, and a record missing its `ER` swallows the one after it. Every `TY`
    # line opens a record, so fewer records than `TY` lines is a damaged file — refused whole,
    # rather than imported as if it were all there.
    opened = sum(1 for line in text.split("\n") if _RIS_LINES.parse_line(line)[0] == "TY")
    if len(records) != opened:
        raise UnrecognisedReferenceFileError(
            f"the RIS file is incomplete: {opened} records begin and {len(records)} end"
        )
    if not records:
        raise UnrecognisedReferenceFileError("the RIS file contains no entries")
    return tuple(_from_ris(record) for record in records)


_RIS_LINES: Final = RisParser()
"""Reads one line the way `rispy.loads` does, so the record count it is checked against comes
from the same tagging."""


_WHOLE_WORKS: Final = frozenset({ItemType.BOOK, ItemType.THESIS, ItemType.REPORT})
"""The types whose RIS `SP` alone is how many pages the work has, not where it starts."""


def _ris_pages(record: dict[str, object]) -> str | None:
    start, end = stated(record.get("start_page")), stated(record.get("end_page"))
    if start is None or end is None:
        whole = canonical_type(stated(record.get("type_of_reference"))) in _WHOLE_WORKS
        return None if whole else page_range(start or end)
    return page_range(start if start == end else f"{start}-{end}")


def _from_ris(record: dict[str, object]) -> ImportedEntry:
    # `AU` and `A1` are both the RIS tag for an author; an exporter writes one or the other, so
    # an `A1` name already listed under `AU` is the same author written twice. An empty
    # `AU  -` line is no author, as it already is in the BibTeX and EndNote paths.
    listed = [str(name).strip() for name in _as_list(record.get("authors"))]
    listed.extend(
        name
        for name in (str(name).strip() for name in _as_list(record.get("first_authors")))
        if name not in listed
    )
    authors = tuple(Author(literal=name) for name in listed if name)
    year_raw = record.get("year") or record.get("publication_year")
    # `UR` is a list tag, which `rispy` files under `urls`; the `url` this read before never
    # existed, so no RIS entry ever carried a link.
    urls = tuple(url for url in (str(url).strip() for url in _as_list(record.get("urls"))) if url)
    # `AB` and `N2` are both the RIS abstract tag.
    abstract = record.get("abstract") or record.get("notes_abstract")
    venue = (
        record.get("journal_name")
        or record.get("alternate_title3")
        or record.get("secondary_title")
        or record.get("publisher")
    )
    return ImportedEntry(
        title=str(record.get("title") or record.get("primary_title") or UNTITLED),
        authors=authors,
        year=year_from_date(str(year_raw) if year_raw is not None else None),
        # `DO` is the DOI tag, but older EndNote exports and several publisher exports leave it
        # out and carry the identifier in `UR` (as a resolver link) or in `M3` (the "type of
        # work" tag, used as a free field).
        doi=_first_doi(record.get("doi"), *urls, record.get("type_of_work")),
        venue=str(venue) if venue else None,
        url=urls[0] if urls else None,
        abstract=str(abstract) if abstract else None,
        volume=stated(record.get("volume")),
        issue=stated(record.get("number")),
        pages=_ris_pages(record),
        publisher=stated(record.get("publisher")),
        place=stated(record.get("place_published")),
        edition=stated(record.get("edition")),
        editors=tuple(
            Author(literal=name)
            for editor in _as_list(record.get("secondary_authors"))
            if (name := str(editor).strip())
        ),
        published_on=iso_date(record.get("date")) or iso_date(year_raw),
        accessed_on=whole_date(record.get("access_date")),
        item_type=str(record.get("type_of_reference") or "") or None,
        raw=dict(record.items()),
    )


def parse_bibtex(data: bytes) -> tuple[ImportedEntry, ...]:
    """A `.bib` export (§16.1), BibTeX or biblatex."""
    text = data.decode("utf-8", errors="replace")
    try:
        # `ignore_nonstandard_types=False`: by default the parser discards every entry whose type
        # is not one of classic BibTeX's fourteen, before it is ever returned — so biblatex's
        # `@online`, `@thesis`, `@report`, `@dataset` and `@software`, which every Zotero (Better
        # BibTeX) export writes, vanished, and a file of nothing else was refused as unreadable.
        library = bibtexparser.loads(text, parser=BibTexParser(ignore_nonstandard_types=False))
    except Exception as error:
        raise UnrecognisedReferenceFileError(f"not a readable BibTeX file: {error}") from error
    entries = [
        entry
        for entry in library.entries
        if entry.get("ENTRYTYPE", "").casefold() not in _BIBTEX_NON_REFERENCES
    ]
    # The parser drops an entry it cannot close — a file cut short loses its last one, and an
    # entry missing its closing brace takes itself out — and reports nothing. Fewer entries read
    # than begin is a damaged file, refused whole rather than imported as if it were all there.
    begun = _bibtex_entries_begun(text)
    if len(entries) < begun:
        raise UnrecognisedReferenceFileError(
            f"the BibTeX file is incomplete: {begun} entries begin and {len(entries)} could be read"
        )
    if not entries:
        raise UnrecognisedReferenceFileError("the BibTeX file contains no entries")
    return tuple(_from_bibtex(entry) for entry in entries)


_BIBTEX_ENTRY_START: Final = re.compile(r"^[ \t]*@([A-Za-z]+)[ \t]*[{(]", re.MULTILINE)
"""Where an entry begins: `@type{` or `@type(` at the start of a line."""

_BIBTEX_NON_REFERENCES: Final = frozenset({"comment", "preamble", "string", "set", "xdata"})
"""The `@` commands that are no reference of their own: BibTeX's comment, preamble and macro
definitions, and biblatex's `@set` (a group of other entries) and `@xdata` (fields other entries
inherit). Read as references, the last two became records titled "Untitled"."""


def _bibtex_entries_begun(text: str) -> int:
    """How many references `text` begins, each read to its own closing delimiter.

    An entry is skipped whole once it is found, so an `@word{` on a line of its abstract is part
    of that abstract and not a second entry; an entry with no field is no reference and the parser
    rightly drops it. One that never closes makes the file incomplete.
    """
    begun = 0
    position = 0
    while (start := _BIBTEX_ENTRY_START.search(text, position)) is not None:
        opener = start.end() - 1
        end = _closing_delimiter(text, opener)
        if end is None:
            raise UnrecognisedReferenceFileError(
                "the BibTeX file is incomplete: an entry never closes"
            )
        kind = start.group(1).casefold()
        if kind not in _BIBTEX_NON_REFERENCES and "=" in text[opener + 1 : end]:
            begun += 1
        position = end + 1
    return begun


def _closing_delimiter(text: str, opener: int) -> int | None:
    """Where the entry opened by the `{` or `(` at `opener` closes, or `None` if it never does.

    Braces inside a field nest, and a `)` inside braces is text, so only the delimiter at the
    entry's own level closes it.
    """
    parenthesised = text[opener] == "("
    depth = 0
    for index in range(opener + 1, len(text)):
        character = text[index]
        if character == "{":
            depth += 1
        elif character == "}":
            if depth == 0:
                return None if parenthesised else index
            depth -= 1
        elif character == ")" and parenthesised and depth == 0:
            return index
    return None


_AUTHOR_SEPARATOR: Final = re.compile(r"\s+and\s+", re.IGNORECASE)


def _bibtex_names(field: str) -> tuple[Author, ...]:
    """A BibTeX name list, split on the ` and ` that separates names, never one inside braces.

    Braces are how BibTeX protects a name from being split or reordered: `{Johnson and Johnson}`
    and `{World Health Organization}` are each one corporate author. Splitting the raw field on
    ` and ` read the first as two people, `{Johnson` and `Johnson}`; and a name that is wholly
    braced keeps its braces as markup, not as part of the name.
    """
    names: list[str] = []
    depth = 0
    start = 0
    position = 0
    while position < len(field):
        character = field[position]
        if character == "{":
            depth += 1
        elif character == "}":
            depth = max(depth - 1, 0)
        elif depth == 0 and (separator := _AUTHOR_SEPARATOR.match(field, position)):
            names.append(field[start:position])
            start = position = separator.end()
            continue
        position += 1
    names.append(field[start:])
    return tuple(Author(literal=name) for raw in names if (name := _unbraced(raw.strip())))


def _unbraced(value: str) -> str:
    """`value` without the braces that wrap the whole of it, however many pairs there are.

    Only a pair that encloses everything is markup to remove; `{IEEE} Standard` keeps its
    braces' content and loses nothing, and `{A} and {B}` is not one braced value.
    """
    while value.startswith("{") and value.endswith("}") and _closes_at_end(value):
        value = value[1:-1].strip()
    return value


def _closes_at_end(value: str) -> bool:
    """Whether the brace that opens `value` is the one that closes it."""
    depth = 0
    for index, character in enumerate(value):
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return index == len(value) - 1
    return False


_MONTHS: Final = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)


def _bibtex_date(entry: dict[str, str]) -> str | None:
    """biblatex's `date`, or BibTeX's `year` with its `month` (a number, or an English name)."""
    if written := iso_date(entry.get("date")):
        return written
    year = iso_date(entry.get("year"))
    month = entry.get("month", "").strip().casefold()
    if year is None or len(year) != 4 or not month:
        return year
    if month[:3] in _MONTHS:
        month = str(_MONTHS.index(month[:3]) + 1)
    return iso_date(f"{year}-{month}")


def _from_bibtex(entry: dict[str, str]) -> ImportedEntry:
    return ImportedEntry(
        # A title the file leaves empty (`title = {}`) is a record with no title, as one with no
        # `title` field at all is — not an empty title, which used to reach the Library and the
        # retrieval chunk as nothing at all.
        title=_unbraced(entry.get("title", "").strip()) or UNTITLED,
        authors=_bibtex_names(entry.get("author", "")),
        # biblatex writes `date` (ISO 8601) where BibTeX writes `year`.
        year=year_from_date(entry.get("year") or entry.get("date")),
        doi=_first_doi(entry.get("doi"), entry.get("url")),
        # Where each entry type keeps its venue: a journal (`journaltitle` in biblatex), the
        # book or proceedings a part appeared in, the school a thesis was written at and the
        # institution a report was issued by — the same fields `bibliography.to_bibtex` writes,
        # so an exported `.bib` reads back with its venue — and a book's publisher.
        venue=entry.get("journal")
        or entry.get("journaltitle")
        or entry.get("booktitle")
        or entry.get("school")
        or entry.get("institution")
        or entry.get("publisher")
        or None,
        url=entry.get("url") or None,
        abstract=entry.get("abstract") or None,
        volume=stated(entry.get("volume")),
        # biblatex's `issue` names a season or a special issue; the number is what is cited.
        issue=stated(entry.get("number") or entry.get("issue")),
        pages=page_range(entry.get("pages")),
        publisher=stated(entry.get("publisher")),
        place=stated(entry.get("address") or entry.get("location")),
        edition=stated(entry.get("edition")),
        editors=_bibtex_names(entry.get("editor", "")),
        published_on=_bibtex_date(entry),
        accessed_on=whole_date(entry.get("urldate")),
        item_type=entry.get("ENTRYTYPE") or None,
        vendor_item_id=entry.get("ID") or None,
        raw=dict(entry),
    )


def parse_endnote_xml(data: bytes) -> tuple[ImportedEntry, ...]:
    """EndNote's own `.xml` export (§16.1). Parsed through `defusedxml` — see this
    module's docstring for why."""
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, DefusedXmlException, LookupError) as error:
        # A rejected external entity or an oversized entity expansion lands here too —
        # `DefusedXmlException` is what `defusedxml` raises for both, and either is
        # exactly as unreadable as a file that does not parse at all (§16.1's file-import
        # boundary makes no distinction a caller needs between the two). So does an XML
        # declaration naming an encoding no codec answers to (`encoding="UTF-8-BOM"`): the
        # parser raises `LookupError` for it, which escaped as a failure retried five times.
        raise UnrecognisedReferenceFileError(f"not a readable EndNote XML file: {error}") from error
    records = root.findall(".//record")
    if not records:
        raise UnrecognisedReferenceFileError("the EndNote XML file contains no <record> entries")
    return tuple(_from_endnote_record(record) for record in records)


def _text(element: Element | None) -> str:
    """A field's whole value.

    EndNote writes a value as a run of `<style>` elements, one per stretch of formatting — a
    title with an italic species name is three — and the spacing lives inside the runs. So the
    value is every run joined, and the whitespace *between* elements (a pretty-printed file's
    indentation) is not part of it. Reading only the first run kept "The role of" of "The role of
    *Escherichia coli* in gut health", and that cut text was what the record, its retrieval chunk
    and every export were made from. A value written without runs is read whole.
    """
    if element is None:
        return ""
    runs = element.findall("./style")
    if not runs:
        return "".join(element.itertext()).strip()
    return "".join("".join(run.itertext()) for run in runs).strip()


def _from_endnote_record(record: Element) -> ImportedEntry:
    title = _text(record.find("./titles/title"))
    venue = _text(record.find("./titles/secondary-title"))
    year = _text(record.find("./dates/year"))
    doi = _text(record.find("./electronic-resource-num"))
    # `related-urls` is the record's link; a Web Page record keeps its address in `web-urls`.
    url = _text(record.find("./urls/related-urls/url")) or _text(record.find("./urls/web-urls/url"))
    doi = _first_doi(doi, url) or ""
    abstract = _text(record.find("./abstract"))
    work_type = _text(record.find("./work-type"))
    item_type_element = record.find("./ref-type")
    item_type = item_type_element.get("name") if item_type_element is not None else None
    rec_number = _text(record.find("./rec-number"))
    volume = _text(record.find("./volume"))
    issue = _text(record.find("./number"))
    pages = _text(record.find("./pages"))
    publisher = _text(record.find("./publisher"))
    place = _text(record.find("./pub-location"))
    edition = _text(record.find("./edition"))
    accessed = _text(record.find("./access-date"))
    editors = tuple(
        Author(literal=name)
        for editor in record.findall("./contributors/secondary-authors/author")
        if (name := _text(editor))
    )

    authors = tuple(
        Author(literal=name)
        for author_element in record.findall("./contributors/authors/author")
        if (name := _text(author_element))
    )

    return ImportedEntry(
        title=title or UNTITLED,
        authors=authors,
        year=year_from_date(year),
        doi=doi or None,
        venue=venue or None,
        url=url or None,
        abstract=abstract or None,
        volume=volume or None,
        issue=issue or None,
        pages=page_range(pages),
        publisher=publisher or None,
        place=place or None,
        edition=edition or None,
        editors=editors,
        published_on=iso_date(year),
        accessed_on=whole_date(accessed),
        item_type=item_type,
        vendor_item_id=rec_number or None,
        # Every field read, not a few of them: a re-uploaded record with nothing else to be
        # recognised by is recognised by being identical (`service._same_record`), so two
        # records that differ only in DOI, author, link or type must differ here too.
        raw={
            "rec_number": rec_number,
            "ref_type": item_type or "",
            "work_type": work_type,
            "title": title,
            "authors": [author.literal for author in authors],
            "venue": venue,
            "year": year,
            "doi": doi,
            "url": url,
            "abstract": abstract,
            "volume": volume,
            "issue": issue,
            "pages": pages,
            "publisher": publisher,
            "place": place,
            "edition": edition,
            "editors": [editor.literal for editor in editors],
            "accessed": accessed,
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


def _first_doi(*candidates: object) -> str | None:
    """The first of `candidates` that is a DOI, exactly as the vendor wrote it.

    A field a vendor has no tag for is where its DOI ends up — a resolver link in the URL
    field, a bare identifier in a free field — and a value that is not a DOI (a publisher page,
    `n/a`) must not be taken for one: it would become the DOI dedup key (§16.1) and every record
    sharing it would be merged. The caller decides the order, so the DOI field wins where it
    holds one. The value is left as written because `service.import_entries` canonicalises it.
    """
    for candidate in candidates:
        text = str(candidate).strip() if candidate is not None else ""
        if text and normalise_doi(text) is not None:
            return text
    return None


def _as_list(value: object) -> Sequence[str]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence):
        return tuple(str(item) for item in value)
    return ()


__all__ = [
    "UnrecognisedReferenceFileError",
    "parse",
    "parse_bibtex",
    "parse_endnote_xml",
    "parse_ris",
]
