"""§16.1's EndNote import path: `.ris`, `.bib` and `.xml`, read-only and hardened
against a hostile upload (§32.53).
"""

from __future__ import annotations

import time
from contextlib import suppress

import pytest

from eulen.workspace.reference_manager import file_import
from eulen.workspace.reference_manager.entries import UNTITLED, Author, normalise_doi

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

KUHN = Author(given="Thomas S.", family="Kuhn")


def _whole(name: str) -> Author:
    return Author(literal=name)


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
    assert entry.authors == (KUHN,)


def test_bibtex_parses_the_core_bibliographic_fields() -> None:
    entries = file_import.parse_bibtex(BIBTEX_SAMPLE.encode("utf-8"))
    assert len(entries) == 1
    entry = entries[0]
    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962
    assert entry.venue == "University of Chicago Press"
    assert entry.authors == (KUHN,)


def test_endnote_xml_parses_the_core_bibliographic_fields() -> None:
    entries = file_import.parse_endnote_xml(ENDNOTE_XML_SAMPLE.encode("utf-8"))
    assert len(entries) == 1
    entry = entries[0]
    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962
    assert entry.authors == (KUHN,)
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


@pytest.mark.parametrize("outer", ["xml", "records"])
def test_endnote_records_right_under_the_root_are_read(outer: str) -> None:
    record = "<record><titles><title>A title</title></titles></record>"

    [entry] = file_import.parse_endnote_xml(f"<{outer}>{record}</{outer}>".encode())

    assert entry.title == "A title"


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

    assert entry.authors == (KUHN,)


def test_a_ris_export_with_a_byte_order_mark_is_read() -> None:
    """EndNote writes its RIS export with a UTF-8 byte-order mark. Left in place, the mark
    hid the first `TY` tag and a valid library was refused as having no entries."""
    [entry] = file_import.parse_ris("\ufeff".encode() + RIS_SAMPLE.encode())

    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962


def test_an_empty_ris_author_line_is_no_author() -> None:
    [entry] = file_import.parse_ris(b"TY  - JOUR\nTI  - A title\nAU  - \nAU  - Kuhn, T.\nER  - \n")

    assert entry.authors == (Author(given="T.", family="Kuhn"),)


@pytest.mark.parametrize(
    ("name", "author"),
    [
        ("Kuhn, Thomas S.", KUHN),
        ("الخطيب، محمد علي", Author(given="محمد علي", family="الخطيب")),
        ("محمد الخطيب", _whole("محمد الخطيب")),
        ("Ministry of Education, Jordan", _whole("Ministry of Education, Jordan")),
        ("وزارة التربية والتعليم، الأردن", _whole("وزارة التربية والتعليم، الأردن")),
        # EndNote ends an organisation's name with a comma, and doubles a comma inside one.
        ("The Royal Library,", _whole("The Royal Library")),
        ("Library of Congress,, Washington", _whole("Library of Congress, Washington")),
        ("King, Martin Luther, Jr.", _whole("King, Martin Luther, Jr.")),
        ("King Jr., Martin Luther", Author(given="Martin Luther", family="King Jr.")),
        ("National Academies Press, US", _whole("National Academies Press, US")),
        # A family name that is also a word of organisations' names.
        ("Union, Ann", Author(given="Ann", family="Union")),
        ("Union, Inc.", _whole("Union, Inc.")),
    ],
)
def test_only_a_persons_name_is_taken_apart(name: str, author: Author) -> None:
    """A name taken apart is cited by its initials, which an organisation does not have."""
    [ris] = file_import.parse_ris(_ris(f"AU  - {name}", f"A2  - {name}"))
    [endnote] = file_import.parse_endnote_xml(
        "<xml><records><record><contributors>"
        f"<authors><author>{name}</author></authors>"
        f"<secondary-authors><author>{name}</author></secondary-authors>"
        "</contributors></record></records></xml>".encode()
    )

    assert ris.authors == ris.editors == endnote.authors == endnote.editors == (author,)
    assert endnote.raw["authors"] == [name]


