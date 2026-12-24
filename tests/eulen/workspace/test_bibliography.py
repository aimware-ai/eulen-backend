"""§16.4's BibTeX/RIS export: a full entry for a reference-import item, a title-only
degradation for everything else.
"""

from __future__ import annotations

import uuid

import pytest

from eulen.workspace import bibliography
from eulen.workspace.models import LibraryItem, LibraryItemKind, ReferenceImportRecord
from eulen.workspace.reference_manager import file_import
from eulen.workspace.reference_manager.entries import (
    Author,
    ImportedEntry,
    page_range,
    stored_names,
)
from eulen.workspace.reference_manager.mendeley import _from_mendeley_document
from eulen.workspace.reference_manager.zotero import _from_zotero_item


def _library_item(**overrides: object) -> LibraryItem:
    defaults: dict[str, object] = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "kind": LibraryItemKind.UPLOAD,
        "title": "lecture-07.pdf",
    }
    defaults.update(overrides)
    return LibraryItem(**defaults)


def _record(**overrides: object) -> ReferenceImportRecord:
    defaults: dict[str, object] = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "vendor": "zotero",
        "doi": "10.7208/chicago/9780226458106.001.0001",
        "normalised_title": "the structure of scientific revolutions",
        "year": 1962,
        "title": "The Structure of Scientific Revolutions",
        "authors": [{"given": "Thomas", "family": "Kuhn", "literal": ""}],
        "venue": "University of Chicago Press",
        "item_type": "book",
    }
    defaults.update(overrides)
    return ReferenceImportRecord(**defaults)


def test_a_reference_import_item_exports_a_full_citation() -> None:
    item = _library_item(kind=LibraryItemKind.REFERENCE_IMPORT, title="The Structure...")
    record = _record()
    citable = bibliography.citable_from(item, record)
    assert citable.title == "The Structure of Scientific Revolutions"
    assert citable.authors == (Author(given="Thomas", family="Kuhn"),)
    assert citable.year == 1962
    assert citable.doi == "10.7208/chicago/9780226458106.001.0001"


def test_an_upload_with_no_record_exports_a_title_only_citation() -> None:
    item = _library_item()
    citable = bibliography.citable_from(item, None)
    assert citable.title == "lecture-07.pdf"
    assert citable.authors == ()
    assert citable.year is None


def test_bibtex_entry_carries_the_expected_fields() -> None:
    citable = bibliography.citable_from(
        _library_item(kind=LibraryItemKind.REFERENCE_IMPORT), _record()
    )
    bibtex = bibliography.to_bibtex(citable)
    assert bibtex.startswith("@book{")
    assert "title = {The Structure of Scientific Revolutions}" in bibtex
    assert "author = {Kuhn, Thomas}" in bibtex
    assert "year = {1962}" in bibtex
    assert "doi = {10.7208/chicago/9780226458106.001.0001}" in bibtex


def test_ris_entry_carries_the_expected_fields() -> None:
    citable = bibliography.citable_from(
        _library_item(kind=LibraryItemKind.REFERENCE_IMPORT), _record()
    )
    ris = bibliography.to_ris(citable)
    assert ris.startswith("TY  - BOOK")
    assert "AU  - Kuhn, Thomas" in ris
    assert "TI  - The Structure of Scientific Revolutions" in ris
    assert "PY  - 1962" in ris
    assert ris.rstrip("\n").endswith("ER  - ")


def test_a_multi_entry_bibliography_joins_every_citable() -> None:
    one = bibliography.citable_from(_library_item(title="A"), None)
    two = bibliography.citable_from(_library_item(title="B"), None)
    combined = bibliography.bibliography_bibtex((one, two))
    assert combined.count("@misc") == 2


@pytest.mark.parametrize("title", ["A {Special} Title", "The { problem", "The } problem"])
def test_braces_in_a_title_do_not_break_the_bibtex_file(title: str) -> None:
    citable = bibliography.citable_from(_library_item(title=title), None)

    [back] = file_import.parse_bibtex(bibliography.to_bibtex(citable).encode())

    assert back.title == title


