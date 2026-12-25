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

**Each file is read in a time that grows only with its length**, because it is read on a thread
nothing can stop, in a worker other students' jobs share. `bibtexparser` looks for the end of a key
through the whole file and goes over an entry again for each of its fields, so a `.bib` is read here
(`_bibtex_fields`); `rispy` copies a text again for each line of it, so it is given each on one line
(`_ris_lines`).
"""

from __future__ import annotations

import codecs
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import suppress
from typing import Final
from xml.etree.ElementTree import Element  # the shared type only; parsing goes through defusedxml

from bibtexparser.customization import InvalidName, splitname
from defusedxml import ElementTree
from rispy.parser import RisParser

from eulen.workspace.reference_manager.entries import (
    NAME_SEPARATOR,
    SUFFIX,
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
from eulen.workspace.reference_manager.latex import latex_text

EXTENSIONS: Final = (".ris", ".bib", ".xml")
"""The file extensions `parse` reads, in the order it tries them — what a client offers in its
file picker (`GET /v1/capabilities/library`)."""

MAX_FILE_BYTES: Final = 20_000_000
"""The largest reference file `POST /v1/reference-managers/endnote/import` accepts."""


class UnrecognisedReferenceFileError(ValueError):
    """The uploaded bytes are not a `.ris`, `.bib` or EndNote `.xml` export this module
    can read."""


_ARABIC_WORD: Final = re.compile(r"[ء-ي]{3}")


def _decoded(data: bytes) -> str:
    """The text of a file whose format does not say how it is encoded: UTF-8, and a line that is
    not UTF-8 in the encoding older programs write on an Arabic or a Western European Windows.

    Line by line, because a `.bib` kept for years holds both. It is the Arabic encoding where
    that spells Arabic words, which Western European text read in it does not. A byte that
    stands for nothing in it costs its own character, never the file.
    """
    older = "cp1256" if _ARABIC_WORD.search(data.decode("cp1256")) else "cp1252"
    lines = []
    # EndNote writes a byte-order mark, and one left in front of the first `TY` tag makes `rispy`
    # read a valid export as one with no entries.
    data = data.removeprefix(codecs.BOM_UTF8)
    for line in data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n"):
        try:
            lines.append(line.decode())
        except UnicodeDecodeError:
            lines.append(line.decode(older, errors="replace"))
    return "\n".join(lines)


def parse_ris(data: bytes) -> tuple[ImportedEntry, ...]:
    """A `.ris` export — EndNote's, or any vendor's RIS interchange (§16.1)."""
    try:
        text = _decoded(data)
        records = _RIS.parse_lines(_ris_lines(text))
    except Exception as error:
        raise UnrecognisedReferenceFileError(f"not a readable RIS file: {error}") from error
    # `rispy` keeps a record only once its `ER` line is read, so a file cut short loses its last
    # record without a word, and a record missing its `ER` swallows the one after it. Every `TY`
    # line opens a record, so fewer records than `TY` lines is a damaged file — refused whole,
    # rather than imported as if it were all there.
    opened = sum(1 for line in text.split("\n") if _RIS.parse_line(line)[0] == "TY")
    if len(records) != opened:
        raise UnrecognisedReferenceFileError(
            f"the RIS file is incomplete: {opened} records begin and {len(records)} end"
        )
    if not records:
        raise UnrecognisedReferenceFileError("the RIS file contains no entries")
    return tuple(_from_ris(record) for record in records)


_RIS: Final = RisParser()

_RIS_TEXTS: Final = frozenset(_RIS.mapping) - {*_RIS.list_tags, "TY", "ER"}
"""The tags whose value is one text, which may run on over the lines after it. A line after any
other is another value."""


def _ris_lines(text: str) -> Iterator[str]:
    """The lines of `text`, with a value that runs over several of them on one: the parser writes
    a value out again for each line it adds to it."""
    value: list[str] = []
    for line in text.split("\n"):
        tag, said = _RIS.parse_line(line)
        if tag is None and value:
            value.append(said)
            continue
        if value:
            yield " ".join(value)
            value = []
        if tag in _RIS_TEXTS:
            value = [line.rstrip()]
        else:
            yield line
    if value:
        yield " ".join(value)


_WHOLE_WORKS: Final = frozenset({ItemType.BOOK, ItemType.THESIS, ItemType.REPORT})
"""The types whose RIS `SP` alone is how many pages the work has, not where it starts."""


def _ris_pages(record: dict[str, object]) -> str | None:
    start, end = stated(record.get("start_page")), stated(record.get("end_page"))
    if start is None or end is None:
        whole = canonical_type(stated(record.get("type_of_reference"))) in _WHOLE_WORKS
        return None if whole else page_range(start or end)
    return page_range(start if start == end else f"{start}-{end}")


_BODY: Final = re.compile(
    r"(?!\A[^\s,،]+\s*[,،])"
    r"\b(?:academy|agency|association|authority|cent(?:er|ral|re)|clinic|collaboration|college|"
    r"commission|committee|company|consortium|corporation|council|department|federal|federation|"
    r"foundation|government|group|inc|institut(?:e|ion)|international|laborator(?:y|ies)|library|"
    r"ministry|museum|national|nations|office|organi[sz]ation|publishing|rights|school|services|"
    r"society|team|union|university|world|for|of|"
    r"(?:ال)?(?:منظمة|جمعية|مؤسسة|معهد|جامعة|مجلس|لجنة|وزارة|دائرة|هيئة|مركز|شركة|بنك|اتحاد))\b",
    re.IGNORECASE,
)
"""A word that marks an organisation's name, unless it is the whole family name: `Union, Ann`.

