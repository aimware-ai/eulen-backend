"""Writer's structured content model — never HTML, never a rendered blob (§16.2, §32.54).

**The shape `documents.content` and `document_revisions.content` actually hold.** §16.2
requires structured JSON "because typed, structured content is what makes export,
citation anchoring and diffing tractable" but does not fix the shape beyond that — this
module is where Eulen's own answer lives, one Pydantic model per `EditorKind`, so a
document's content is validated on every write rather than trusted as an opaque `dict`.

**A `doc` is a flat list of typed blocks.** Headings, paragraphs and lists are what a
prose document actually is; nesting them into a tree buys structure `export/` and
`writer.py`'s diffing would only have to flatten back out. A paragraph is itself a list of
runs — plain text, or text carrying an inline citation — because that is the one place
formatting and attribution both have to live at once: a sentence can be half-bold and
half-cited, and a run is the unit that is either.

**A table, a formula and a piece of code are blocks of their own.** They are what a methods
section, a proof and a lab report are made of, and flattened into a paragraph each stops being
one: a table becomes a row of bars, and code loses the spacing that is part of what it says. A
table's cell is a list of runs, as a list item is, so it can be cited; a formula is the TeX it
was written as, on its own line (`MathBlock`) or within a sentence (`Run.math`).

**A citation of a reference and the bibliography are written text that remember their sources.** A
run that cites one of the person's references names it (`Run.reference`), and so does each entry of
a `BibliographyBlock`, so changing the document's style (`DocContent.citation_style`) or a
reference's details writes them again (`citation_styles`), while every reader of the content that
wants words, an export among them, has them without looking anything up.

**A `sheet` is a sparse cell map**, addressed by the `A1`-style reference every export
format and every student already reads. Sparse because a spreadsheet's whole point is that
most cells are empty, and a dense grid would make a ten-row table cost the same as a
ten-thousand-row one.

**`slides` is titles, bullets and speaker notes.** Nothing richer is asked for anywhere in
§16, and the three fields are exactly what `python-pptx` needs to build a slide.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Annotated, Any, Final, Literal

from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import TokenizerError
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from eulen.services import diagrams
from eulen.services.xml_text import xml_safe
from eulen.workspace.citation_styles import MAX_REFERENCES, CitationStyle
from eulen.workspace.models import EditorKind

MAX_CITATION_QUOTE: Final = 2_000
MAX_HEADING_TEXT: Final = 500
MAX_PARAGRAPH_RUNS: Final = 200
MAX_LIST_ITEMS: Final = 200
MAX_DOC_BLOCKS: Final = 2_000
MAX_RUN_TEXT: Final = 20_000
MAX_TABLE_ROWS: Final = 200
MAX_TABLE_COLUMNS: Final = 20
MAX_CODE_TEXT: Final = 20_000
MAX_CODE_LANGUAGE: Final = 40
MAX_FORMULA: Final = 2_000
"""The structural bounds, named so a producer can satisfy them rather than be refused.

`export/message_content.py` builds these blocks from a report the model wrote, and a report
that happened to cross one of them used to fail its export outright — permanently, because
the same text produces the same refusal. Splitting to the bound is the fix; these names are
what it splits to, and the field declarations below use the same constants, so a split and
the check can never disagree.
"""


class Citation(BaseModel):
    """One inline citation carried by a run (§10.12, §16.2).

    Verified the same way a chat answer's citation is: the quote must be a literal
    substring of the chunk it names, and a cited page must fall within that chunk's own
    span (`eulen/knowledge/citations.py`). `writer.py` runs that check on every assistant
    edit before the run is allowed into a revision.
    """

    model_config = ConfigDict(frozen=True)

    chunk_id: uuid.UUID
    quote: str = Field(min_length=1, max_length=MAX_CITATION_QUOTE)
    page: int | None = None


_LINK_SCHEMES: Final = ("http://", "https://", "mailto:")


def link_destination(address: str | None) -> str | None:
    """`address` where a run may point at it, and `None` where the model drops it.

    A run reaches the PDF as an `<a href>` and a DOCX as an external relationship, and a
    `javascript:` or `data:` target there is a payload rather than a link. Only
    `http`/`https`/`mailto` therefore survive — here, by `Run`'s own validator, and by a
    producer deciding whether an address is worth carrying as text.
    """
    if address is None or not address.lower().startswith(_LINK_SCHEMES):
        return None
    return address


RunLink = Annotated[str | None, AfterValidator(link_destination)]
"""A run's address, filtered by `link_destination` as the run is built.

The filter is the annotation rather than a `@field_validator` method because the method is
reached only by Pydantic, so `tools/unused_code` cannot see the reference and reports it —
the same problem `ThreadTitle` solves the same way in `eulen/chat/schemas.py`."""


class Run(BaseModel):
    """One span of text within a paragraph, optionally cited, linked or emphasised."""

    model_config = ConfigDict(frozen=True)

    text: str = Field(max_length=MAX_RUN_TEXT)
    bold: bool = False
    italic: bool = False
    citation: Citation | None = None
    link: RunLink = None
    """Where the run's text points, as an `http`/`https`/`mailto` URL, or `None`.

    Only those three schemes are kept — `link_destination` drops anything else — because a run
    reaches the PDF as an `<a href>` and a DOCX as an external relationship, and a
    `javascript:` or `data:` target there is a payload rather than a link. A dropped link
    keeps its text: the words are the document, the address is the decoration."""
    math: bool = False
    """Whether `text` is a formula's TeX, without delimiters, rather than words."""
    reference: uuid.UUID | None = None
    """The Library item `text` cites, in the document's citation style, or null."""


class HeadingBlock(BaseModel):
    model_config = ConfigDict(frozen=True)

    type: Literal["heading"] = "heading"
    level: int = Field(ge=1, le=3)
    text: str = Field(max_length=MAX_HEADING_TEXT)


class ParagraphBlock(BaseModel):
    model_config = ConfigDict(frozen=True)

    type: Literal["paragraph"] = "paragraph"
    runs: tuple[Run, ...] = Field(min_length=1, max_length=MAX_PARAGRAPH_RUNS)


class ListBlock(BaseModel):
    model_config = ConfigDict(frozen=True)

    type: Literal["bullet_list", "numbered_list"]
    items: tuple[tuple[Run, ...], ...] = Field(min_length=1, max_length=MAX_LIST_ITEMS)
    start: int = Field(default=1, ge=0)
    """The number a `numbered_list`'s first item carries; ignored for a bullet list.

    A numbered list longer than `MAX_LIST_ITEMS` is split across several blocks, and without
    this the second block would restart at 1. It is also what makes two *independent* lists
    keep their own numbering: each block is numbered from its own start.

    Zero is a start a report can write — CommonMark renders `0.` as `<ol start="0">` — so the
    bound admits it; every renderer writes the number as given."""


