"""XLSX and CSV export of a Writer `sheet` document (§16.2, §16.4).

A tab is set right-to-left as a whole (`sheetView.rightToLeft`) rather than cell by cell,
because a spreadsheet's reading order is a property of the sheet — mixing directions
cell by cell is not a shape §16.3's constrained schema, or any real spreadsheet, asks for.

**A sheet is a sparse map of addresses, and the two formats expand it differently.** XLSX
stores the cells that exist, so its cost follows how many there are. CSV has no gaps: every row
that holds a cell is written as wide as the widest column, so its cost follows *where* the
cells are. `{"A1": ..., "XFD2000": ...}` is a few bytes of JSON and, laid out naively, two rows
of sixteen thousand fields — and a few thousand such rows used to be gigabytes on a worker
shared with every upload. `iter_sheet_csv` therefore produces one row at a time, never the whole
dense grid, and refuses a tab whose extent exceeds `MAX_CSV_CELLS` before writing any of it.

**Content stored before the write gate had its rules is exported, not refused**, where the
format allows it: a tab name Excel would reject is made one (illegal characters replaced,
shortened, de-duplicated) rather than failing the whole workbook. An address that names no
cell cannot be exported at all, and says so (`SheetInvalidError`) instead of "could not be
rendered".

**A cell is data, never an instruction.** Text that begins like a formula is written as text
(an XLSX string cell; a CSV field with a leading apostrophe), because a spreadsheet opened by
the student would otherwise evaluate what a classmate, an import or an assistant put in it. A
formula that reaches outside the workbook (`is_dangerous_formula`) is exported as the text of
that formula, so a document stored before the write gate refused one is still exportable and
nothing in it runs.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterator
from typing import Final

from openpyxl import Workbook

from eulen.workspace.export.bidi import is_rtl
from eulen.workspace.writer_content import (
    EXCEL_MAX_SHEET_NAME,
    MAX_CSV_CELLS,
    SheetContent,
    SheetTab,
    is_dangerous_formula,
    layout_of,
    normalise_reference,
)

_ILLEGAL_TAB_CHARACTERS: Final = re.compile(r"[\[\]:*?/\\\x00-\x1f]")
_FORMULA_TRIGGERS: Final = ("=", "+", "-", "@", "\t", "\r")
"""What a spreadsheet application takes as the start of a formula when it opens a text field."""


class SheetExportError(ValueError):
    """A spreadsheet that cannot be exported, and why — in words a student can act on."""


class SheetTooLargeError(SheetExportError):
    """A tab whose CSV would lay out more than `MAX_CSV_CELLS` cells."""


class SheetInvalidError(SheetExportError):
    """A cell whose address names no cell on a spreadsheet's grid."""


def _tab_name(name: str, taken: set[str]) -> str:
    """`name` as a tab name Excel accepts and no earlier tab already has.

    A name the write gate accepted is returned as it is; this only repairs one it would
    refuse. The repair is deterministic, so exporting the same document twice names its tabs
    the same way.
    """
    cleaned = _ILLEGAL_TAB_CHARACTERS.sub("-", name).strip().strip("'").strip() or "Sheet"
    if cleaned.casefold() == "history":
        cleaned = f"{cleaned}-"
    candidate = cleaned[:EXCEL_MAX_SHEET_NAME]
    suffix = 1
    while candidate.casefold() in taken:
        suffix += 1
        tail = f" ({suffix})"
        candidate = cleaned[: EXCEL_MAX_SHEET_NAME - len(tail)] + tail
    taken.add(candidate.casefold())
    return candidate


def _csv_field(value: str | float | int | bool | None) -> str:
    """One cell as CSV text, with a leading apostrophe on text a spreadsheet would run.

    Only text is guarded: a number the student typed (`-5`) is a number, and so is a text that
    reads as one.
    """
    if value is None:
        return ""
    text = str(value)
    if not isinstance(value, str) or not text.startswith(_FORMULA_TRIGGERS):
        return text
    try:
        float(text)
    except ValueError:
        return f"'{text}"
    return text


def _locate(reference: str) -> tuple[str, int, int]:
    try:
        return normalise_reference(reference)
    except ValueError as error:
        raise SheetInvalidError(
            f"the cell address {reference!r} is not on the spreadsheet"
        ) from error


def render_sheet_xlsx(content: SheetContent) -> bytes:
    workbook = Workbook()
    if workbook.active is not None:
        workbook.remove(workbook.active)

    taken: set[str] = set()
    for tab in content.sheets:
        worksheet = workbook.create_sheet(title=_tab_name(tab.name, taken))
        sample = " ".join(str(cell.value) for cell in tab.cells.values() if cell.value is not None)
        worksheet.sheet_view.rightToLeft = is_rtl(sample)
        written: set[str] = set()
        for reference, cell in tab.cells.items():
            canonical, _, _ = _locate(reference)
            if canonical in written:
                raise SheetInvalidError(f"the cell {canonical} is given twice")
            written.add(canonical)
            target = worksheet[canonical]
            if cell.formula and not is_dangerous_formula(cell.formula):
                target.value = f"={cell.formula}"
            else:
                target.value = f"={cell.formula}" if cell.formula else cell.value
                if isinstance(target.value, str):
                    target.data_type = "s"

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def iter_sheet_csv(content: SheetContent) -> Iterator[bytes]:
    """The first tab as CSV, one encoded row at a time (§16.4: CSV has no concept of tabs).

    Memory is the cells that exist plus **one** row of padding, never the grid they imply. The
    extent is checked first, so a tab that is too large yields nothing rather than a partial
    file.
    """
    if not content.sheets:
        return
    tab = content.sheets[0]
    rows, widest = _extent(tab)
    if rows * widest > MAX_CSV_CELLS:
        raise SheetTooLargeError(
            f"this tab lays out {rows:,} rows to column {widest:,}, over the "
            f"{MAX_CSV_CELLS:,} cells a CSV export writes"
        )
    by_row: dict[int, dict[int, str]] = {}
    for reference, cell in tab.cells.items():
        _, column, row = _locate(reference)
        by_row.setdefault(row, {})[column] = _csv_field(cell.value)

    line = io.StringIO()
    writer = csv.writer(line)
    for row_number in sorted(by_row):
        present = by_row[row_number]
        line.seek(0)
        line.truncate()
        writer.writerow([present.get(column, "") for column in range(1, widest + 1)])
        yield line.getvalue().encode("utf-8")


def _extent(tab: SheetTab) -> tuple[int, int]:
    try:
        return layout_of(tab)
    except ValueError as error:
        raise SheetInvalidError(str(error)) from error


def render_sheet_csv(content: SheetContent) -> bytes:
    """The first tab only — CSV has no concept of multiple sheets (§16.4)."""
    return b"".join(iter_sheet_csv(content))


__all__ = [
    "SheetExportError",
    "SheetInvalidError",
    "SheetTooLargeError",
    "iter_sheet_csv",
    "render_sheet_csv",
    "render_sheet_xlsx",
]
