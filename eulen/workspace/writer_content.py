"""Writer's structured content model — never HTML, never a rendered blob (§16.2, §32.54).

**The shape `documents.content` and `document_revisions.content` actually hold.** §16.2
requires structured JSON "because typed, structured content is what makes export,
citation anchoring and diffing tractable" but does not fix the shape beyond that — this
module is where Eulen's own answer lives, one Pydantic model per `EditorKind`, so a
document's content is validated on every write rather than trusted as an opaque `dict`.

**A `doc` is a flat list of typed blocks.** Headings, paragraphs and lists are what a
prose document actually is; nesting them into a tree buys structure `export.py` and
`writer.py`'s diffing would only have to flatten back out. A paragraph is itself a list of
runs — plain text, or text carrying an inline citation — because that is the one place
formatting and attribution both have to live at once: a sentence can be half-bold and
half-cited, and a run is the unit that is either.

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
import uuid
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Final, Literal

from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import TokenizerError
from pydantic import BaseModel, ConfigDict, Field

from eulen.workspace import diagrams
from eulen.workspace.models import EditorKind


class Citation(BaseModel):
    """One inline citation carried by a run (§10.12, §16.2).

    Verified the same way a chat answer's citation is: the quote must be a literal
    substring of the chunk it names, and a cited page must fall within that chunk's own
    span (`eulen/knowledge/citations.py`). `writer.py` runs that check on every assistant
    edit before the run is allowed into a revision.
    """

    model_config = ConfigDict(frozen=True)

    chunk_id: uuid.UUID
    quote: str = Field(min_length=1, max_length=2000)
    page: int | None = None


class Run(BaseModel):
    """One span of text within a paragraph, optionally cited or emphasised."""

    model_config = ConfigDict(frozen=True)

    text: str = Field(max_length=20_000)
    bold: bool = False
    italic: bool = False
    citation: Citation | None = None


class HeadingBlock(BaseModel):
    model_config = ConfigDict(frozen=True)

    type: Literal["heading"] = "heading"
    level: int = Field(ge=1, le=3)
    text: str = Field(max_length=500)


class ParagraphBlock(BaseModel):
    model_config = ConfigDict(frozen=True)

    type: Literal["paragraph"] = "paragraph"
    runs: tuple[Run, ...] = Field(min_length=1, max_length=200)


class ListBlock(BaseModel):
    model_config = ConfigDict(frozen=True)

    type: Literal["bullet_list", "numbered_list"]
    items: tuple[tuple[Run, ...], ...] = Field(min_length=1, max_length=200)


DIAGRAM_SPEC_CHARACTERS: Final = 20_000
"""The most a diagram block may hold — `diagram_max_characters`'s default, as a schema bound.
A report's fenced diagram longer than this is exported as its text."""


class DiagramBlock(BaseModel):
    """A diagram-as-code artifact, embedded inline (§16.4.1, §32.70).

    Carries the raw specification rather than a rendered image, exactly as §16.4.1
    requires: "a diagram-as-code artifact can be corrected by the student, diffed in
    `document_revisions`, and re-rendered — an image cannot." Validity is
    `eulen/workspace/diagrams.py`'s concern, not this model's; a block may hold a
    specification that has not yet been validated.
    """

    model_config = ConfigDict(frozen=True)

    type: Literal["diagram"] = "diagram"
    format: Literal["mermaid", "chart"]
    spec: str = Field(max_length=DIAGRAM_SPEC_CHARACTERS)


Block = Annotated[
    HeadingBlock | ParagraphBlock | ListBlock | DiagramBlock,
    Field(discriminator="type"),
]


class DocContent(BaseModel):
    """`documents.content` for `EditorKind.DOC` — a flat list of blocks."""

    model_config = ConfigDict(frozen=True)

    blocks: tuple[Block, ...] = Field(max_length=2_000)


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
_ILLEGAL_XML_CHARACTERS: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
"""Characters an XLSX part cannot carry; `openpyxl` refuses a cell that holds one."""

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


