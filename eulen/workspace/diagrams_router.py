"""§16.4.1's two diagram routes: what a client needs to recognise a diagram, and a preview that
judges one specification and draws it.

**The server draws every diagram a student sees.** A chart or a Mermaid diagram, in chat, in a
Council session or in Writer, reaches a client as two pictures `eulen/services/diagrams.py`
drew — one for each color scheme — never as a drawing for the client to make: there is no
Mermaid, no configuration and no chart code on any client to drift from what an export embeds.
A chat answer or a Council take says which of its diagram blocks are valid
(`MessageResponse.diagrams`); a client asks `POST /v1/diagrams/preview` for each one's pictures
as it shows it, and Writer asks it as a student edits.
"""

from __future__ import annotations

import base64
import math
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict

from eulen.accounts.dependencies import (
    PrincipalBeforeConsentDep,
    PrincipalDep,
    enforce_workload_limit,
)
from eulen.services import diagrams
from eulen.services.diagrams import DiagramFormat, DiagramInvalidReason
from eulen.workspace.runtime import runtime_of

router = APIRouter(prefix="/v1", tags=["diagrams"])


class DiagramCapabilities(BaseModel):
    """`GET /v1/capabilities/diagrams` (§16.4.1, §26.2)."""

    model_config = ConfigDict(frozen=True)

    fence_languages: dict[str, DiagramFormat]
    """A fenced block whose info string's first word is one of these, compared
    case-insensitively, is a diagram of that format; every other block is code."""

    max_characters: int
    """The longest specification the server accepts, in characters."""

    chart_kinds: tuple[str, ...] = ("bar", "line", "pie")
    mermaid_kinds: tuple[str, ...]
    """The Mermaid diagrams Eulen accepts: a specification's first line opens with one."""


class DiagramPreviewRequest(BaseModel):
    """`POST /v1/diagrams/preview` — one specification to judge and draw."""

    model_config = ConfigDict(extra="forbid")

    format: DiagramFormat
    spec: str


class DiagramPictureSet(BaseModel):
    """One diagram's pictures: a PNG for each color scheme, each a `data:` URL to show as an
    image (`<img>`), never to parse as markup.

    Show `dark` while the page is in its dark color scheme and `light` otherwise, at `width` by
    `height` CSS pixels; each image holds more pixels than that, so it stays sharp on a dense
    screen. Both have a transparent ground. A picture cannot follow increased contrast, and
    each already clears its floors; in forced colors it is not repainted, so keep it on a plate
    of its own scheme's background color (`eulen-frontend` `docs/design/06-color.md` §5.4)."""

    model_config = ConfigDict(frozen=True)

    width: float
    height: float
    light: str
    dark: str


class DiagramPreview(BaseModel):
    """Whether a specification may be drawn, and its pictures."""

    model_config = ConfigDict(frozen=True)

    status: Literal["valid", "invalid"]
    reason: DiagramInvalidReason | None = None
    """Why an `invalid` specification failed — a closed set the client writes copy for. Two
    reasons are known only once the diagram is drawn: `malformed` for Mermaid that Mermaid's
    own parser refuses, and `too_large` for a diagram larger than any picture is drawn."""

    pictures: DiagramPictureSet | None = None
    """A `valid` diagram's pictures. `None` only where none could be drawn just now — the
    drawing service is unreachable, busy, or did not finish in time — so show the specification
    as code, and ask again after `retry_after_seconds`."""

    retry_after_seconds: int | None = None
    """With a `valid` diagram and no `pictures`: how long to wait before asking again. `None`
    there means asking again will not help (this deployment draws no pictures); `None` always
    otherwise."""


def _data_url(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


@router.get("/capabilities/diagrams", summary="How to recognise a diagram")
async def read_diagram_capabilities(
    request: Request, principal: PrincipalDep
) -> DiagramCapabilities:
    """§16.4.1's diagram vocabulary.

    Authenticated but not tier-gated — every account's diagrams are recognised the same way —
    and the same answer for every caller, so a client fetches it once per session. A `/v1`
    route, so §5.3's deny-by-default applies to it like every other.
    """
    runtime = runtime_of(request)
    return DiagramCapabilities(
        fence_languages=dict(diagrams.FENCE_LANGUAGES),
        max_characters=runtime.diagram_max_characters,
        mermaid_kinds=diagrams.MERMAID_DIRECTIVES,
    )


@router.post("/diagrams/preview", summary="Judge a diagram, and draw it")
async def preview_diagram(
    request: Request, principal: PrincipalBeforeConsentDep, body: DiagramPreviewRequest
) -> DiagramPreview:
    """The validator every write and export uses, applied to one specification, then the drawing
    itself — the one way a client gets a diagram's pictures (§16.4.1).

    What Writer shows beside a diagram while the student edits it, so a specification that would
    be refused on save is flagged as it is typed, and what chat and Council show for every valid
    diagram block. Drawing can refuse what saving accepts — `malformed` where Mermaid's own parser
    refuses it, `too_large` where it is larger than any picture — and a client shows such a
    diagram as code. `200` either way: an invalid specification is an answer, not a failed request.

    **A drawing counts against its own hourly limit** (`diagram_render_rate_limit_per_hour`,
    §6.4): a picture is browser work on a shared service. A diagram this server process drew
    before — for anyone, since the same specification draws the same pictures — is answered from
    its memory and counts for nothing, and so is one that cannot be drawn just now. Over the
    limit is a bare `429`.

    Nothing is kept or charged, and it is how an account's saved diagrams are shown, so it needs no
    consent, like every other way to read one's work (§5.7).
    """
    runtime = runtime_of(request)

    async def admit() -> None:
        await enforce_workload_limit(
            request, principal, action="diagram", setting="diagram_render_rate_limit_per_hour"
        )

    try:
        spec = diagrams.validate(
            body.format, body.spec, max_characters=runtime.diagram_max_characters
        )
        drawn = await runtime.pictures.pictures(spec, admit=admit)
    except diagrams.DiagramValidationError as error:
        return DiagramPreview(status="invalid", reason=error.reason)
    if drawn is None:
        wait = runtime.pictures.retry_after()
        return DiagramPreview(
            status="valid", retry_after_seconds=None if wait is None else max(1, math.ceil(wait))
        )
    return DiagramPreview(
        status="valid",
        pictures=DiagramPictureSet(
            width=drawn.width,
            height=drawn.height,
            light=_data_url(drawn.light),
            dark=_data_url(drawn.dark),
        ),
    )


__all__ = [
    "DiagramCapabilities",
    "DiagramPictureSet",
    "DiagramPreview",
    "DiagramPreviewRequest",
    "router",
]
