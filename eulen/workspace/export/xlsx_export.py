"""XLSX and CSV export of a Writer `sheet` document (§16.2, §16.4).

A tab is set right-to-left as a whole (`sheetView.rightToLeft`) rather than cell by cell,
because a spreadsheet's reading order is a property of the sheet — mixing directions
cell by cell is not a shape §16.3's constrained schema, or any real spreadsheet, asks for.
"""

from __future__ import annotations

import csv
import io

from openpyxl import Workbook

from eulen.workspace.export.bidi import is_rtl
from eulen.workspace.writer_content import SheetCell, SheetContent


def render_sheet_xlsx(content: SheetContent) -> bytes:
    workbook = Workbook()
    if workbook.active is not None:
        workbook.remove(workbook.active)

    for tab in content.sheets:
        worksheet = workbook.create_sheet(title=tab.name[:31] or "Sheet")
        sample = " ".join(str(cell.value) for cell in tab.cells.values() if cell.value is not None)
        worksheet.sheet_view.rightToLeft = is_rtl(sample)
        for reference, cell in tab.cells.items():
            target = worksheet[reference]
            target.value = f"={cell.formula}" if cell.formula else cell.value

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def render_sheet_csv(content: SheetContent) -> bytes:
    """The first tab only — CSV has no concept of multiple sheets (§16.4)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    if content.sheets:
        tab = content.sheets[0]
        for row_cells in _rows(tab.cells):
            writer.writerow(row_cells)
    return buffer.getvalue().encode("utf-8")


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
    return [
        [parsed[row_number].get(column, "") for column in range(1, max_column + 1)]
        for row_number in sorted(parsed)
    ]


__all__ = ["render_sheet_csv", "render_sheet_xlsx"]
