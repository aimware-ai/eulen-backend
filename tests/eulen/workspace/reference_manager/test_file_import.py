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
    [
        ("1962", 1962),
        ("c. 1962 (reprinted)", 1962),
        ("62", None),
        ("", None),
        ("²⁰²⁰", None),
        ("1962///", 1962),
        ("5/1/2019", 2019),
        ("20190501", 2019),
        ("123456", None),
    ],
    ids=[
        "plain",
        "embedded",
        "too-short",
        "empty",
        "not-ascii-digits",
        "ris-slashes",
        "month-first",
        "compact",
        "no-year-run",
    ],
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


def test_a_bibtex_title_left_empty_is_a_record_with_no_title() -> None:
    """`title = {}` used to reach the Library as an empty title and an empty retrieval chunk."""
    [empty] = file_import.parse_bibtex(b"@article{k, title={}, year={2020}}")
    [blank] = file_import.parse_bibtex(b"@article{k, title={  }, year={2020}}")

    assert empty.title == blank.title == UNTITLED


def test_a_bibtex_title_keeps_its_protected_words() -> None:
    [whole] = file_import.parse_bibtex(b"@article{k, title={{Whole Braced Title}}}")
    [inner] = file_import.parse_bibtex(b"@article{k, title={{IEEE} Standard for {X}}}")

    assert whole.title == "Whole Braced Title"
    assert inner.title == "{IEEE} Standard for {X}"


# ---------------------------------------------------------------------------- biblatex ---


BIBLATEX_SAMPLE = b"""@online{site, title={A Web Page}, url={https://example.org}, date={2021}}
@thesis{t, title={A Thesis}, institution={University of Jordan}, type={mathesis}, date={2019}}
@article{a, title={An Article}, journaltitle={Journal of Testing}, date={2021-05-03}}
@dataset{d, title={A Dataset}, year={2022}}
"""


def test_biblatex_entry_types_are_imported_not_dropped() -> None:
    """The parser's default drops every type outside classic BibTeX's fourteen."""
    entries = file_import.parse_bibtex(BIBLATEX_SAMPLE)

    assert [entry.title for entry in entries] == [
        "A Web Page",
        "A Thesis",
        "An Article",
        "A Dataset",
    ]
    assert [entry.item_type for entry in entries] == ["online", "thesis", "article", "dataset"]


def test_a_file_of_nothing_but_biblatex_types_is_read() -> None:
    [entry] = file_import.parse_bibtex(b"@online{w, title={Only Online}}")

    assert entry.title == "Only Online"


def test_biblatex_journaltitle_and_date_are_read() -> None:
    article = file_import.parse_bibtex(BIBLATEX_SAMPLE)[2]

    assert article.venue == "Journal of Testing"
    assert article.year == 2021


@pytest.mark.parametrize(
    ("entry", "venue"),
    [
        (b"@phdthesis{t, title={T}, school={MIT}}", "MIT"),
        (b"@mastersthesis{t, title={T}, school={MIT}}", "MIT"),
        (b"@techreport{r, title={T}, institution={NASA}}", "NASA"),
        (b"@inproceedings{c, title={T}, booktitle={Proc}, publisher={ACM}}", "Proc"),
        (b"@book{b, title={T}, publisher={Press}}", "Press"),
    ],
)
def test_the_venue_is_read_from_the_field_each_entry_type_keeps_it_in(
    entry: bytes, venue: str
) -> None:
    """`school` and `institution` are what Eulen's own `.bib` export writes for a thesis and a
    report, so an exported file read back used to lose them."""
    [parsed] = file_import.parse_bibtex(entry)

    assert parsed.venue == venue


@pytest.mark.parametrize(
    ("field", "names"),
    [
        ("{Johnson and Johnson}", ["Johnson and Johnson"]),
        ("{{World Health Organization}}", ["World Health Organization"]),
        ("{World Health Organization}", ["World Health Organization"]),
        ("Kuhn, Thomas and Popper, Karl", ["Kuhn, Thomas", "Popper, Karl"]),
        ("Kuhn, Thomas and {Johnson and Johnson}", ["Kuhn, Thomas", "Johnson and Johnson"]),
        ("Kuhn, Thomas\n  and Popper, Karl", ["Kuhn, Thomas", "Popper, Karl"]),
        ('M{\\"u}ller, J. and Smith, A.', ['M{\\"u}ller, J.', "Smith, A."]),
    ],
)
def test_bibtex_names_split_only_outside_braces(field: str, names: list[str]) -> None:
    """A braced name is one name: a corporate author was split into `{Johnson` and `Johnson}`."""
    data = ("@article{k, title={T}, author={" + field + "}}").encode()

    [entry] = file_import.parse_bibtex(data)

    assert [author.literal for author in entry.authors] == names


# ------------------------------------------------------------------ a damaged file ---


@pytest.mark.parametrize(
    "data",
    [
        b"@article{a, title={A}}\n@article{b, title={B}",
        b"@article{a, title={A}\n@article{b, title={B}}\n",
    ],
    ids=["cut-short", "unclosed-in-the-middle"],
)
def test_a_bibtex_file_with_an_entry_the_parser_could_not_close_is_refused(data: bytes) -> None:
    """The parser drops such an entry and says nothing; the rest used to import as if it were
    the whole file."""
    with pytest.raises(file_import.UnrecognisedReferenceFileError, match="incomplete"):
        file_import.parse_bibtex(data)


def test_biblatex_sets_and_xdata_are_not_imported_as_references() -> None:
    """Containers of other entries' fields, not references: read as references they became
    records titled "Untitled"."""
    data = (
        b"@set{s, entryset={a,b}}\n@xdata{x, publisher={P}}\n"
        b"@article{a, title={A}, xdata={x}}\n@article{b, title={B}}\n"
    )

    assert [entry.title for entry in file_import.parse_bibtex(data)] == ["A", "B"]


