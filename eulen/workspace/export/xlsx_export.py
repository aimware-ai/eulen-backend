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

**A cell is data, never an instruction.** `openpyxl` types any string beginning with `=` as a
formula, which a spreadsheet evaluates when the file is opened — so a value the model wrote
would become a live `=HYPERLINK(...)` the student never typed. Text that a spreadsheet would
read as a formula is therefore written as text: in XLSX a string cell flagged `quotePrefix`,
and in CSV a field neutralised with a leading apostrophe (`eulen.workspace.csv_safety`). Only
the `formula` field is written as a formula, and only when `writer_content.validate_formula`
accepts it; one it refuses — a document stored before the write gate refused it — is exported
as the text of that formula, so the student's own words survive and nothing in it runs.
"""

from __future__ import annotations

import codecs
import csv
import io
import re
from collections.abc import Iterator
from typing import Final

from openpyxl import Workbook

from eulen.services.xml_text import xml_safe
from eulen.workspace.csv_safety import looks_like_formula, neutralise
from eulen.workspace.export.bidi import is_rtl
from eulen.workspace.export.metadata import rewrite_application, stamp_xlsx
from eulen.workspace.writer_content import (
    EXCEL_MAX_SHEET_NAME,
    MAX_CSV_CELLS,
    SheetCell,
    SheetContent,
    SheetTab,
    is_dangerous_formula,
    layout_of,
    normalise_reference,
)

_ILLEGAL_TAB_CHARACTERS: Final = re.compile(r"[\[\]:*?/\\\x00-\x1f]")

_NEWER_FUNCTIONS: Final = """
ACOT ACOTH AGGREGATE ARABIC ARRAYTOTEXT BASE BETA.DIST BETA.INV BINOM.DIST BINOM.DIST.RANGE
BINOM.INV BITAND BITLSHIFT BITOR BITRSHIFT BITXOR CEILING.MATH CEILING.PRECISE CHISQ.DIST
CHISQ.DIST.RT CHISQ.INV CHISQ.INV.RT CHISQ.TEST CHOOSECOLS CHOOSEROWS COMBINA CONCAT
CONFIDENCE.NORM CONFIDENCE.T COT COTH COVARIANCE.P COVARIANCE.S CSC CSCH DAYS DECIMAL DROP
ERF.PRECISE ERFC.PRECISE EXPAND EXPON.DIST F.DIST F.DIST.RT F.INV F.INV.RT F.TEST FILTER
FLOOR.MATH FLOOR.PRECISE FORECAST.ETS FORECAST.ETS.CONFINT FORECAST.ETS.SEASONALITY
FORECAST.ETS.STAT FORECAST.LINEAR FORMULATEXT GAMMA GAMMA.DIST GAMMA.INV GAMMALN.PRECISE GAUSS
HSTACK HYPGEOM.DIST IFNA IFS IMCOSH IMCOT IMCSC IMCSCH IMSEC IMSECH IMSINH IMTAN ISFORMULA
ISOWEEKNUM LOGNORM.DIST LOGNORM.INV MAXIFS MINIFS MODE.MULT MODE.SNGL MUNIT NEGBINOM.DIST
NORM.DIST NORM.INV NORM.S.DIST NORM.S.INV NUMBERVALUE PDURATION PERCENTILE.EXC PERCENTILE.INC
PERCENTRANK.EXC PERCENTRANK.INC PERMUTATIONA PHI POISSON.DIST QUARTILE.EXC QUARTILE.INC RANDARRAY
RANK.AVG RANK.EQ RRI SEC SECH SEQUENCE SHEET SHEETS SKEW.P SORT SORTBY STDEV.P STDEV.S SWITCH
T.DIST T.DIST.2T T.DIST.RT T.INV T.INV.2T T.TEST TAKE TEXTAFTER TEXTBEFORE TEXTJOIN TEXTSPLIT
TOCOL TOROW UNICHAR UNICODE UNIQUE VALUETOTEXT VAR.P VAR.S VSTACK WEIBULL.DIST WRAPCOLS WRAPROWS
XLOOKUP XMATCH XOR Z.TEST
"""
"""The functions Excel gained after the file format was written. A workbook stores a call to one
under a prefix no spreadsheet shows, and one stored without it opens as `#NAME?`. `LET` and
`LAMBDA` are not here: the names they bind need a prefix of their own."""

_NEWER_CALL: Final = re.compile(
    rf"""("[^"]*"|'[^']*')|(?<![\w.])({"|".join(map(re.escape, _NEWER_FUNCTIONS.split()))})\s*\(""",
    re.IGNORECASE,
)
"""A call to one of them, or a quoted text or tab name, which is passed over."""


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

    **A name has two sets of rules to satisfy, and both are applied here.** Excel's own — no
    `[ ] : * ? / \\`, no apostrophe at either end, 31 characters — and XML's, because the
    name is written into the workbook as XML: `U+FFFE`, `U+FFFF` and a lone surrogate are
    characters `openpyxl` refuses at save, which failed the whole workbook rather than the
    tab. A name that is nothing but such a character falls back to "Sheet" like an empty one.
    """
    cleaned = xml_safe(_ILLEGAL_TAB_CHARACTERS.sub("-", name)).strip().strip("'").strip() or "Sheet"
    if cleaned.casefold() == "history":
        cleaned = f"{cleaned}-"
    candidate = cleaned[:EXCEL_MAX_SHEET_NAME].strip().strip("'").strip() or "Sheet"
    suffix = 1
    while candidate.casefold() in taken:
        suffix += 1
        tail = f" ({suffix})"
        candidate = cleaned[: EXCEL_MAX_SHEET_NAME - len(tail)] + tail
    taken.add(candidate.casefold())
    return candidate


def _csv_field(cell: SheetCell) -> str:
    """One cell as CSV text, neutralised where a spreadsheet would otherwise evaluate it.

    **A formula is part of the cell, and CSV has no formula cells.** Reading only the stored
    value exported a formula-only cell as an empty field — the student's formula vanished
    from the one format it cannot survive in anyway. Its text is what the formula says, so
    the text is what is written: `=SUM(A1:A3)`, neutralised like any other field a
    spreadsheet would evaluate, which is text and not an instruction.
    """
    text = f"={cell.formula}" if cell.formula else cell.value
    return "" if text is None else neutralise(str(text))


def _placed(tab: SheetTab) -> Iterator[tuple[str, int, int, SheetCell]]:
    """Each cell of `tab` by its canonical address, columns and rows, in stored order.

    **One address may be named once.** `A1` and `a1` are the same cell; XLSX refused a tab
    that gave both while CSV silently kept whichever came last, so one document exported two
    different sheets depending on the format. Both refuse it now, and both do so before
    writing anything — a stream that has already emitted rows cannot be taken back.
    """
    written: set[str] = set()
    for reference, cell in tab.cells.items():
        canonical, column, row = _locate(reference)
        if canonical in written:
            raise SheetInvalidError(f"the cell {canonical} is given twice")
        written.add(canonical)
        yield canonical, column, row, cell


def _locate(reference: str) -> tuple[str, int, int]:
    try:
        return normalise_reference(reference)
    except ValueError as error:
        raise SheetInvalidError(
            f"the cell address {reference!r} is not on the spreadsheet"
        ) from error


def _as_stored(formula: str) -> str:
    """`formula` as a workbook holds it: each call in `_NEWER_FUNCTIONS` under its stored name."""

    def named(found: re.Match[str]) -> str:
        if found[1] is not None:
            return found[0]
        name = found[2].upper()
        return f"_xlfn.{'_xlws.' if name in ('FILTER', 'SORT') else ''}{name}("

    return _NEWER_CALL.sub(named, formula)


def render_sheet_xlsx(content: SheetContent) -> bytes:
    workbook = Workbook()
    stamp_xlsx(workbook)
    if workbook.active is not None:
        workbook.remove(workbook.active)

    taken: set[str] = set()
    for tab in content.sheets:
        worksheet = workbook.create_sheet(title=_tab_name(tab.name, taken))
        sample = " ".join(str(cell.value) for cell in tab.cells.values() if cell.value is not None)
        worksheet.sheet_view.rightToLeft = is_rtl(sample)
        for canonical, _column, _row, cell in _placed(tab):
            target = worksheet[canonical]
            # One choke point for the cell's text: a stored document may carry a character
            # `openpyxl` refuses (§16.4), and that is true of a value, of the text of a
            # formula it will not run, and of a formula it will — the prefix is ASCII either
            # way, so sanitising the finished string covers all three.
            if cell.formula and not is_dangerous_formula(cell.formula):
                target.value = xml_safe(f"={_as_stored(cell.formula)}")
                continue
            text = f"={cell.formula}" if cell.formula else cell.value
            target.value = xml_safe(text) if isinstance(text, str) else text
            if isinstance(target.value, str):
                # The stored type is forced to a string, so the writer emits no `<f>` element
                # for a spreadsheet to evaluate; and where the text reads as a formula,
                # `quotePrefix` — Excel's own "this cell is text" flag — shows it as written
                # without an apostrophe in the formula bar. Two independent guarantees, because
                # either one alone has failed in the wild (§16.4).
                target.data_type = "s"
                if looks_like_formula(target.value):
                    target.quotePrefix = True

    buffer = io.BytesIO()
    workbook.save(buffer)
    # `openpyxl` names itself in `docProps/app.xml` and exposes no property for it; the package
    # is rewritten to say Eulen wrote it instead (§26.3).
    return rewrite_application(buffer.getvalue())


def iter_sheet_csv(content: SheetContent) -> Iterator[bytes]:
    """The first tab as CSV, one encoded row at a time (§16.4: CSV has no concept of tabs).

    Memory is the cells that exist plus **one** row of padding, never the grid they imply. The
    extent is checked first, so a tab that is too large yields nothing rather than a partial
    file.

    **UTF-8 with a BOM**, written first: Excel on Windows reads a BOM-less UTF-8 CSV in the
    machine's legacy code page and mangles every Arabic cell, and a BOM is the one marker that
    makes it read the file as UTF-8 (§22.1).
    """
    tab = content.sheets[0] if content.sheets else None
    widest = 0
    by_row: dict[int, dict[int, str]] = {}
    if tab is not None:
        rows, widest = _extent(tab)
        if rows * widest > MAX_CSV_CELLS:
            raise SheetTooLargeError(
                f"this tab lays out {rows:,} rows to column {widest:,}, over the "
                f"{MAX_CSV_CELLS:,} cells a CSV export writes"
            )
        # Every address is checked, and every cell read, before the first byte is yielded:
        # an address off the grid or given twice refuses the tab rather than leaving the
        # caller with half a file.
        for _canonical, column, row, cell in _placed(tab):
            by_row.setdefault(row, {})[column] = _csv_field(cell)
    yield codecs.BOM_UTF8
    if tab is None:
        return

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