A file seldom marks an organisation as one: Google Scholar writes `World Health Organization` as
it would a person, who would be cited as `Organization, W. H.` The few people called by such a
word are kept as the file writes them (`Jason Rights`)."""


def _written_names(names: Iterable[str]) -> tuple[Author, ...]:
    """Names as RIS and EndNote write them: a person `Family, Given`, and any other whole.

    EndNote ends an organisation's name with a comma, and doubles a comma that is part of it."""
    authors = []
    for name in names:
        parts = [part.strip() for part in NAME_SEPARATOR.split(name)]
        if len(parts) == 2 and all(parts) and not _BODY.search(name):
            authors.append(Author(family=parts[0], given=parts[1]))
        elif whole := name.replace(",,", ",").strip(" ,\N{ARABIC COMMA}"):
            authors.append(Author(literal=whole))
    return tuple(authors)


def _from_ris(record: dict[str, object]) -> ImportedEntry:
    # `AU` and `A1` are both the RIS tag for an author; an exporter writes one or the other, so
    # an `A1` name already listed under `AU` is the same author written twice.
    authors = _written_names(_as_list(record.get("authors")))
    first = _written_names(_as_list(record.get("first_authors")))
    listed = frozenset(authors)
    year_raw = record.get("year") or record.get("publication_year")
    # `UR` is a list tag, which `rispy` files under `urls`.
    urls = tuple(url for url in (str(url).strip() for url in _as_list(record.get("urls"))) if url)
    # `AB` and `N2` are both the RIS abstract tag.
    abstract = record.get("abstract") or record.get("notes_abstract")
    container = stated(
        record.get("journal_name")
        or record.get("alternate_title3")
        or record.get("secondary_title")
    )
    publisher = stated(record.get("publisher"))
    kind = stated(record.get("type_of_reference"))
    return ImportedEntry(
        title=str(record.get("title") or record.get("primary_title") or UNTITLED),
        authors=(*authors, *(name for name in first if name not in listed)),
        year=year_from_date(str(year_raw) if year_raw is not None else None),
        # `DO` is the DOI tag, but older EndNote exports and several publisher exports leave it
        # out and carry the identifier in `UR` (as a resolver link) or in `M3` (the "type of
        # work" tag, used as a free field).
        doi=_first_doi(record.get("doi"), *urls, record.get("type_of_work")),
        venue=_venue(kind, container, publisher) or publisher,
        url=urls[0] if urls else None,
        abstract=str(abstract) if abstract else None,
        volume=stated(record.get("volume")),
        issue=stated(record.get("number")),
        pages=_ris_pages(record),
        publisher=publisher,
        place=stated(record.get("place_published")),
        edition=stated(record.get("edition")),
        editors=_written_names(_as_list(record.get("secondary_authors"))),
        published_on=iso_date(record.get("date")) or iso_date(year_raw),
        accessed_on=whole_date(record.get("access_date")),
        item_type=kind,
        raw=dict(record.items()),
    )