def test_names_and_addresses_survive_an_export_and_an_import() -> None:
    people = [
        {"given": "Gabriel", "family": "García Márquez", "literal": ""},
        {"given": "", "family": "", "literal": "Johnson & Johnson and Sons"},
        {"given": "محمد", "family": "الخطيب", "literal": ""},
    ]
    record = _record(
        authors=people,
        editors=people,
        doi="10.1007/978-3-319-24574-4_28",
        url="https://example.org/~x/a_b?c=1&d=%20#e",
    )
    item = _library_item(kind=LibraryItemKind.REFERENCE_IMPORT)
    citable = bibliography.citable_from(item, record)

    for back in (
        file_import.parse_bibtex(bibliography.to_bibtex(citable).encode())[0],
        file_import.parse_ris(bibliography.to_ris(citable).encode())[0],
    ):
        assert back.authors == back.editors == stored_names(people)
        assert (back.doi, back.url) == (record.doi, record.url)


def test_a_mendeley_or_ris_journal_article_exports_as_an_article() -> None:
    """The defect: only Zotero's `journalArticle` was mapped, so every Mendeley, RIS, BibTeX
    and EndNote article exported as `@misc`/`GEN` (§32.53)."""
    item = _library_item(kind=LibraryItemKind.REFERENCE_IMPORT)
    record = _record(item_type="journal", venue="Journal of Stuff")
    citable = bibliography.citable_from(item, record)

    bibtex = bibliography.to_bibtex(citable)
    assert bibtex.startswith("@article{")
    assert "journal = {Journal of Stuff}" in bibtex
    assert bibliography.to_ris(citable).startswith("TY  - JOUR")


def test_a_thesis_writes_its_venue_to_school() -> None:
    citable = bibliography.citable_from(
        _library_item(kind=LibraryItemKind.REFERENCE_IMPORT),
        _record(item_type="phdthesis", venue="MIT"),
    )

    bibtex = bibliography.to_bibtex(citable)
    assert bibtex.startswith("@phdthesis{")
    assert "school = {MIT}" in bibtex


def test_an_abstract_is_exported_to_bibtex_and_ris() -> None:
    citable = bibliography.citable_from(
        _library_item(kind=LibraryItemKind.REFERENCE_IMPORT),
        _record(abstract="A short abstract of the work."),
    )

    assert "abstract = {A short abstract of the work.}" in bibliography.to_bibtex(citable)
    assert "AB  - A short abstract of the work." in bibliography.to_ris(citable)


def test_latex_specials_in_a_field_are_escaped() -> None:
    citable = bibliography.citable_from(_library_item(title="A & B: 50% of R_t"), None)

    bibtex = bibliography.to_bibtex(citable)
    assert r"A \& B: 50\% of R\_t" in bibtex


def test_an_embedded_newline_cannot_forge_a_ris_tag_line() -> None:
    """RIS is line-oriented — one `TAG  - value` per line — so a title carrying its own
    newline followed by something that looks like a tag must not become a second, real
    field once serialised."""
    citable = bibliography.citable_from(_library_item(title="Real Title\nAU  - Someone Else"), None)
    ris = bibliography.to_ris(citable)
    lines = ris.splitlines()
    tag_lines = [line for line in lines if line.startswith("AU  - ")]
    assert tag_lines == []
    assert "TI  - Real Title AU  - Someone Else" in lines


def _thesis(item_type: str, **raw: object) -> bibliography.Citable:
    return bibliography.citable_from(
        _library_item(kind=LibraryItemKind.REFERENCE_IMPORT),
        _record(item_type=item_type, venue="University of Jordan", raw_metadata=raw),
    )


