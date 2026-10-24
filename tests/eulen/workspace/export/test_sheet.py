"""A spreadsheet's addresses, its write-time rules, and what its exports may cost (§16.2, §16.4).

The CSV tests are the scale tests for the defect that motivated them: a sparse sheet is a few
bytes of JSON, and laid out naively its CSV was every present row padded to the widest column.
Pure — no database, no worker.
"""

from __future__ import annotations

import codecs
import inspect
import io
import tracemalloc
from typing import Any

import pytest
from openpyxl import load_workbook

from eulen.workspace import writer_content as content
from eulen.workspace.export.xlsx_export import (
    SheetInvalidError,
    SheetTooLargeError,
    iter_sheet_csv,
    render_sheet_csv,
    render_sheet_xlsx,
)
from eulen.workspace.models import EditorKind

BOUND = 20_000


def _sheet(*tabs: dict[str, Any]) -> dict[str, Any]:
    return {"sheets": list(tabs)}


def _tab(name: str = "Sheet1", **cells: Any) -> dict[str, Any]:
    return {
        "name": name,
        "cells": {reference: {"value": value} for reference, value in cells.items()},
    }


def _write(value: dict[str, Any]) -> None:
    """Through the write gate, as the Writer router and `writer.py` both pass it."""
    content.validate(EditorKind.SHEET, value, diagram_max_characters=BOUND)


def _model(value: dict[str, Any]) -> content.SheetContent:
    """Without the write gate: how a document stored before the gate had its rules is read."""
    return content.SheetContent.model_validate(value)


# ----------------------------------------------------------------------- addresses ---


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("A1", ("A1", 1, 1)),
        ("a1", ("A1", 1, 1)),
        (" b12 ", ("B12", 2, 12)),
        ("Z9", ("Z9", 26, 9)),
        ("AA10", ("AA10", 27, 10)),
        ("XFD1048576", ("XFD1048576", 16_384, 1_048_576)),
    ],
)
def test_an_address_is_read_the_one_way(reference: str, expected: tuple[str, int, int]) -> None:
    assert content.normalise_reference(reference) == expected


@pytest.mark.parametrize(
    "reference",
    ["", "foo", "A0", "0A", "1A", "A-1", "A1:B2", "$A$1", "XFE1", "A1048577", "ABCD1", "A01", "é1"],
)
def test_an_address_naming_no_cell_is_refused(reference: str) -> None:
    with pytest.raises(ValueError, match=r"cell|grid"):
        content.normalise_reference(reference)


def test_the_last_column_is_xfd() -> None:
    assert content.column_number("XFD") == content.EXCEL_MAX_COLUMNS


# ----------------------------------------------------------------- the write gate ---


def test_an_ordinary_sheet_is_accepted() -> None:
    _write(_sheet(_tab("Marks", A1="Name", B1="Score", A2="Alice", B2=95), _tab("المجموع", A1=1)))


@pytest.mark.parametrize(
    "name",
    [
        "Q1/Q2",
        "Budget: 2026",
        "What?",
        "a*b",
        "[x]",
        "back\\slash",
        "'quoted",
        "ends'",
        "History",
        "history",
    ],
)
def test_a_tab_name_excel_would_refuse_is_refused_when_written(name: str) -> None:
    with pytest.raises(content.ContentValidationError):
        _write(_sheet(_tab(name, A1=1)))


@pytest.mark.parametrize("name", ["x" * 32, " padded", "padded ", "   "])
def test_a_tab_name_too_long_or_padded_is_refused_when_written(name: str) -> None:
    with pytest.raises(content.ContentValidationError):
        _write(_sheet(_tab(name, A1=1)))


def test_two_tabs_may_not_share_a_name_in_any_case() -> None:
    with pytest.raises(content.ContentValidationError, match="share the name"):
        _write(_sheet(_tab("Marks", A1=1), _tab("MARKS", A1=2)))


@pytest.mark.parametrize("reference", ["foo", "A0", "XFE1", "A1048577", "a1", "A1 "])
def test_a_cell_address_that_is_not_canonical_is_refused_when_written(reference: str) -> None:
    with pytest.raises(content.ContentValidationError):
        _write(_sheet({"name": "S", "cells": {reference: {"value": 1}}}))