def _venue(kind: str | None, container: str | None, publisher: str | None) -> str | None:
    """What a record appeared in, or who issued a book, a thesis or a report: what one of those
    names beside its publisher is a series."""
    if canonical_type(kind) in _WHOLE_WORKS:
        return publisher or container
    return container


def parse_bibtex(data: bytes) -> tuple[ImportedEntry, ...]:
    """A `.bib` export (§16.1), BibTeX or biblatex."""
    try:
        entries = list(_bibtex_entries(_decoded(data)))
    except (KeyError, ValueError) as error:
        raise UnrecognisedReferenceFileError(f"not a readable BibTeX file: {error}") from error
    if not entries:
        raise UnrecognisedReferenceFileError("the BibTeX file contains no entries")
    return tuple(_from_bibtex(entry) for entry in entries)


_BIBTEX_ENTRY: Final = re.compile(r"(?:^|(?<=[})]))[ \t]*@\s*([A-Za-z]+)\s*[{(]", re.MULTILINE)
"""Where an entry begins: `@type{` or `@type(` at the start of a line, or right after another."""

_BIBTEX_FIELD: Final = re.compile(r"""[^={}"]+=\s*(?:[{"]|\d+\s*\Z)""")
"""What stands where an entry's key belongs, if its program gave it none: its first field. A key
may hold a `=` too."""

_BIBTEX_NON_REFERENCES: Final = frozenset({"comment", "preamble", "set", "xdata"})
"""The `@` commands that are no reference of their own: BibTeX's comment and preamble, and
biblatex's `@set` (a group of other entries) and `@xdata` (fields other entries inherit)."""


def _bibtex_entries(text: str) -> Iterator[dict[str, str]]:
    """Each reference in `text`: its type as `ENTRYTYPE`, its key as `ID`, and its fields.

    Each is read to its own closing delimiter, so an `@word{` on a line of its abstract is part of
    that abstract and not a second entry. One with no field is no reference.
    """
    strings = {month: month for month in _MONTHS}  # The ones every style defines.
    room = MAX_FILE_BYTES

    def meaning(word: str) -> str:
        """The text an abbreviation stands for. It may be made of others, so a few lines can stand
        for more text than there is memory for."""
        nonlocal room
        stands_for = strings[word.casefold()]
        room -= len(stands_for)
        if room < 0:
            raise ValueError("its abbreviations stand for more text than a file may hold")
        return stands_for

    position = 0
    while (start := _BIBTEX_ENTRY.search(text, position)) is not None:
        opener = start.end() - 1
        end = _closing_delimiter(text, opener)
        if end is None:
            raise ValueError("it is incomplete: an entry never closes")
        position = end + 1
        kind, entry = start[1].casefold(), text[opener + 1 : end]
        if kind in _BIBTEX_NON_REFERENCES:
            continue
        key, _, rest = entry.partition(",")
        if kind == "string" or _BIBTEX_FIELD.match(key):
            key, rest = "", entry
        fields = _bibtex_fields(rest, meaning)
        if kind == "string":
            strings |= fields
        elif fields:
            yield {"ENTRYTYPE": kind, "ID": key.strip(), **fields}


def _closing_delimiter(text: str, opener: int) -> int | None:
    """Where the entry opened by the `{` or `(` at `opener` closes, or `None` if it never does.

    Braces inside a field nest, and a `)` inside braces or quotation marks is text, so only the
    delimiter at the entry's own level closes it.
    """
    parenthesised = text[opener] == "("
    depth, quoted = 0, False
    for index in range(opener + 1, len(text)):
        character = text[index]
        if character == "{":
            depth += 1
        elif character == "}":
            if depth == 0:
                return None if parenthesised else index
            depth -= 1
        elif depth == 0 and character == '"':
            quoted = not quoted
        elif depth == 0 and character == ")" and parenthesised and not quoted:
            return index
    return None