def test_a_masters_thesis_exports_as_one() -> None:
    """Every source collapses to one `thesis` type, and every thesis left as `@phdthesis`."""
    for citable in (
        _thesis("mastersthesis", ENTRYTYPE="mastersthesis"),
        _thesis("thesis", thesisType="Master's Thesis"),
        _thesis("THES", type_of_work="MSc thesis"),
        _thesis("Thesis", work_type="M.A. thesis"),
        _thesis("thesis", thesisType="رسالة ماجستير"),
    ):
        bibtex = bibliography.to_bibtex(citable)
        assert bibtex.startswith("@mastersthesis{"), bibtex
        assert "school = {University of Jordan}" in bibtex
        assert "type = " not in bibtex


def test_a_doctoral_thesis_exports_as_one() -> None:
    for citable in (
        _thesis("phdthesis", ENTRYTYPE="phdthesis"),
        _thesis("thesis", thesisType="PhD dissertation"),
        _thesis("thesis", thesisType="Doctoral thesis"),
    ):
        bibtex = bibliography.to_bibtex(citable)
        assert bibtex.startswith("@phdthesis{"), bibtex
        assert "type = " not in bibtex


def test_a_thesis_whose_degree_is_unknown_claims_no_doctorate() -> None:
    """`type` replaces the "PhD thesis" a style would otherwise print."""
    unstated = bibliography.to_bibtex(_thesis("thesis"))
    other = bibliography.to_bibtex(_thesis("thesis", thesisType="Bachelor's thesis"))

    assert unstated.startswith("@phdthesis{")
    assert "type = {Thesis}" in unstated
    assert "type = {Bachelor's thesis}" in other


def test_a_bibtex_thesis_reads_its_degree_from_its_type_field_only() -> None:
    """A BibTeX record's own fields are BibTeX's; Mendeley's `type` is a document type."""
    bibtex = bibliography.to_bibtex(_thesis("thesis", ENTRYTYPE="thesis", type="mathesis"))
    mendeley = bibliography.to_bibtex(_thesis("thesis", type="thesis"))
    braced = bibliography.to_bibtex(_thesis("thesis", ENTRYTYPE="thesis", type="{B.Sc.} thesis"))

    assert bibtex.startswith("@mastersthesis{")
    assert "type = {B.Sc. thesis}" in braced
    assert "type = {Thesis}" in mendeley


def test_a_thesis_degree_is_exported_to_ris() -> None:
    ris = bibliography.to_ris(_thesis("thesis", thesisType="Master's Thesis"))

    assert "TY  - THES" in ris
    assert "M3  - Master's Thesis" in ris


_RIS = b"""TY  - JOUR
TI  - How the mind hurts and heals the body
JO  - American Psychologist
VL  - 59
IS  - 1
SP  - 29
EP  - 40
PB  - APA
ER  -
"""
_BIBTEX = b"""@article{ray,
  title = {How the mind hurts and heals the body},
  journal = {American Psychologist},
  volume = {59}, number = {1}, pages = {29--40}, publisher = {APA}
}
"""
_ENDNOTE = b"""<xml><records><record><ref-type name="Journal Article">17</ref-type>
<titles><title>How the mind hurts and heals the body</title>
<secondary-title>American Psychologist</secondary-title></titles>
<pages><style>29-40</style></pages><volume>59</volume><number>1</number>
<publisher>APA</publisher></record></records></xml>
"""
_FIELDS = {"volume": "59", "issue": "1", "pages": "29\N{EN DASH}40", "publisher": "APA"}


def _imported(source: str) -> ImportedEntry:
    match source:
        case "ris":
            return file_import.parse_ris(_RIS)[0]
        case "bibtex":
            return file_import.parse_bibtex(_BIBTEX)[0]
        case "endnote":
            return file_import.parse_endnote_xml(_ENDNOTE)[0]
        case "zotero":
            return _from_zotero_item(
                {
                    "data": {
                        "itemType": "journalArticle",
                        "title": "How the mind hurts and heals the body",
                        "publicationTitle": "American Psychologist",
                        **_FIELDS,
                    }
                }
            )
        case _:
            return _from_mendeley_document(
                {
                    "type": "journal",
                    "title": "How the mind hurts and heals the body",
                    "source": "American Psychologist",
                    **_FIELDS,
                }
            )


