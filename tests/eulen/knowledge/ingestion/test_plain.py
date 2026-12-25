"""§7.7's four engine-free routes, against real files of each type.

Text, spreadsheets, notebooks and citation files need no model and no service, which is
exactly why they are `DocumentParser` implementations like everything else: the pipeline
resolves a route to a parser, and a route that reached into an `if` chain instead would be a
route the bake-off could not swap and the registry could not report on.

The spreadsheet cases hold §7.6's `FORMULAS_NOT_EVALUATED` mitigation and §7.7's "typed
structured parse" — a date that rendered as a float day count is a fact rendered wrong, and it
is quotable.
"""

from __future__ import annotations

import contextlib
import datetime
import io
import time
import zipfile

import pytest

from eulen.knowledge.ingestion import plain
from eulen.knowledge.ingestion.hardening import SanitisationError
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.plain import (
    MAXIMUM_SPREADSHEET_ROWS,
    CitationParser,
    NotebookParser,
    SpreadsheetParser,
    TextParser,
)
from tests.eulen.knowledge.ingestion.conftest import notebook, xlsx

# ------------------------------------------------------------------------- text ---


def test_prose_splits_on_the_blank_lines_its_author_wrote() -> None:
    document = TextParser().parse(b"First paragraph.\n\nSecond paragraph.\n")

    assert [block.text for block in document.blocks] == [
        "First paragraph.",
        "Second paragraph.",
    ]


def test_a_text_document_has_no_pages() -> None:
    """§10.4's rectangle addressing belongs to the paginated corpus; a `.txt` has no page 3."""
    document = TextParser().parse(b"Body.")

    assert document.pages == ()
    assert all(block.page is None for block in document.blocks)


def test_source_is_read_as_text() -> None:
    """§7.6's third named consequence: never executed, interpreted, or written to a path.

    There is no transformation to assert, which is the point — what is asserted is that the
    parser returns the source as the model will read it.
    """
    body = b"import os\n\ndef mitosis():\n    return 4\n"

    assert "def mitosis()" in TextParser().parse(body).text


def test_arabic_prose_survives_the_read() -> None:
    body = "الميتوكوندريا هي موقع الفسفرة التأكسدية.\n\nالبلاستيدات الخضراء تلتقط الضوء."

    assert TextParser().parse(body.encode()).text.count("\n") == 1


def test_a_notebooks_stored_output_never_becomes_a_block() -> None:
    """The route that makes §7.6's second consequence real rather than documented."""
    document = NotebookParser().parse(
        notebook(
            [("markdown", "# Mitosis"), ("code", "plot(cells)")],
            output_marker="AAAABASE64BLOB",
        )
    )

    assert "AAAABASE64BLOB" not in document.text
    assert "plot(cells)" in document.text


def test_binary_bytes_are_refused_rather_than_mangled() -> None:
    with pytest.raises(DocumentParseError):
        TextParser().parse(bytes(range(256)) * 40)


def test_a_notebook_that_is_not_json_is_refused() -> None:
    with pytest.raises(SanitisationError):
        NotebookParser().parse(b"# this is a python file, not a notebook")


# ------------------------------------------------------------------ spreadsheets ---


def test_a_csv_whose_first_header_is_pk_is_a_table_not_a_workbook() -> None:
    """Two bytes are not a container test. A primary-key column called `PK` began the file with
    the first two bytes of a ZIP and was handed to the workbook reader, which raised."""
    document = SpreadsheetParser().parse(b"PK,name,score\n1,Ali,90\n2,Sara,95\n")

    assert "PK\tname\tscore" in document.text
    assert "2\tSara\t95" in document.text


def test_a_wide_sheet_is_read_to_the_column_bound_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row bound alone left the other axis open."""
    monkeypatch.setattr(plain, "MAXIMUM_SPREADSHEET_COLUMNS", 3)

    document = SpreadsheetParser().parse(b"a,b,c,d,e\n1,2,3,4,5\n")

    assert document.text.splitlines()[0] == "a\tb\tc"
    assert any("columns" in warning for warning in document.warnings)


def test_a_sheet_rendering_is_cut_at_the_character_bound_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plain, "MAXIMUM_SPREADSHEET_CHARACTERS", 20)

    document = SpreadsheetParser().parse(b"aaaaaaaaaa\nbbbbbbbbbb\ncccccccccc\n")

    assert document.text == "aaaaaaaaaa"
    assert any("cut" in warning for warning in document.warnings)


def test_a_corrupt_workbook_part_way_through_is_a_parse_failure() -> None:
    """A workbook that opens and then cannot be read is the file's problem, typed as one."""
    broken = xlsx("Sheet", [["a", 1]])[:-60]

    with pytest.raises(DocumentParseError):
        SpreadsheetParser().parse(broken)


