"""References written in a citation style: the entry a bibliography carries and the citation that
goes in the text (§16.4).

**Formatted by a maintained citation engine, never by a model and never by hand.** Typst's engine
runs the published definitions of the six styles Eulen offers (`services.skills`, which teaches a
model the same six). A model asked for a reference list invents what a record lacks; this prints
what the record holds and the style's own words for what it does not (`n.d.`).

**A reference's text is data.** The engine reads `$…$` in a title as a formula, and a formula can
run code, so every character it gives a meaning is escaped (`_plain`), and it can read nothing but
its own instructions besides. What it cannot read, an address or a date that is not one, is left
out, because it would refuse the whole list for it.

**Each reference is written in the language of its own title.** An Arabic source is listed with
Arabic terms and punctuation and an English one with English ones, whichever language the document
is in, which is how a bilingual reference list is written; the document's language decides only
which come first (`_ordered`).

What the engine gets wrong is put right here, each with a test: it changes the capitals in a
journal's name, calls an article with no volume a preprint, and leaves some entries without their
full stop.
"""

from __future__ import annotations

import json
import re
import tempfile
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Final

import typst
from pydantic import AnyHttpUrl, ValidationError

from eulen.accounts.models import Language
from eulen.workspace.bibliography import citable_from
from eulen.workspace.models import LibraryItem, ReferenceImportRecord
from eulen.workspace.reference_manager.entries import ItemType, canonical_type, stored_names

MAX_REFERENCES: Final = 300
"""The most references formatted at once: under a second of work."""


class CitationStyle(StrEnum):
    """The styles offered, by the identifiers their skills have."""

    APA = "apa"
    MLA = "mla"
    CHICAGO = "chicago"
    TURABIAN = "turabian"
    IEEE = "ieee"
    HARVARD = "harvard"


_ENGINE_STYLE: Final[dict[CitationStyle, str]] = {
    CitationStyle.APA: "apa",
    CitationStyle.MLA: "modern-language-association",
    CitationStyle.CHICAGO: "chicago-notes",
    CitationStyle.TURABIAN: "turabian-fullnote-8",
    CitationStyle.IEEE: "ieee",
    CitationStyle.HARVARD: "harvard-cite-them-right",
}

_NOTES: Final = frozenset({CitationStyle.CHICAGO, CitationStyle.TURABIAN})
"""The styles that cite in a note rather than in the sentence."""

_ENDS_WITHOUT_STOP: Final = frozenset(
    {CitationStyle.MLA, CitationStyle.CHICAGO, CitationStyle.TURABIAN, CitationStyle.HARVARD}
)


@dataclass(frozen=True, slots=True)
class Name:
    """A person's name in two parts, or a whole name in `family` alone."""

    family: str
    given: str = ""


@dataclass(frozen=True, slots=True)
class Reference:
    """What a style needs of one source."""

    key: str
    """The caller's own name for it, given back on what is written."""
    title: str
    kind: ItemType = ItemType.MISC
    authors: tuple[Name, ...] = ()
    editors: tuple[Name, ...] = ()
    published_on: str | None = None
    """`2024`, `2024-05` or `2024-05-17`."""
    venue: str | None = None
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    publisher: str | None = None
    place: str | None = None
    edition: str | None = None
    degree: str | None = None
    doi: str | None = None
    url: str | None = None
    accessed_on: date | None = None

    @property
    def language(self) -> Language:
        return Language.AR if _mostly_arabic(self.title) else Language.EN


@dataclass(frozen=True, slots=True)
class Span:
    text: str
    italic: bool = False


@dataclass(frozen=True, slots=True)
class Written:
    """One reference in a style."""

    key: str
    entry: tuple[Span, ...]
    """Its line in the bibliography, without a number."""
    in_text: tuple[Span, ...]
    """What cites it: `(Smith, 2020)`, `[1]`, or, in a style that cites in notes, the note."""
    number: int | None = None
    """Its number, in a style that numbers its list."""
    language: Language = Language.EN