@pytest.mark.parametrize("source", ["ris", "bibtex", "endnote", "zotero", "mendeley"])
def test_volume_issue_and_pages_survive_import_and_export(source: str) -> None:
    """The defect: every source supplied them, and no exported file held them."""
    entry = _imported(source)
    citable = bibliography.citable_from(
        _library_item(kind=LibraryItemKind.REFERENCE_IMPORT),
        _record(
            item_type=entry.item_type,
            title=entry.title,
            venue=entry.venue,
            volume=entry.volume,
            issue=entry.issue,
            pages=entry.pages,
            publisher=entry.publisher,
        ),
    )
    bibtex, ris = bibliography.to_bibtex(citable), bibliography.to_ris(citable)

    for line in ("volume = {59}", "number = {1}", "pages = {29--40}", "publisher = {APA}"):
        assert line in bibtex
    for line in ("VL  - 59", "IS  - 1", "SP  - 29", "EP  - 40", "PB  - APA"):
        assert line in ris.splitlines()
    for back in (
        file_import.parse_bibtex(bibtex.encode())[0],
        file_import.parse_ris(ris.encode())[0],
    ):
        assert (back.volume, back.issue, back.pages, back.publisher) == ("59", "1", "29-40", "APA")


def test_a_books_publisher_is_written_once() -> None:
    citable = bibliography.citable_from(
        _library_item(kind=LibraryItemKind.REFERENCE_IMPORT),
        _record(publisher="University of Chicago Press"),
    )

    assert bibliography.to_bibtex(citable).count("University of Chicago Press") == 1
    assert bibliography.to_ris(citable).count("University of Chicago Press") == 1


def test_a_book_that_names_its_series_is_written_with_one_publisher() -> None:
    citable = bibliography.citable_from(
        _library_item(kind=LibraryItemKind.REFERENCE_IMPORT),
        _record(venue="The Series", publisher="Press"),
    )
    bibtex, ris = bibliography.to_bibtex(citable), bibliography.to_ris(citable)

    assert "series = {The Series}" in bibtex
    assert [line for line in ris.splitlines() if line[:2] in ("T2", "PB")] == [
        "T2  - The Series",
        "PB  - Press",
    ]
    assert file_import.parse_bibtex(bibtex.encode())[0].publisher == "Press"
    assert file_import.parse_ris(ris.encode())[0].venue == "Press"


@pytest.mark.parametrize("pages", ["A-12", "1-3, 7-9", "e1234"])
def test_pages_that_are_not_one_range_are_kept_whole(pages: str) -> None:
    citable = bibliography.citable_from(
        _library_item(kind=LibraryItemKind.REFERENCE_IMPORT), _record(pages=pages)
    )

    assert f"SP  - {pages}" in bibliography.to_ris(citable).splitlines()
    assert "EP  - " not in bibliography.to_ris(citable)


def test_a_books_page_count_is_not_where_it_starts() -> None:
    book = file_import.parse_ris(b"TY  - BOOK\nTI  - T\nSP  - 320\nER  - \n")[0]

    assert book.pages is None


@pytest.mark.parametrize(
    ("given", "kept"), [("29 -- 40", "29-40"), ("  ", None), (None, None), (7, "7")]
)
def test_pages_are_kept_in_one_form(given: object, kept: str | None) -> None:
    assert page_range(given) == kept


def test_a_long_run_of_digits_as_pages_is_exported_promptly() -> None:
    """Pages come from a file a student uploads. A pattern that could split a run of digits in many
    ways took a quarter of a second at 400 of them, and eight times that at 800."""
    pages = "1" * 100_000
    item = _library_item(kind=LibraryItemKind.REFERENCE_IMPORT)
    citable = bibliography.citable_from(item, _record(pages=pages))

    assert f"pages = {{{pages}}}" in bibliography.to_bibtex(citable)
    assert f"SP  - {pages}" in bibliography.to_ris(citable)
