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
from collections.abc import Mapping
from typing import Annotated, Any, Final, Literal

from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import TokenizerError
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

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


EXCEL_MAX_SHEET_NAME: Final = 31
"""A tab name's own bound, from the file format rather than from taste: OOXML refuses a
longer one, so a name accepted here and dropped by `openpyxl` would be a save that failed
after the write that was supposed to be safe (§16.2)."""

EXCEL_MAX_COLUMNS: Final = 16_384
EXCEL_MAX_ROWS: Final = 1_048_576
"""The grid's own bounds — `XFD` and row `1048576` — so a reference outside them is refused
at validation rather than raised out of `openpyxl` at export."""

MAX_CELLS_PER_TAB: Final = 50_000
"""How many cells one tab may hold before the byte bound — which cannot see an address —
would be the only thing standing between a sparse map and an export that expands it."""

MAX_CELL_TEXT: Final = 32_767
"""A cell's own text limit in OOXML."""

_ILLEGAL_SHEET_NAME: Final = re.compile(r"[\[\]:*?/\\]")
"""The characters OOXML forbids in a tab name. Every one is addressed by `openpyxl`'s own
XML writer or by the `sheetView` it emits, so a name carrying one is a save that fails."""

_CONTROL_CHARACTERS: Final = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
"""C0 controls (bar tab, newline and carriage return) and DEL, which OOXML's XML writer
cannot carry and no spreadsheet reads as text."""

_A1_REFERENCE: Final = re.compile(r"^([A-Z]{1,3})([1-9][0-9]{0,6})$")
"""One canonical `A1` address. Anchored and uppercase, so a reference is normalised before
it is ever a key — the shape every export reads `coordinate_from_string` for."""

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


def _column_index(letters: str) -> int:
    """`A`→1, `Z`→26, `AA`→27: the base-26 number a column letter spells."""
    index = 0
    for character in letters:
        index = index * 26 + (ord(character) - ord("A") + 1)
    return index


def normalise_reference(reference: str) -> str:
    """A canonical `A1` address, or a `ValueError` — the one place a cell's address is read.

    Uppercased, de-spaced and bounds-checked, so the key stored is the key every export can
    turn into coordinates. A reference outside `EXCEL_MAX_COLUMNS`×`EXCEL_MAX_ROWS` is
    refused here rather than raised out of `openpyxl` when the export renders (§16.2).
    """
    match = _A1_REFERENCE.match(reference.strip().upper())
    if match is None:
        raise ValueError(f"{reference!r} is not an A1 cell reference")
    column, row = match.group(1), int(match.group(2))
    if _column_index(column) > EXCEL_MAX_COLUMNS or row > EXCEL_MAX_ROWS:
        raise ValueError(f"{reference!r} is outside the spreadsheet's bounds")
    return f"{column}{row}"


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
    `="WEBSERVICE"` (a harmless string) and cannot see `=SUM(A1,HYPERLINK("…"))`, where the
    dangerous call is nested inside a safe one.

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
    if _CONTROL_CHARACTERS.search(stripped):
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


class SheetCell(BaseModel):
    model_config = ConfigDict(frozen=True)

    value: str | float | int | bool | None = None
    formula: str | None = Field(default=None, min_length=1, max_length=1_000)

    @field_validator("value")
    @classmethod
    def _check_value(
        cls, value: str | float | int | bool | None
    ) -> str | float | int | bool | None:
        if isinstance(value, str):
            if len(value) > MAX_CELL_TEXT:
                raise ValueError(f"a cell value is at most {MAX_CELL_TEXT} characters")
            if _CONTROL_CHARACTERS.search(value):
                raise ValueError("a cell value carries a control character")
        elif isinstance(value, float) and not math.isfinite(value):
            raise ValueError("a cell value must be a finite number")
        return value

    @field_validator("formula")
    @classmethod
    def _check_formula(cls, formula: str | None) -> str | None:
        if formula is None:
            return None
        return validate_formula(formula)