def write(
    references: Sequence[Reference], style: CitationStyle, *, language: Language
) -> tuple[Written, ...]:
    """Every reference in `style`, in the order its bibliography lists them.

    `references` is in the order the document first cites them, which is the order a numbered
    style keeps. The rest are alphabetical, those in the document's `language` first. References
    are written together, since two works by one author in one year are told apart by a letter.

    Takes about 4 ms a reference, and longer the first time: call it off the event loop.
    """
    if len({reference.key for reference in references}) != len(references):
        raise ValueError("two references have the same key")
    listed = _ordered(references, style, language)
    written: dict[str, Written] = {}
    for own in Language:
        group = [reference for reference in listed if reference.language is own]
        if group:
            written |= _run(group, style, own)
    numbers = {reference.key: number for number, reference in enumerate(listed, start=1)}
    if style is not CitationStyle.IEEE:
        return tuple(written[reference.key] for reference in listed)
    return tuple(
        Written(
            key=reference.key,
            entry=written[reference.key].entry,
            in_text=(Span(f"[{numbers[reference.key]}]"),),
            number=numbers[reference.key],
            language=reference.language,
        )
        for reference in listed
    )


def reference_of(item: LibraryItem, record: ReferenceImportRecord | None) -> Reference:
    """A Library item as a source to cite: everything its record holds, or its title alone."""
    if record is None:
        return Reference(key=str(item.id), title=item.title)
    return Reference(
        key=str(item.id),
        title=record.title,
        kind=canonical_type(record.item_type),
        authors=_names(record.authors),
        editors=_names(record.editors or []),
        published_on=record.published_on or (str(record.year) if record.year else None),
        venue=record.venue,
        volume=record.volume,
        issue=record.issue,
        pages=record.pages,
        publisher=record.publisher,
        place=record.place,
        edition=record.edition,
        degree=citable_from(item, record).degree,
        doi=record.doi,
        url=record.url,
        accessed_on=record.accessed_on,
    )


# --------------------------------------------------------------------------- what goes in ---


def _names(stored: Sequence[dict[str, Any]]) -> tuple[Name, ...]:
    """Stored names in two parts, or whole where that is how they are stored."""
    return tuple(
        Name(family=name.family, given=name.given) if name.family else Name(name.display())
        for name in stored_names(stored)
    )


_ACTIVE: Final = re.compile(r"[\\${}]")


def _line(text: str | None) -> str:
    """`text` on one line, without the characters no page can hold: control characters, and code
    points that stand for none."""
    return " ".join(
        "".join(
            " " if unicodedata.category(each) in ("Cc", "Cn") else each for each in text or ""
        ).split()
    )


def _plain(text: str) -> str:
    """`text` as the engine prints it unchanged, with nothing in it read as markup or code."""
    return _ACTIVE.sub(lambda found: "\\" + found[0], _line(text))


def _verbatim(text: str) -> str:
    """`text` with its capitals kept: a journal's name is not a title to put in title case."""
    return "{" + _plain(text) + "}"


def _person(name: Name) -> dict[str, str]:
    """A name, which the engine prints as it is given."""
    given = _line(name.given)
    return {"name": _line(name.family)} | ({"given-name": given} if given else {})


def _address(written: str | None) -> str | None:
    """A web address, spelled as the engine prints it."""
    address = _line(written)
    try:
        return str(AnyHttpUrl(f"https://{address}" if address.startswith("www.") else address))
    except ValidationError:
        return None


_DATE: Final = re.compile(r"([0-9]{4})(?:-(0[1-9]|1[0-2])(?:-([0-9]{2}))?)?")


def _date(written: str | None) -> str | None:
    """As much of a date as is one."""
    found = _DATE.match(written or "")
    if found is None:
        return None
    try:
        return date.fromisoformat(found[0]).isoformat()
    except ValueError:
        return f"{found[1]}-{found[2]}" if found[2] else found[1]