DIAGRAM_SPEC_CHARACTERS: Final = 20_000
"""The most a diagram block may hold — `diagram_max_characters`'s default, as a schema bound.
A report's fenced diagram longer than this is exported as its text."""


class DiagramBlock(BaseModel):
    """A diagram-as-code artifact, embedded inline (§16.4.1, §32.70).

    Carries the raw specification rather than a rendered image, exactly as §16.4.1
    requires: "a diagram-as-code artifact can be corrected by the student, diffed in
    `document_revisions`, and re-rendered — an image cannot." Validity is
    `eulen/services/diagrams.py`'s concern, not this model's; a block may hold a
    specification that has not yet been validated.
    """

    model_config = ConfigDict(frozen=True)

    type: Literal["diagram"] = "diagram"
    format: Literal["mermaid", "chart"]
    spec: str = Field(max_length=DIAGRAM_SPEC_CHARACTERS)


Row = Annotated[tuple[tuple[Run, ...], ...], Field(min_length=1, max_length=MAX_TABLE_COLUMNS)]
"""One row of a table: its cells, each a run sequence that may be empty."""


def _rectangular(rows: tuple[Row, ...]) -> tuple[Row, ...]:
    """Every row as wide as the first, and no cell past a paragraph's own bound."""
    if any(len(row) != len(rows[0]) for row in rows):
        raise ValueError("every row of a table has the same number of cells")
    if any(len(cell) > MAX_PARAGRAPH_RUNS for row in rows for cell in row):
        raise ValueError(f"a table cell holds at most {MAX_PARAGRAPH_RUNS} runs")
    return rows


class TableBlock(BaseModel):
    """A table: rows of cells, all the same width. The first row is the header where `header`."""

    model_config = ConfigDict(frozen=True)

    type: Literal["table"] = "table"
    header: bool = True
    rows: Annotated[
        tuple[Row, ...],
        Field(min_length=1, max_length=MAX_TABLE_ROWS),
        AfterValidator(_rectangular),
    ]


class CodeBlock(BaseModel):
    """Code, or any text whose line breaks and spacing are part of it."""

    model_config = ConfigDict(frozen=True)

    type: Literal["code"] = "code"
    language: str | None = Field(default=None, max_length=MAX_CODE_LANGUAGE)
    text: str = Field(max_length=MAX_CODE_TEXT)


class MathBlock(BaseModel):
    """A formula on its own line, as TeX without delimiters."""

    model_config = ConfigDict(frozen=True)

    type: Literal["math"] = "math"
    tex: str = Field(max_length=MAX_FORMULA)


class BibliographyEntry(BaseModel):
    """One reference as the document's citation style writes it."""

    model_config = ConfigDict(frozen=True)

    reference: uuid.UUID
    runs: tuple[Run, ...] = Field(min_length=1, max_length=MAX_PARAGRAPH_RUNS)
    listed: bool = False
    """Whether the person listed it themselves, so that it stays when nothing cites it."""


class BibliographyBlock(BaseModel):
    """The document's list of references."""

    model_config = ConfigDict(frozen=True)

    type: Literal["bibliography"] = "bibliography"
    entries: tuple[BibliographyEntry, ...] = Field(default=(), max_length=MAX_REFERENCES)


Block = Annotated[
    HeadingBlock
    | ParagraphBlock
    | ListBlock
    | DiagramBlock
    | TableBlock
    | CodeBlock
    | MathBlock
    | BibliographyBlock,
    Field(discriminator="type"),
]


class DocContent(BaseModel):
    """`documents.content` for `EditorKind.DOC` — a flat list of blocks."""

    model_config = ConfigDict(frozen=True)

    blocks: tuple[Block, ...] = Field(max_length=MAX_DOC_BLOCKS)
    citation_style: CitationStyle | None = None
    """The style its references are written in, or null where it cites none."""


class SheetCell(BaseModel):
    model_config = ConfigDict(frozen=True)

    value: str | float | int | bool | None = None
    formula: str | None = Field(default=None, max_length=1_000)


class SheetTab(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, max_length=100)
    cells: dict[str, SheetCell] = Field(default_factory=dict)


class SheetContent(BaseModel):
    """`documents.content` for `EditorKind.SHEET` — one or more named tabs."""

    model_config = ConfigDict(frozen=True)

    sheets: tuple[SheetTab, ...] = Field(min_length=1, max_length=50)


EXCEL_MAX_COLUMNS: Final = 16_384
EXCEL_MAX_ROWS: Final = 1_048_576
"""The grid's own bounds (`XFD`, row `1048576`): an address outside them names no cell."""

EXCEL_MAX_SHEET_NAME: Final = 31
EXCEL_MAX_CELL_TEXT: Final = 32_767
"""What OOXML allows a tab name and a cell's text."""

MAX_CELLS_PER_TAB: Final = 50_000
"""How many cells one tab may hold. The byte bound cannot see an *address*: a sparse map is a few
bytes a cell, and what an export expands it to depends on where the cells are, not how many."""

MAX_CSV_CELLS: Final = 1_000_000
"""The most cells a tab's CSV may lay out: the rows that hold a cell times the widest column.

`{"A1": ..., "XFD2000": ...}` is a handful of bytes that CSV expands to every present row padded
to column 16,384. Unbounded, a few kilobytes of JSON asked a shared worker for gigabytes."""

_A1: Final = re.compile(r"^([A-Z]{1,3})([1-9][0-9]{0,6})$")
_ILLEGAL_TAB_NAME: Final = re.compile(r"[\[\]:*?/\\]")

_DANGEROUS_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        # Reach the network.
        "WEBSERVICE",
        "HYPERLINK",
        "IMAGE",
        "FILTERXML",
        "IMPORTXML",
        "IMPORTDATA",
        "IMPORTHTML",
        "IMPORTFEED",
        "IMPORTRANGE",
        "STOCKHISTORY",
        # Reach the shell or another program: the Excel-4 macro surface and DDE.
        "CALL",
        "EXEC",
        "REGISTER.ID",
        "FOPEN",
        "ENVIRON",
        "DDE",
        "RTD",
    }
)
"""The functions a stored formula may not call.

Two of Excel's surfaces make a formula more than arithmetic: the ones that reach the network
(`WEBSERVICE`, `HYPERLINK`, `IMAGE`, the `IMPORT*` family, `STOCKHISTORY`) and the ones that
reach the shell or another process (`CALL`, `EXEC`, `REGISTER.ID`, `FOPEN`, `ENVIRON`, and the
DDE/RTD feeds). A study sheet's arithmetic needs none of them, and refusing them is what keeps
a formula the model wrote from becoming a live request when the file is opened — the same
posture §21.4 takes toward untrusted content, applied to a spreadsheet cell.

**Matched against tokens, never against text** — see `validate_formula`."""