class SheetTab(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, max_length=EXCEL_MAX_SHEET_NAME)
    cells: dict[str, SheetCell] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _check_name(cls, name: str) -> str:
        if _CONTROL_CHARACTERS.search(name):
            raise ValueError("a tab name carries a control character")
        if _ILLEGAL_SHEET_NAME.search(name):
            raise ValueError("a tab name may not contain any of [ ] : * ? / \\")
        if name != name.strip():
            raise ValueError("a tab name may not begin or end with whitespace")
        if name.startswith("'") or name.endswith("'"):
            raise ValueError("a tab name may not begin or end with an apostrophe")
        return name

    @field_validator("cells")
    @classmethod
    def _check_cells(cls, cells: dict[str, SheetCell]) -> dict[str, SheetCell]:
        if len(cells) > MAX_CELLS_PER_TAB:
            raise ValueError(f"a tab holds at most {MAX_CELLS_PER_TAB} cells")
        return {normalise_reference(reference): cell for reference, cell in cells.items()}


class SheetContent(BaseModel):
    """`documents.content` for `EditorKind.SHEET` — one or more named tabs."""

    model_config = ConfigDict(frozen=True)

    sheets: tuple[SheetTab, ...] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def _unique_names(self) -> SheetContent:
        seen: set[str] = set()
        for sheet in self.sheets:
            folded = sheet.name.casefold()
            if folded in seen:
                raise ValueError(f"two tabs share the name {sheet.name!r}")
            seen.add(folded)
        return self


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
    kind: EditorKind, content: dict[str, Any], *, diagram_max_characters: int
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
    """
    model = CONTENT_MODEL[kind]
    try:
        parsed = model.model_validate(content)
    except Exception as error:
        raise ContentValidationError(str(error)) from error
    for where, block in diagram_blocks(parsed).items():
        try:
            diagrams.validate(block.format, block.spec, max_characters=diagram_max_characters)
        except diagrams.DiagramValidationError as error:
            unit = "slide" if isinstance(parsed, SlidesContent) else "block"
            raise ContentValidationError(f"{unit} {where + 1}: {error}") from error
    return parsed


class ContentTooLargeError(ContentValidationError):
    """`documents.content` is larger than the byte bound its kind is stored under.

    A subclass so a caller that only knows the validation failure still refuses the write,
    and a distinct class so the route can answer §4.3's `context_too_large` for a size the
    student can act on rather than the generic `invalid` of a malformed one.
    """


def serialise(parsed: BaseModel) -> dict[str, Any]:
    """The one canonical form of validated content: what `documents.content` stores.

    Dumped from the model, never persisted as the client sent it, so an unknown key the
    schema dropped cannot reach the database or a later export, and a reference the
    validator normalised is stored normalised (§16.2).
    """
    return parsed.model_dump(mode="json")


def size_of(content: Mapping[str, Any]) -> int:
    """The UTF-8 byte size of content as it will be stored — the number the bound is against.

    Measured on the serialised form rather than on `len(str(...))`, which counts characters
    of a Python repr and so let an edit walk past a bound stated in bytes (§16.2).
    """
    return len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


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


def citations_in(content: DocContent) -> tuple[Citation, ...]:
    """Every citation a `doc`'s content carries, in block order.

    What `writer.py` verifies against the corpus before a revision is accepted — the same
    role `eulen/knowledge/citations.extract` plays for a chat answer, applied to content
    that is already structured rather than to prose a regular expression has to find.

    **Every block that can carry a citation, not only a paragraph.** A list item is a run
    sequence like a paragraph's, and the export numbers its citations (`export/references.py`
    reads the same two block kinds). Reading only paragraphs here left a fabricated citation
    in a bullet unverified while the export still printed it — the one gap §10.12's check
    exists to close.
    """
    found: list[Citation] = []
    for block in content.blocks:
        if isinstance(block, ParagraphBlock):
            runs = block.runs
        elif isinstance(block, ListBlock):
            runs = tuple(run for item in block.items for run in item)
        else:
            continue
        for run in runs:
            if run.citation is not None:
                found.append(run.citation)
    return tuple(found)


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
    "EXCEL_MAX_COLUMNS",
    "EXCEL_MAX_ROWS",
    "EXCEL_MAX_SHEET_NAME",
    "MAX_CELLS_PER_TAB",
    "MAX_CELL_TEXT",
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
    "citations_in",
    "diagram_blocks",
    "normalise_reference",
    "plain_text",
    "plain_text_of",
    "serialise",
    "size_of",
    "validate",
    "validate_formula",
]