def test_a_csv_is_read_as_a_table() -> None:
    document = SpreadsheetParser().parse(b"name,mass\nproton,1.007\nelectron,0.00055\n")

    assert "name\tmass" in document.text
    assert "proton\t1.007" in document.text


@pytest.mark.parametrize(
    ("body", "lines"),
    [
        (
            # Doubled quotes that first appear after the sample the dialect is read from.
            b"text,ok\n" + b"plain,yes\n" * 1_000 + b'"He said ""no"", then left",ok\n',
            ['He said "no", then left\tok'],
        ),
        (b"Haddad, N\t12\nKuhn, T\t15\nPopper, K\t9\n", ["Haddad, N\t12", "Kuhn, T\t15"]),
        (b"name,mass\rproton,1.007\r", ["name\tmass", "proton\t1.007"]),
        ("\ufeffname,mass\nproton,1.007\n".encode(), ["name\tmass"]),
    ],
    ids=["late-quotes", "tabs-round-commas", "old-mac-line-ends", "byte-order-mark"],
)
def test_a_delimited_file_is_read_as_its_program_wrote_it(body: bytes, lines: list[str]) -> None:
    rendered = SpreadsheetParser().parse(body).text.splitlines()

    assert [line for line in lines if line not in rendered] == []


def test_a_semicolon_delimited_csv_is_read_correctly() -> None:
    """The delimiter is sniffed from the content, because a European export uses `;`."""
    document = SpreadsheetParser().parse(b"name;mass\nproton;1.007\nelectron;0.00055\n")

    assert "proton\t1.007" in document.text


def test_a_single_column_file_is_not_an_error() -> None:
    """No delimiter to find is a column of values rather than a malformed file."""
    assert "proton" in SpreadsheetParser().parse(b"element\nproton\nelectron\n").text


def test_a_workbook_keeps_its_sheet_name_and_header_row() -> None:
    """A column heading is what makes a cell mean something."""
    document = SpreadsheetParser().parse(xlsx("Constants", [["name", "mass"], ["proton", 1.007]]))

    assert "Constants" in document.text
    assert "name\tmass" in document.text


def test_a_row_ends_at_its_last_filled_cell() -> None:
    """The reader hands every row over at full width; the empty cells after the last filled one
    are tabs a student pays to embed, and no reason to say the sheet was cut."""
    document = SpreadsheetParser().parse(
        xlsx("Marks", [["name", "", "mark"], ["Ali", None, 90], ["Sara", 95, None]])
    )

    assert document.blocks[1].text == "name\t\tmark\nAli\t\t90\nSara\t95"
    assert document.warnings == ()


def test_a_sheet_is_read_whole_whatever_size_it_declares() -> None:
    """Some exporters write `A1` as the extent of every sheet."""
    whole = xlsx("Log", [["n"], [1], [2], [3]])
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(whole)) as source, zipfile.ZipFile(buffer, "w") as target:
        for name in source.namelist():
            body = source.read(name).replace(b'<dimension ref="A1:A4"', b'<dimension ref="A1"')
            target.writestr(name, body)
    assert buffer.getvalue() != whole

    assert SpreadsheetParser().parse(buffer.getvalue()).blocks[1].text == "n\n1\n2\n3"


def test_a_date_cell_renders_as_a_date() -> None:
    """§7.7's "typed structured parse". A float day count is a fact rendered wrong, and a
    model can quote it."""
    document = SpreadsheetParser().parse(xlsx("Log", [["measured"], [datetime.date(2021, 3, 4)]]))

    assert "2021-03-04" in document.text
    assert "00:00" not in document.text


def test_a_whole_number_stored_as_a_float_loses_its_spurious_decimal() -> None:
    document = SpreadsheetParser().parse(xlsx("Counts", [["n"], [12.0]]))

    assert "12" in document.text
    assert "12.0" not in document.text


def test_a_formula_is_read_as_its_cached_value_and_never_evaluated() -> None:
    """§7.6's `FORMULAS_NOT_EVALUATED`.

    `openpyxl` in `data_only` mode returns what the spreadsheet application last cached and
    computes nothing. A workbook written by a tool that cached no values yields an empty cell
    — Eulen reporting what the file contains rather than becoming a spreadsheet engine to find
    out what it would contain.
    """
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet["A1"] = "total"
    sheet["A2"] = "=SUM(1,2)"
    buffer = io.BytesIO()
    workbook.save(buffer)

    body = SpreadsheetParser().parse(buffer.getvalue()).text

    assert "=SUM" not in body
    assert "3" not in body