def test_a_line_of_a_field_that_starts_like_an_entry_is_part_of_that_field() -> None:
    data = b"@article{a, title={A},\n  abstract={Write to\n@lab{x} for the data.}}\n"

    [entry] = file_import.parse_bibtex(data)

    assert entry.title == "A"


def test_an_entry_with_no_fields_does_not_make_the_file_incomplete() -> None:
    """The parser drops it, and there was nothing in it to lose."""
    data = b"@article{a, title={A}}\n@article{b,\n}\n"

    assert [entry.title for entry in file_import.parse_bibtex(data)] == ["A"]


def test_a_parenthesised_entry_is_read_to_its_own_close() -> None:
    data = b"@article(a, title={A (revised)})\n@book{b, title={B}}\n"

    assert [entry.title for entry in file_import.parse_bibtex(data)] == ["A (revised)", "B"]


def test_bibtex_commands_that_are_not_entries_are_not_counted_as_lost() -> None:
    data = b'@string{j = {J}}\n@preamble{"x"}\n@comment{c}\n@article{a, title={A}, journal=j}\n'

    [entry] = file_import.parse_bibtex(data)

    assert entry.venue == "J"


@pytest.mark.parametrize(
    "data",
    [
        b"TY  - JOUR\nTI  - First\nER  - \n\nTY  - JOUR\nTI  - Second\n",
        b"TY  - JOUR\nTI  - Only\n",
        b"TY  - JOUR\nTI  - First\nTY  - BOOK\nTI  - Second\nER  - \n",
    ],
    ids=["cut-short", "one-record-no-er", "er-missing-in-the-middle"],
)
def test_a_ris_file_with_a_record_that_never_ends_is_refused(data: bytes) -> None:
    """`rispy` keeps a record only at its `ER`: the last of a cut-short file vanished, and one
    missing its `ER` merged into the next."""
    with pytest.raises(file_import.UnrecognisedReferenceFileError, match="incomplete"):
        file_import.parse_ris(data)


@pytest.mark.parametrize("encoding", ["UTF-8-BOM", "unicode", "x-nonsense"])
def test_an_xml_declaration_naming_no_known_encoding_is_refused(encoding: str) -> None:
    """The parser raises `LookupError` for it, which escaped the boundary and was retried."""
    data = (
        f'<?xml version="1.0" encoding="{encoding}"?>'
        "<xml><records><record><rec-number>1</rec-number></record></records></xml>"
    ).encode()

    with pytest.raises(file_import.UnrecognisedReferenceFileError):
        file_import.parse_endnote_xml(data)


# ------------------------------------------------------------- EndNote's style runs ---


MULTI_RUN_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<xml><records><record>
  <rec-number>42</rec-number>
  <ref-type name="Journal Article">17</ref-type>
  <contributors><authors>
    <author><style face="normal">Lovelace, </style><style face="bold">Ada</style></author>
  </authors></contributors>
  <titles>
    <title>
      <style face="normal">The role of </style>
      <style face="italic">Escherichia coli</style>
      <style face="normal"> in gut health</style>
    </title>
    <secondary-title><style face="italic">Journal of </style><style>Microbiology</style>
    </secondary-title>
  </titles>
  <abstract><style>A study of </style><style face="italic">Drosophila</style>
    <style> genetics.</style></abstract>
</record></records></xml>
"""


def test_an_endnote_field_split_into_formatting_runs_is_read_whole() -> None:
    """EndNote writes a value as one `<style>` per stretch of formatting; only the first was
    read, so an italic species name cut a title short."""
    [entry] = file_import.parse_endnote_xml(MULTI_RUN_XML)

    assert entry.title == "The role of Escherichia coli in gut health"
    assert entry.venue == "Journal of Microbiology"
    assert entry.abstract == "A study of Drosophila genetics."
    assert [author.literal for author in entry.authors] == ["Lovelace, Ada"]
    assert entry.raw["title"] == entry.title


def test_an_endnote_web_page_keeps_its_web_url_and_the_doi_in_it() -> None:
    xml = (
        b"<xml><records><record><titles><title>A page</title></titles>"
        b"<urls><web-urls><url>https://doi.org/10.1234/web</url></web-urls></urls>"
        b"</record></records></xml>"
    )

    [entry] = file_import.parse_endnote_xml(xml)

    assert entry.url == "https://doi.org/10.1234/web"
    assert entry.doi == "https://doi.org/10.1234/web"


def test_two_endnote_records_that_differ_only_outside_the_old_five_fields_differ_in_raw() -> None:
    """A record with nothing else to dedup by is recognised by `raw` alone, which held five
    fields: two different untitled works with one `rec-number` were taken for one."""

    def record(doi: str, author: str, kind: str) -> bytes:
        return (
            f'<xml><records><record><rec-number>1</rec-number><ref-type name="{kind}">17'
            f"</ref-type><contributors><authors><author>{author}</author></authors>"
            f"</contributors><electronic-resource-num>{doi}</electronic-resource-num>"
            "</record></records></xml>"
        ).encode()

    [first] = file_import.parse_endnote_xml(record("10.1000/aaa", "Ada", "Journal Article"))
    [second] = file_import.parse_endnote_xml(record("10.1000/bbb", "Grace", "Book"))

    assert first.raw != second.raw
    assert (
        file_import.parse_endnote_xml(record("10.1000/aaa", "Ada", "Journal Article"))[0].raw
        == first.raw
    )
