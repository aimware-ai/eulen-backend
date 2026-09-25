"""The four routes that need no engine: text, spreadsheets, notebooks and citation files
(§7.6, §7.7).

**These are `DocumentParser` implementations like any other**, even though none of them
loads a model, because the pipeline resolves a route to a parser and a route that reached
into an `if` chain instead would be a route the bake-off could not swap and the registry
could not report on.

**None of them has pages, and that is a fact about the formats rather than a shortfall.** A
`.py` file, a CSV and a BibTeX library have no page 3; §10.4's rectangle addressing belongs
to the paginated corpus, and inventing a page here would produce citations whose highlights
resolve to nothing. `corpus_chunks`' check constraint holds the same line at the schema.

**A spreadsheet is read for its values and never for its formulas** (§7.6's
`FORMULAS_NOT_EVALUATED`). `openpyxl` in `data_only` mode returns the value the spreadsheet
application last cached and never computes one, so nothing in a cell is evaluated by Eulen.
A workbook saved by a tool that wrote no cached values yields empty cells, which is the
honest outcome: Eulen reports what the file contains rather than becoming a spreadsheet
engine to find out what it would contain.

**A notebook is JSON, and it is parsed as JSON** (§7.6). `hardening.strip_notebook_outputs`
discards stored outputs before a single byte reaches a block, so no base64 image blob and no
attacker-authored HTML enters the context as though a student had typed it.

**Citation files are parsed, not read.** A `.bib` or `.ris` file is a record list, and
rendering each record as a labelled line is what makes a chunk of it something a citation can
be built from — which is the point of §16.1 sharing this path with reference-manager import.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from collections.abc import Iterator, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from eulen.knowledge.ingestion.hardening import strip_notebook_outputs
from eulen.knowledge.ingestion.parsers import (
    BlockKind,
    DocumentParseError,
    ParsedBlock,
    ParsedDocument,
)

logger = logging.getLogger(__name__)

TEXT_ENGINE: Final = "text"
SPREADSHEET_ENGINE: Final = "spreadsheet"
CITATION_ENGINE: Final = "citation"

MAXIMUM_SPREADSHEET_ROWS: Final = 5_000
"""How many rows of one sheet reach the model.

