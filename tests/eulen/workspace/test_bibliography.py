"""§16.4's BibTeX/RIS export: a full entry for a reference-import item, a title-only
degradation for everything else.
"""

from __future__ import annotations

import uuid

from eulen.workspace import bibliography
from eulen.workspace.models import LibraryItem, LibraryItemKind, ReferenceImportRecord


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
    assert citable.authors == ("Thomas Kuhn",)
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
    assert "author = {Thomas Kuhn}" in bibtex
    assert "year = {1962}" in bibtex
    assert "doi = {10.7208/chicago/9780226458106.001.0001}" in bibtex


def test_ris_entry_carries_the_expected_fields() -> None:
    citable = bibliography.citable_from(
        _library_item(kind=LibraryItemKind.REFERENCE_IMPORT), _record()
    )
    ris = bibliography.to_ris(citable)
    assert ris.startswith("TY  - BOOK")
    assert "AU  - Thomas Kuhn" in ris
    assert "TI  - The Structure of Scientific Revolutions" in ris
    assert "PY  - 1962" in ris
    assert ris.rstrip("\n").endswith("ER  - ")


def test_a_multi_entry_bibliography_joins_every_citable() -> None:
    one = bibliography.citable_from(_library_item(title="A"), None)
    two = bibliography.citable_from(_library_item(title="B"), None)
    combined = bibliography.bibliography_bibtex((one, two))
    assert combined.count("@misc") == 2


def test_braces_in_a_title_are_escaped_in_bibtex() -> None:
    citable = bibliography.citable_from(_library_item(title="A {Special} Title"), None)
    bibtex = bibliography.to_bibtex(citable)
    assert r"\{Special\}" in bibtex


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
