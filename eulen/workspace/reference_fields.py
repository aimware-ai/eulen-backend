"""A reference's fields as a student sees and corrects them (§16.1): one shape for what a lookup
found, what they add, and what they edit.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Final
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from eulen.knowledge.external.works import Work
from eulen.workspace.models import ReferenceImportRecord
from eulen.workspace.reference_manager.entries import (
    Author,
    ImportedEntry,
    ItemType,
    canonical_type,
    iso_date,
    normalise_doi,
    page_range,
    stated,
    year_from_date,
)

MAX_REFERENCE_CHARACTERS: Final = 1_000
MAX_ABSTRACT_CHARACTERS: Final = 20_000
MAX_NAMES: Final = 100


def _line(value: str) -> str | None:
    return stated(value)


def _title(value: str) -> str:
    title = stated(value)
    if title is None:
        raise ValueError("a reference needs a title")
    return title


def _doi(value: str) -> str | None:
    if not value.strip():
        return None
    doi = normalise_doi(value)
    if doi is None:
        raise ValueError("not a DOI")
    return doi


def _address(value: str) -> str | None:
    address = value.strip()
    if not address:
        return None
    parts = urlsplit(address)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("not a web address")
    return address


def _date(value: str) -> str | None:
    if not value.strip():
        return None
    written = iso_date(value)
    if written is None or (len(written) == 10 and not _is_a_day(written)):
        raise ValueError("a date is written 2024, 2024-05 or 2024-05-17")
    return written


def _is_a_day(value: str) -> bool:
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


_Bounded = StringConstraints(max_length=MAX_REFERENCE_CHARACTERS)
Line = Annotated[str, _Bounded, AfterValidator(_line)]
"""One line of text; a blank one is no value."""


class PersonName(BaseModel):
    """A name in its two parts, or whole in `literal` for an organisation or a name that is not
    split."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    given: Annotated[str, _Bounded] = ""
    family: Annotated[str, _Bounded] = ""
    literal: Annotated[str, _Bounded] = ""


class ReferenceFields(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: Annotated[str, _Bounded, AfterValidator(_title)]
    kind: ItemType = ItemType.MISC
    authors: tuple[PersonName, ...] = Field(default=(), max_length=MAX_NAMES)
    editors: tuple[PersonName, ...] = Field(default=(), max_length=MAX_NAMES)
    published_on: Annotated[str, _Bounded, AfterValidator(_date)] | None = None
    """`2024`, `2024-05` or `2024-05-17`."""
    venue: Line | None = None
    """What it appeared in: a journal, the book a chapter is in, a website. A book's, thesis's or
    report's is who issued it."""
    volume: Line | None = None
    issue: Line | None = None
    pages: Line | None = None
    publisher: Line | None = None
    place: Line | None = None
    edition: Line | None = None
    doi: Annotated[str, _Bounded, AfterValidator(_doi)] | None = None
    url: Annotated[str, StringConstraints(max_length=2_000), AfterValidator(_address)] | None = None
    accessed_on: date | None = None
    abstract: Annotated[str, StringConstraints(max_length=MAX_ABSTRACT_CHARACTERS)] | None = None


def entry_of(fields: ReferenceFields) -> ImportedEntry:
    """The fields as the entry every reference is written from."""
    return ImportedEntry(
        title=fields.title,
        authors=_authors(fields.authors),
        year=year_from_date(fields.published_on),
        doi=fields.doi,
        venue=fields.venue,
        url=fields.url,
        abstract=fields.abstract or None,
        volume=fields.volume,
        issue=fields.issue,
        pages=page_range(fields.pages),
        publisher=fields.publisher,
        place=fields.place,
        edition=fields.edition,
        editors=_authors(fields.editors),
        published_on=fields.published_on,
        accessed_on=fields.accessed_on,
        item_type=fields.kind.value,
    )


def _authors(names: tuple[PersonName, ...]) -> tuple[Author, ...]:
    written = (
        Author(
            given=stated(name.given) or "",
            family=stated(name.family) or "",
            literal=stated(name.literal) or "",
        )
        for name in names
    )
    return tuple(name for name in written if name.display())


def fields_of(record: ReferenceImportRecord) -> ReferenceFields:
    """A stored record's fields.

    Built without validation: what a vendor sent years ago is shown as it is, and is checked when
    the student saves it."""
    return ReferenceFields.model_construct(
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
        doi=record.doi,
        url=record.url,
        accessed_on=record.accessed_on,
        abstract=record.abstract,
    )


def _names(stored: list[dict[str, Any]]) -> tuple[PersonName, ...]:
    return tuple(
        PersonName.model_construct(
            given=name.get("given", ""),
            family=name.get("family", ""),
            literal=name.get("literal", ""),
        )
        for name in stored
    )


def fields_from_work(work: Work) -> ReferenceFields:
    """What a lookup found, for the student to check before it is saved."""
    return ReferenceFields.model_construct(
        title=work.title,
        kind=ItemType(work.kind.value),
        authors=tuple(
            PersonName(given=name.given, family=name.family, literal=name.literal)
            for name in work.authors
        ),
        editors=tuple(
            PersonName(given=name.given, family=name.family, literal=name.literal)
            for name in work.editors
        ),
        published_on=work.published_on or (str(work.year) if work.year else None),
        venue=work.venue,
        volume=work.volume,
        issue=work.issue,
        pages=page_range(work.pages),
        publisher=work.publisher,
        place=work.place,
        edition=work.edition,
        doi=work.doi,
        url=work.url,
        accessed_on=None,
        abstract=work.abstract,
    )


__all__ = [
    "MAX_NAMES",
    "PersonName",
    "ReferenceFields",
    "entry_of",
    "fields_from_work",
    "fields_of",
]