_XL_PREFIXES: Final = ("_XLFN.", "_XLWS.", "_XLETA.")

_QUOTED: Final = re.compile(r"""("[^"]*"|'[^']*')""")
"""A string, or a tab's name in quotes. A quote doubled inside one makes two that touch, and both
are kept."""

_FILE: Final = re.compile(r"[\[/\\]")
"""What the name of another file holds and a tab's cannot: a bracket round it, or a path."""


def _function_name(token_value: str) -> str:
    """The function a token names, normalised.

    `openpyxl`'s token keeps the parenthesis (`"HYPERLINK("`) and what stands before the name: a
    tab (`Sheet1!`) or the other end of a range (`A1:`). Excel marks a function newer than the
    file format with a `_xlfn.`/`_xlws.` prefix, one handed over as a value with `_xleta.`, and
    an implicit intersection with `@`. All are stripped, the marks **repeatedly** —
    `_xlfn._xlws.WEBSERVICE(` and `@@WEBSERVICE(` are the same call as `WEBSERVICE(`, and a
    control that unwraps one layer is not a control.
    """
    name = re.split("[!:]", token_value.rstrip("("))[-1].upper().lstrip("@")
    while name.startswith(_XL_PREFIXES):
        name = name.partition(".")[2].lstrip("@")
    return name


def _as_read(formula: str) -> str:
    """`formula` with the spacing Excel ignores taken out, all of it outside quotes.

    Excel reads `WEBSERVICE ("http://x")` as the `WEBSERVICE` call, but `openpyxl`'s tokenizer
    reads the gap as the end of a name: it yields a range operand and a separate parenthesis
    rather than a `FUNC` token, and a name check that reads tokens then sees no call at all. So
    the space before a parenthesis goes. Any other stays, as one space: between two references it
    is an operator, and closing it up would hide the second name inside the first.

    Format characters (`Cf`: zero-width space, soft hyphen, word joiner) are invisible to a
    reader and are not whitespace, so they are removed by category.
    """
    pieces = _QUOTED.split(formula)
    for index in range(0, len(pieces), 2):
        visible = "".join(c for c in pieces[index] if unicodedata.category(c) != "Cf")
        pieces[index] = re.sub(r"\s+", " ", visible).replace(" (", "(")
    return "".join(pieces)


def validate_formula(formula: str) -> str:
    """`formula` as a storable formula, or a `ValueError` (§16.2, §16.4).

    **Tokenised, not pattern-matched.** `openpyxl.formula.Tokenizer` is a real lexer — the one
    `openpyxl` itself uses to translate formulas — so a call is a `FUNC` token and a quoted
    string is a `TEXT` operand. A regular expression cannot tell those apart: it refuses
    `="WEBSERVICE"` (a harmless string) and cannot see a dangerous call for what it is once it
    is nested inside a safe one.

    **A formula that cannot be parsed is refused.** A control that only understands the inputs
    it was shown is not a control, and nothing Eulen's sheet schema can express needs a
    construct Excel's own lexer rejects — the DDE form `=cmd|'…'!A0` is exactly such a
    construct, and it fails closed here.

    Two policies, each deliberately narrow:

    - a **function** in `_DANGEROUS_FUNCTIONS` — one that reaches the network, the shell or
      another process rather than the workbook — called, or handed to another function to call;
    - a **reference out of the workbook**: into another file (`[book.xlsx]Sheet1!A1`,
      `'C:\\d\\book.xlsx'!name`), which is how a formula reads what the student does not have or
      runs a macro kept there (`[book.xlsm]!run()`), or to another program (`cmd|topic!item`).

    **Checked as Excel reads it.** The tokens are taken from `_as_read(formula)`, because
    `openpyxl`'s tokenizer splits `WEBSERVICE ("http://x")`, which is the call, into pieces that
    carry no `FUNC` token at all. The formula **returned** is the one passed in, spacing and all:
    this is a check, not a rewriting.

    Everything else is left alone: arithmetic, `SUM`/`IF`/`VLOOKUP`, numbers including `-5` and
    `1e5`, and strings that merely contain a dangerous word.

    **Refused when the file cannot hold it as written.** XML admits no `U+FFFE`, `U+FFFF` or
    lone surrogate, so an XLSX writer *removes* one — and a character the check saw and the
    written formula no longer carries is a name the check never read: `WEB\\ufffeSERVICE(…)`
    tokenised as an unknown name and was written back as a live `WEBSERVICE` call. The
    comparison is against `xml_safe`, the one rule every writer applies, so the spelling
    checked and the spelling written are the same by construction.
    """
    stripped = formula.strip()
    if not stripped:
        raise ValueError("a formula must not be empty")
    if xml_safe(stripped) != stripped:
        raise ValueError("a formula holds a character the file cannot carry")
    try:
        tokens = Tokenizer(f"={_as_read(stripped)}").items
    except TokenizerError as error:
        raise ValueError(f"the formula could not be parsed: {error}") from error
    except Exception as error:
        # The lexer reports some malformed input by failing rather than by `TokenizerError` —
        # an unbalanced `)` or `}` pops an empty stack (`IndexError`). Whatever it raises, it
        # could not read the formula, and a formula that cannot be read is refused.
        raise ValueError("the formula could not be parsed") from error
    for token in tokens:
        if token.type != "FUNC" and token.subtype != "RANGE":
            continue
        if _FILE.search(token.value) or "|" in _QUOTED.sub("", token.value):
            raise ValueError("the formula reaches outside this spreadsheet")
        named = _function_name(token.value)
        used = token.type == "FUNC" or "_XLETA." in token.value.upper()
        if used and named in _DANGEROUS_FUNCTIONS:
            raise ValueError(f"the formula calls {named}, which this spreadsheet does not accept")
    return formula


def is_dangerous_formula(formula: str) -> bool:
    """Whether `formula` is one `validate_formula` refuses — one that would reach beyond the
    workbook when the file is opened, or that cannot be read well enough to say it would not.

    A write refuses one; an export of a document stored before that rule writes it as **text**
    rather than as a live formula, so the student's own words survive and nothing runs.
    """
    try:
        validate_formula(formula)
    except ValueError:
        return True
    return False


def column_number(letters: str) -> int:
    """`A` is 1, `Z` 26, `AA` 27: the base-26 number a column's letters spell."""
    number = 0
    for letter in letters:
        number = number * 26 + (ord(letter) - ord("A") + 1)
    return number