_BIBTEX_PIECE: Final = re.compile(r"""\s*([^\s"#%'(),={}]+)\s*=|[{}",#=]|[^{}",#=]+""")
"""The `name =` a field begins with, a character that means something, or the text up to one."""


def _bibtex_fields(entry: str, meaning: Callable[[str], str]) -> dict[str, str]:
    """The fields of `entry`, each value without the braces or the quotation marks round it.

    A word with neither round it is a number, or an abbreviation that `meaning` writes out.
    """
    fields: dict[str, str] = {}
    name = ""
    value: list[str] = []
    depth, quoted = 0, False
    for piece in _BIBTEX_PIECE.finditer(f"{entry},"):
        mark = piece[0]
        if mark == "}":
            depth -= 1
        if mark == '"' and depth == 0:
            quoted = not quoted
        elif depth or quoted:
            value.append(mark)
        elif mark == "," or piece[1]:
            if name or value:
                fields.setdefault(name, "".join(value))
            name, value = (piece[1] or "").casefold(), []
        elif (word := mark.strip()) and word not in "{}#":
            value.append(word if word.isdecimal() else meaning(word))
        if mark == "{":
            depth += 1
    if quoted or "" in fields:
        raise ValueError("a quotation in it never closes, or a value has no name")
    return fields


_NAME_LIST_MARK: Final = re.compile(r"[{}]| and ", re.IGNORECASE)


def _bibtex_names(field: str) -> tuple[Author, ...]:
    """A BibTeX name list, split on the ` and ` that separates names, never one inside braces:
    `{Johnson and Johnson}` is one corporate author."""
    text = " ".join(field.split())
    names: list[str] = []
    depth = 0
    start = 0
    for found in _NAME_LIST_MARK.finditer(text):
        if found[0] == "{":
            depth += 1
        elif found[0] == "}":
            depth = max(depth - 1, 0)
        elif depth == 0:
            names.append(text[start : found.start()])
            start = found.end()
    names.append(text[start:])
    if names[-1] == "others":  # BibTeX's "et al.", which Google Scholar ends a long list with.
        names.pop()
    return tuple(name for written in names if (name := bibtex_name(written)).display())


def bibtex_name(written: str) -> Author:
    """One name as BibTeX reads it: `Ludwig van Beethoven`, `van Beethoven, Ludwig` or
    `King, Jr., Martin Luther`, with its family name and its given names apart.

    An organisation is kept whole, and so is a name of one word, as a braced name is. So is one
    that ends in a suffix (`Martin Luther King Jr.`), which BibTeX would take for a name, and one
    with neither a comma nor a capital letter: BibTeX tells the parts of a name by their case,
    which Arabic does not have.
    """
    name = written.replace("\N{ARABIC COMMA}", ",").strip()
    parts: dict[str, list[str]] = {}
    whole = _BODY.search(name) or SUFFIX.search(name.replace("~", " "))
    if not whole and ("," in name or any(letter.isupper() for letter in name)):
        # It raises for a name with too many commas, or one that ends in a backslash.
        with suppress(InvalidName, StopIteration):
            parts = splitname(name)
    given = latex_text(" ".join(parts.get("first", ())))
    family = latex_text(
        " ".join(word for part in ("von", "last", "jr") for word in parts.get(part, ()))
    )
    if given and family:
        return Author(given=given, family=family)
    return Author(literal=latex_text(name).strip(" ,"))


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


def _bibtex_date(fields: dict[str, str | None]) -> str | None:
    """biblatex's `date`, or BibTeX's `year` with its `month` (a number, or an English name)."""
    if written := iso_date(fields.get("date")):
        return written
    year = iso_date(fields.get("year"))
    month = (fields.get("month") or "").casefold()
    if year is None or len(year) != 4 or not month:
        return year
    if month[:3] in _MONTHS:
        month = str(_MONTHS.index(month[:3]) + 1)
    return iso_date(f"{year}-{month}")


_ADDRESS_MARKUP: Final = re.compile(r"\\url\b|[\\{}]")