def test_an_empty_bibtex_or_endnote_file_is_refused_rather_than_imported_as_nothing() -> None:
    with pytest.raises(file_import.UnrecognisedReferenceFileError, match="no entries"):
        file_import.parse_bibtex(b"@comment{an export with nothing in it}")
    with pytest.raises(file_import.UnrecognisedReferenceFileError, match="no <record>"):
        file_import.parse_endnote_xml(b"<xml><records></records></xml>")


@pytest.mark.parametrize(
    "data",
    [
        b"@article{k, title = undefined # macro}",
        b'@article{k, title = "A, year = {2020}}',
        b"@article{k, title = {A}, {B}, year = {2020}}",
        # Each abbreviation is twice the one before it.
        b"@string{a0 = {text}}\n"
        + b"".join(b"@string{a%d = a%d # a%d}\n" % (n + 1, n, n) for n in range(40))
        + b"@article{k, title = a40}",
    ],
    ids=["undefined-abbreviation", "open-quotation", "value-with-no-name", "endless-abbreviation"],
)
def test_a_bibtex_file_that_cannot_be_read_is_refused(data: bytes) -> None:
    """Refused whole, never imported with a field wrong or missing."""
    with pytest.raises(file_import.UnrecognisedReferenceFileError, match="BibTeX"):
        file_import.parse_bibtex(data)


@pytest.mark.parametrize(
    "data",
    [
        b"@ article { k , title = { A } , year = 2020 }\n@book\n{ l, title={B}}",
        b"@article{k, title={A}} @book{l, title={B}}",
        b'@article(k, title="A") @book(l, note="1) b", title={B})',
        b"@article{\n author={C, D}, title={A}}\n@book{, title={B}}",
        b"@article{k, title={A} year=2020}\n@book{l, title={B},}",
        b"@article{smith=2020a, title={A}}\n@book{year=2020, title={B}}",
        b"@article{k,\r title={A}}\r@book{l,\r title={B}}\r",
    ],
    ids=[
        "spaced",
        "one-line",
        "parenthesised",
        "no-key",
        "comma-left-out",
        "equals-in-a-key",
        "carriage-returns",
    ],
)
def test_a_bibtex_entry_is_read_however_it_is_laid_out(data: bytes) -> None:
    assert [entry.title for entry in file_import.parse_bibtex(data)] == ["A", "B"]


def test_a_bibtex_value_is_put_together_from_its_parts() -> None:
    data = (
        b'@string{acm = "ACM"}\n@STRING{press = acm # { Press}}\n'
        b'@book{k, title = "On {"}a = b{"}, " # {the {C} # part}, publisher = Press,\n'
        b"month = mar, year = 2020}"
    )

    [entry] = file_import.parse_bibtex(data)

    assert (entry.title, entry.publisher) == ('On "a = b", the C # part', "ACM Press")
    assert entry.published_on == "2020-03"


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
    assert entry.authors == (Author(given="T.", family="Kuhn"),)
    assert entry.venue == "Journal of Examples"
    assert entry.abstract == "An abstract."

    [book] = file_import.parse_ris(b"TY  - BOOK\nTI  - A book\nPB  - University Press\nER  - \n")
    assert book.venue == "University Press"


def test_an_author_written_under_both_ris_author_tags_is_one_author() -> None:
    [entry] = file_import.parse_ris(_ris("AU  - Kuhn, T.", "A1  - Kuhn, T.", "A1  - Popper, K."))

    assert [author.display() for author in entry.authors] == ["T. Kuhn", "K. Popper"]


def test_a_books_series_is_not_its_publisher() -> None:
    """RIS and EndNote keep the series where another record keeps the journal it is in."""
    ris = b"TY  - BOOK\nTI  - A book\nT2  - The Series\nPB  - Press\nER  - \n"
    endnote = (
        b'<xml><records><record><ref-type name="Book">6</ref-type><titles><title>A book</title>'
        b"<secondary-title>The Series</secondary-title></titles><publisher>Press</publisher>"
        b"</record></records></xml>"
    )
    [book] = file_import.parse_ris(ris)
    [other] = file_import.parse_endnote_xml(endnote)
    [chapter] = file_import.parse_ris(ris.replace(b"BOOK", b"CHAP"))

    assert (book.venue, other.venue, chapter.venue) == ("Press", "Press", "The Series")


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


