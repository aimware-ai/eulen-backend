"""BibTeX and RIS export — hand-written serialisation against Eulen's own small,
controlled field set (§16.1, §16.4).

**Writing, not a library's writer.** `reference_manager/file_import.py` reads BibTeX and
RIS because a student's upload is untrusted input a real parser should own; writing is
the opposite problem; the field set is `ReferenceImportRecord`'s own few columns,
and there is nothing on this side of the boundary that benefits from a general-purpose
library's escaping and formatting choices over doing it directly.

**One canonical type, whatever the vendor called it.** The raw type a vendor gave is kept on
the record (`item_type`), and `canonical_type` reduces it to Eulen's own vocabulary so a
Mendeley, RIS, BibTeX or EndNote article exports as `@article`/`JOUR` rather than the
`@misc`/`GEN` every non-Zotero source used to fall through to — and so the venue is written to
the field its entry type expects (`journal`, `booktitle`, `publisher`, `school`), not always to
`publisher`.

**Export reads the record's normalised columns**, not `raw_metadata`, with one exception: a
thesis's degree, which no column holds and which decides between `@mastersthesis` and
`@phdthesis` (`_thesis_degree`).

**Two inputs, both defensible degradations of the same shape.** A `reference_import`
Library item has a real `ReferenceImportRecord` behind it — full author/year/venue/volume/issue/
pages/DOI/abstract — and exports as a complete entry. Every other kind (`upload`, `pinned_passage`,
`bookmark`) exports as a minimal `@misc`/`GEN` entry carrying only a title, because
that is honestly all Eulen knows about it — no author or year is fabricated to fill a
field a citation manager would otherwise expect.

**LaTeX specials are escaped.** A generated `.bib` is LaTeX source: an unescaped `&`, `%`, `_`,
`$`, `#`, `~`, `^` or `\\` in a title breaks the file or silently mangles it, so every field
value is escaped on the way out (`_escape`). Importing the LaTeX that was in a `.bib` is not
the goal; emitting LaTeX that compiles is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Final

from eulen.workspace.models import LibraryItem, ReferenceImportRecord
from eulen.workspace.reference_manager.entries import ItemType, canonical_type


@dataclass(frozen=True, slots=True)
class Citable:
    """The fields either export format needs, resolved from whichever source a Library
    item actually has."""

    key: str
    title: str
    authors: tuple[str, ...] = ()
    year: int | None = None
    venue: str | None = None
    doi: str | None = None
    url: str | None = None
    abstract: str | None = None
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    """One page or a range written with a single hyphen (`entries.page_range`)."""
    publisher: str | None = None
    place: str | None = None
    edition: str | None = None
    editors: tuple[str, ...] = ()
    published_on: str | None = None
    """The date as far as it is stated (`entries.iso_date`)."""
    accessed_on: date | None = None
    item_type: str = "misc"
    """A canonical `ItemType` value (`entries.canonical_type`), whatever the vendor called it."""

    degree: str | None = None
    """A thesis's degree in its source's own words (`Master's Thesis`, `PhD dissertation`)."""

    degree_level: str | None = None
    """`masters` or `doctoral` where a thesis's degree is known to be one, else `None`."""


_BIBTEX_TYPES: Final[dict[str, str]] = {
    "article": "article",
    "book": "book",
    "chapter": "incollection",
    "conference": "inproceedings",
    "thesis": "phdthesis",
    "report": "techreport",
    "dataset": "misc",
    "webpage": "misc",
    "misc": "misc",
}
"""`ItemType` value → BibTeX entry type."""

_RIS_TYPES: Final[dict[str, str]] = {
    "article": "JOUR",
    "book": "BOOK",
    "chapter": "CHAP",
    "conference": "CONF",
    "thesis": "THES",
    "report": "RPRT",
    "dataset": "DATA",
    "webpage": "ELEC",
    "misc": "GEN",
}
"""`ItemType` value → RIS `TY` tag."""

_BIBTEX_VENUE_FIELD: Final[dict[str, str]] = {
    "article": "journal",
    "incollection": "booktitle",
    "inproceedings": "booktitle",
    "book": "publisher",
    "phdthesis": "school",
    "mastersthesis": "school",
    "techreport": "institution",
}
"""Which BibTeX field a venue belongs in, by entry type; `howpublished` where none fits."""

_RIS_VENUE_TAG: Final[dict[str, str]] = {
    "JOUR": "JO",
    "BOOK": "PB",
    "CHAP": "T2",
    "CONF": "T2",
    "THES": "PB",
    "RPRT": "PB",
}
"""Which RIS tag a venue belongs in, by record type; `T2` (secondary title) where none fits."""

_BIBTEX_ESCAPES: Final[dict[str, str]] = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}
"""The characters that break or corrupt LaTeX, and what each becomes.

Applied in one pass over the value, so an escape this module introduces is never escaped
again — `\textbackslash{}`'s own braces are the reason a `str.replace` chain would be wrong
here.
"""

