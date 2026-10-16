"""BibTeX and RIS export — hand-written serialisation against Eulen's own small,
controlled field set (§16.1, §16.4).

**Writing, not a library's writer.** `reference_manager/file_import.py` reads BibTeX and
RIS because a student's upload is untrusted input a real parser should own; writing is
the opposite problem; the field set is `ReferenceImportRecord`'s own few columns,
and there is nothing on this side of the boundary that benefits from a general-purpose
library's escaping and formatting choices over doing it directly.

**One canonical type, whatever the vendor called it.** The raw type a vendor gave is kept on
the record (`item_type`, `raw_metadata`), and `canonical_type` reduces it to Eulen's own
vocabulary so a Mendeley, RIS, BibTeX or EndNote article exports as `@article`/`JOUR` rather
than the `@misc`/`GEN` every non-Zotero source used to fall through to — and so the venue is
written to the field its entry type expects (`journal`, `booktitle`, `publisher`, `school`),
not always to `publisher`.

**Two inputs, both defensible degradations of the same shape.** A `reference_import`
Library item has a real `ReferenceImportRecord` behind it — full author/year/venue/DOI/abstract
— and exports as a complete entry. Every other kind (`upload`, `pinned_passage`,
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
from typing import Final

from eulen.workspace.models import LibraryItem, ReferenceImportRecord
from eulen.workspace.reference_manager.entries import canonical_type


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
    item_type: str = "misc"
    """A canonical `ItemType` value (`entries.canonical_type`), whatever the vendor called it."""


_BIBTEX_TYPES: Final[dict[str, str]] = {
    "article": "article",
    "book": "book",
    "chapter": "incollection",
    "conference": "inproceedings",
    "thesis": "phdthesis",
    "report": "techreport",
    "dataset": "misc",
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

_KEY_SAFE_PATTERN = re.compile(r"[^A-Za-z0-9]+")


def citable_from(item: LibraryItem, record: ReferenceImportRecord | None) -> Citable:
    """The exportable fields for one Library item.

    `record` is present exactly for `reference_import` items; every other kind
    degrades to a title-only citation, honestly rather than by inventing an author.
    """
    if record is not None:
        authors = tuple(_author_name(author) for author in record.authors)
        return Citable(
            key=key_for(item.id.hex, record.title),
            title=record.title,
            authors=tuple(name for name in authors if name),
            year=record.year,
            venue=record.venue,
            doi=record.doi,
            url=record.url,
            abstract=record.abstract,
            item_type=canonical_type(record.item_type).value,
        )
    return Citable(key=key_for(item.id.hex, item.title), title=item.title)


def _author_name(author: dict[str, object]) -> str:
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
    if citable.authors:
        fields.append(("author", " and ".join(citable.authors)))
    if citable.year is not None:
        fields.append(("year", str(citable.year)))
    if citable.venue:
        fields.append((_BIBTEX_VENUE_FIELD.get(entry_type, "howpublished"), citable.venue))
    if citable.abstract:
        fields.append(("abstract", citable.abstract))
    if citable.doi:
        fields.append(("doi", citable.doi))
    if citable.url:
        fields.append(("url", citable.url))
    body = ",\n".join(f"  {name} = {{{_escape(value)}}}" for name, value in fields)
    return f"@{entry_type}{{{citable.key},\n{body}\n}}\n"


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
    if citable.abstract:
        lines.append(f"AB  - {_single_line(citable.abstract)}")
    if citable.doi:
        lines.append(f"DO  - {_single_line(citable.doi)}")
    if citable.url:
        lines.append(f"UR  - {_single_line(citable.url)}")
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
    "bibliography_bibtex",
    "bibliography_ris",
    "citable_from",
    "key_for",
    "to_bibtex",
    "to_ris",
]