def test_a_lowercase_address_is_told_how_to_be_written() -> None:
    with pytest.raises(content.ContentValidationError, match="write the address as A1"):
        _write(_sheet({"name": "S", "cells": {"a1": {"value": 1}}}))


def test_a_value_the_file_format_cannot_hold_is_refused_when_written() -> None:
    with pytest.raises(content.ContentValidationError, match="the file cannot carry"):
        _write(_sheet(_tab("S", A1="bad\x00text")))
    # `U+FFFE` is well-formed Python and invalid XML. Accepted here, it was stored and then
    # silently exported without it — the value the student wrote and the value the file held
    # were not the same one.
    with pytest.raises(content.ContentValidationError, match="the file cannot carry"):
        _write(_sheet(_tab("S", A1="bad" + chr(0xFFFE) + "text")))
    with pytest.raises(content.ContentValidationError, match="characters"):
        _write(_sheet(_tab("S", A1="x" * (content.EXCEL_MAX_CELL_TEXT + 1))))


def test_a_tab_over_the_cell_bound_is_refused_when_written() -> None:
    cells = {f"A{row}": {"value": 1} for row in range(1, content.MAX_CELLS_PER_TAB + 2)}

    with pytest.raises(content.ContentValidationError, match="at most"):
        _write(_sheet({"name": "S", "cells": cells}))


def test_a_sparse_sheet_that_lays_out_gigabytes_is_refused_when_written() -> None:
    """The shape of the attack: a column of cells and one far-right cell. A few kilobytes of JSON,
    and a CSV of two thousand rows each sixteen thousand fields wide."""
    cells: dict[str, Any] = {f"A{row}": {"value": "x"} for row in range(1, 2_001)}
    cells["XFD1"] = {"value": "far"}

    with pytest.raises(content.ContentValidationError, match="lay out"):
        _write(_sheet({"name": "S", "cells": cells}))


def test_a_wide_but_short_sheet_is_fine() -> None:
    _write(_sheet(_tab("Wide", XFD1=1, A1=2)))  # two cells; one row; sixteen thousand fields


# ----------------------------------------------------- stored before the gate: exports ---


def test_a_legacy_tab_name_is_made_into_one_excel_accepts() -> None:
    legacy = _model(_sheet(_tab("Q1/Q2: Budget", A1=1)))

    book = load_workbook(io.BytesIO(render_sheet_xlsx(legacy)))

    assert book.sheetnames == ["Q1-Q2- Budget"]


def test_legacy_tab_names_are_shortened_and_kept_distinct() -> None:
    long = "x" * 40
    legacy = _model(
        _sheet(_tab(long, A1=1), _tab(long + "y", A1=2), _tab("SAME", A1=3), _tab("same", A1=4))
    )

    names = load_workbook(io.BytesIO(render_sheet_xlsx(legacy))).sheetnames

    assert len(names) == 4
    assert len({name.casefold() for name in names}) == 4
    assert all(len(name) <= content.EXCEL_MAX_SHEET_NAME for name in names)


def test_a_legacy_tab_name_is_shortened_without_leaving_a_bad_end_character() -> None:
    """Clean-up ran before the cut, so shortening a name could expose a trailing apostrophe
    or space — the two characters Excel's own rules forbid at either end."""
    names = load_workbook(
        io.BytesIO(
            render_sheet_xlsx(
                _model(_sheet(_tab("a" * 30 + "'x", A1=1), _tab("b" * 30 + " y", A1=2)))
            )
        )
    ).sheetnames

    assert len(names) == 2
    assert all(not name.endswith(("'", " ")) for name in names), names
    assert all(len(name) <= content.EXCEL_MAX_SHEET_NAME for name in names)


def test_a_reserved_tab_name_is_repaired() -> None:
    names = load_workbook(
        io.BytesIO(render_sheet_xlsx(_model(_sheet(_tab("History", A1=1)))))
    ).sheetnames

    assert names[0].casefold() != "history"


def test_a_lowercase_legacy_address_is_exported_at_its_canonical_cell() -> None:
    legacy = _model(_sheet({"name": "S", "cells": {"b2": {"value": "here"}}}))

    assert load_workbook(io.BytesIO(render_sheet_xlsx(legacy)))["S"]["B2"].value == "here"


