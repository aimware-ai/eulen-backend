"""A reference's fields as a student writes them, and through import and export (§16.1)."""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from pydantic import ValidationError

from eulen.knowledge.external.works import WorkKind
from eulen.workspace import bibliography
from eulen.workspace.models import LibraryItem, LibraryItemKind, ReferenceImportRecord
from eulen.workspace.reference_fields import ReferenceFields, entry_of, fields_of
from eulen.workspace.reference_manager import file_import, service
from eulen.workspace.reference_manager.entries import (
    ImportedEntry,
    ItemType,
    iso_date,
    whole_date,
)
from eulen.workspace.reference_manager.mendeley import _from_mendeley_document
from eulen.workspace.reference_manager.zotero import _from_zotero_item

CHAPTER = {
    "title": "Mitosis",
    "kind": "chapter",
    "authors": [{"given": "Lina", "family": "Haddad"}],
    "editors": [{"literal": "Rana Aziz"}],
    "published_on": "2020-05",
    "venue": "Cells",
    "pages": "10 – 20",
    "publisher": "Oxford University Press",
    "place": "Oxford",
    "edition": "2",
    "doi": "https://doi.org/10.1000/ABC",
    "url": "https://example.org/cells",
    "accessed_on": "2026-12-01",
}


def _stored(entry: ImportedEntry) -> ReferenceImportRecord:
    record = ReferenceImportRecord(id=uuid.uuid4(), item_type=entry.item_type, raw_metadata={})
    service._describe(record, entry)
    return record


def _exported(record: ReferenceImportRecord) -> tuple[str, str]:
    item = LibraryItem(
        id=uuid.uuid4(), user_id=uuid.uuid4(), kind=LibraryItemKind.REFERENCE_IMPORT, title="T"
    )
    citable = bibliography.citable_from(item, record)
    return bibliography.to_bibtex(citable), bibliography.to_ris(citable)


def test_what_a_student_writes_is_what_they_read_back() -> None:
    written = ReferenceFields.model_validate(CHAPTER)
    record = _stored(entry_of(written))

    assert (record.doi, record.pages, record.year) == ("10.1000/abc", "10-20", 2020)
    assert fields_of(record) == written.model_copy(update={"pages": "10-20"})


def test_the_fields_survive_an_export_and_an_import() -> None:
    bibtex, ris = _exported(_stored(entry_of(ReferenceFields.model_validate(CHAPTER))))

    for back in (
        file_import.parse_bibtex(bibtex.encode())[0],
        file_import.parse_ris(ris.encode())[0],
    ):
        assert (back.place, back.edition, back.published_on, back.accessed_on) == (
            "Oxford",
            "2",
            "2020-05",
            date(2026, 12, 1),
        )
        assert [editor.display() for editor in back.editors] == ["Rana Aziz"]


@pytest.mark.parametrize(
    ("published_on", "line"),
    [("2020-05-17", "DA  - 2020/05/17/"), ("2020-05", "DA  - 2020/05//"), ("2020", None)],
)
def test_ris_writes_a_date_as_far_as_it_is_known(published_on: str, line: str | None) -> None:
    fields = ReferenceFields(title="T", published_on=published_on)
    _, ris = _exported(_stored(entry_of(fields)))

    assert [found for found in ris.splitlines() if found.startswith("DA")] == (
        [line] if line else []
    )


def test_a_connected_managers_editors_place_and_dates_are_kept() -> None:
    zotero = _from_zotero_item(
        {
            "meta": {"parsedDate": "2020-05-17"},
            "data": {
                "itemType": "bookSection",
                "title": "Mitosis",
                "creators": [
                    {"creatorType": "author", "firstName": "Lina", "lastName": "Haddad"},
                    {"creatorType": "editor", "firstName": "Rana", "lastName": "Aziz"},
                ],
                "place": "Oxford",
                "edition": "2nd",
                "accessDate": "2026-12-01T10:00:00Z",
            },
        }
    )
    mendeley = _from_mendeley_document(
        {
            "title": "Mitosis",
            "authors": [{"first_name": "Lina", "last_name": "Haddad"}],
            "editors": [{"first_name": "Rana", "last_name": "Aziz"}],
            "year": 2020,
            "month": 5,
            "day": 17,
            "city": "Oxford",
            "edition": "2nd",
            "accessed": "2026-12-01",
        }
    )
    for entry in (zotero, mendeley):
        assert [author.display() for author in entry.authors] == ["Lina Haddad"]
        assert [editor.display() for editor in entry.editors] == ["Rana Aziz"]
        assert (entry.place, entry.edition, entry.published_on, entry.accessed_on) == (
            "Oxford",
            "2nd",
            "2020-05-17",
            date(2026, 12, 1),
        )


def test_an_edited_books_editors_are_not_listed_twice() -> None:
    entry = _from_zotero_item(
        {
            "data": {
                "itemType": "book",
                "title": "Cells",
                "creators": [
                    {"creatorType": "author", "lastName": "Haddad"},
                    {"creatorType": "editor", "lastName": "Aziz"},
                ],
            }
        }
    )

    assert [author.family for author in entry.authors] == ["Haddad"]
    assert [editor.family for editor in entry.editors] == ["Aziz"]


@pytest.mark.parametrize(
    ("value", "read"),
    [
        ("2024", "2024"),
        ("2024-5-7", "2024-05-07"),
        ("2024/05//", "2024-05"),
        ("2024-13-01", "2024"),
        ("٢٠٢٤-٠٥", "2024-05"),
        ("0000-00-00", None),
        ("5/1/2019", None),
        ("May 2019", None),
        ("20190501", None),
        (None, None),
    ],
)
def test_only_a_date_written_year_first_is_read(value: object, read: str | None) -> None:
    assert iso_date(value) == read


def test_a_day_that_does_not_exist_is_no_day() -> None:
    assert whole_date("2024-02-31") is None


@pytest.mark.parametrize(
    "change",
    [
        {"title": "   "},
        {"doi": "n/a"},
        {"url": "javascript:alert(1)"},
        {"url": "example"},
        {"published_on": "May 2020"},
        {"published_on": "2024-02-31"},
        {"kind": "poem"},
        {"unknown": "x"},
    ],
)
def test_what_is_not_a_reference_is_refused(change: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        ReferenceFields.model_validate({**CHAPTER, **change})


def test_blank_fields_and_nameless_people_are_no_value() -> None:
    entry = entry_of(
        ReferenceFields.model_validate(
            {"title": "T", "doi": "", "url": " ", "venue": " ", "authors": [{}, {"family": "Aziz"}]}
        )
    )

    assert (entry.doi, entry.url, entry.venue) == (None, None, None)
    assert [author.family for author in entry.authors] == ["Aziz"]


def test_every_kind_a_lookup_finds_is_one_a_reference_has() -> None:
    assert {kind.value for kind in WorkKind} == {kind.value for kind in ItemType}