_PAGE_SPAN: Final = re.compile(r"(?<![^\W_])(?=[^\W\d_]*\d)([^\W_]+)-(?=[^\W\d_]*\d)([^\W_]+)")
"""A first and a last page: a number on both sides, which `A-12` does not have."""

_KEY_SAFE_PATTERN = re.compile(r"[^A-Za-z0-9]+")


def citable_from(item: LibraryItem, record: ReferenceImportRecord | None) -> Citable:
    """The exportable fields for one Library item.

    `record` is present exactly for `reference_import` items; every other kind
    degrades to a title-only citation, honestly rather than by inventing an author.
    """
    if record is not None:
        authors = tuple(author_name(author) for author in record.authors)
        item_type = canonical_type(record.item_type)
        degree, level = _thesis_degree(record) if item_type is ItemType.THESIS else (None, None)
        return Citable(
            key=key_for(item.id.hex, record.title),
            title=record.title,
            authors=tuple(name for name in authors if name),
            year=record.year,
            venue=record.venue,
            doi=record.doi,
            url=record.url,
            abstract=record.abstract,
            volume=record.volume,
            issue=record.issue,
            pages=record.pages,
            publisher=record.publisher,
            place=record.place,
            edition=record.edition,
            editors=tuple(name for editor in record.editors or () if (name := author_name(editor))),
            published_on=record.published_on,
            accessed_on=record.accessed_on,
            item_type=item_type.value,
            degree=degree,
            degree_level=level,
        )
    return Citable(key=key_for(item.id.hex, item.title), title=item.title)


_MASTERS_PATTERN: Final = re.compile(
    r"master|\bmathesis\b|\bm\.?\s?(?:a|s|sc|phil|res|eng)\b|ماجستير", re.IGNORECASE
)
"""A master's degree as sources write it: English, biblatex's `mathesis` key, and Arabic."""

_DOCTORAL_PATTERN: Final = re.compile(
    r"ph\.?\s?d|doctor|\bd\.?\s?phil\b|\bed\.?\s?d\b|دكتوراه", re.IGNORECASE
)
"""A doctorate as sources write it — `phdthesis` included — in English and Arabic."""


def _thesis_degree(record: ReferenceImportRecord) -> tuple[str | None, str | None]:
    """A thesis's degree as its source stated it, and whether that is a master's or a doctorate.

    Every source collapses to one `thesis` type (`entries.canonical_type`), so the degree lives
    only where the source wrote it: BibTeX's own entry type (`@mastersthesis`) or `type` field,
    Zotero's `thesisType`, RIS's `M3` and EndNote's work type. Exporting every thesis as
    `@phdthesis` stated a doctorate the record never claimed.
    """
    raw = record.raw_metadata or {}
    if "ENTRYTYPE" in raw:  # a BibTeX record, whose other fields are BibTeX's
        stated = raw.get("type")
    else:
        stated = raw.get("thesisType") or raw.get("type_of_work") or raw.get("work_type")
    degree = str(stated).strip() if stated else None
    entry_type = (record.item_type or "").casefold()
    if entry_type == "mastersthesis" or (degree and _MASTERS_PATTERN.search(degree)):
        return degree, "masters"
    if entry_type == "phdthesis" or (degree and _DOCTORAL_PATTERN.search(degree)):
        return degree, "doctoral"
    return degree, None


def author_name(author: dict[str, object]) -> str:
    """One stored author as the name a reader sees: the literal form where the source gave one,
    else given and family names together."""
    literal = author.get("literal")
    if literal:
        return str(literal).strip()
    given = author.get("given", "")
    family = author.get("family", "")
    return f"{given} {family}".strip()


def key_for(identifier: str, title: str) -> str:
    slug = _KEY_SAFE_PATTERN.sub("", title)[:24] or "item"
    return f"{slug}{identifier[:8]}"


def to_bibtex(citable: Citable) -> str:
    entry_type = _BIBTEX_TYPES.get(citable.item_type, "misc")
    fields: list[tuple[str, str]] = [("title", citable.title)]
    if citable.item_type == ItemType.THESIS.value:
        if citable.degree_level == "masters":
            entry_type = "mastersthesis"
        elif citable.degree_level is None:
            # BibTeX has no thesis type that claims no degree, so a thesis whose degree is not
            # known to be a doctorate keeps `@phdthesis` with `type`, which every standard style
            # prints in place of "PhD thesis" — the source's own words, or just "Thesis".
            fields.append(("type", citable.degree or "Thesis"))
    if citable.authors:
        fields.append(("author", " and ".join(citable.authors)))
    if citable.year is not None:
        fields.append(("year", str(citable.year)))
    if citable.venue:
        fields.append((_BIBTEX_VENUE_FIELD.get(entry_type, "howpublished"), citable.venue))
    if citable.volume:
        fields.append(("volume", citable.volume))
    if citable.issue:
        fields.append(("number", citable.issue))
    if citable.pages:
        # BibTeX sets a range with an en dash, which it writes as two hyphens.
        fields.append(("pages", _PAGE_SPAN.sub(r"\1--\2", citable.pages)))
    if publisher := _other_publisher(citable):
        fields.append(("publisher", publisher))
    if citable.place:
        fields.append(("address", citable.place))
    if citable.edition:
        fields.append(("edition", citable.edition))
    if citable.editors:
        fields.append(("editor", " and ".join(citable.editors)))
    if citable.published_on and len(citable.published_on) > 4:
        fields.append(("month", str(int(citable.published_on[5:7]))))
    if citable.abstract:
        fields.append(("abstract", citable.abstract))
    if citable.doi:
        fields.append(("doi", citable.doi))
    if citable.url:
        fields.append(("url", citable.url))
    if citable.accessed_on:
        fields.append(("urldate", citable.accessed_on.isoformat()))
    body = ",\n".join(f"  {name} = {{{_escape(value)}}}" for name, value in fields)
    return f"@{entry_type}{{{citable.key},\n{body}\n}}\n"