def test_an_oversized_sheet_is_bounded_and_says_so() -> None:
    """A 2 MB XLSX can hold a million rows, which is orders of magnitude past the whole
    256K context budget for one attachment. The truncation is recorded rather than silent, and
    for the log, where a sheet's title does not belong."""
    rows: list[list[object]] = [["n"]]
    rows.extend([index] for index in range(MAXIMUM_SPREADSHEET_ROWS + 50))
    document = SpreadsheetParser().parse(xlsx("Long", rows))

    assert document.warnings == (f"sheet 1 was read to {MAXIMUM_SPREADSHEET_ROWS} rows",)


def test_a_workbook_is_read_to_the_last_sheet_that_fits_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What one sheet may hold is bounded, and how many there are is not. A workbook of
    measurements on seven long sheets is a real file, and refusing it reads none of them."""
    from openpyxl import Workbook

    monkeypatch.setattr(plain, "MAXIMUM_CHARACTERS", 60)
    workbook = Workbook(write_only=True)
    for title in ("First", "Second", "Third"):
        workbook.create_sheet(title).append(["m" * 20])
    buffer = io.BytesIO()
    workbook.save(buffer)

    document = SpreadsheetParser().parse(buffer.getvalue())

    assert document.text.splitlines() == ["First", "m" * 20, "Second", "m" * 20]
    assert document.warnings == ("sheet 3 and those after it were left out",)


# -------------------------------------------------------------------- citations ---


def test_a_bibtex_entry_becomes_labelled_lines() -> None:
    """Labelled rather than run together, because §10.12 verifies a quotation as a literal
    substring: a model quoting "author: Haddad, N." is quoting something the chunk contains."""
    body = (
        b"@article{haddad2021, title = {Photosynthesis in Arid Climates}, "
        b"author = {Haddad, N.}, year = {2021}, doi = {10.1000/x}}"
    )

    text = CitationParser().parse(body).text

    assert "title: Photosynthesis in Arid Climates" in text
    assert "doi: 10.1000/x" in text


def test_bibtex_capitalisation_braces_are_not_part_of_the_title() -> None:
    """In BibTeX `{DNA}` tells the formatter not to lowercase the word; a chunk that kept the
    braces would be a chunk no quotation of the real title can match."""
    body = b"@article{k, title = {Replication of {DNA} in Archaea}, year = {2020}}"

    assert "title: Replication of DNA in Archaea" in CitationParser().parse(body).text


def test_a_nested_brace_does_not_end_the_record_early() -> None:
    body = b"@book{k, title = {A {Very} Long Title}, publisher = {Elsevier}, year = {2019}}"

    text = CitationParser().parse(body).text

    assert "publisher: Elsevier" in text


def test_a_bibtex_file_gives_every_reference_as_it_was_written() -> None:
    """What reference managers write around and inside the references: abbreviations, comments,
    braces inside braces, joined strings, and BibDesk's encoded bookmark of the PDF."""
    body = rb"""
@comment{jabref-meta: databaseType:bibtex;}
@string{jacm = "Journal of the ACM"}
@preamble{"\newcommand{\noop}[1]{}"}
@article{a, title = {On {DNA}, {RNA} and Proteins}, journal = jacm, year = 2020,
  month = jan # "~1", bdsk-file-1 = {YnBsaXN0MDDSAQID}, date-added = {2020-05-01}}
@inproceedings{b, title = "Schr{\"o}dinger, Revisited", booktitle = "Proc. " # jacm}
"""

    assert [block.text for block in CitationParser().parse(body).blocks] == [
        "type: article\ntitle: On DNA, RNA and Proteins\njournal: Journal of the ACM\n"
        "year: 2020\nmonth: jan~1\ndate-added: 2020-05-01",
        'type: inproceedings\ntitle: Schr\\"odinger, Revisited\n'
        "booktitle: Proc. Journal of the ACM",
    ]


def test_a_left_out_comma_does_not_join_two_fields() -> None:
    body = b"@article{k, title={A} year=2020}"

    assert CitationParser().parse(body).text == "type: article\ntitle: A\nyear: 2020"


def test_an_abbreviation_named_as_a_field_does_not_rename_it() -> None:
    body = b"@string{series = {Lecture Notes}}\n@book{k, series = series, title = {A}}"

    assert CitationParser().parse(body).text == "type: book\nseries: Lecture Notes\ntitle: A"


def test_abbreviations_made_of_others_do_not_grow_without_end() -> None:
    """Each is twice the one before it, so the last stands for more than there is memory for."""
    body = b"@string{a0 = {text}}\n" + b"".join(
        b"@string{a%d = a%d # a%d}\n" % (n + 1, n, n) for n in range(40)
    )

    text = CitationParser().parse(body + b"@article{k, title = {A}, note = a40}").text

    assert "title: A" in text
    assert len(text) < 2_000_000