@pytest.mark.parametrize("reference", ["foo", "A0", "XFE1"])
def test_an_address_naming_no_cell_fails_the_export_with_a_reason(reference: str) -> None:
    legacy = _model(_sheet({"name": "S", "cells": {reference: {"value": 1}}}))

    with pytest.raises(SheetInvalidError, match=r"not on the spreadsheet|grid"):
        render_sheet_xlsx(legacy)
    with pytest.raises(SheetInvalidError):
        render_sheet_csv(legacy)


def test_one_cell_given_twice_under_two_spellings_is_refused_not_overwritten() -> None:
    legacy = _model(_sheet({"name": "S", "cells": {"a1": {"value": 1}, "A1": {"value": 2}}}))

    with pytest.raises(SheetInvalidError, match="given twice"):
        render_sheet_xlsx(legacy)


# ------------------------------------------------------------------------- CSV scale ---


def test_the_csv_of_an_ordinary_sheet_is_its_rows() -> None:
    sheet = _model(_sheet(_tab("S", A1="Name", C1="Score", A3="Alice, B.", C3='say "hi"')))

    rows = render_sheet_csv(sheet).decode("utf-8-sig").splitlines()

    assert rows == ["Name,,Score", '"Alice, B.",,"say ""hi"""']


def test_the_csv_carries_arabic_as_utf_8() -> None:
    sheet = _model(_sheet(_tab("S", A1="المجموع", B1="٩٥")))

    csv_bytes = render_sheet_csv(sheet)

    # A BOM, so Excel reads it as UTF-8 rather than in the machine's legacy code page.
    assert csv_bytes.startswith(codecs.BOM_UTF8)
    assert csv_bytes.decode("utf-8-sig").strip() == "المجموع,٩٥"


def test_an_empty_sheet_is_a_csv_of_its_bom_alone() -> None:
    assert render_sheet_csv(_model(_sheet(_tab("S")))) == codecs.BOM_UTF8


def test_the_csv_is_produced_one_row_at_a_time() -> None:
    sheet = _model(_sheet(_tab("S", A1=1, A2=2, A3=3, C3=4)))

    rows = iter_sheet_csv(sheet)

    assert inspect.isgenerator(rows)
    assert next(rows) == codecs.BOM_UTF8
    assert next(rows) == b"1,,\r\n"
    assert next(rows) == b"2,,\r\n"
    assert next(rows) == b"3,,4\r\n"
    with pytest.raises(StopIteration):
        next(rows)


def test_the_first_tab_only_is_exported() -> None:
    sheet = _model(_sheet(_tab("One", A1="first"), _tab("Two", A1="second")))

    assert render_sheet_csv(sheet) == codecs.BOM_UTF8 + b"first\r\n"


def _attack(rows: int) -> content.SheetContent:
    cells: dict[str, Any] = {f"A{row}": {"value": "x"} for row in range(1, rows + 1)}
    cells["XFD1"] = {"value": "far"}
    return _model(_sheet({"name": "S", "cells": cells}))


def test_the_attack_shape_is_refused_before_a_byte_is_written() -> None:
    """2,000 rows to column 16,384 is 32 million fields. It is refused up front, with a reason."""
    with pytest.raises(SheetTooLargeError, match=r"CSV export writes"):
        next(iter_sheet_csv(_attack(2_000)))


def test_refusing_the_attack_costs_memory_of_the_cells_not_of_the_grid() -> None:
    """Before: 314 MB of Python heap for 2,000 rows, nearly 10 GB extrapolated to the 60,000 a
    2 MB document could address. The bound is on what the refusal itself allocates."""
    attack = _attack(2_000)
    tracemalloc.start()
    try:
        with pytest.raises(SheetTooLargeError):
            render_sheet_csv(attack)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 5_000_000


def test_a_tall_sheet_with_cells_far_apart_is_written_one_row_at_a_time() -> None:
    """Fifty rows, each with a cell in column 1 and one in column 400: 20,000 fields, inside the
    cap. The peak is one padded row, not the grid."""
    cells = {
        f"{content_letters(column)}{row}": {"value": 1}
        for row in range(1, 51)
        for column in (1, 400)
    }
    sheet = _model(_sheet({"name": "S", "cells": cells}))
    tracemalloc.start()
    try:
        size = sum(len(row) for row in iter_sheet_csv(sheet))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert size > 0
    assert peak < 5_000_000


def content_letters(column: int) -> str:
    """The letters of column number `column` (1 is `A`)."""
    letters = ""
    while column:
        column, remainder = divmod(column - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters
