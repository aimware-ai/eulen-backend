"""The routes that need no engine: text, notebooks, spreadsheets and citation files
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

**A notebook is JSON, and it is parsed as JSON** (§7.6). It has its own route and so its own
parser: `hardening.strip_notebook_outputs` discards stored outputs before a single byte
reaches a block, so no base64 image blob and no attacker-authored HTML enters the context as
though a student had typed it. It was once a flag on the text parser that nothing set, which
is why a row cannot now be on the route and be read by anything that does not strip.

**Citation files are parsed, not read.** A `.bib` or `.ris` file is a record list, and
rendering each field of a record as a labelled line is what makes a chunk of it something a
citation can be built from. Both are read here in one pass, and not by `bibtexparser` or
`rispy`, which take minutes over a file built to stall them: an upload is read in a worker that
other students' jobs share.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from collections.abc import Callable, Iterator, Sequence
from datetime import date, datetime
from decimal import Decimal
from itertools import islice
from typing import Any, Final

from eulen.knowledge.ingestion.chunking import DEFAULT_CHARACTERS
from eulen.knowledge.ingestion.hardening import strip_notebook_outputs
from eulen.knowledge.ingestion.parsers import (
    MAXIMUM_CHARACTERS,
    BlockKind,
    DocumentParseError,
    ParsedBlock,
    ParsedDocument,
    TextSyntax,
)
from eulen.knowledge.ingestion.sniff import decode, is_zip
from eulen.knowledge.ingestion.source import source_blocks, structured_blocks

logger = logging.getLogger(__name__)

TEXT_ENGINE: Final = "text"
NOTEBOOK_ENGINE: Final = "notebook"
SPREADSHEET_ENGINE: Final = "spreadsheet"
CITATION_ENGINE: Final = "citation"

MAXIMUM_SPREADSHEET_ROWS: Final = 5_000
"""How many rows of one sheet reach the model.

A spreadsheet's size on disk says nothing about its length: a 2 MB XLSX can hold a million
rows, and a million rows rendered as text is orders of magnitude past the whole 256K context
budget (§8.1) for a single attachment. The bound is on the
*rendering*, not on the file, and what it truncates is recorded as a warning so the ingestion
log says the sheet was longer rather than the corpus quietly holding a prefix of it.
"""

MAXIMUM_SPREADSHEET_COLUMNS: Final = 256
"""How many columns of one row reach the model.

The row bound alone leaves the other axis open: a sheet of 5,000 rows by 16,384 columns is
eighty million cells from a file that fits the upload cap. A column past this is dropped from
the rendering and the sheet's warning says so."""

MAXIMUM_CITATION_RECORDS: Final = 50_000
"""How many references one `.bib` or `.ris` file yields.

A 25 MB file of minimal entries is hundreds of thousands of records; the bound is on the work
and on the chunks an upload can create, and a reference manager's own import has its own
ceiling (`reference_manager_import_max_entries`)."""

MAXIMUM_SPREADSHEET_CHARACTERS: Final = 4_000_000
"""How many characters of one sheet's rendering are kept.

Rows and columns bound the *shape*; this bounds the *text* — a handful of cells holding
megabytes each is a small grid and a very large rendering. Truncation is on a whole line, and
recorded as a warning."""

_BLOCK_PARAGRAPHS: Final = re.compile(r"\n\s*\n+")


def _paragraph_blocks(text: str, kind: BlockKind = BlockKind.TEXT) -> tuple[ParsedBlock, ...]:
    """Split prose on blank lines, which is where its author already divided it."""
    pieces = [piece.strip() for piece in _BLOCK_PARAGRAPHS.split(text) if piece.strip()]
    return tuple(ParsedBlock(text=piece, kind=kind) for piece in pieces)


class TextParser:
    """§7.7's `TEXT` route: plain text, Markdown and source files.

    **Read as text and never executed, interpreted, or written to a path** (§7.6). Nothing
    here opens a file, imports a module or shells out; the bytes were already decoded by the
    sniffer and what happens to them is `str` operations — and, for Python and Markdown, a
    tokenizer and a Markdown block parser reading those strings, neither of which runs
    anything (`source.py`). That is true of every parser in this package and is stated for
    this one because here it is the load-bearing property rather than an incidental one.

    **Prose is divided into paragraphs; everything else along its own structure**
    (`parse_text`). A `.py` file, a Markdown file and a YAML file keep their indentation and
    line ends exactly, because there they are what the text means.
    """

    @property
    def name(self) -> str:
        return TEXT_ENGINE

    def available(self) -> bool:
        """Always. This route needs nothing that a deployment can fail to install."""
        return True

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        return self.parse_text(data, syntax=TextSyntax.PROSE, language=language)

    def parse_text(
        self,
        data: bytes,
        *,
        syntax: TextSyntax,
        target_characters: int = DEFAULT_CHARACTERS,
        language: str | None = None,
    ) -> ParsedDocument:
        text = decode(data)
        if text is None:
            raise DocumentParseError(TEXT_ENGINE, "the bytes are not text")
        if syntax is TextSyntax.PROSE:
            return ParsedDocument(blocks=_paragraph_blocks(text), engine=TEXT_ENGINE)
        return ParsedDocument(
            blocks=structured_blocks(text, syntax, target_characters=target_characters),
            engine=TEXT_ENGINE,
        )


class NotebookParser:
    """§7.7's `NOTEBOOK` route: `.ipynb`, read as JSON with every stored output discarded.

    A malformed notebook is a `SanitisationError` — the file could not be reduced to what the
    model may read — and ends the ingestion as `not_sanitisable`, not as a parse failure and
    never as a raw-text read of the same bytes.

    Its cells are code as often as prose, so they are read as indented source: a blank line
    inside a function no longer re-indents the rest of it to column zero.
    """

    @property
    def name(self) -> str:
        return NOTEBOOK_ENGINE

    def available(self) -> bool:
        return True

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        text = decode(data)
        if text is None:
            raise DocumentParseError(NOTEBOOK_ENGINE, "the bytes are not text")
        return ParsedDocument(
            blocks=source_blocks(strip_notebook_outputs(text)), engine=NOTEBOOK_ENGINE
        )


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


def _render_rows(rows: Sequence[Sequence[str]]) -> tuple[str, tuple[str, ...]]:
    """A table as tab-separated lines, bounded on both axes and in text, and what was cut.

    Tabs rather than a Markdown pipe table: a Markdown table pays alignment padding on every
    row for a rendering nothing renders, and a cell containing a pipe would break the table
    it was supposed to be part of. What the bounds removed is returned as warnings rather
    than dropped silently, so the ingestion log says the sheet was larger than its rendering.
    """
    warnings: list[str] = []
    lines: list[str] = []
    total = 0
    clipped_columns = False
    for row in rows:
        cells = list(row)
        while cells and not cells[-1]:
            cells.pop()
        if not cells:
            continue
        if len(cells) > MAXIMUM_SPREADSHEET_COLUMNS:
            clipped_columns = True
            del cells[MAXIMUM_SPREADSHEET_COLUMNS:]
        line = "\t".join(cells)
        if total + len(line) + 1 > MAXIMUM_SPREADSHEET_CHARACTERS:
            warnings.append(f"the rendering was cut at {MAXIMUM_SPREADSHEET_CHARACTERS} characters")
            break
        lines.append(line)
        total += len(line) + 1
    if clipped_columns:
        warnings.append(f"rows were read to {MAXIMUM_SPREADSHEET_COLUMNS} columns")
    return "\n".join(lines), tuple(warnings)


class SpreadsheetParser:
    """§7.7's `SPREADSHEET` route: XLSX and CSV, typed and unevaluated.

    The rendering keeps the sheet name and the header row rather than flattening everything into
    prose: a column heading is what makes a cell mean something.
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
        # A workbook is a ZIP container by its full local-header signature, the test the
        # sniffer applied. Two bytes are not that test: a CSV whose first header is `PK`
        # (a primary key column) begins with them too.
        if is_zip(data[:4]):
            return self._workbook(data)
        return self._delimited(data)

    def _delimited(self, data: bytes) -> ParsedDocument:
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
        # The same tabs on every line are its columns: a comma there is inside a cell.
        tabs = {line.count("\t") for line in sample.splitlines()[:-1] or [sample]}
        reader = csv.reader(
            io.StringIO(text, newline=""),
            dialect,
            delimiter="\t" if len(tabs) == 1 and 0 not in tabs else dialect.delimiter,
            # What a doubled quote means, whether or not the sample held one.
            doublequote=True,
        )
        rows: list[list[str]] = []
        overflowed = False
        for index, row in enumerate(reader):
            if index >= MAXIMUM_SPREADSHEET_ROWS:
                overflowed = True
                break
            rows.append([_cell(cell) for cell in row[: MAXIMUM_SPREADSHEET_COLUMNS + 1]])
        body, warnings = _render_rows(rows)
        notes = (
            (f"the file was read to {MAXIMUM_SPREADSHEET_ROWS} rows", *warnings)
            if overflowed
            else warnings
        )
        blocks = (ParsedBlock(text=body, kind=BlockKind.TABLE),) if body else ()
        return ParsedDocument(blocks=blocks, engine=SPREADSHEET_ENGINE, warnings=notes)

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
        written = 0
        try:
            # A warning names a sheet by its number: it is logged, and the title is the person's.
            for number, sheet in enumerate(workbook.worksheets, start=1):
                # The extent a sheet declares is its exporter's claim, and some write `A1`.
                sheet.reset_dimensions()
                rows: list[list[str]] = []
                overflowed = False
                for index, row in enumerate(
                    sheet.iter_rows(values_only=True, max_col=MAXIMUM_SPREADSHEET_COLUMNS + 1)
                ):
                    if index >= MAXIMUM_SPREADSHEET_ROWS:
                        overflowed = True
                        break
                    rows.append([_cell(cell) for cell in row])
                body, notes = _render_rows(rows)
                if not body:
                    continue
                label = str(sheet.title or "").strip()
                written += len(label) + len(body) + 2
                if written > MAXIMUM_CHARACTERS:
                    warnings.append(f"sheet {number} and those after it were left out")
                    break
                if overflowed:
                    warnings.append(f"sheet {number} was read to {MAXIMUM_SPREADSHEET_ROWS} rows")
                warnings.extend(f"sheet {number}: {note}" for note in notes)
                if label:
                    blocks.append(ParsedBlock(text=label, kind=BlockKind.HEADING))
                blocks.append(ParsedBlock(text=body, kind=BlockKind.TABLE))
        except (KeyError, ValueError, OSError, BadZipFile) as error:
            # A workbook can open and still be unreadable part-way: a worksheet part the
            # package declares and does not hold, or a stream the container cuts short.
            raise DocumentParseError(SPREADSHEET_ENGINE, type(error).__name__) from error
        finally:
            workbook.close()

        return ParsedDocument(
            blocks=tuple(blocks), engine=SPREADSHEET_ENGINE, warnings=tuple(warnings)
        )


# Possessive, so a file built to make them backtrack is still read once.
_BIBTEX_ENTRY: Final = re.compile(r"@\s*+(\w++)\s*+\{")
_BIBTEX_TOKEN: Final = re.compile(r'[{}",=#]|[^{}",=#]++')
_RIS_LINE: Final = re.compile(r"^([A-Z][A-Z0-9])\s+-\s?(.*)$")

_ABBREVIATED_CHARACTERS: Final = 1_000_000
"""How much text the abbreviations of one `.bib` are written out as, all their uses together.
One may be made of others, so a few lines can stand for more text than there is memory for.
Past this, one is left as it is written."""

RIS_LABELS: Final[dict[str, str]] = {
    "TY": "type",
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
    "EP": "last page",
    "DO": "doi",
    "UR": "url",
    "AB": "abstract",
    "N2": "abstract",
    "PB": "publisher",
    "SN": "issn",
}
"""RIS tags this parser names, and their BibTeX-side equivalents.

A closed map rather than every tag in the specification: what a citation needs is what
`source_records` and a BibTeX export carry (§16.1, §16.4), and an unmapped tag is dropped
rather than rendered under a two-letter code no reader recognises.
"""


def _bibtex_records(text: str) -> Iterator[dict[str, str]]:
    """Each reference of a `.bib`, with its `@string` abbreviations written out.

    An entry runs to its own closing brace. From the first one that never closes, an entry also
    ends where the next begins, so a missing brace costs its own entry and not the rest.
    """
    strings: dict[str, str] = {}
    room = _ABBREVIATED_CHARACTERS

    def meaning(word: str) -> str:
        nonlocal room
        stands_for = strings.get(word.casefold())
        if stands_for is None or len(stands_for) > room:
            return word
        room -= len(stands_for)
        return stands_for

    broken = False
    start = _BIBTEX_ENTRY.search(text)
    while start is not None:
        following = _BIBTEX_ENTRY.search(text, start.end()) if broken else None
        stop = following.start() if following is not None else len(text)
        fields, end = _bibtex_fields(text, start.end(), stop, meaning)
        if end is None and not broken:
            broken = True
            continue
        kind = start[1].casefold()
        if kind == "string":
            strings.update(fields)
        elif fields and kind not in ("comment", "preamble"):
            yield {"type": kind, **fields}
        start = _BIBTEX_ENTRY.search(text, stop if end is None else end)


def _bibtex_fields(
    text: str, position: int, stop: int, meaning: Callable[[str], str]
) -> tuple[dict[str, str], int | None]:
    """The fields of the entry open at `position`, and where it closes if it does by `stop`.

    Inner braces are dropped because in BibTeX they are capitalisation protection — a `{DNA}`
    tells BibTeX not to lowercase the word — and they are not part of the title. A chunk that
    kept them would be a chunk whose quotation of the title cannot match what anyone reading
    the paper would type.
    """
    fields: dict[str, list[str]] = {}
    value: list[str] = []
    word = ""
    depth, quoted, end = 0, False, None
    for token in _BIBTEX_TOKEN.finditer(text, position, stop):
        mark = token[0]
        if mark == "}" and depth == 0:
            end = token.end()
            break
        if mark in "{}":
            depth += 1 if mark == "{" else -1
        elif depth:
            value.append(mark)
        elif mark == '"':
            quoted = not quoted
        elif quoted:
            value.append(mark)
        elif mark == "=":
            # The word before it is a name, whatever else it stands for.
            del value[-1:]
            value = fields[word.casefold()] = []
        elif mark == ",":
            value = []
        elif mark != "#":  # A number, an abbreviation or, before any `=`, a name.
            word = mark.strip()
            value.append(meaning(word))
    return {
        name: " ".join("".join(parts).split())
        for name, parts in fields.items()
        # BibDesk keeps an encoded bookmark of the PDF here.
        if not name.startswith("bdsk-file")
    }, end


def _ris_records(text: str) -> Iterator[dict[str, str]]:
    record: dict[str, list[list[str]]] = {}
    value: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        match = _RIS_LINE.match(line)
        if match is None:
            # A long value is wrapped, and only its first line carries the tag.
            value.append(f" {line}")
            continue
        tag, stated = match.group(1), match.group(2).strip()
        if tag in ("TY", "ER"):  # A record whose `ER` was lost ends where the next begins.
            if record:
                yield _joined(record)
            record = {"TY": [[stated.casefold()]]} if tag == "TY" else {}
            value = []
            continue
        value = [stated]
        if tag in RIS_LABELS:
            record.setdefault(tag, []).append(value)
    if record:
        yield _joined(record)


def _joined(record: dict[str, list[list[str]]]) -> dict[str, str]:
    """A record by label. What two of its tags both state, as an abstract, is given once."""
    labels: dict[str, dict[str, None]] = {}
    for tag, values in record.items():
        stated = "; ".join(filter(None, (" ".join("".join(parts).split()) for parts in values)))
        labels.setdefault(RIS_LABELS[tag], {})[stated] = None
    return {label: "; ".join(filter(None, stated)) for label, stated in labels.items()}


def _render_record(record: dict[str, str]) -> str:
    """One reference as the labelled lines a chunk of it is quotable from.

    Labelled rather than run together, because §10.12 verifies a quotation as a literal
    substring: a model quoting "Author: Haddad, N." from a rendered record is quoting
    something the chunk literally contains, while a prose paraphrase of the same fields would
    not be.
    """
    return "\n".join(f"{key}: {value}" for key, value in record.items() if value)


class CitationParser:
    """§7.7's `CITATION` route: `.bib` and `.ris`.

    Both formats produce the same record shape, so a `.bib` exported from Zotero and a `.ris`
    exported from EndNote chunk identically.
    """

    @property
    def name(self) -> str:
        return CITATION_ENGINE

    def available(self) -> bool:
        return True

    def parse(self, data: bytes, *, language: str | None = None) -> ParsedDocument:
        text = decode(data)
        if text is None:
            raise DocumentParseError(CITATION_ENGINE, "the bytes are not text")

        # BibTeX announces itself with `@type{`; RIS announces itself with `TY  - `. The
        # discriminator is the content rather than the filename, for the same reason the
        # sniffer's is: a `.bib` holding RIS is a mislabelled file, not an unparseable one.
        records = list(islice(_bibtex_records(text), MAXIMUM_CITATION_RECORDS))
        if not records:
            records = list(islice(_ris_records(text), MAXIMUM_CITATION_RECORDS))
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
    "MAXIMUM_CITATION_RECORDS",
    "MAXIMUM_SPREADSHEET_COLUMNS",
    "MAXIMUM_SPREADSHEET_ROWS",
    "NOTEBOOK_ENGINE",
    "RIS_LABELS",
    "SPREADSHEET_ENGINE",
    "TEXT_ENGINE",
    "CitationParser",
    "NotebookParser",
    "SpreadsheetParser",
    "TextParser",
]