def _other_publisher(citable: Citable) -> str | None:
    """The publisher, where the venue is not already that same body."""
    return None if citable.publisher == citable.venue else citable.publisher


def _escape(value: str) -> str:
    """`value`, safe to sit inside a BibTeX field's braces."""
    return "".join(_BIBTEX_ESCAPES.get(character, character) for character in value)


def _single_line(value: str) -> str:
    """A field value with every line-break collapsed to a space.

    RIS is a line-oriented format — one `TAG  - value` per line — so an embedded
    newline in a title or author name is not merely untidy, it is a forged field: a
    title of `"Real Title\\nAU  - Someone Else"` would inject a fake `AU` line that
    RIS's own tag prefix makes indistinguishable from a real one. Collapsing rather than
    stripping keeps the text readable instead of concatenating two words together.
    """
    return " ".join(value.splitlines())


def to_ris(citable: Citable) -> str:
    ris_type = _RIS_TYPES.get(citable.item_type, "GEN")
    lines = [f"TY  - {ris_type}"]
    lines.extend(f"AU  - {_single_line(author)}" for author in citable.authors)
    lines.append(f"TI  - {_single_line(citable.title)}")
    if citable.year is not None:
        lines.append(f"PY  - {citable.year}")
    if citable.venue:
        lines.append(f"{_RIS_VENUE_TAG.get(ris_type, 'T2')}  - {_single_line(citable.venue)}")
    if citable.volume:
        lines.append(f"VL  - {_single_line(citable.volume)}")
    if citable.issue:
        lines.append(f"IS  - {_single_line(citable.issue)}")
    if citable.pages:
        pages = _single_line(citable.pages)
        # Only a plain range has an end: `1-3, 7-9` and the single page `A-12` are kept whole.
        if span := _PAGE_SPAN.fullmatch(pages):
            lines.extend((f"SP  - {span[1]}", f"EP  - {span[2]}"))
        else:
            lines.append(f"SP  - {pages}")
    if publisher := _other_publisher(citable):
        lines.append(f"PB  - {_single_line(publisher)}")
    if citable.place:
        lines.append(f"CY  - {_single_line(citable.place)}")
    if citable.edition:
        lines.append(f"ET  - {_single_line(citable.edition)}")
    lines.extend(f"A2  - {_single_line(editor)}" for editor in citable.editors)
    if citable.published_on and len(citable.published_on) > 4:
        # RIS writes a date with its slashes whether or not the day is known.
        # `YYYY/MM/DD/`: RIS keeps its slashes whether or not the day is known.
        parts = [*citable.published_on.split("-"), "", ""][:4]
        lines.append(f"DA  - {'/'.join(parts)}")
    if ris_type == "THES" and citable.degree:
        # `M3`, RIS's type of work, is where a thesis's degree goes.
        lines.append(f"M3  - {_single_line(citable.degree)}")
    if citable.abstract:
        lines.append(f"AB  - {_single_line(citable.abstract)}")
    if citable.doi:
        lines.append(f"DO  - {_single_line(citable.doi)}")
    if citable.url:
        lines.append(f"UR  - {_single_line(citable.url)}")
    if citable.accessed_on:
        lines.append(f"Y2  - {citable.accessed_on:%Y/%m/%d}")
    lines.append("ER  - ")
    return "\n".join(lines) + "\n"


def bibliography_bibtex(citables: tuple[Citable, ...]) -> str:
    """A multi-entry `.bib` file — export of the whole Library selection, not one item
    at a time (§16.4)."""
    return "\n".join(to_bibtex(citable) for citable in citables)


def bibliography_ris(citables: tuple[Citable, ...]) -> str:
    return "\n".join(to_ris(citable) for citable in citables)


__all__ = [
    "Citable",
    "author_name",
    "bibliography_bibtex",
    "bibliography_ris",
    "citable_from",
    "key_for",
    "to_bibtex",
    "to_ris",
]