def _entry(reference: Reference) -> dict[str, Any]:
    """One reference in the engine's own bibliography format."""
    kind = reference.kind
    entry: dict[str, Any] = {"title": _plain(reference.title)}
    if reference.authors:
        entry["author"] = [_person(name) for name in reference.authors]
    if dated := _date(reference.published_on):
        entry["date"] = dated
    if edition := _line(reference.edition):
        entry["edition"] = edition
    if pages := _line(reference.pages):
        entry["page-range"] = pages
    if doi := _line(reference.doi):
        entry["serial-number"] = {"doi": doi}
    elif address := _address(reference.url):
        entry["url"] = (
            {"value": address, "date": reference.accessed_on.isoformat()}
            if reference.accessed_on
            else address
        )

    # What issued a work that stands alone may be in either field: a vendor puts a book's
    # publisher, a thesis's university and a report's institution in `venue`.
    contained = kind in (ItemType.ARTICLE, ItemType.CHAPTER, ItemType.CONFERENCE, ItemType.WEBPAGE)
    issuer = reference.publisher or (None if contained else reference.venue)
    publisher: dict[str, str] = {"name": _verbatim(issuer)} if issuer else {}
    if publisher and reference.place:
        publisher["location"] = _verbatim(reference.place)
    numbering = {
        name: value
        for name, value in (("volume", _line(reference.volume)), ("issue", _line(reference.issue)))
        if value
    }
    editors = [_person(name) for name in reference.editors]
    parent: dict[str, Any] = {}
    if contained and reference.venue:
        parent = {"title": _verbatim(reference.venue)}

    match kind:
        case ItemType.ARTICLE:
            entry["type"] = "article"
            parent |= {"type": "periodical"} | numbering
        case ItemType.CHAPTER | ItemType.CONFERENCE:
            entry["type"] = "chapter"
            parent |= {"type": "book"} | numbering
            if editors:
                parent["editor"] = editors
            if publisher:
                parent["publisher"] = publisher
        case ItemType.WEBPAGE:
            entry["type"] = "web"
            parent |= {"type": "web"}
            if publisher and not reference.venue:
                parent["title"] = publisher["name"]
        case ItemType.THESIS:
            degree = reference.degree or _THESIS[reference.language]
            entry |= {"type": "thesis", "genre": _verbatim(degree)}
        case ItemType.DATASET:
            entry |= {"type": "report", "genre": _DATASET[reference.language]}
        case ItemType.REPORT:
            entry["type"] = "report"
        case ItemType.BOOK | ItemType.MISC:
            entry["type"] = "book"
    if not contained:
        entry |= {name: value for name, value in numbering.items() if name == "volume"}
        if editors:
            entry["editor"] = editors
        if publisher:
            entry["publisher"] = publisher
    if parent.get("title"):
        entry["parent"] = parent
    elif kind is ItemType.ARTICLE:
        entry |= numbering
    return entry


_THESIS: Final = {Language.EN: "Thesis", Language.AR: "رسالة جامعية"}
_DATASET: Final = {Language.EN: "Data set", Language.AR: "مجموعة بيانات"}


# ------------------------------------------------------------------------------- the order ---

_LEADING_ARTICLE: Final = re.compile(r"^(?:the|an?)\s+|^ال(?=\w{2})")


def _sortable(text: str) -> str:
    """A name or title as an alphabetical list files it: no case, accents, marks, punctuation or
    leading article, and one form of the alef."""
    decomposed = unicodedata.normalize("NFKD", text)
    bare = "".join(each for each in decomposed if not unicodedata.combining(each))
    words = " ".join(re.sub(r"[^\w\s]", " ", bare).casefold().replace("ـ", "").split())
    return _LEADING_ARTICLE.sub("", words)


def _ordered(
    references: Sequence[Reference], style: CitationStyle, language: Language
) -> list[Reference]:
    if style is CitationStyle.IEEE:
        return list(references)

    def place(reference: Reference) -> tuple[object, ...]:
        title = _sortable(reference.title)
        names = [
            part
            for name in reference.authors or reference.editors
            for part in (_sortable(name.family), _sortable(name.given))
        ] or [title]
        # A work with no date comes before the dated ones by the same author.
        dated = (
            reference.published_on or ""
            if style in (CitationStyle.APA, CitationStyle.HARVARD)
            else ""
        )
        return reference.language is not language, names, dated[:4], title, dated

    return sorted(references, key=place)


# --------------------------------------------------------------------------- what comes out ---


@dataclass(slots=True)
class _Page(HTMLParser):
    """The engine's page read back: a paragraph for each citation, a heading for each entry, and
    the notes, in the order they were asked for."""

    citations: list[list[Span]] = field(default_factory=list)
    entries: list[list[Span]] = field(default_factory=list)
    notes: list[list[Span]] = field(default_factory=list)
    _into: list[Span] | None = None
    _italic: int = 0
    _raised: int = 0
    _in_notes: bool = False

    def __post_init__(self) -> None:
        super().__init__(convert_charrefs=True)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        opened = {"p": self.citations, "h2": self.entries}.get(tag)
        if tag == "ol":
            self._in_notes = True
        elif tag == "li" and self._in_notes:
            opened = self.notes
        elif tag == "em":
            self._italic += 1
        elif tag == "sup":
            self._raised += 1
        if opened is not None:
            self._into = []
            opened.append(self._into)

    def handle_endtag(self, tag: str) -> None:
        if tag == "em":
            self._italic -= 1
        elif tag == "sup":
            self._raised -= 1
        elif tag in ("p", "h2", "li"):
            self._into = None

    def handle_data(self, data: str) -> None:
        if self._into is not None and not self._raised:
            self._into.append(Span(data, italic=self._italic > 0))


def _run(
    references: Sequence[Reference], style: CitationStyle, language: Language
) -> dict[str, Written]:
    """`references`, all in one language, written together."""
    labels = [f"r{index}" for index in range(len(references))]
    entries = {
        label: _entry(reference) for label, reference in zip(labels, references, strict=True)
    }
    source = "\n".join(
        [
            f'#set text(lang: "{language.value}")',
            *(
                f'#html.elem("p", cite(<{label}>))\n#html.elem("h2", cite(<{label}>, form: "full"))'
                for label in labels
            ),
            "#bibliography(bytes(sys.inputs.entries), title: none, "
            f'style: "{_ENGINE_STYLE[style]}")',
        ]
    )
    with tempfile.TemporaryDirectory() as folder:
        written = Path(folder) / "references.typ"
        written.write_text(source, encoding="utf-8")
        page = typst.compile(
            written,
            root=Path(folder),
            format="html",
            ignore_system_fonts=True,
            sys_inputs={"entries": json.dumps(entries, ensure_ascii=False)},
        )
    read = _Page()
    read.feed(page.decode())
    cited = read.notes if style in _NOTES else read.citations
    return {
        reference.key: Written(
            key=reference.key,
            entry=_finished(entry, reference, style, language, ends=True),
            in_text=_finished(citation, reference, style, language, ends=style in _NOTES),
            language=language,
        )
        for reference, entry, citation in zip(references, read.entries, cited, strict=True)
    }


_NUMBER: Final = re.compile(r"^\[\d+\]\s*")
_CLOSED: Final = re.compile(r"[.?!؟][”\"’»]?$")


def _finished(
    spans: Sequence[Span],
    reference: Reference,
    style: CitationStyle,
    language: Language,
    *,
    ends: bool,
) -> tuple[Span, ...]:
    """What the engine wrote, put right."""
    italics = "".join(("i" if span.italic else "r") * len(span.text) for span in spans)
    text = "".join(span.text for span in spans)

    def put(pattern: str, replacement: str) -> None:
        nonlocal text, italics
        for found in reversed(list(re.finditer(pattern, text))):
            new = found.expand(replacement)
            start, end = found.span()
            text = text[:start] + new + text[end:]
            italics = italics[:start] + italics[start:end][:1] * len(new) + italics[end:]

    put(r"\s+", " ")
    if ends:
        put(_NUMBER.pattern, "")
    if style is CitationStyle.IEEE and reference.edition:
        put(re.escape(f"{reference.edition}.,"), reference.edition.replace("\\", r"\\") + " ed.,")
    if style is CitationStyle.HARVARD and reference.kind is ItemType.ARTICLE:
        put(r" \[Preprint\]", "")
    put(r",(?=[.)])", "")
    if language is Language.AR:
        # Only before a name: another `&` is part of a title or of a publisher's name.
        names = [
            re.escape(start)
            for name in (*reference.authors, *reference.editors)
            for start in (name.family, name.given, name.given and f"{name.given[0]}.")
            if start
        ]
        if names:
            put(rf" & (?={'|'.join(names)})", " و")
        # The conjunction is written on to the word it joins.
        put(r"(?<= )و (?=[ء-ي])", "و")
        if reference.edition:
            put(r"\b(\d+) ط\b", r"ط \1")
        put(r"(?<=[ء-ي\d)”»\"]),(?= )", "،")
        put(r"(?<=[ء-ي\d)”»\"]);(?= )", "؛")
        put(r"\b(\d{1,2} [ء-ي]+)، (\d{4})\b", r"\1 \2")
    trimmed = text.rstrip()
    if ends and style in (_ENDS_WITHOUT_STOP | {CitationStyle.IEEE}):
        address = style is CitationStyle.IEEE and re.search(r"://\S+$", trimmed)
        if not address and not _CLOSED.search(trimmed):
            trimmed += "."
    italics = italics.ljust(len(trimmed), "r")
    written: list[Span] = []
    for character, slant in zip(trimmed, italics, strict=False):
        italic = slant == "i"
        if written and written[-1].italic is italic:
            written[-1] = Span(written[-1].text + character, italic)
        else:
            written.append(Span(character, italic))
    return tuple(written)


_ARABIC: Final = re.compile(r"[ء-ي]")
_LATIN: Final = re.compile(r"[A-Za-z]")


def _mostly_arabic(text: str) -> bool:
    return len(_ARABIC.findall(text)) > len(_LATIN.findall(text))


__all__ = [
    "MAX_REFERENCES",
    "CitationStyle",
    "Name",
    "Reference",
    "Span",
    "Written",
    "reference_of",
    "write",
]