def normalise_reference(reference: str) -> tuple[str, int, int]:
    """`(canonical A1 address, column, row)` for `reference`, or a `ValueError`.

    Case-insensitive and tolerant of surrounding space, bounds-checked against the grid. The
    one reading of a cell's address, shared by the write gate and by every export, so a
    reference one accepts is a reference the other can turn into coordinates.
    """
    match = _A1.match(reference.strip().upper())
    if match is None:
        raise ValueError(f"{reference!r} is not an A1 cell address")
    letters, row = match.group(1), int(match.group(2))
    column = column_number(letters)
    if column > EXCEL_MAX_COLUMNS or row > EXCEL_MAX_ROWS:
        raise ValueError(f"{reference!r} is outside the spreadsheet grid")
    return f"{letters}{row}", column, row


def layout_of(tab: SheetTab) -> tuple[int, int]:
    """`(rows holding a cell, widest column)` of one tab — what its CSV is laid out from."""
    rows: set[int] = set()
    widest = 0
    for reference in tab.cells:
        _, column, row = normalise_reference(reference)
        rows.add(row)
        widest = max(widest, column)
    return len(rows), widest


def tab_key(raw_tab: object) -> str:
    """One stored tab, as the string two stored tabs are compared by: canonical JSON."""
    return json.dumps(raw_tab, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def unchanged_tabs(stored: Mapping[str, Any] | None) -> frozenset[str]:
    """The tabs a stored spreadsheet already has, by `tab_key` — what a write may carry over
    without meeting rules the document was stored before."""
    if stored is None:
        return frozenset()
    tabs = stored.get("sheets")
    if not isinstance(tabs, list):
        return frozenset()
    return frozenset(tab_key(tab) for tab in tabs)


def check_sheet(content: SheetContent, *, unchanged: Sequence[bool] = ()) -> None:
    """The rules a spreadsheet must meet **to be written** (§16.2); `ContentValidationError`
    names the first it breaks.

    Applied at the write gate (`validate`) and not by the model itself, so a document stored
    before these rules existed can still be read, reverted to and exported rather than being
    refused by a rule it never had a chance to meet. What the exports need of such a document
    they enforce themselves.

    Each rule is one the export would otherwise have failed on afterwards, with nothing but
    "could not be rendered" to say why: a tab name Excel rejects, an address that names no
    cell, a character the file format cannot hold, and an extent that CSV expands past
    `MAX_CSV_CELLS`.

    **A tab the document already had is not held to rules it was stored before.** `unchanged[i]`
    says tab `i` is byte-for-byte one the stored document (or the revision being restored) holds:
    it is skipped, so a student editing one tab of an older spreadsheet is not refused over
    another they never touched, and restoring an old revision is not refused over what it always
    contained. A tab they *do* change meets every rule, and the refusal names it and the rule.
    """
    seen: dict[str, bool] = {}
    for number, tab in enumerate(content.sheets, start=1):
        carried = number <= len(unchanged) and unchanged[number - 1]
        where = f"tab {number} ({tab.name!r})"
        folded = tab.name.casefold()
        if folded in seen and not (carried and seen[folded]):
            raise ContentValidationError(f"{where}: two tabs share the name")
        seen[folded] = carried
        if carried:
            continue
        _check_tab_name(tab.name, where)
        if len(tab.cells) > MAX_CELLS_PER_TAB:
            raise ContentValidationError(f"{where}: at most {MAX_CELLS_PER_TAB} cells")
        for reference, cell in tab.cells.items():
            _check_cell(reference, cell, where)
        rows, widest = layout_of(tab)
        if rows * widest > MAX_CSV_CELLS:
            raise ContentValidationError(
                f"{where}: {rows:,} rows reaching column {widest:,} is more than the "
                f"{MAX_CSV_CELLS:,} cells a spreadsheet may lay out"
            )


def _check_tab_name(name: str, where: str) -> None:
    if not name.strip() or name != name.strip():
        raise ContentValidationError(f"{where}: a tab name cannot be blank or padded")
    if len(name) > EXCEL_MAX_SHEET_NAME:
        raise ContentValidationError(
            f"{where}: a tab name is at most {EXCEL_MAX_SHEET_NAME} characters"
        )
    if _ILLEGAL_TAB_NAME.search(name):
        raise ContentValidationError(f"{where}: a tab name cannot contain any of [ ] : * ? / \\")
    if xml_safe(name) != name:
        raise ContentValidationError(f"{where}: a tab name holds a character the file cannot carry")
    if name.startswith("'") or name.endswith("'") or name.casefold() == "history":
        raise ContentValidationError(f"{where}: that tab name is reserved or malformed")


def _check_cell(reference: str, cell: SheetCell, where: str) -> None:
    try:
        canonical, _, _ = normalise_reference(reference)
    except ValueError as error:
        raise ContentValidationError(f"{where}: {error}") from error
    if canonical != reference:
        raise ContentValidationError(
            f"{where}: write the address as {canonical}, not {reference!r}"
        )
    if isinstance(cell.value, str):
        if len(cell.value) > EXCEL_MAX_CELL_TEXT:
            raise ContentValidationError(
                f"{where}: {reference} holds more than {EXCEL_MAX_CELL_TEXT} characters"
            )
        if xml_safe(cell.value) != cell.value:
            raise ContentValidationError(
                f"{where}: {reference} holds a character the file cannot carry"
            )
    if isinstance(cell.value, float) and not math.isfinite(cell.value):
        raise ContentValidationError(f"{where}: {reference} is not a finite number")
    if cell.formula is not None:
        try:
            validate_formula(cell.formula)
        except ValueError as error:
            raise ContentValidationError(f"{where}: {reference}: {error}") from error


class Slide(BaseModel):
    model_config = ConfigDict(frozen=True)

    title: str = Field(max_length=200)
    bullets: tuple[str, ...] = Field(default_factory=tuple, max_length=50)
    diagram: DiagramBlock | None = None
    """One diagram on the slide, beside its bullets or in their place (§16.4, §16.4.1) —
    the same block a document holds, validated and exported the same way."""

    notes: str | None = Field(default=None, max_length=5_000)


class SlidesContent(BaseModel):
    """`documents.content` for `EditorKind.SLIDES` — an ordered deck."""

    model_config = ConfigDict(frozen=True)

    slides: tuple[Slide, ...] = Field(min_length=1, max_length=300)


REGION_LIMIT: Final = 400
"""The most a targeted edit may return, in whatever unit its region counts.

One number for three units — blocks, slides, cells — because it bounds the same thing in each:
how much one assistant edit may write. A block is a paragraph, a slide is a title and some
bullets, a cell is a value, so the units are not the same size; what they share is that an
answer past this is not an edit to the thing the student named, and a bound keeps one bad answer
from writing a document's worth of content into a revision nobody can review.
"""


class BlockTarget(BaseModel):
    """One block of a `doc`, by position — what a targeted edit rewrites."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["block"] = "block"
    index: int = Field(ge=0)


class SlideTarget(BaseModel):
    """One slide of a deck, by position."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["slide"] = "slide"
    index: int = Field(ge=0)


class SheetTarget(BaseModel):
    """An `A1:C10`-addressed rectangle of one tab — what a targeted edit rewrites."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["sheet_range"] = "sheet_range"
    tab: str = Field(min_length=1, max_length=100)
    range: str = Field(min_length=2, max_length=50)


EditTarget = Annotated[
    BlockTarget | SlideTarget | SheetTarget,
    Field(discriminator="type"),
]
"""Which part of a document one assistant edit is scoped to (§16.2).

**The whole point is that an edit is a change, not a replacement.** §16.2's interaction model is
that Eulen drafts *with* the student, so a suggestion has to be legible as a change to something
— and asking a model to re-emit a 200-slide deck to change one bullet is both unreliable (the
answer must fit the output cap) and unreadable in the revision history. Naming a region means
the answer is only that region, and the revision that results is the region's worth of
difference.

Absent, an edit is a whole-document draft, which stays the default for a document small enough
to re-emit in one answer (`drafting.WHOLE_DOCUMENT_CHARACTERS`).
"""


class BlockRegion(BaseModel):
    """What the assistant returns for a `BlockTarget`: the blocks that replace it.

    More than one, so "split this paragraph into a paragraph and a list" is one edit; fewer than
    the target held is not expressible, because removing content is a different ask the student
    makes by editing the block.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    blocks: tuple[Block, ...] = Field(min_length=1, max_length=REGION_LIMIT)


class SlideRegion(BaseModel):
    """What the assistant returns for a `SlideTarget`: the slides that replace it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    slides: tuple[Slide, ...] = Field(min_length=1, max_length=REGION_LIMIT)


class SheetRegion(BaseModel):
    """What the assistant returns for a `SheetTarget`: the addressed cells, rewritten.

    Addressed by `A1` reference like the tab it belongs to, and **bounded**, so a model cannot
    answer with a cell map larger than the rectangle it was given (`merge_region` refuses one
    that names a cell outside it).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    cells: dict[str, SheetCell] = Field(default_factory=dict, max_length=REGION_LIMIT)


CONTENT_MODEL: dict[EditorKind, type[BaseModel]] = {
    EditorKind.DOC: DocContent,
    EditorKind.SHEET: SheetContent,
    EditorKind.SLIDES: SlidesContent,
}
"""Which model validates `documents.content`, keyed by `documents.kind`.

A table rather than an `if`, for the reason every other closed-enum dispatch in this
codebase is one: adding a fourth editor kind is a line here, not a branch to find."""


class ContentValidationError(ValueError):
    """`documents.content` does not match the shape its `kind` requires."""


def parse(kind: EditorKind, content: dict[str, Any]) -> BaseModel:
    """`content` as its editor kind's model, or a `ContentValidationError` saying where it does
    not fit."""
    try:
        return CONTENT_MODEL[kind].model_validate(content)
    except ValidationError as error:
        raise ContentValidationError(diagrams.problem_in(error)) from error


def validate(
    kind: EditorKind,
    content: dict[str, Any],
    *,
    diagram_max_characters: int,
    unchanged: frozenset[str] = frozenset(),
) -> BaseModel:
    """Parse and validate one document's content against its editor kind's schema.

    Raised rather than returning `None` on failure, because every caller — the Writer
    router accepting a student's edit, and `writer.py` accepting an assistant-authored
    one — has nothing sensible to do with invalid content except refuse the write.

    **Every diagram is validated here too** (§16.4.1, §32.70): "a malformed diagram
    specification fails validation server-side and never reaches a client". `DiagramBlock`
    deliberately leaves that to `eulen/services/diagrams.py`, and until now nothing called
    it — so a specification carrying Mermaid's `click`/`href` interactivity, which
    `diagrams.py` refuses as untrusted content, was stored and served as written. Validating
    where every write already passes means no write can skip it. `diagram_max_characters`
    is required so each caller passes the configured bound rather than a default.

    `unchanged` is `unchanged_tabs` of the stored spreadsheet being edited, or of the revision
    being restored: those tabs are carried over without meeting rules they predate
    (`check_sheet`).
    """
    parsed = parse(kind, content)
    if isinstance(parsed, SheetContent):
        raw_tabs = content.get("sheets")
        carried = (
            [tab_key(tab) in unchanged for tab in raw_tabs] if isinstance(raw_tabs, list) else []
        )
        check_sheet(parsed, unchanged=carried)
    for where, block in diagram_blocks(parsed).items():
        try:
            diagrams.validate(block.format, block.spec, max_characters=diagram_max_characters)
        except diagrams.DiagramValidationError as error:
            unit = "slide" if isinstance(parsed, SlidesContent) else "block"
            raise ContentValidationError(f"{unit} {where + 1}: {error}") from error
    return parsed


class ContentTooLargeError(ContentValidationError):
    """`documents.content` is larger than the bound its kind is stored under.

    A subclass, so a caller that knows only the validation failure still refuses the write; a
    distinct class so the route can answer `context_too_large` — a size the student can act on —
    rather than the generic invalid.
    """


def serialise(parsed: BaseModel) -> dict[str, Any]:
    """The one canonical form of validated content: what `documents.content` stores.

    Dumped from the model, never persisted as the client sent it, so an unknown key the schema
    dropped cannot reach the database or a later export (§16.2). **Only the fields the content
    set**: a default the student never wrote is not added, so what is stored is what they wrote,
    a stored document does not grow a `null` per run and per cell, and a tab sent back exactly
    as it was fetched compares equal to the stored one (`unchanged_tabs`).
    """
    return parsed.model_dump(mode="json", exclude_unset=True)


def differs(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Whether stored content `after` is not what `before` already was.

    Python calls `True` and `1` equal and a spreadsheet does not, so what `==` finds the same is
    compared again as JSON, which writes them apart. A whole float stays the int it equals
    (`_whole`).
    """
    return before != after or tab_key(_whole(before)) != tab_key(_whole(after))


def size_of(content: Mapping[str, Any]) -> int:
    """The UTF-8 size of `content` as JSON — the number a bound stated in bytes is against.

    Measured on the JSON, not on `len(str(content))`: that counts characters of a Python `repr`,
    which lets Arabic text (two bytes a character) walk a byte bound at twice its size.
    """
    return len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def gate(
    kind: EditorKind,
    content: dict[str, Any],
    *,
    diagram_max_characters: int,
    max_content_bytes: int | None = None,
    unchanged: frozenset[str] = frozenset(),
) -> BaseModel:
    """Everything a write must pass before it is stored: the size bound, then `validate`.

    The size first, because a document over the bound is refused as too large however it would
    have failed the schema. **Synchronous CPU work over up to the whole bound** (serialising,
    schema, diagram and sheet checks); `writer.py` calls it in a worker thread so a large edit
    never holds the event loop every other request shares.
    """
    if max_content_bytes is not None and size_of(content) > max_content_bytes:
        raise ContentTooLargeError(f"the content is larger than {max_content_bytes:,} bytes")
    return validate(
        kind, content, diagram_max_characters=diagram_max_characters, unchanged=unchanged
    )


def diagram_blocks(content: BaseModel) -> dict[int, DiagramBlock]:
    """Every diagram a document holds, by position — a `doc`'s block index, a deck's slide
    index. A sheet holds none. The one reading of "where are the diagrams" that validation
    and every export share."""
    if isinstance(content, DocContent):
        return {
            index: block
            for index, block in enumerate(content.blocks)
            if isinstance(block, DiagramBlock)
        }
    if isinstance(content, SlidesContent):
        return {
            index: slide.diagram
            for index, slide in enumerate(content.slides)
            if slide.diagram is not None
        }
    return {}


def run_groups(content: DocContent) -> tuple[tuple[Run, ...], ...]:
    """Every run sequence that can carry a citation: each paragraph's runs, each list item's, each
    table cell's and each listed reference's, in block order.

    The one reading of "where can a citation live". Verification (`citations_in`) and the
    exporters' numbering (`export/references.py`) share it, because they once disagreed: a
    citation inside a list item was printed in the export as a numbered source but was never
    checked on save.
    """
    groups: list[tuple[Run, ...]] = []
    for block in content.blocks:
        if isinstance(block, ParagraphBlock):
            groups.append(block.runs)
        elif isinstance(block, ListBlock):
            groups.extend(block.items)
        elif isinstance(block, TableBlock):
            groups.extend(cell for row in block.rows for cell in row)
        elif isinstance(block, BibliographyBlock):
            groups.extend(entry.runs for entry in block.entries)
    return tuple(groups)


def citations_in(content: DocContent) -> tuple[Citation, ...]:
    """Every citation a `doc`'s content carries, in block order (`run_groups`).

    What `writer.py` verifies against the corpus before a revision is accepted — the same
    role `eulen/knowledge/citations.extract` plays for a chat answer, applied to content
    that is already structured rather than to prose a regular expression has to find.

    **Every block that can carry a citation, not only a paragraph.** A list item is a run
    sequence like a paragraph's, and the export numbers its citations (`export/references.py`
    reads the same block kinds). Reading only paragraphs here left a fabricated citation
    in a bullet unverified while the export still printed it — the one gap §10.12's check
    exists to close.
    """
    return tuple(
        run.citation for runs in run_groups(content) for run in runs if run.citation is not None
    )


def references_in(content: DocContent) -> frozenset[uuid.UUID]:
    """Every reference a `doc` cites or lists."""
    cited = {run.reference for runs in run_groups(content) for run in runs if run.reference}
    listed = {
        entry.reference
        for block in content.blocks
        if isinstance(block, BibliographyBlock)
        for entry in block.entries
    }
    return frozenset(cited | listed)


def words_of(runs: Iterable[Run]) -> str:
    """The words of `runs`, without their formulas: what a direction is read from, since a
    formula's TeX is Latin letters in every language."""
    return "".join(run.text for run in runs if not run.math)


def table_text(table: TableBlock) -> str:
    """A table's words: one line per row, its cells set apart by a tab."""
    return "\n".join(
        "\t".join("".join(run.text for run in cell) for cell in row) for row in table.rows
    )


def plain_text(content: DocContent) -> str:
    """A `doc`'s content, flattened to plain text — what a diagram-free, citation-free
    export or a search index reads.

    Blank lines between blocks rather than a single joined string, so a heading does not
    run into the paragraph after it once the structure is gone. A table keeps one line per row,
    its cells set apart by a tab.
    """
    lines: list[str] = []
    for block in content.blocks:
        if isinstance(block, HeadingBlock):
            lines.append(block.text)
        elif isinstance(block, ParagraphBlock):
            lines.append("".join(run.text for run in block.runs))
        elif isinstance(block, ListBlock):
            lines.extend("".join(run.text for run in item) for item in block.items)
        elif isinstance(block, TableBlock):
            lines.append(table_text(block))
        elif isinstance(block, CodeBlock):
            lines.append(block.text)
        elif isinstance(block, MathBlock):
            lines.append(block.tex)
        elif isinstance(block, BibliographyBlock):
            lines.extend("".join(run.text for run in entry.runs) for entry in block.entries)
        elif isinstance(block, DiagramBlock):
            continue
    return "\n\n".join(lines)


def plain_text_of(kind: EditorKind, content: Mapping[str, Any]) -> str:
    """One document's content as plain text, whatever its editor kind (§16.2).

    What a revision diff reads (`writer.py`'s `diff`). A `doc` flattens its blocks
    (`plain_text`); a `sheet` lists each tab's non-empty cells by address; a `slides` deck
    lists each slide's title, bullets and speaker notes. Validated on the way in, because content
    read back from a revision is the same shape an accepted write produced.
    """
    if kind is EditorKind.DOC:
        return plain_text(DocContent.model_validate(content))
    if kind is EditorKind.SHEET:
        sheet = SheetContent.model_validate(content)
        lines: list[str] = []
        for tab in sheet.sheets:
            lines.append(f"[{tab.name}]")
            for reference, cell in sorted(tab.cells.items()):
                value = "" if cell.value is None else str(cell.value)
                formula = f"={cell.formula}" if cell.formula else ""
                lines.append(f"{reference}\t{value}{formula}")
        return "\n".join(lines)
    slides = SlidesContent.model_validate(content)
    lines = []
    for index, slide in enumerate(slides.slides, start=1):
        lines.append(f"[slide {index}] {slide.title}")
        lines.extend(f"- {bullet}" for bullet in slide.bullets)
        if slide.notes:
            lines.append(f"[notes] {slide.notes}")
    return "\n".join(lines)


# ----------------------------------------------------------------- targeted editing ---


TARGET_MODEL: dict[EditorKind, type[BaseModel]] = {
    EditorKind.DOC: BlockTarget,
    EditorKind.SHEET: SheetTarget,
    EditorKind.SLIDES: SlideTarget,
}
"""Which target a document's editor kind accepts. A `block` target on a deck, or a `slide`
target on a sheet, is a request the student could not have meant."""


class TargetMismatchError(ValueError):
    """A target names a region the document does not have.

    An index past the end, a tab that is not there, a range that is not `A1` notation, or a
    target kind the document's editor does not accept. All four are the same fact — the address
    does not resolve — and all four are requests the student can fix.
    """


def sheet_range_cells(range_: str, *, limit: int = REGION_LIMIT) -> tuple[str, ...]:
    """Every `A1` reference a range names, in reading order, or a refusal.

    Parsed with `openpyxl.utils.cell` rather than by hand: `A1:C10` has to survive absolute
    references (`$A$1`), a whole-column range (`A:C`), and the column-name arithmetic past `Z`
    that would otherwise be this module's own bug. Bounded before it is expanded, so an
    unbounded range is refused rather than materialised.
    """
    from openpyxl.utils.cell import get_column_letter, range_boundaries

    try:
        min_col, min_row, max_col, max_row = range_boundaries(range_)
    except ValueError as error:
        raise TargetMismatchError(f"{range_!r} is not an A1 cell or range.") from error
    if not (min_col and min_row and max_col and max_row):
        raise TargetMismatchError(f"{range_!r} is not an A1 cell or range.")
    if min_col > max_col or min_row > max_row:
        raise TargetMismatchError(f"{range_!r} is inside out.")
    if (max_col - min_col + 1) * (max_row - min_row + 1) > limit:
        raise TargetMismatchError(f"{range_!r} names more than {limit} cells.")
    return tuple(
        f"{get_column_letter(column)}{row}"
        for row in range(min_row, max_row + 1)
        for column in range(min_col, max_col + 1)
    )


def check_target(content: BaseModel, target: EditTarget) -> None:
    """Refuse a target this document cannot address, before anything is asked for."""
    expected = TARGET_MODEL[EditorKind(_kind_of(content))]
    if not isinstance(target, expected):
        raise TargetMismatchError(
            f"a {_kind_of(content).value} document is edited by {expected.__name__}."
        )
    if isinstance(target, BlockTarget):
        assert isinstance(content, DocContent)
        if target.index >= len(content.blocks):
            raise TargetMismatchError(
                f"the document has {len(content.blocks)} blocks; there is no block {target.index}."
            )
    elif isinstance(target, SlideTarget):
        assert isinstance(content, SlidesContent)
        if target.index >= len(content.slides):
            raise TargetMismatchError(
                f"the deck has {len(content.slides)} slides; there is no slide {target.index}."
            )
    else:
        assert isinstance(target, SheetTarget)
        assert isinstance(content, SheetContent)
        if not any(tab.name == target.tab for tab in content.sheets):
            raise TargetMismatchError(f"the spreadsheet has no tab named {target.tab!r}.")
        sheet_range_cells(target.range)


def _kind_of(content: BaseModel) -> EditorKind:
    if isinstance(content, DocContent):
        return EditorKind.DOC
    if isinstance(content, SlidesContent):
        return EditorKind.SLIDES
    return EditorKind.SHEET


def region_schema(target: EditTarget) -> type[BaseModel]:
    """What the assistant is asked to return for this target — the region, not the document."""
    if isinstance(target, BlockTarget):
        return BlockRegion
    if isinstance(target, SlideTarget):
        return SlideRegion
    return SheetRegion


def region_source(content: BaseModel, target: EditTarget) -> dict[str, Any]:
    """The addressed region's current content, as the JSON to show the assistant.

    Only the region, plus the outline the caller adds: a targeted edit exists so the answer need
    not carry the whole document, and a prompt that carried it anyway would give up the reason
    for the target.
    """
    if isinstance(target, BlockTarget):
        assert isinstance(content, DocContent)
        return content.blocks[target.index].model_dump(mode="json")
    if isinstance(target, SlideTarget):
        assert isinstance(content, SlidesContent)
        return content.slides[target.index].model_dump(mode="json")
    assert isinstance(content, SheetContent)
    tab = next(tab for tab in content.sheets if tab.name == target.tab)
    return {
        reference: tab.cells[reference].model_dump(mode="json")
        for reference in sheet_range_cells(target.range)
        if reference in tab.cells
    }


def merge_region(content: BaseModel, target: EditTarget, region: BaseModel) -> dict[str, Any]:
    """The whole document with the addressed region replaced by what the assistant returned.

    **A region that names anything outside its own address is refused.** The address is the
    authorization for the edit: a student who asked for one paragraph did not ask for the model
    to also rewrite the conclusion, and a `SheetRegion` naming `Z99` while the target was `A1:B2`
    is exactly that — so the keys are checked against the range rather than trusted.
    """
    # The stored form (`serialise`), not a full dump: a tab or block the edit does not address
    # stays byte-for-byte what was stored, so a spreadsheet's other tabs are still carried over
    # by `unchanged_tabs` rather than held to write rules they predate.
    document = serialise(content)
    if isinstance(target, BlockTarget):
        assert isinstance(region, BlockRegion)
        blocks = document["blocks"]
        document["blocks"] = [
            *blocks[: target.index],
            *serialise(region)["blocks"],
            *blocks[target.index + 1 :],
        ]
        return document
    if isinstance(target, SlideTarget) and isinstance(region, SlideRegion):
        slides = document["slides"]
        document["slides"] = [
            *slides[: target.index],
            *serialise(region)["slides"],
            *slides[target.index + 1 :],
        ]
        return document

    assert isinstance(target, SheetTarget) and isinstance(region, SheetRegion)
    addressed = set(sheet_range_cells(target.range))
    outside = set(region.cells) - addressed
    if outside:
        raise TargetMismatchError(
            f"{sorted(outside)[0]} is outside the addressed range {target.range}."
        )
    for tab in document["sheets"]:
        if tab["name"] == target.tab:
            # Either may hold no cells, and what holds none may not say so (`serialise`).
            tab["cells"] = tab.get("cells", {}) | serialise(region).get("cells", {})
            return document
    raise TargetMismatchError(  # pragma: no cover — `check_target` found the tab
        f"the spreadsheet has no tab named {target.tab!r}."
    )


OUTLINE_LIMIT: Final = 300
"""The most lines of outline a targeted prompt carries.

An outline exists to let the assistant place the region it is editing. Three hundred lines of
"which headings does this document have" is enough for that on any real document, and past it
the prompt is paying for a table of contents.
"""


def outline(content: BaseModel, *, limit: int = OUTLINE_LIMIT) -> tuple[str, ...]:
    """One line per addressable unit, for the prompt to place the target in (§16.2).

    Deliberately structural rather than textual: a heading's own words, a slide's own title, and
    for everything else what kind of thing it is. The assistant is editing *a* region and needs
    to know what comes before and after it, not to read the document again — that is the whole
    reason a target was named.
    """
    if isinstance(content, DocContent):
        return tuple(_block_line(index, block) for index, block in enumerate(content.blocks))[
            :limit
        ]
    if isinstance(content, SlidesContent):
        return tuple(f"{index}: {slide.title!r}" for index, slide in enumerate(content.slides))[
            :limit
        ]
    assert isinstance(content, SheetContent)
    return tuple(_tab_line(tab) for tab in content.sheets)[:limit]


def _block_line(index: int, block: Block) -> str:
    if isinstance(block, HeadingBlock):
        return f"{index}: heading({block.level}) {block.text[:80]!r}"
    if isinstance(block, ParagraphBlock):
        return f"{index}: paragraph, {len(block.runs)} runs"
    if isinstance(block, ListBlock):
        return f"{index}: {block.type}, {len(block.items)} items"
    if isinstance(block, TableBlock):
        return f"{index}: table, {len(block.rows)} rows by {len(block.rows[0])} columns"
    if isinstance(block, CodeBlock):
        return f"{index}: code, {len(block.text)} characters"
    if isinstance(block, MathBlock):
        return f"{index}: math {block.tex[:80]!r}"
    if isinstance(block, BibliographyBlock):
        return f"{index}: bibliography, {len(block.entries)} entries"
    return f"{index}: diagram({block.format}), {len(block.spec)} characters"


def _canonical(unit: BaseModel) -> str:
    """One unit of content as the string two units are compared by: its full JSON, defaults
    included, with sorted keys — so a run sent with `"bold": false` and one stored without it
    are the same run, and key order is never a difference. A whole float is the int it equals
    (`_whole`), for this comparison only: a browser cannot keep `5.0` apart from `5`."""
    return json.dumps(
        _whole(unit.model_dump(mode="json")),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _whole(value: Any) -> Any:
    """`value` with every float that has no fraction made the int it equals, at any depth.

    A spreadsheet cell stored or proposed as `5.0` (JSONB keeps the text it was given) comes back
    from a browser as `5`, which parses as an `int`; both are the same cell. A `bool` is never
    touched — it is not a `float` — so `true` stays apart from `1`, and a non-finite float is
    no whole number (`check_sheet` refuses one anyway)."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _whole(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_whole(item) for item in value]
    return value


def _units(content: BaseModel) -> dict[str, str]:
    """Every unit `content` is composed of, by canonical value, each with where it sits.

    The unit is what a review accepts or declines one at a time: a `doc`'s block, a deck's
    slide, and a spreadsheet's cell — `(tab, address, cell)` — beside each tab's name, so a tab
    is only ever one a source already has."""
    if isinstance(content, DocContent):
        return {
            _canonical(block): f"block {index + 1}" for index, block in enumerate(content.blocks)
        }
    if isinstance(content, SlidesContent):
        return {
            _canonical(slide): f"slide {index + 1}" for index, slide in enumerate(content.slides)
        }
    assert isinstance(content, SheetContent)
    units: dict[str, str] = {}
    for tab in content.sheets:
        units[json.dumps(["tab", tab.name], ensure_ascii=False)] = f"tab {tab.name!r}"
        for reference, cell in tab.cells.items():
            key = json.dumps(["cell", tab.name, reference, _canonical(cell)], ensure_ascii=False)
            units[key] = f"cell {reference} of tab {tab.name!r}"
    return units


def foreign_unit(candidate: BaseModel, *sources: BaseModel) -> str | None:
    """Where `candidate` holds a unit none of `sources` holds, or `None` where it holds none.

    What a partly accepted proposal is checked with (§16.2): the content a student accepts may be
    composed of the document's own units and the proposal's, in any order and with any of them
    left out, but of nothing else — so a revision written under Eulen's name carries only what the
    student had already saved or Eulen had proposed. Compared by canonical value (`_canonical`),
    never by position: moving a block is composition, rewording one is not.
    """
    known: set[str] = set()
    for source in sources:
        known.update(_units(source))
    for key, where in _units(candidate).items():
        if key not in known:
            return where
    return None


def _tab_line(tab: SheetTab) -> str:
    if not tab.cells:
        return f"{tab.name!r}: empty"
    from openpyxl.utils.cell import column_index_from_string, coordinate_from_string

    columns: list[int] = []
    rows: list[int] = []
    for reference in tab.cells:
        column, row = coordinate_from_string(reference)
        columns.append(column_index_from_string(column))
        rows.append(row)
    return (
        f"{tab.name!r}: {len(tab.cells)} cells, "
        f"{min(columns)}-{max(columns)} columns by {min(rows)}-{max(rows)} rows used"
    )


__all__ = [
    "CONTENT_MODEL",
    "DIAGRAM_SPEC_CHARACTERS",
    "EXCEL_MAX_CELL_TEXT",
    "EXCEL_MAX_COLUMNS",
    "EXCEL_MAX_ROWS",
    "EXCEL_MAX_SHEET_NAME",
    "MAX_CELLS_PER_TAB",
    "MAX_CITATION_QUOTE",
    "MAX_CODE_LANGUAGE",
    "MAX_CODE_TEXT",
    "MAX_CSV_CELLS",
    "MAX_DOC_BLOCKS",
    "MAX_FORMULA",
    "MAX_HEADING_TEXT",
    "MAX_LIST_ITEMS",
    "MAX_PARAGRAPH_RUNS",
    "MAX_RUN_TEXT",
    "MAX_TABLE_COLUMNS",
    "MAX_TABLE_ROWS",
    "OUTLINE_LIMIT",
    "REGION_LIMIT",
    "TARGET_MODEL",
    "BibliographyBlock",
    "BibliographyEntry",
    "Block",
    "BlockRegion",
    "BlockTarget",
    "Citation",
    "CodeBlock",
    "ContentTooLargeError",
    "ContentValidationError",
    "DiagramBlock",
    "DocContent",
    "EditTarget",
    "HeadingBlock",
    "ListBlock",
    "MathBlock",
    "ParagraphBlock",
    "Row",
    "Run",
    "RunLink",
    "SheetCell",
    "SheetContent",
    "SheetRegion",
    "SheetTab",
    "SheetTarget",
    "Slide",
    "SlideRegion",
    "SlideTarget",
    "SlidesContent",
    "TableBlock",
    "TargetMismatchError",
    "check_sheet",
    "check_target",
    "citations_in",
    "column_number",
    "diagram_blocks",
    "differs",
    "foreign_unit",
    "gate",
    "is_dangerous_formula",
    "layout_of",
    "link_destination",
    "merge_region",
    "normalise_reference",
    "outline",
    "parse",
    "plain_text",
    "plain_text_of",
    "references_in",
    "region_schema",
    "region_source",
    "run_groups",
    "serialise",
    "sheet_range_cells",
    "size_of",
    "tab_key",
    "table_text",
    "unchanged_tabs",
    "validate",
    "validate_formula",
    "words_of",
]
