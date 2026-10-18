"""§16.1's EndNote import path: `.ris`, `.bib` and `.xml`, read-only and hardened
against a hostile upload (§32.53).
"""

from __future__ import annotations

import pytest

from eulen.workspace.reference_manager import file_import
from eulen.workspace.reference_manager.entries import UNTITLED, normalise_doi

RIS_SAMPLE = """TY  - JOUR
TI  - The Structure of Scientific Revolutions
AU  - Kuhn, Thomas S.
PY  - 1962
JO  - University of Chicago Press
DO  - 10.7208/chicago/9780226458106.001.0001
UR  - https://doi.org/10.7208/chicago/9780226458106.001.0001
ER  -
"""

BIBTEX_SAMPLE = """@book{kuhn1962structure,
  title={The Structure of Scientific Revolutions},
  author={Kuhn, Thomas S.},
  year={1962},
  publisher={University of Chicago Press},
  doi={10.7208/chicago/9780226458106.001.0001}
}
"""

ENDNOTE_XML_SAMPLE = """<?xml version="1.0"?>
<xml><records>
<record>
  <rec-number>1</rec-number>
  <ref-type name="Journal Article">17</ref-type>
  <contributors><authors>
    <author><style>Kuhn, Thomas S.</style></author>
  </authors></contributors>
  <titles>
    <title><style>The Structure of Scientific Revolutions</style></title>
    <secondary-title><style>University of Chicago Press</style></secondary-title>
  </titles>
  <dates><year><style>1962</style></year></dates>
  <electronic-resource-num><style>10.7208/chicago/9780226458106.001.0001</style></electronic-resource-num>
</record>
</records></xml>
"""

XXE_XML_SAMPLE = """<?xml version="1.0"?>
<!DOCTYPE xml [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<xml><records><record><titles><title><style>&xxe;</style></title></titles></record></records></xml>
"""


def test_ris_parses_the_core_bibliographic_fields() -> None:
    entries = file_import.parse_ris(RIS_SAMPLE.encode("utf-8"))
    assert len(entries) == 1
    entry = entries[0]
    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962
    assert entry.doi == "10.7208/chicago/9780226458106.001.0001"
    assert entry.authors[0].literal == "Kuhn, Thomas S."


def test_bibtex_parses_the_core_bibliographic_fields() -> None:
    entries = file_import.parse_bibtex(BIBTEX_SAMPLE.encode("utf-8"))
    assert len(entries) == 1
    entry = entries[0]
    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962
    assert entry.venue == "University of Chicago Press"


def test_endnote_xml_parses_the_core_bibliographic_fields() -> None:
    entries = file_import.parse_endnote_xml(ENDNOTE_XML_SAMPLE.encode("utf-8"))
    assert len(entries) == 1
    entry = entries[0]
    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962
    assert entry.authors[0].literal == "Kuhn, Thomas S."
    assert entry.item_type == "Journal Article"


def test_a_malicious_external_entity_is_never_resolved() -> None:
    """The XXE hardening this module exists for: a `SYSTEM` entity referencing a local
    file must never be expanded into the parsed content, whether by raising outright or
    by parsing with the entity left inert."""
    try:
        entries = file_import.parse_endnote_xml(XXE_XML_SAMPLE.encode("utf-8"))
    except file_import.UnrecognisedReferenceFileError:
        return
    for entry in entries:
        assert "root:" not in entry.title
        assert "/etc/passwd" not in entry.title


@pytest.mark.parametrize(
    ("filename", "sample"),
    [
        ("library.ris", RIS_SAMPLE),
        ("Library.BIB", BIBTEX_SAMPLE),
        ("endnote-export.xml", ENDNOTE_XML_SAMPLE),
    ],
)
def test_dispatch_by_extension_routes_to_the_right_parser(filename: str, sample: str) -> None:
    entries = file_import.parse(filename, sample.encode("utf-8"))
    assert entries[0].title == "The Structure of Scientific Revolutions"


def test_an_unrecognised_extension_is_refused() -> None:
    with pytest.raises(file_import.UnrecognisedReferenceFileError):
        file_import.parse("library.pdf", b"%PDF-1.4")


def test_malformed_ris_is_refused_rather_than_silently_producing_nothing() -> None:
    with pytest.raises(file_import.UnrecognisedReferenceFileError):
        file_import.parse_ris(b"not a ris file at all \x00\x01")


