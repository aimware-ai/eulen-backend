"""§16.4.1's two diagram routes: the rendering contract every client follows, and a preview
that judges one specification and draws a chart.

**One Mermaid, everywhere.** A diagram a student sees in chat, in Writer and in an export
must be the same drawing, so the Mermaid release, its npm integrity and its
`mermaid.initialize` argument are not a client's choice: `GET /v1/capabilities/diagrams`
publishes exactly what `eulen/workspace/diagrams.py` renders exports with. A client pins the
`mermaid` package to `version` — exactly, no range — confirms its lockfile's integrity
matches `npm_integrity` in its own build, and initialises with `initialize` verbatim. A
native client (§1) bundles the same release. Moving to another release is one change here
that every client's build then fails against until it follows.

**One chart renderer, everywhere.** A chart is drawn by the server alone — the SVG an
export embeds — so there is no second chart implementation to drift from it. A chat answer
carries each valid chart's SVG (`MessageResponse.diagrams`); Writer, whose diagrams are
edited live, asks `POST /v1/diagrams/preview`.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict

from eulen.accounts.dependencies import PrincipalDep
from eulen.workspace import diagrams
from eulen.workspace.diagrams import DiagramFormat, DiagramInvalidReason
from eulen.workspace.runtime import runtime_of

router = APIRouter(prefix="/v1", tags=["diagrams"])


class MermaidContract(BaseModel):
    """The Mermaid every renderer of a Eulen diagram runs."""

    model_config = ConfigDict(frozen=True)

    package: Literal["mermaid"] = "mermaid"
    version: str
    """Pin exactly this release."""

    npm_integrity: str
    """npm's integrity for that release's tarball — what the client's lockfile must record."""

    initialize: dict[str, object]
    """`mermaid.initialize`'s argument, to pass verbatim. Its `fontFamily` names Noto Sans and
    Noto Naskh Arabic, which a client loads so its drawing matches the exported one."""

    directives: tuple[str, ...]
    """The diagram kinds Eulen accepts: a specification's first line opens with one."""


class DiagramCapabilities(BaseModel):
    """`GET /v1/capabilities/diagrams` (§16.4.1, §26.2)."""

    model_config = ConfigDict(frozen=True)

    fence_languages: dict[str, DiagramFormat]
    """A fenced block whose info string's first word is one of these, compared
    case-insensitively, is a diagram of that format; every other block is code."""

    max_characters: int
    """The longest specification the server accepts, in characters."""

    chart_kinds: tuple[str, ...] = ("bar", "line", "pie")
    mermaid: MermaidContract


class DiagramPreviewRequest(BaseModel):
    """`POST /v1/diagrams/preview` — one specification to judge."""

    model_config = ConfigDict(extra="forbid")

    format: DiagramFormat
    spec: str


class DiagramPreview(BaseModel):
    """Whether a specification may be drawn, and a valid chart drawn."""

    model_config = ConfigDict(frozen=True)

    status: Literal["valid", "invalid"]
    reason: DiagramInvalidReason | None = None
    """Why an `invalid` specification failed — a closed set the client writes copy for."""

    svg: str | None = None
    """A valid chart as every export draws it. Display as an image (`<img>` with a `data:`
    URL), never as inline markup. `None` for Mermaid, which the client draws itself."""


@router.get("/capabilities/diagrams", summary="How to draw a diagram")
async def read_diagram_capabilities(
    request: Request, principal: PrincipalDep
) -> DiagramCapabilities:
    """§16.4.1's rendering contract.

    Authenticated but not tier-gated — every account draws diagrams the same way — and the
    same answer for every caller, so a client fetches it once per session. A `/v1` route,
    so §5.3's deny-by-default applies to it like every other.
    """
    runtime = runtime_of(request)
    return DiagramCapabilities(
        fence_languages=dict(diagrams.FENCE_LANGUAGES),
        max_characters=runtime.diagram_max_characters,
        mermaid=MermaidContract(
            version=diagrams.MERMAID_VERSION,
            npm_integrity=diagrams.MERMAID_NPM_INTEGRITY,
            initialize=dict(diagrams.MERMAID_CONFIG),
            directives=diagrams.MERMAID_DIRECTIVES,
        ),
    )


@router.post("/diagrams/preview", summary="Judge a diagram, and draw a chart")
async def preview_diagram(
    request: Request, principal: PrincipalDep, body: DiagramPreviewRequest
) -> DiagramPreview:
    """The validator every write and export uses, applied to one specification (§16.4.1).

    What a Writer client shows beside a diagram while the student edits it, so a
    specification that would be refused on save is flagged as it is typed — and the one way
    a client gets a chart drawn, since charts have a single renderer. `200` either way: an
    invalid specification is an answer, not a failed request.
    """
    runtime = runtime_of(request)
    try:
        spec = diagrams.validate(
            body.format, body.spec, max_characters=runtime.diagram_max_characters
        )
    except diagrams.DiagramValidationError as error:
        return DiagramPreview(status="invalid", reason=error.reason)
    svg = (
        diagrams.render_chart_svg(spec).decode("utf-8")
        if isinstance(spec, diagrams.ChartSpec)
        else None
    )
    return DiagramPreview(status="valid", svg=svg)


__all__ = [
    "DiagramCapabilities",
    "DiagramPreview",
    "DiagramPreviewRequest",
    "MermaidContract",
    "router",
]
