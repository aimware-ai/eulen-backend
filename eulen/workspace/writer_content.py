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

import uuid
from typing import Annotated, Any, Final, Literal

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

    The one reading of "where can a citation live", so the places that need it cannot
    drift. It is here rather than in each of them because they once disagreed: a citation
    inside a list item was printed by `export/references.py` as a numbered source but was
    never checked by `writer.py` on save, so a fabricated citation written into a bullet
    reached a handed-in document unverified.
    """
    groups: list[tuple[Run, ...]] = []
    for block in content.blocks:
        if isinstance(block, ParagraphBlock):
            groups.append(block.runs)
        elif isinstance(block, ListBlock):
            groups.extend(block.items)
    return tuple(groups)


def citations_in(content: DocContent) -> tuple[Citation, ...]:
    """Every citation a `doc`'s content carries, in block order — paragraphs and list items
    alike.

    What `writer.py` verifies against the corpus before a revision is accepted — the same
    role `eulen/knowledge/citations.extract` plays for a chat answer, applied to content
    that is already structured rather than to prose a regular expression has to find.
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
    if min_col is None or min_row is None or max_col is None or max_row is None:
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
    document = content.model_dump(mode="json")
    if isinstance(target, BlockTarget):
        assert isinstance(region, BlockRegion)
        blocks = document["blocks"]
        document["blocks"] = [
            *blocks[: target.index],
            *region_dump(region, "blocks"),
            *blocks[target.index + 1 :],
        ]
        return document
    if isinstance(target, SlideTarget) and isinstance(region, SlideRegion):
        slides = document["slides"]
        document["slides"] = [
            *slides[: target.index],
            *region_dump(region, "slides"),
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
            tab["cells"] = {**tab["cells"], **region_dump(region, "cells")}
            return document
    raise TargetMismatchError(  # pragma: no cover — `check_target` found the tab
        f"the spreadsheet has no tab named {target.tab!r}."
    )


def region_dump(region: BaseModel, field: str) -> Any:
    """One field of a parsed region as JSON, in the shape the document stores."""
    return region.model_dump(mode="json")[field]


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
    return f"{index}: diagram({block.format}), {len(block.spec)} characters"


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
    "OUTLINE_LIMIT",
    "REGION_LIMIT",
    "TARGET_MODEL",
    "Block",
    "BlockRegion",
    "BlockTarget",
    "Citation",
    "ContentValidationError",
    "DiagramBlock",
    "DocContent",
    "EditTarget",
    "HeadingBlock",
    "ListBlock",
    "ParagraphBlock",
    "Run",
    "SheetCell",
    "SheetContent",
    "SheetRegion",
    "SheetTab",
    "SheetTarget",
    "Slide",
    "SlideRegion",
    "SlideTarget",
    "SlidesContent",
    "TargetMismatchError",
    "check_target",
    "citations_in",
    "diagram_blocks",
    "merge_region",
    "outline",
    "plain_text",
    "region_schema",
    "region_source",
    "run_groups",
    "sheet_range_cells",
    "validate",
]