def test_a_ris_file_the_parser_itself_cannot_read_is_refused_by_the_boundary() -> None:
    """`rispy` can raise from *inside* its own parser on a truncated record — a hostile or
    simply broken upload. The boundary must translate any such failure into its own refusal
    rather than let a third-party exception escape as a five-hundred (§16.1, §32.53), which
    is a different path from a file that parses cleanly into no entries."""
    with pytest.raises(file_import.UnrecognisedReferenceFileError, match="not a readable RIS file"):
        file_import.parse_ris(b"TY  - JOUR\nTI  - x\nER  - \nTY\n")


def test_malformed_endnote_xml_is_refused() -> None:
    with pytest.raises(file_import.UnrecognisedReferenceFileError):
        file_import.parse_endnote_xml(b"<not><valid")


def test_an_endnote_record_with_a_blank_author_imports_the_others() -> None:
    """An empty `<author>` element is no author, exactly as an empty RIS `AU  -` line is not
    one: the record imports with the authors it actually has rather than a nameless entry."""
    xml = (
        b'<?xml version="1.0"?><xml><records><record>'
        b"<rec-number>1</rec-number>"
        b"<contributors><authors>"
        b"<author><style>Kuhn, Thomas S.</style></author>"
        b"<author><style></style></author>"
        b"</authors></contributors>"
        b"<titles><title><style>A title</style></title></titles>"
        b"</record></records></xml>"
    )

    [entry] = file_import.parse_endnote_xml(xml)

    assert [author.literal for author in entry.authors] == ["Kuhn, Thomas S."]


def test_a_ris_export_with_a_byte_order_mark_is_read() -> None:
    """EndNote writes its RIS export with a UTF-8 byte-order mark. Left in place, the mark
    hid the first `TY` tag and a valid library was refused as having no entries."""
    [entry] = file_import.parse_ris("\ufeff".encode() + RIS_SAMPLE.encode())

    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962


def test_an_empty_ris_author_line_is_no_author() -> None:
    [entry] = file_import.parse_ris(b"TY  - JOUR\nTI  - A title\nAU  - \nAU  - Kuhn, T.\nER  - \n")

    assert [author.literal for author in entry.authors] == ["Kuhn, T."]


def test_an_empty_bibtex_or_endnote_file_is_refused_rather_than_imported_as_nothing() -> None:
    with pytest.raises(file_import.UnrecognisedReferenceFileError, match="no entries"):
        file_import.parse_bibtex(b"@comment{an export with nothing in it}")
    with pytest.raises(file_import.UnrecognisedReferenceFileError, match="no <record>"):
        file_import.parse_endnote_xml(b"<xml><records></records></xml>")


def test_a_bibtex_file_that_cannot_be_read_is_refused() -> None:
    """A title built from a string macro the file never defines is a file the parser
    cannot resolve — refused, never imported with the field silently dropped."""
    with pytest.raises(file_import.UnrecognisedReferenceFileError, match="BibTeX"):
        file_import.parse_bibtex(b"@article{k, title = undefined # macro}")


@pytest.mark.parametrize(
    ("year", "expected"),
    [("1962", 1962), ("c. 1962 (reprinted)", 1962), ("62", None), ("", None), ("²⁰²⁰", None)],
    ids=["plain", "embedded", "too-short", "empty", "not-ascii-digits"],
)
def test_a_year_is_four_digits_or_nothing(year: str, expected: int | None) -> None:
    """A year that cannot be read as four decimal digits is absent rather than guessed —
    superscript digits pass `isdigit` and must still not become a year."""
    ris = f"TY  - JOUR\nTI  - A title\nPY  - {year}\nER  - \n".encode()

    [entry] = file_import.parse_ris(ris)

    assert entry.year == expected


def test_an_author_field_of_any_shape_is_normalised_to_a_list() -> None:
    """`rispy` hands authors back as a list today; a single string or an unexpected value
    from another version must not become one author per character or an exception."""
    [entry] = file_import.parse_ris(b"TY  - JOUR\nTI  - A title\nER  - \n")

    assert entry.authors == ()
    assert file_import._as_list("Kuhn, T.") == ("Kuhn, T.",)
    assert file_import._as_list(["A", 2]) == ("A", "2")
    assert file_import._as_list(1962) == ()


# ------------------------------------------------------- a DOI the vendor has no tag for ---


def _ris(*lines: str) -> bytes:
    return (
        "TY  - JOUR\nTI  - A title\n" + "".join(f"{line}\n" for line in lines) + "ER  - \n"
    ).encode()