A spreadsheet is the one accepted type whose size on disk says nothing about its length: a
2 MB XLSX can hold a million rows, and a million rows rendered as text is orders of magnitude
past the whole 256K context budget (§8.1) for a single attachment. The bound is on the
*rendering*, not on the file, and what it truncates is recorded as a warning so the ingestion
log says the sheet was longer rather than the corpus quietly holding a prefix of it.
"""

_BLOCK_PARAGRAPHS: Final = re.compile(r"\n\s*\n+")


def _paragraph_blocks(text: str, kind: BlockKind = BlockKind.TEXT) -> tuple[ParsedBlock, ...]:
    """Split prose on blank lines, which is where its author already divided it."""
    pieces = [piece.strip() for piece in _BLOCK_PARAGRAPHS.split(text) if piece.strip()]
    return tuple(ParsedBlock(text=piece, kind=kind) for piece in pieces)


class TextParser:
    """§7.7's `TEXT` route: plain text, Markdown, source files and notebooks.

    **Read as text and never executed, interpreted, or written to a path** (§7.6). Nothing
    here opens a file, imports a module or shells out; the bytes were already decoded by the
    sniffer and what happens to them is `str` operations. That is true of every parser in
    this package and is stated for this one because here it is the load-bearing property
    rather than an incidental one.
    """

    def __init__(self, *, notebook: bool = False) -> None:
        self._notebook = notebook

    @property
    def name(self) -> str:
        return TEXT_ENGINE

    def available(self) -> bool:
        """Always. This route needs nothing that a deployment can fail to install."""
        return True

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        from eulen.knowledge.ingestion.sniff import decode

        text = decode(data)
        if text is None:
            raise DocumentParseError(TEXT_ENGINE, "the bytes are not text")
        if self._notebook:
            text = strip_notebook_outputs(text)
        return ParsedDocument(blocks=_paragraph_blocks(text), engine=TEXT_ENGINE)


def _cell(value: Any) -> str:
    """One spreadsheet cell as the string a model reads.

    Typed rather than stringified blindly (§7.7's "typed structured parse"): a date renders
    as an ISO date rather than as a float day count, and a number keeps its own repr rather
    than acquiring a spurious `.0`. A cell rendered wrong is a fact rendered wrong, and it is
    quotable.
    """
    if value is None:
        return ""
    if isinstance(value, datetime):
        # A date-only cell arrives as a `datetime` at midnight, and rendering the midnight
        # would add a time the spreadsheet never carried — a fact invented in a cell that a
        # citation can quote.
        if (value.hour, value.minute, value.second, value.microsecond) == (0, 0, 0, 0):
            return value.date().isoformat()
        return value.isoformat(sep=" ", timespec="minutes")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value).strip()


def _render_rows(rows: Sequence[Sequence[str]]) -> str:
    """A table as tab-separated lines under its own header.

    Tabs rather than a Markdown pipe table: a Markdown table pays alignment padding on every
    row for a rendering nothing renders, and a cell containing a pipe would break the table
    it was supposed to be part of.
    """
    return "\n".join("\t".join(row) for row in rows if any(cell for cell in row))


class SpreadsheetParser:
    """§7.7's `SPREADSHEET` route: XLSX and CSV, typed and unevaluated.

    Shared with the Writer spreadsheet import path (§16.2, §7.6), which is why the rendering
    keeps the sheet name and the header row rather than flattening everything into prose: a
    column heading is what makes a cell mean something, and an import that lost it would have
    to guess.
    """

    @property
    def name(self) -> str:
        return SPREADSHEET_ENGINE

    def available(self) -> bool:
        try:
            import openpyxl  # noqa: F401
        except ImportError:
            return False
        return True

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        head = data[:4]
        if head[:2] == b"PK":
            return self._workbook(data)
        return self._delimited(data)

    def _delimited(self, data: bytes) -> ParsedDocument:
        from eulen.knowledge.ingestion.sniff import decode

        text = decode(data)
        if text is None:
            raise DocumentParseError(SPREADSHEET_ENGINE, "the bytes are not text")
        sample = text[:8192]
        try:
            dialect: Any = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            # A single-column file has no delimiter to find, which is not an error: it is a
            # column of values, and the default dialect reads it correctly.
            dialect = csv.excel
        rows = [[_cell(cell) for cell in row] for row in csv.reader(io.StringIO(text), dialect)]
        return self._document(rows[:MAXIMUM_SPREADSHEET_ROWS], name="", truncated=len(rows))

    def _workbook(self, data: bytes) -> ParsedDocument:
        from zipfile import BadZipFile

        from openpyxl import load_workbook
        from openpyxl.utils.exceptions import InvalidFileException

        try:
            # `data_only=True` returns cached values and computes none (§7.6). `read_only`
            # streams rather than materialising every cell object, which is what keeps a
            # large workbook inside the worker's memory.
            workbook = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        except (InvalidFileException, KeyError, OSError, ValueError, BadZipFile) as error:
            # `BadZipFile` is neither an `OSError` nor a `ValueError`: a truncated or corrupt
            # archive raised straight past this translation and out of the parser's contract,
            # so an ingestion job's typed handlers never saw it as the parse failure it is.
            raise DocumentParseError(SPREADSHEET_ENGINE, type(error).__name__) from error

        blocks: list[ParsedBlock] = []
        warnings: list[str] = []
        try:
            for sheet in workbook.worksheets:
                rows: list[list[str]] = []
                overflowed = False
                for index, row in enumerate(sheet.iter_rows(values_only=True)):
                    if index >= MAXIMUM_SPREADSHEET_ROWS:
                        overflowed = True
                        break
                    rows.append([_cell(cell) for cell in row])
                body = _render_rows(rows)
                if not body:
                    continue
                if overflowed:
                    warnings.append(
                        f"sheet {sheet.title!r} was read to {MAXIMUM_SPREADSHEET_ROWS} rows"
                    )
                title = str(sheet.title or "").strip()
                if title:
                    blocks.append(ParsedBlock(text=title, kind=BlockKind.HEADING))
                blocks.append(ParsedBlock(text=body, kind=BlockKind.TABLE))
        finally:
            workbook.close()

        return ParsedDocument(
            blocks=tuple(blocks), engine=SPREADSHEET_ENGINE, warnings=tuple(warnings)
        )

    def _document(
        self, rows: Sequence[Sequence[str]], *, name: str, truncated: int
    ) -> ParsedDocument:
        body = _render_rows(rows)
        blocks = (ParsedBlock(text=body, kind=BlockKind.TABLE),) if body else ()
        warnings = (
            (f"the file was read to {MAXIMUM_SPREADSHEET_ROWS} rows",)
            if truncated > MAXIMUM_SPREADSHEET_ROWS
            else ()
        )
        return ParsedDocument(blocks=blocks, engine=SPREADSHEET_ENGINE, warnings=warnings)


_BIBTEX_ENTRY: Final = re.compile(r"@(\w+)\s*\{\s*([^,]*),", re.UNICODE)
_BIBTEX_FIELD: Final = re.compile(
    r"(\w+)\s*=\s*(?:\{(.*?)\}|\"(.*?)\"|([^,}\s][^,}]*))\s*(?:,|$)", re.DOTALL | re.UNICODE
)
_RIS_LINE: Final = re.compile(r"^([A-Z][A-Z0-9])\s+-\s?(.*)$")

RIS_LABELS: Final[dict[str, str]] = {
    "TI": "title",
    "T1": "title",
    "AU": "author",
    "A1": "author",
    "PY": "year",
    "Y1": "year",
    "JO": "journal",
    "JF": "journal",
    "T2": "journal",
    "VL": "volume",
    "IS": "issue",
    "SP": "pages",
    "DO": "doi",
    "UR": "url",
    "AB": "abstract",
    "PB": "publisher",
    "SN": "issn",
}
"""RIS tags this parser names, and their BibTeX-side equivalents.

A closed map rather than every tag in the specification: what a citation needs is what
`source_records` and a BibTeX export carry (§16.1, §16.4), and an unmapped tag is dropped
rather than rendered under a two-letter code no reader recognises.
"""


def _bibtex_records(text: str) -> Iterator[dict[str, str]]:
    for match in _BIBTEX_ENTRY.finditer(text):
        start = match.end()
        depth = 1
        index = match.start()
        # Walk from the entry's opening brace to its matching close, so a `title = {a {b} c}`
        # does not end the record at the inner brace.
        while index < len(text) and text[index] != "{":
            index += 1
        cursor = index + 1
        while cursor < len(text) and depth:
            if text[cursor] == "{":
                depth += 1
            elif text[cursor] == "}":
                depth -= 1
            cursor += 1
        body = text[start : cursor - 1]

        record = {"type": match.group(1).casefold(), "key": match.group(2).strip()}
        for field in _BIBTEX_FIELD.finditer(body):
            value = next((part for part in field.groups()[1:] if part is not None), "")
            record[field.group(1).casefold()] = _bibtex_value(value)
        yield record


def _bibtex_value(value: str) -> str:
    """One BibTeX field, as its text rather than as its markup.

    Inner braces are stripped because in BibTeX they are capitalisation protection — a
    `{DNA}` tells BibTeX not to lowercase the word — and they are not part of the title. A
    chunk that kept them would be a chunk whose quotation of the title cannot match what
    anyone reading the paper would type.
    """
    return " ".join(value.replace("{", "").replace("}", "").split())


def _ris_records(text: str) -> Iterator[dict[str, str]]:
    record: dict[str, str] = {}
    for raw in text.splitlines():
        match = _RIS_LINE.match(raw.strip())
        if match is None:
            continue
        tag, value = match.group(1), match.group(2).strip()
        if tag == "TY":
            record = {"type": value.casefold()}
            continue
        if tag == "ER":
            if record:
                yield record
            record = {}
            continue
        label = RIS_LABELS.get(tag)
        if label is None or not value:
            continue
        record[label] = f"{record[label]}; {value}" if label in record else value
    if record:
        yield record


def _render_record(record: dict[str, str]) -> str:
    """One reference as the labelled lines a chunk of it is quotable from.

    Labelled rather than run together, because §10.12 verifies a quotation as a literal
    substring: a model quoting "Author: Haddad, N." from a rendered record is quoting
    something the chunk literally contains, while a prose paraphrase of the same fields would
    not be.
    """
    lines = [f"{key}: {value}" for key, value in record.items() if key != "key" and value]
    return "\n".join(lines)


class CitationParser:
    """§7.7's `CITATION` route: `.bib` and `.ris`, shared with §16.1's import path.

    Both formats produce the same record shape, so a `.bib` exported from Zotero and a `.ris`
    exported from EndNote chunk identically — which is what lets §16.1 deduplicate by DOI and
    then by normalised title and year across both.
    """

    @property
    def name(self) -> str:
        return CITATION_ENGINE

    def available(self) -> bool:
        return True

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        from eulen.knowledge.ingestion.sniff import decode

        text = decode(data)
        if text is None:
            raise DocumentParseError(CITATION_ENGINE, "the bytes are not text")

        # BibTeX announces itself with `@type{`; RIS announces itself with `TY  - `. The
        # discriminator is the content rather than the filename, for the same reason the
        # sniffer's is: a `.bib` holding RIS is a mislabelled file, not an unparseable one.
        records = list(_bibtex_records(text)) if "@" in text and _BIBTEX_ENTRY.search(text) else []
        if not records:
            records = list(_ris_records(text))
        if not records:
            raise DocumentParseError(CITATION_ENGINE, "no BibTeX or RIS records were found")

        blocks = tuple(
            ParsedBlock(text=rendered, kind=BlockKind.TEXT)
            for record in records
            if (rendered := _render_record(record))
        )
        return ParsedDocument(blocks=blocks, engine=CITATION_ENGINE)


__all__ = [
    "CITATION_ENGINE",
    "MAXIMUM_SPREADSHEET_ROWS",
    "RIS_LABELS",
    "SPREADSHEET_ENGINE",
    "TEXT_ENGINE",
    "CitationParser",
    "SpreadsheetParser",
    "TextParser",
]