def _address(value: str) -> str | None:
    """A DOI or a web address without the LaTeX round it. A bare `~` in one is its own."""
    return stated(_ADDRESS_MARKUP.sub("", value.replace(r"\textasciitilde", "~")))


def _from_bibtex(entry: dict[str, str]) -> ImportedEntry:
    fields = {name: stated(latex_text(value)) for name, value in entry.items()}
    url = _address(entry.get("url", ""))
    return ImportedEntry(
        title=fields.get("title") or UNTITLED,
        authors=_bibtex_names(entry.get("author", "")),
        # biblatex writes `date` (ISO 8601) where BibTeX writes `year`.
        year=year_from_date(fields.get("year") or fields.get("date")),
        doi=_first_doi(_address(entry.get("doi", "")), url),
        # Where each entry type keeps its venue: a journal (`journaltitle` in biblatex), the
        # book or proceedings a part appeared in, the school a thesis was written at and the
        # institution a report was issued by — the same fields `bibliography.to_bibtex` writes,
        # so an exported `.bib` reads back with its venue — and a book's publisher.
        venue=fields.get("journal")
        or fields.get("journaltitle")
        or fields.get("booktitle")
        or fields.get("school")
        or fields.get("institution")
        or fields.get("publisher"),
        url=url,
        abstract=fields.get("abstract"),
        volume=fields.get("volume"),
        # biblatex's `issue` names a season or a special issue; the number is what is cited.
        issue=fields.get("number") or fields.get("issue"),
        pages=page_range(fields.get("pages")),
        publisher=fields.get("publisher"),
        place=fields.get("address") or fields.get("location"),
        edition=fields.get("edition"),
        editors=_bibtex_names(entry.get("editor", "")),
        published_on=_bibtex_date(fields),
        accessed_on=whole_date(fields.get("urldate")),
        item_type=entry.get("ENTRYTYPE") or None,
        vendor_item_id=entry.get("ID") or None,
        raw=dict(entry),
    )


def parse_endnote_xml(data: bytes) -> tuple[ImportedEntry, ...]:
    """EndNote's own `.xml` export (§16.1). Parsed through `defusedxml` — see this
    module's docstring for why."""
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, LookupError, ValueError) as error:
        # `ValueError` is what `defusedxml` raises for a rejected external entity or an
        # oversized entity expansion, and either is exactly as unreadable as a file that does
        # not parse at all (§16.1's file-import boundary makes no distinction a caller needs
        # between the two). It is also what the parser raises for an encoding of several bytes a
        # character (`GB18030`), and `LookupError` for one no codec answers to (`UTF-8-BOM`).
        raise UnrecognisedReferenceFileError(f"not a readable EndNote XML file: {error}") from error
    # Where EndNote keeps them, or right under the root, and not at any depth: a record inside
    # another's title would be read once for each record it is in.
    records = root.findall("./records/record") or root.findall("./record")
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
    container = _text(record.find("./titles/secondary-title"))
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
    authors = [_text(each) for each in record.findall("./contributors/authors/author")]
    editors = [_text(each) for each in record.findall("./contributors/secondary-authors/author")]

    return ImportedEntry(
        title=title or UNTITLED,
        authors=_written_names(authors),
        year=year_from_date(year),
        doi=doi or None,
        venue=_venue(item_type, container or None, publisher or None),
        url=url or None,
        abstract=abstract or None,
        volume=volume or None,
        issue=issue or None,
        pages=page_range(pages),
        publisher=publisher or None,
        place=place or None,
        edition=edition or None,
        editors=_written_names(editors),
        published_on=iso_date(year),
        accessed_on=whole_date(accessed),
        item_type=item_type,
        vendor_item_id=rec_number or None,
        # Every field read, not a few of them: a re-uploaded record with nothing else to be
        # recognised by is recognised by being identical (`service._known`), so two
        # records that differ only in DOI, author, link or type must differ here too.
        raw={
            "rec_number": rec_number,
            "ref_type": item_type or "",
            "work_type": work_type,
            "title": title,
            "authors": authors,
            "venue": container,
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
            "editors": editors,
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