def test_a_bibtex_record_is_read_as_text_and_its_addresses_as_they_are() -> None:
    [entry] = file_import.parse_bibtex(
        rb"""@book{k, title={{IEEE} Standard
            for {\'E}coles}, publisher={Wiley \& Sons}, doi={10.1007/978-3-319-24574-4\_28},
            url={\url{https://example.org/~x/a\_b--c?d=1\&e=\%20}}}"""
    )

    assert (entry.title, entry.publisher) == ("IEEE Standard for Écoles", "Wiley & Sons")
    assert entry.doi == "10.1007/978-3-319-24574-4_28"
    assert entry.url == "https://example.org/~x/a_b--c?d=1&e=%20"
    # What the file said is kept as it said it.
    assert entry.raw["publisher"] == r"Wiley \& Sons"


# ---------------------------------------------------------------------------- biblatex ---


BIBLATEX_SAMPLE = b"""@online{site, title={A Web Page}, url={https://example.org}, date={2021}}
@thesis{t, title={A Thesis}, institution={University of Jordan}, type={mathesis}, date={2019}}
@article{a, title={An Article}, journaltitle={Journal of Testing}, date={2021-05-03}}
@dataset{d, title={A Dataset}, year={2022}}
"""


def test_biblatex_entry_types_are_imported_not_dropped() -> None:
    """Zotero's exports are full of types that classic BibTeX does not have."""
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
        ("Kuhn, Thomas S. and Popper, Karl", [KUHN, Author(given="Karl", family="Popper")]),
        ("Kuhn, Thomas S.\n  and Popper, Karl", [KUHN, Author(given="Karl", family="Popper")]),
        # Given names first, as arXiv and DBLP write them.
        ("Thomas S. Kuhn and Karl Popper", [KUHN, Author(given="Karl", family="Popper")]),
        ("Ludwig van Beethoven", [Author(given="Ludwig", family="van Beethoven")]),
        ("King, Jr., Martin Luther", [Author(given="Martin Luther", family="King Jr.")]),
        ("King, Martin Luther, Jr.", [_whole("King, Martin Luther, Jr.")]),
        ("Martin Luther King Jr.", [_whole("Martin Luther King Jr.")]),
        ("Martin Luther King~Jr.", [_whole("Martin Luther King Jr.")]),
        ("Garcia Lopez, JR.", [Author(given="JR.", family="Garcia Lopez")]),
        ("Randolph E. Bank", [Author(given="Randolph E.", family="Bank")]),
        (r"{\'E}douard M{\"u}ller", [Author(given="Édouard", family="Müller")]),
        ("الخطيب، محمد", [Author(given="محمد", family="الخطيب")]),
        ("محمد الخطيب", [_whole("محمد الخطيب")]),
        ("Plato", [_whole("Plato")]),
        ("Smith, J., Jones, K., Brown, L.", [_whole("Smith, J., Jones, K., Brown, L.")]),
        ("Thomas Kuhn\\ ", [_whole("Thomas Kuhn\\")]),
        # An organisation, braced or not.
        ("Kuhn, Thomas S. and {Johnson and Johnson}", [KUHN, _whole("Johnson and Johnson")]),
        ("{{Northfield Press, Amman}}", [_whole("Northfield Press, Amman")]),
        ("World Health Organization", [_whole("World Health Organization")]),
        ("Human Rights Watch", [_whole("Human Rights Watch")]),
        ("European Central Bank", [_whole("European Central Bank")]),
        ("Council, James", [Author(given="James", family="Council")]),
        # A list Google Scholar has cut short.
        ("Kuhn, Thomas S. and others", [KUHN]),
    ],
)
def test_bibtex_names_are_read_as_bibtex_reads_them(field: str, names: list[Author]) -> None:
    data = ("@article{k, title={T}, author={" + field + "}, editor={" + field + "}}").encode()

    [entry] = file_import.parse_bibtex(data)

    assert list(entry.authors) == list(entry.editors) == names


