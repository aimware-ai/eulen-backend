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


__all__ = [
    "CONTENT_MODEL",
    "DIAGRAM_SPEC_CHARACTERS",
    "Block",
    "Citation",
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
    "plain_text",
    "run_groups",
    "validate",
]
