"""BibTeX and RIS export — hand-written serialisation against Eulen's own small,
controlled field set (§16.1, §16.4).

**Writing, not a library's writer.** `reference_manager/file_import.py` reads BibTeX and
RIS because a student's upload is untrusted input a real parser should own; writing is
the opposite problem; the field set is `ReferenceImportRecord`'s own five or six columns,
and there is nothing on this side of the boundary that benefits from a general-purpose
library's escaping and formatting choices over doing it directly.

**Two inputs, both defensible degradations of the same shape.** A `reference_import`
Library item has a real `ReferenceImportRecord` behind it — full author/year/venue/DOI —
and exports as a complete entry. Every other kind (`upload`, `pinned_passage`,
`bookmark`) exports as a minimal `@misc`/`GEN` entry carrying only a title, because
that is honestly all Eulen knows about it — no author or year is fabricated to fill a
field a citation manager would otherwise expect.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from eulen.workspace.models import LibraryItem, ReferenceImportRecord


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
    item_type: str = "misc"


_BIBTEX_TYPE_MAP: dict[str, str] = {
    "journalArticle": "article",
    "book": "book",
    "bookSection": "incollection",
    "conferencePaper": "inproceedings",
    "thesis": "phdthesis",
    "report": "techreport",
}
_RIS_TYPE_MAP: dict[str, str] = {
    "journalArticle": "JOUR",
    "book": "BOOK",
    "bookSection": "CHAP",
    "conferencePaper": "CONF",
    "thesis": "THES",
    "report": "RPRT",
}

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
            item_type=record.item_type or "misc",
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
    entry_type = _BIBTEX_TYPE_MAP.get(citable.item_type, "misc")
    fields: list[tuple[str, str]] = [("title", citable.title)]
    if citable.authors:
        fields.append(("author", " and ".join(citable.authors)))
    if citable.year is not None:
        fields.append(("year", str(citable.year)))
    if citable.venue:
        fields.append(("journal" if entry_type == "article" else "publisher", citable.venue))
    if citable.doi:
        fields.append(("doi", citable.doi))
    if citable.url:
        fields.append(("url", citable.url))
    body = ",\n".join(f"  {name} = {{{_escape_braces(value)}}}" for name, value in fields)
    return f"@{entry_type}{{{citable.key},\n{body}\n}}\n"


def _escape_braces(value: str) -> str:
    return value.replace("{", r"\{").replace("}", r"\}")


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
    ris_type = _RIS_TYPE_MAP.get(citable.item_type, "GEN")
    lines = [f"TY  - {ris_type}"]
    lines.extend(f"AU  - {_single_line(author)}" for author in citable.authors)
    lines.append(f"TI  - {_single_line(citable.title)}")
    if citable.year is not None:
        lines.append(f"PY  - {citable.year}")
    if citable.venue:
        lines.append(f"JO  - {_single_line(citable.venue)}")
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