# ------------------------------------------------------------------ an older encoding ---


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1256"])
def test_an_arabic_file_from_an_older_program_is_read(encoding: str) -> None:
    title = "أثر النوم في الذاكرة"
    ris = _ris("A1  - الخطيب، سمر", "JO  - مجلة العلوم").replace(b"A title", title.encode())

    [entry] = file_import.parse_ris(ris.decode().encode(encoding))

    assert (entry.title, entry.venue) == (title, "مجلة العلوم")
    assert entry.authors == (Author(given="سمر", family="الخطيب"),)


def test_a_file_with_a_line_in_an_older_encoding_keeps_every_other_line() -> None:
    """Files kept for years are joined from exports of different programs."""
    data = "@article{a, title={Naïve “café”}}\n".encode() + "@article{b, title={Über}}\n".encode(
        "cp1252"
    )

    assert [entry.title for entry in file_import.parse_bibtex(data)] == ["Naïve “café”", "Über"]


def test_a_byte_that_stands_for_nothing_costs_one_character_and_not_the_file() -> None:
    data = _ris("JO  - Science").replace(b"A title", b"A t\x9dtle")

    [entry] = file_import.parse_ris(data)

    assert (entry.title, entry.venue) == ("A t\N{REPLACEMENT CHARACTER}tle", "Science")


# ------------------------------------------------------ a damaged or a hostile file ---


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("a.bib", b"@a{b}\n" * 100_000),
        ("a.bib", b"@a{k, " + b"a=1," * 150_000 + b"}"),
        ("a.ris", b"TY  - JOUR\nAB  - a\n" + b"a\n" * 1_000_000 + b"ER  - \n"),
        (
            "a.ris",
            b"TY  - JOUR\n"
            + b"".join(b"AU  - a%d\nA1  - b%d\n" % (n, n) for n in range(20_000))
            + b"ER  - \n",
        ),
        (
            "a.xml",
            b"<xml>"
            + b"<records><record><titles><title>" * 30_000
            + b"</title></titles></record></records>" * 30_000
            + b"</xml>",
        ),
    ],
    ids=["no-fields", "many-fields", "wrapped-text", "two-author-tags", "nested-records"],
)
def test_a_file_built_to_stall_the_reader_is_read_in_linear_time(name: str, data: bytes) -> None:
    """A step that grows with the square of the file takes minutes here, on a thread nothing can
    stop, in a worker other students' jobs share."""
    started = time.perf_counter()
    with suppress(file_import.UnrecognisedReferenceFileError):  # One of these holds no reference.
        file_import.parse(name, data)

    assert time.perf_counter() - started < 20


def test_a_wrapped_ris_text_is_one_value_and_a_wrapped_list_several() -> None:
    [entry] = file_import.parse_ris(
        _ris(
            "AB  - The first line",
            "   and the second.",
            "",
            "AU  - Kuhn, T.",
            "Popper, K.",
            "UR  - https://example.org/a",
            "https://doi.org/10.1234/abc",
        )
    )

    assert entry.abstract == "The first line and the second."
    assert [author.display() for author in entry.authors] == ["T. Kuhn", "K. Popper"]
    assert (entry.url, entry.doi) == ("https://example.org/a", "https://doi.org/10.1234/abc")


@pytest.mark.parametrize(
    "data",
    [
        b"@article{a, title={A}}\n@article{b, title={B}",
        b"@article{a, title={A}\n@article{b, title={B}}\n",
    ],
    ids=["cut-short", "unclosed-in-the-middle"],
)
def test_a_bibtex_file_with_an_entry_that_never_closes_is_refused(data: bytes) -> None:
    """Imported without it, the rest would pass for the whole file."""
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
    """There is nothing in it to lose."""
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


@pytest.mark.parametrize("encoding", ["UTF-8-BOM", "unicode", "x-nonsense", "GB18030", "Big5"])
def test_an_xml_declaration_naming_an_encoding_the_parser_has_not_is_refused(encoding: str) -> None:
    """The parser raises `LookupError` for one it does not know and `ValueError` for one of
    several bytes a character; let through, either would be retried."""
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
    assert entry.authors == (Author(given="Ada", family="Lovelace"),)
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
