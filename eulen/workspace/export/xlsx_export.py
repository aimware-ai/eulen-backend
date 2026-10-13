"""XLSX and CSV export of a Writer `sheet` document (§16.2, §16.4).

A tab is set right-to-left as a whole (`sheetView.rightToLeft`) rather than cell by cell,
because a spreadsheet's reading order is a property of the sheet — mixing directions
cell by cell is not a shape §16.3's constrained schema, or any real spreadsheet, asks for.

**A cell's text is never a formula by accident.** `openpyxl` types any string beginning with
`=` as a formula, which a spreadsheet evaluates when the file is opened — so a value the model
wrote would become a live `=HYPERLINK(...)` the student never typed. `render_sheet_xlsx` forces
the string type on exactly those cells, and the CSV arm neutralises every field
(`eulen.workspace.csv_safety`). Only the `formula` field, which the schema has already vetted
(`writer_content.validate_formula`), is written as a formula.
"""

from __future__ import annotations

import csv
import io
from typing import Final

from openpyxl import Workbook

from eulen.workspace.csv_safety import looks_like_formula, neutralise
from eulen.workspace.export.bidi import is_rtl
from eulen.workspace.export.metadata import rewrite_application, stamp_xlsx
from eulen.workspace.writer_content import SheetCell, SheetContent

MAX_CSV_CELLS: Final = 1_000_000
"""The most cells a CSV export will lay out.

A sparse sheet is addressed by cell, not by extent, so `{"A1": ..., "XFD2000": ...}` is a
handful of bytes that a naive renderer expands to millions of comma-separated empties — the
padding is `max_column` wide on every present row. This bound turns that from an
out-of-memory on a shared worker into a refusal a student can see, and a real study sheet is
orders of magnitude inside it."""


class SheetTooLargeError(ValueError):
    """A tab whose dense form is larger than the CSV export renders (§16.4)."""


def render_sheet_xlsx(content: SheetContent) -> bytes:
    workbook = Workbook()
    stamp_xlsx(workbook)
    if workbook.active is not None:
        workbook.remove(workbook.active)

    for tab in content.sheets:
        worksheet = workbook.create_sheet(title=tab.name)
        sample = " ".join(str(cell.value) for cell in tab.cells.values() if cell.value is not None)
        worksheet.sheet_view.rightToLeft = is_rtl(sample)
        for reference, cell in tab.cells.items():
            target = worksheet[reference]
            if cell.formula is not None:
                target.value = f"={cell.formula}"
                continue
            target.value = cell.value
            if isinstance(cell.value, str) and looks_like_formula(cell.value):
                # Two independent guarantees, because either one alone has failed in the wild:
                # the stored type is forced to a string, so the writer emits no `<f>` element
                # for a spreadsheet to evaluate; and `quotePrefix` is Excel's own "this cell is
                # text" flag, which is what shows the value as written without an apostrophe in
                # the formula bar. Neither is the whole control — the schema refuses a value
                # that reaches the network only through its `formula` field, and the CSV arm
                # neutralises independently (§16.4).
                target.data_type = "s"
                target.quotePrefix = True

    buffer = io.BytesIO()
    workbook.save(buffer)
    # `openpyxl` names itself in `docProps/app.xml` and exposes no property for it; the package
    # is rewritten to say Eulen wrote it instead (§26.3).
    return rewrite_application(buffer.getvalue())


def render_sheet_csv(content: SheetContent) -> bytes:
    """The first tab only — CSV has no concept of multiple sheets (§16.4).

    UTF-8 with a BOM: Excel on Windows reads a BOM-less UTF-8 CSV in the machine's legacy
    code page and mangles every Arabic cell, and a BOM is the one marker that makes it read
    the file as UTF-8 (§22.1).
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    if content.sheets:
        tab = content.sheets[0]
        for row_cells in _rows(tab.cells):
            writer.writerow([neutralise(cell) for cell in row_cells])
    return buffer.getvalue().encode("utf-8-sig")


def _rows(cells: dict[str, SheetCell]) -> list[list[str]]:
    """Group an `A1`-addressed sparse cell map into ordered rows and columns."""
    from openpyxl.utils.cell import column_index_from_string, coordinate_from_string

    parsed: dict[int, dict[int, str]] = {}
    for reference, cell in cells.items():
        column_letter, row_number = coordinate_from_string(reference)
        column_index = column_index_from_string(column_letter)
        parsed.setdefault(row_number, {})[column_index] = (
            "" if cell.value is None else str(cell.value)
        )

    if not parsed:
        return []
    max_column = max(column for row in parsed.values() for column in row)
    if len(parsed) * max_column > MAX_CSV_CELLS:
        raise SheetTooLargeError(
            f"this spreadsheet lays out {len(parsed) * max_column:,} CSV cells, over the "
            f"{MAX_CSV_CELLS:,} this export renders"
        )
    return [
        [parsed[row_number].get(column, "") for column in range(1, max_column + 1)]
        for row_number in sorted(parsed)
    ]


__all__ = ["MAX_CSV_CELLS", "SheetTooLargeError", "render_sheet_csv", "render_sheet_xlsx"]