def _function_name(token_value: str) -> str:
    """The function a `FUNC` token calls, normalised.

    `openpyxl`'s token keeps the parenthesis (`"HYPERLINK("`), and Excel marks a function newer
    than the file format with a `_xlfn.`/`_xlws.` prefix (and an implicit-intersection `@`).
    All three are stripped, so the comparison is against the name Excel would actually call.
    """
    name = token_value.rstrip("(").lstrip("@")
    for prefix in ("_XLFN.", "_XLWS."):
        if name.upper().startswith(prefix):
            return name[len(prefix) :].upper()
    return name.upper()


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
      another process rather than the workbook;
    - a **reference into another workbook** (`[book.xlsx]Sheet1!A1`), which is how a formula
      reads a file the student does not have.

    Everything else is left alone: arithmetic, `SUM`/`IF`/`VLOOKUP`, numbers including `-5` and
    `1e5`, and strings that merely contain a dangerous word.
    """
    stripped = formula.strip()
    if not stripped:
        raise ValueError("a formula must not be empty")
    if _ILLEGAL_XML_CHARACTERS.search(stripped):
        raise ValueError("a formula carries a control character")
    try:
        tokens = Tokenizer(f"={stripped}").items
    except TokenizerError as error:
        raise ValueError(f"the formula could not be parsed: {error}") from error
    for token in tokens:
        if token.type == "FUNC":
            called = _function_name(token.value)
            if called in _DANGEROUS_FUNCTIONS:
                raise ValueError(
                    f"the formula calls {called}, which this spreadsheet does not accept"
                )
        elif token.type == "OPERAND" and token.subtype == "RANGE" and "[" in token.value:
            raise ValueError("the formula reads another workbook")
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
    if _ILLEGAL_TAB_NAME.search(name) or _ILLEGAL_XML_CHARACTERS.search(name):
        raise ContentValidationError(f"{where}: a tab name cannot contain any of [ ] : * ? / \\")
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
        if _ILLEGAL_XML_CHARACTERS.search(cell.value):
            raise ContentValidationError(f"{where}: {reference} holds a control character")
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
    deliberately leaves that to `eulen/workspace/diagrams.py`, and until now nothing called
    it — so a specification carrying Mermaid's `click`/`href` interactivity, which
    `diagrams.py` refuses as untrusted content, was stored and served as written. Validating
    where every write already passes means no write can skip it. `diagram_max_characters`
    is required so each caller passes the configured bound rather than a default.

    `unchanged` is `unchanged_tabs` of the stored spreadsheet being edited, or of the revision
    being restored: those tabs are carried over without meeting rules they predate
    (`check_sheet`).
    """
    model = CONTENT_MODEL[kind]
    try:
        parsed = model.model_validate(content)
    except Exception as error:
        raise ContentValidationError(str(error)) from error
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
    """Every run sequence that can carry a citation: each paragraph's runs and each list
    item's, in block order.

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
    return tuple(groups)


def citations_in(content: DocContent) -> tuple[Citation, ...]:
    """Every citation a `doc`'s content carries, in block order — paragraphs and list items.

    What `writer.py` verifies against the corpus before a revision is accepted — the same
    role `eulen/knowledge/citations.extract` plays for a chat answer, applied to content
    that is already structured rather than to prose a regular expression has to find.

    **Every block that can carry a citation, not only a paragraph.** A list item is a run
    sequence like a paragraph's, and the export numbers its citations (`export/references.py`
    reads the same two block kinds). Reading only paragraphs here left a fabricated citation
    in a bullet unverified while the export still printed it — the one gap §10.12's check
    exists to close.
    """
    return tuple(
        run.citation for runs in run_groups(content) for run in runs if run.citation is not None
    )


def plain_text(content: DocContent) -> str:
    """A `doc`'s content, flattened to plain text — what a diagram-free, citation-free
    export or a search index reads.

    Blank lines between blocks rather than a single joined string, so a heading does not
    run into the paragraph after it once the structure is gone.
    """
    lines: list[str] = []
    for block in content.blocks:
        if isinstance(block, HeadingBlock):
            lines.append(block.text)
        elif isinstance(block, ParagraphBlock):
            lines.append("".join(run.text for run in block.runs))
        elif isinstance(block, ListBlock):
            lines.extend("".join(run.text for run in item) for item in block.items)
        elif isinstance(block, DiagramBlock):
            continue
    return "\n\n".join(lines)


def plain_text_of(kind: EditorKind, content: Mapping[str, Any]) -> str:
    """One document's content as plain text, whatever its editor kind (§16.2).

    What a revision diff reads (`writer.py`'s `diff`). A `doc` flattens its blocks
    (`plain_text`); a `sheet` lists each tab's non-empty cells by address; a `slides` deck
    lists each slide's title and bullets. Validated on the way in, because content read back
    from a revision is the same shape an accepted write produced.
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
    return "\n".join(lines)


__all__ = [
    "CONTENT_MODEL",
    "DIAGRAM_SPEC_CHARACTERS",
    "EXCEL_MAX_CELL_TEXT",
    "EXCEL_MAX_COLUMNS",
    "EXCEL_MAX_ROWS",
    "EXCEL_MAX_SHEET_NAME",
    "MAX_CELLS_PER_TAB",
    "MAX_CSV_CELLS",
    "Block",
    "Citation",
    "ContentTooLargeError",
    "ContentValidationError",
    "DiagramBlock",
    "DocContent",
    "HeadingBlock",
    "ListBlock",
    "ParagraphBlock",
    "Run",
    "SheetCell",
    "SheetContent",
    "SheetTab",
    "Slide",
    "SlidesContent",
    "check_sheet",
    "citations_in",
    "column_number",
    "diagram_blocks",
    "gate",
    "is_dangerous_formula",
    "layout_of",
    "normalise_reference",
    "plain_text",
    "plain_text_of",
    "run_groups",
    "serialise",
    "size_of",
    "tab_key",
    "unchanged_tabs",
    "validate",
    "validate_formula",
]