def test_a_ris_doi_that_only_the_url_field_carries_is_recovered() -> None:
    """EndNote and several publisher exports leave `DO` out and write the identifier as a
    resolver link in `UR`. `rispy` files that tag under `urls`, a list — so the DOI was lost,
    and the record then deduplicated on its title alone."""
    [entry] = file_import.parse_ris(
        _ris("UR  - https://example.org/landing", "UR  - https://doi.org/10.1234/ABC")
    )

    assert entry.doi == "https://doi.org/10.1234/ABC"
    assert normalise_doi(entry.doi) == "10.1234/abc"


def test_a_ris_doi_that_only_the_m3_field_carries_is_recovered() -> None:
    """`M3` is RIS's "type of work", used as a free field by some exports to hold the DOI."""
    [entry] = file_import.parse_ris(_ris("M3  - doi:10.1234/abc"))

    assert entry.doi == "doi:10.1234/abc"


def test_the_ris_doi_tag_wins_over_the_fields_that_may_also_hold_one() -> None:
    [entry] = file_import.parse_ris(
        _ris("DO  - 10.1/first", "UR  - https://doi.org/10.2/second", "M3  - 10.3/third")
    )

    assert entry.doi == "10.1/first"


def test_a_value_that_is_not_a_doi_is_not_taken_for_one() -> None:
    """`M3` is usually "Journal Article" and a `DO` is sometimes `n/a`. Taken as DOIs they
    would become the dedup key, and every record that carried one would merge into the first."""
    [entry] = file_import.parse_ris(
        _ris("DO  - n/a", "M3  - Journal Article", "UR  - https://example.org/landing")
    )

    assert entry.doi is None


def test_a_ris_url_is_read_from_the_tag_rispy_files_it_under() -> None:
    """The `url` this read before never existed, so no RIS entry ever carried a link."""
    [entry] = file_import.parse_ris(_ris("UR  - https://example.org/landing"))

    assert entry.url == "https://example.org/landing"


def test_a_ris_record_with_only_the_other_common_tags_is_read_whole() -> None:
    """`A1` is the primary-author tag, `JF` the full journal name and `N2` the abstract; each
    was dropped because only `AU`, `JO`/`T2` and `AB` were read. `PB` is where Eulen's own RIS
    export writes a book's publisher, so a book it exported lost its venue on re-import."""
    [entry] = file_import.parse_ris(
        _ris("A1  - Kuhn, T.", "JF  - Journal of Examples", "N2  - An abstract.")
    )
    assert [author.literal for author in entry.authors] == ["Kuhn, T."]
    assert entry.venue == "Journal of Examples"
    assert entry.abstract == "An abstract."

    [book] = file_import.parse_ris(b"TY  - BOOK\nTI  - A book\nPB  - University Press\nER  - \n")
    assert book.venue == "University Press"


def test_an_author_written_under_both_ris_author_tags_is_one_author() -> None:
    [entry] = file_import.parse_ris(_ris("AU  - Kuhn, T.", "A1  - Kuhn, T.", "A1  - Popper, K."))

    assert [author.literal for author in entry.authors] == ["Kuhn, T.", "Popper, K."]


def test_a_bibtex_doi_that_only_the_url_field_carries_is_recovered() -> None:
    """Google Scholar and several databases export `url = {https://doi.org/…}` and no `doi`."""
    [entry] = file_import.parse_bibtex(
        b"@article{k, title={A title}, url={https://doi.org/10.1234/abc}}"
    )

    assert entry.doi == "https://doi.org/10.1234/abc"
    assert entry.url == "https://doi.org/10.1234/abc"


def test_an_endnote_xml_doi_that_only_the_url_field_carries_is_recovered() -> None:
    xml = ENDNOTE_XML_SAMPLE.replace(
        "<electronic-resource-num><style>10.7208/chicago/9780226458106.001.0001"
        "</style></electronic-resource-num>",
        "<urls><related-urls><url>https://doi.org/10.1234/abc</url></related-urls></urls>",
    )

    [entry] = file_import.parse_endnote_xml(xml.encode())

    assert entry.doi == "https://doi.org/10.1234/abc"


def test_a_record_with_no_title_is_given_the_placeholder_dedup_ignores() -> None:
    """Every adapter names a title-less record the same way, and `service.import_entries` knows
    that name — which is how all of a student's untitled records stop collapsing into one."""
    [ris] = file_import.parse_ris(b"TY  - JOUR\nER  - \n")
    [bibtex] = file_import.parse_bibtex(b"@article{k, year={2020}}")
    [endnote] = file_import.parse_endnote_xml(b"<xml><records><record></record></records></xml>")

    assert ris.title == bibtex.title == endnote.title == UNTITLED