def test_a_bibtex_entry_that_never_closes_costs_no_other() -> None:
    body = (
        b"@article{a, title = {Cut short, year = {2020}\n\n"
        b"@book{b, title = {Whole}}\n@misc{c, title={Last}}"
    )

    assert [block.text for block in CitationParser().parse(body).blocks] == [
        "type: article\ntitle: Cut short, year = 2020",
        "type: book\ntitle: Whole",
        "type: misc\ntitle: Last",
    ]


@pytest.mark.parametrize(
    "body",
    [
        b"@a{" * 330_000,
        b"@a{x," + b"a" * 1_000_000 + b"}",
        b"@a{x, t = " + b"{" * 1_000_000,
        b"@article{k, title = {T}}\n" * 40_000,
        b"TY  - JOUR\nAB  - a\n" + b"wrapped\n" * 125_000 + b"ER  - \n",
        b"TY  - JOUR\n" + b"AU  - A\n" * 125_000 + b"ER  - \n",
    ],
    ids=["open-entries", "one-name", "open-braces", "small-entries", "wrapped", "repeated"],
)
def test_a_megabyte_built_to_stall_the_citation_reader_is_read_in_linear_time(body: bytes) -> None:
    """A step that grows with the square of the file takes minutes here, and holds every other
    job in the worker while it does."""
    started = time.perf_counter()
    with contextlib.suppress(DocumentParseError):  # Some of these hold no reference at all.
        CitationParser().parse(body)

    assert time.perf_counter() - started < 20


def test_a_wrapped_ris_abstract_and_a_record_that_never_ends_are_kept_whole() -> None:
    body = (
        b"TY  - JOUR\nTI  - A paper\nAB  - The first line\nof a wrapped abstract\n"
        b"   and its end.\nN1  - a note\nand its second line\nSP  - 12\nEP  - 19\n"
        b"TY  - BOOK\nTI  - A book\nN2  - Its blurb.\nER  - \n\n2.\n"
    )

    assert [block.text for block in CitationParser().parse(body).blocks] == [
        "type: jour\ntitle: A paper\n"
        "abstract: The first line of a wrapped abstract and its end.\n"
        "pages: 12\nlast page: 19",
        "type: book\ntitle: A book\nabstract: Its blurb.",
    ]


def test_a_ris_record_produces_the_same_shape() -> None:
    """One record shape from both formats, which is what lets §16.1 deduplicate across a
    `.bib` from Zotero and a `.ris` from EndNote."""
    body = b"TY  - JOUR\nTI  - Cell Walls\nAU  - Nasser, L\nPY  - 2019\nDO  - 10.1000/y\nER  - \n"

    text = CitationParser().parse(body).text

    assert "title: Cell Walls" in text
    assert "doi: 10.1000/y" in text


def test_several_ris_authors_are_kept() -> None:
    body = b"TY  - JOUR\nTI  - A paper\nAU  - One, A\nAU  - Two, B\nER  - \n"

    assert "author: One, A; Two, B" in CitationParser().parse(body).text


def test_what_two_ris_tags_both_state_is_given_once() -> None:
    """Zotero and EndNote write one abstract, and one journal, under two tags. Two authors of one
    name are still two."""
    body = (
        b"TY  - JOUR\nAU  - Wang, Y\nAU  - Wang, Y\nT2  - Cell\nJO  - Cell\nJF  - The Cell\n"
        b"AB  - What was\nfound.\nN2  - What was found.\nER  - \n"
    )

    assert CitationParser().parse(body).blocks[0].text == (
        "type: jour\nauthor: Wang, Y; Wang, Y\njournal: Cell; The Cell\nabstract: What was found."
    )


def test_each_record_is_its_own_block() -> None:
    body = (
        b"@article{a, title = {First}, year = {2020}}\n@article{b, title = {Second}, year = {2021}}"
    )

    assert len(CitationParser().parse(body).blocks) == 2


def test_a_file_with_no_records_is_refused() -> None:
    """An empty bibliography is a file that grounds nothing, and reporting it as an empty
    document would be reporting a successful parse of nothing."""
    with pytest.raises(DocumentParseError):
        CitationParser().parse(b"just some prose about references")


def test_the_format_is_decided_by_content_rather_than_by_filename() -> None:
    """A `.bib` holding RIS is a mislabelled file, not an unparseable one — the same posture
    the sniffer takes one layer up."""
    body = b"TY  - BOOK\nTI  - Mislabelled\nER  - \n"

    assert "title: Mislabelled" in CitationParser().parse(body).text
