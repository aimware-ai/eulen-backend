"""Diagrams as code — schema-validated, never trusted as a rendered image (§16.4.1,
§32.70).

**Two families, one obligation each.** §16.4.1 names Mermaid for flow/sequence/class/ER
diagrams and "a constrained chart schema" for plots. Both are validated server-side
before either reaches a client — "a malformed diagram specification fails validation
server-side and never reaches a client" is §11's own verification line for this phase —
and both can be rendered server-side for export embedding.

**Why it is on the platform tier** (`EULEN_MODULAR_MONOLITH.md` §3.4, B5). A chat turn draws an
answer's charts with it (`chat.turn`, `chat.streaming`), `agent` a Council session's takes
(`agent.router`), and the workspace its exports and documents — three blocks, one validator and
one renderer per family, and none of them owns it. Held in `workspace` it made `chat` and
`agent` reach sideways into a sibling block. Its one first-party dependency, `xml_safe`, came
with it (`services.xml_text`), and so did the Mermaid build it hands the browser (`assets/`);
it reads no configuration — the composition root hands `MermaidRenderer` its browser and its
timeout — and no block's rows, so the tier's admission rule holds. Rendering a Mermaid
specification is also §3.3's extension point: export jobs depend on `DiagramRenderer`, and
`MermaidRenderer` is what fills it.

**Mermaid is validated structurally, not executed, to decide whether it is well-formed.**
This module never runs Mermaid's own parser to check a specification; it checks the
outer shape a real diagram must have (a recognised directive keyword, a bounded length,
none of Mermaid's own interactive constructs) and leaves full syntactic validity to the
renderer that actually draws it — the same posture `eulen/knowledge/ingestion` takes
toward a file it sniffs before a real parser touches it.

**`click`/`href`/`link`/inline script constructs are refused outright**, because Mermaid
supports node-level interactivity that can carry a URL or a callback, and a diagram is content
a model wrote from a student's own conversation — the same untrusted-content posture §21.4's
retrieval-side choke point takes toward a fetched page, applied here to a generated one.
`link` and `links` are the class- and sequence-diagram spellings of the same statement —
`link Animal "https://…"` attaches a URL a reader can be sent to — and `securityLevel: 'strict'`
does not remove an `http(s)` one, so they are refused alongside `click` rather than trusted to
the sanitizer. The renderer additionally runs with `securityLevel: 'strict'`, which is defence
in depth rather than the only check.

**Chart rendering needs no new dependency.** The constrained schema below is a bar, line
or pie chart over labelled data — simple enough to draw as SVG directly, in bounded, pure
Python, without a plotting library's fonts, backends and transitive weight for a shape
this small.

**What an export embeds is a `RenderedDiagram`** — SVG where the renderer drew vectors and
the format can hold them (a chart in a PDF), PNG everywhere else. DOCX cannot hold SVG
(`python-docx` embeds raster images only), so a chart bound for DOCX is rasterised by
`eulen/workspace/export/pdf_export.py`'s `rasterise` — through the same WeasyPrint the PDF
draws it with, so a chart looks the same in both files, Arabic labels included.

**Every color is Eulen's, and follows the student's appearance** (`eulen-frontend`
`docs/design/06-color.md` §5, whose values the constants under "colors" below copy exactly).
A chart a client shows is an SVG image carrying its own stylesheet: the light colors as
presentation attributes, the dark ones under `prefers-color-scheme: dark`, and system colors
with patterns under `forced-colors: active`, on a transparent ground so the page's own
background shows through. An image's stylesheet cannot be relied on to see `prefers-contrast`
(with the setting emulated, it did not in Chromium, Firefox or WebKit), so a chart's one set of
values per scheme already clears the more-contrast floors. Mermaid, which a client draws
inline, gets one `mermaid.initialize` argument per appearance (`MERMAID_APPEARANCES`).
**An export is a document to print or share,
so it is drawn in the light palette, deliberately**: `render_chart` leaves the stylesheet out,
and `MermaidRenderer` renders the light configuration in an explicitly light, unforced page,
each on a transparent ground that the document's own page shows through.

**Mermaid is drawn by Eulen's own diagram browser** — Playwright's official server on the
private network (`deploy/diagram-browser/`, `DIAGRAM_RENDER_BROWSER_URL`), handed the Mermaid
build vendored in `assets/`. Chosen over a hosted-browser vendor (2026-09-27) because a
diagram is a student's content and this keeps it inside Eulen's infrastructure, needs no
route to the internet, costs a small service rather than a per-minute plan, and runs the
exact Playwright release the client library is — see `EULEN_BACKEND_ARCHITECTURE.md`
§16.4.1. **Unavailable is still not an error** (§32.44): with no browser reachable, the
export carries the diagram's labelled source in place of its picture.

**The browser returns a PNG of the diagram, not its SVG.** Mermaid draws flowchart and class
diagram labels as HTML inside `<foreignObject>`, which only a browser lays out: WeasyPrint's
SVG renderer has no `foreignObject` at all, so an embedded Mermaid SVG would reach the PDF
as empty boxes (measured 2026-09-27: every flowchart and class-diagram label is a
`foreignObject`, none a `<text>`). Mermaid's SVG-text mode avoids that but breaks Arabic
labels under a non-browser renderer (measured the same day: resvg dropped the first letter of
each label to a line of its own). A screenshot of what Chromium drew is Mermaid rendered
exactly as a student sees it in light, shaped by the browser's own text engine, and it embeds
unchanged in either format.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import json
import logging
import math
import re
import time
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from importlib import resources
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Final, Literal, Protocol, get_args

from markdown_it import MarkdownIt
from markdown_it.token import Token
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from eulen.services.xml_text import xml_safe

if TYPE_CHECKING:
    from playwright.async_api import Page

logger = logging.getLogger(__name__)

DIAGRAMS_EXTENSION: Final = "diagrams"
"""The name the tier's manifest declares the diagram renderer under (§3.3)."""

MERMAID_DIRECTIVES: Final[tuple[str, ...]] = (
    "flowchart",
    "graph",
    "sequenceDiagram",
    "classDiagram",
    "erDiagram",
)
"""§16.4.1's four Mermaid diagram families. A specification not opening with one of
these is not one of the diagrams this phase supports, whatever else it might parse as."""

_DISALLOWED_PATTERN: Final = re.compile(
    r"(?im)^[ \t]*(?:click|href|links?)\b"  # Mermaid's interactive-statement keywords, line-start
    r"|</?script"  # markup, in either direction
    r"|javascript:"  # a script URL
    r"|%%\s*\{"  # any Mermaid directive block, `%%{init: ...}%%` and `%% {` included
)
"""Mermaid's interactivity and directive surface, refused outright.

**Every interactivity keyword is refused, in every family's spelling.** Mermaid attaches a URL
or a callback to a node through a statement whose first word is `click` (flowchart), `href`
(flowchart's URL form), or `link`/`links` (class and sequence diagrams — `link Animal
"https://…"` is the class-diagram statement, `links` the sequence-diagram one). Each is anchored
to the start of a line, because that is where the keyword has to be to be a statement, and
because a node the model labelled `Click to expand` is ordinary text and validates. Measured
2026-10-23: the pattern this replaces named only `click`, so `link`/`links`/`href` statements
passed validation while this module's docstring promised interactivity was refused. Under
`securityLevel: 'strict'` Mermaid's `sanitizeUrl` neutralises `javascript:`, `data:` and
`vbscript:` but returns an `http(s)` link intact, so what got through was a clickable external
link inside a diagram. `linkStyle` — a styling statement, and no URL — is not matched, because
the word boundary after `link` falls inside it.

**Any `%%{ ... }%%` directive, not only `init`**, with or without space before the brace.
Mermaid accepts `init` and its alias `initialize` (and `wrap`), all of which reconfigure the
renderer — including the security level this module sets explicitly below — and
`%%{initialize: ...}%%` slips past a pattern that names only `init`. None of §16.4.1's four
families needs a directive to be a correct diagram, so the whole construct is refused.

`</?script` catches both directions of the tag, not only `<script`. A specification is
rendered by a client's own Mermaid as well as by `MermaidRenderer`, and markup that can
open or close a script block has no place in any of §16.4.1's four families. The server's
renderer never places the text in markup at all — it reaches Mermaid as a call argument —
so this pattern protects every other renderer the specification reaches, not that one.
"""


DiagramFormat = Literal["mermaid", "chart"]
"""§16.4.1's two families: Mermaid for flow, sequence, class and ER diagrams; the chart
schema for plots."""


class DiagramInvalidReason(StrEnum):
    """Why a specification failed validation — a closed set a client writes its own copy
    for, rather than a sentence from this module (§26.3: typed, never prose)."""

    EMPTY = "empty"
    TOO_LONG = "too_long"
    UNSUPPORTED_KIND = "unsupported_kind"
    """A Mermaid diagram that is not one of §16.4.1's four families."""

    DISALLOWED_CONSTRUCT = "disallowed_construct"
    """Interactivity, an init directive or markup (`_DISALLOWED_PATTERN`)."""

    TOO_LARGE = "too_large"
    """A valid chart whose drawing would take the answer past `MAX_ANSWER_SVG_CHARACTERS`.

    A member of its own, decided 2026-10-24, rather than `MALFORMED` or `TOO_LONG`: either
    would describe a valid chart falsely, and the client writes per-reason copy. A client that
    renders every `invalid` block as its source needs no new behaviour; only one that switches
    over the members exhaustively needs a new arm."""

    MALFORMED = "malformed"
    """A chart that is not JSON, or not the constrained schema."""


class DiagramValidationError(ValueError):
    """A diagram specification failed §16.4.1's server-side validation."""

    def __init__(self, reason: DiagramInvalidReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class MermaidSpec(BaseModel):
    """A validated Mermaid specification, held as text (§16.4.1)."""

    model_config = ConfigDict(frozen=True)

    text: str


class ChartSeries(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, max_length=100)
    values: tuple[FiniteFloat, ...] = Field(min_length=1, max_length=200)
    """Finite numbers only. `json.loads` accepts `NaN` and `Infinity`, and a plain `float`
    passes them, which would put `nan` coordinates into the drawing."""


class ChartSpec(BaseModel):
    """§16.4.1's "constrained chart schema" — a bar, line or pie chart over labelled
    data, and nothing else."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["bar", "line", "pie"]
    title: str = Field(default="", max_length=200)
    categories: tuple[Annotated[str, Field(max_length=100)], ...] = Field(
        min_length=1, max_length=200
    )
    series: tuple[ChartSeries, ...] = Field(min_length=1, max_length=20)

    def model_post_init(self, __context: object) -> None:
        for series in self.series:
            if len(series.values) != len(self.categories):
                raise ValueError(
                    f"series {series.name!r} has {len(series.values)} values for "
                    f"{len(self.categories)} categories"
                )
        if self.kind == "pie":
            if len(self.series) != 1:
                raise ValueError("a pie chart takes exactly one series")
            values = self.series[0].values
            total = sum(values)
            if any(value < 0 for value in values) or total <= 0:
                raise ValueError("a pie chart's values are shares: none negative, not all zero")
            # Every value is finite, but their sum need not be: measured 2026-10-23, two shares
            # of 1e308 summed to `inf`, passed validation, and `_render_pie` then divided each
            # share by infinity — a sweep of 0.0 — so the "valid" chart drew no wedge at all.
            # A total no float can hold is not a set of shares.
            if not math.isfinite(total):
                raise ValueError("a pie chart's values must add up to a finite total")


def validate_mermaid(spec: str, *, max_characters: int) -> MermaidSpec:
    """§16.4.1's Mermaid validation: a recognised directive, bounded, and free of the
    interactive constructs a generated diagram never needs.
    """
    stripped = _bounded(spec, max_characters=max_characters)
    # The first line that is neither blank nor a comment. Mermaid's own comment is a line
    # beginning `%%` and it may precede the directive — a specification opening with one is a
    # valid diagram, and reading only the literal first line refused it (measured 2026-10-23).
    opening = next(
        (
            candidate
            for line in markdown_lines(stripped)
            if (candidate := line.strip()) and not candidate.startswith("%%")
        ),
        "",
    )
    # The whole first word, not a prefix of it: `startswith` accepted `graphviz` because it
    # begins with `graph`, letting a diagram through that Mermaid cannot parse.
    directive = opening.split(maxsplit=1)[0] if opening else ""
    if directive not in MERMAID_DIRECTIVES:
        raise DiagramValidationError(
            DiagramInvalidReason.UNSUPPORTED_KIND,
            f"{opening!r} does not open with a recognised Mermaid directive",
        )
    if _DISALLOWED_PATTERN.search(stripped):
        raise DiagramValidationError(
            DiagramInvalidReason.DISALLOWED_CONSTRUCT,
            "the specification uses a disallowed construct (click/href/script/init)",
        )
    return MermaidSpec(text=stripped)


def validate_chart(spec: dict[str, object]) -> ChartSpec:
    """§16.4.1's chart validation, against the constrained schema above."""
    try:
        return ChartSpec.model_validate(spec)
    except Exception as error:
        raise DiagramValidationError(DiagramInvalidReason.MALFORMED, str(error)) from error


def validate(
    diagram_format: DiagramFormat, spec: str, *, max_characters: int
) -> MermaidSpec | ChartSpec:
    """Validate one diagram specification, dispatching on its declared format.

    Both formats are held to `max_characters` — a chart's per-field bounds limit what it
    may say, and this limits how much text is parsed to find out."""
    if diagram_format == "mermaid":
        return validate_mermaid(spec, max_characters=max_characters)
    stripped = _bounded(spec, max_characters=max_characters)
    try:
        parsed = json.loads(stripped)
    except ValueError as error:
        raise DiagramValidationError(
            DiagramInvalidReason.MALFORMED, f"chart specification is not valid JSON: {error}"
        ) from error
    if not isinstance(parsed, dict):
        raise DiagramValidationError(
            DiagramInvalidReason.MALFORMED, "chart specification must be a JSON object"
        )
    return validate_chart(parsed)


def _bounded(spec: str, *, max_characters: int) -> str:
    stripped = spec.strip()
    if not stripped:
        raise DiagramValidationError(
            DiagramInvalidReason.EMPTY, "a diagram specification must not be empty"
        )
    if len(stripped) > max_characters:
        raise DiagramValidationError(
            DiagramInvalidReason.TOO_LONG,
            f"the specification is {len(stripped)} characters, over the "
            f"{max_characters}-character bound",
        )
    return stripped


_MARKDOWN_LINE_ENDING: Final = re.compile(r"\r\n|\r|\n")


def markdown_lines(text: str) -> list[str]:
    """`text` split into the lines CommonMark numbers — which is what a token's `map` indexes.

    **Not `str.splitlines()`.** CommonMark ends a line at `\\n`, `\\r\\n` or `\\r` and nowhere
    else, while `splitlines()` also breaks on `\\x0b`, `\\x0c`, `\\x1c`–`\\x1e`, `\\x85`,
    `\\u2028` and `\\u2029`. Any of those inside an answer shifts every later line against the
    parser's own numbering, so a line read by number is the wrong line: measured 2026-10-23,
    a `\\u2028` in a paragraph above a diagram made a *closed* block read as unterminated
    (so a valid diagram exported as source) and an *unclosed* one read as closed (so a
    truncated diagram was drawn as the whole thing).
    """
    return _MARKDOWN_LINE_ENDING.split(text)


# ------------------------------------------------------------------ rendered output ---

RASTER_SCALE: Final = 2
"""Device pixels per CSS pixel in every PNG this module and its exporters produce.

Two, as a high-density screen draws: a chart laid out six inches wide on a page prints at
roughly 200 dpi, sharp on paper, while a large diagram's image stays a few hundred
kilobytes rather than several megabytes."""


@dataclass(frozen=True, slots=True)
class RenderedDiagram:
    """One diagram, drawn for an export to embed (§16.4.1).

    `media_type` says what `data` holds: SVG where the renderer drew vectors and the export
    can carry them, PNG otherwise. `width` and `height` are the diagram's layout size in CSS
    pixels; a PNG holds `RASTER_SCALE` times as many in each dimension.
    """

    data: bytes
    media_type: Literal["image/svg+xml", "image/png"]
    width: float
    height: float


def scale_to_fit(picture: RenderedDiagram, *, width: float, height: float) -> float:
    """How much to scale `picture` so it fits a `width` × `height` box (CSS pixels).

    Down as far as the box requires; up only as far as `RASTER_SCALE`, the resolution a PNG
    was drawn at, so a small diagram may fill more of a slide without blurring. One rule for
    every export that places a diagram in a fixed box, so a deck's PPTX and PDF agree.
    """
    return min(width / picture.width, height / picture.height, RASTER_SCALE)


# --------------------------------------------------------------------------- colors ---
#
# The backend's copy of `eulen-frontend` `docs/design/06-color.md`: the neutrals of §1.2 and the
# chart and diagram colors of §5. Every value here equals the spec's exactly, and a change is
# made in both places together; `tests/eulen/services/test_diagram_colors.py` measures each one
# against the floors the spec states. Nothing else in this repository spells a chart or
# diagram color.

Appearance = Literal["light", "dark", "light_more_contrast", "dark_more_contrast"]
"""The four appearances a client draws in (`06-color.md` §1.2): the device's color scheme,
and whether it asks for more contrast. Forced colors is not one of them — it overrides every
appearance with the system's own colors (`06-color.md` §4, rule 9)."""

ColorScheme = Literal["light", "dark"]
"""What a chart image can follow. An SVG shown as an image matches `prefers-color-scheme`, and
cannot be relied on to match `prefers-contrast`, so a chart carries one set of colors per scheme
(`06-color.md` §5)."""


@dataclass(frozen=True, slots=True)
class Neutrals:
    """One appearance's neutral tokens (`06-color.md` §1.2) — shades of Ivory's warm tone."""

    background: str
    fill: str
    hairline: str
    control: str
    text: str
    text_secondary: str


NEUTRALS: Final[Mapping[Appearance, Neutrals]] = MappingProxyType(
    {
        "light": Neutrals(
            background="#FAF9F7",
            fill="#EFECE8",
            hairline="#DEDCD8",
            control="#82807B",
            text="#1F1E1B",
            text_secondary="#5D5A56",
        ),
        "dark": Neutrals(
            background="#171613",
            fill="#242320",
            hairline="#302F2C",
            control="#7C7A75",
            text="#FAF9F7",
            text_secondary="#BAB7B2",
        ),
        "light_more_contrast": Neutrals(
            background="#FAF9F7",
            fill="#EAE8E3",
            hairline="#94928D",
            control="#54524E",
            text="#110F0C",
            text_secondary="#423F3B",
        ),
        "dark_more_contrast": Neutrals(
            background="#0A0907",
            fill="#1A1815",
            hairline="#74716C",
            control="#B3B1AB",
            text="#FAF9F7",
            text_secondary="#DCDAD6",
        ),
    }
)
"""`06-color.md` §1.2's neutral tokens: `color.background`, `color.fill`, `color.border.hairline`,
`color.border.control`, `color.text.primary` and `color.text.secondary`, in each appearance."""


@dataclass(frozen=True, slots=True)
class ChartColors:
    """One color scheme's chart colors (`06-color.md` §5.1–§5.2)."""

    series: tuple[str, ...]
    """The categorical slots, in their fixed order: Royal Blue first, because the chart is
    Eulen's own drawing. Every series past the last slot takes the slots again, with a texture
    (bars and slices) or a dash (lines) for each further round, so no two series look alike."""

    title: str
    label: str
    """Value-axis numbers, category labels and legend text."""

    gridline: str
    axis: str
    """The value axis and the zero line a bar grows from."""

    surface: str
    """The gap between slices, the ring around a line's markers, and the stripes of a texture —
    painted in the background color of the scheme's page, so on that page a gap reads as the page
    itself (on another, an export's white for one, it is a near match)."""


CHART_COLORS: Final[Mapping[ColorScheme, ChartColors]] = MappingProxyType(
    {
        "light": ChartColors(
            series=("#0035D0", "#D36495", "#521E8D", "#6189F0", "#7E2F80", "#9E76BB"),
            title=NEUTRALS["light"].text,
            # The more-contrast secondary text, in both light appearances: an image cannot see
            # the contrast preference, and the ordinary secondary text (6.52:1) is short of the
            # 7:1 floor that preference sets.
            label=NEUTRALS["light_more_contrast"].text_secondary,
            gridline=NEUTRALS["light"].hairline,
            axis=NEUTRALS["light"].control,
            surface=NEUTRALS["light"].background,
        ),
        "dark": ChartColors(
            series=("#4F90F5", "#C3518D", "#CD99FE", "#2663C9", "#D56FCB", "#7C5792"),
            title=NEUTRALS["dark"].text,
            label=NEUTRALS["dark"].text_secondary,
            gridline=NEUTRALS["dark"].hairline,
            axis=NEUTRALS["dark"].control,
            surface=NEUTRALS["dark"].background,
        ),
    }
)
"""`06-color.md` §5's chart colors. The series are the only values new to the spec; every other
role is a neutral token of §1.2."""

CHART_SLOTS: Final = len(CHART_COLORS["light"].series)


# --------------------------------------------------------------- chart SVG rendering ---

_CHART_WIDTH: Final = 640
_CHART_HEIGHT: Final = 400
_MARGIN: Final = 48
_LEGEND_ITEM_WIDTH: Final = 120
_LEGEND_ROW_HEIGHT: Final = 16
_AXIS_TICKS: Final = 4
_PIE_LEGEND_ITEM_WIDTH: Final = 140
_PIE_LEGEND_TOP: Final = _CHART_HEIGHT - _MARGIN + 8
_LEGEND_FONT_SIZE: Final = 11
"""The size a legend entry is set in, in CSS pixels — `font-size="11"` on every legend label."""

_LEGEND_TEXT_INDENT: Final = 14
"""Where a bar or pie legend entry's label starts, in CSS pixels from the entry's swatch: the
10-pixel swatch and the 4-pixel gap after it."""

_LINE_KEY_WIDTH: Final = 32
"""A line chart's legend key, in CSS pixels: the series' marker, then a stretch of its own line
dashed as the line is — long enough past the marker (22 pixels) to show a whole period of the
longest dash (16), so two series that share a slot have keys told apart by their dash."""

_LINE_TEXT_INDENT: Final = _LINE_KEY_WIDTH + 6

_BAR_GAP: Final = 2.0
"""The gap, in CSS pixels, between bars that would otherwise touch: the page shows through it,
so two neighbouring series never meet edge to edge (`06-color.md` §5.3)."""

_MARKERS_PER_SERIES: Final = 20
"""At most this many markers on one line, evenly spaced and always including its last point:
enough to name the line by its shape anywhere along it, without a 200-point series turning into
a solid band of markers."""

_DASHES: Final[tuple[str | None, ...]] = (None, "6 4", "2 3", "8 3 2 3")
"""A line's dash by the round its series is in: solid the first time the slots come round, then
dashed, dotted and dash-dotted — twenty series, the schema's most, all look different. Drawn
with butt caps (`_line_stroke`): a round cap adds the stroke's width to every dash, which
measured 2026-11-23 closed "2 3" into a chain of pills and "8 3 2 3" into a nearly solid line."""

_WRAP_SLOT: Final = 4
"""The slot a pie's last drawn slice takes when it would otherwise wear the same slot as the
first drawn slice it closes the ring beside (`_slice_marks`). The fifth slot is the one that
stays clear of both its neighbours when those are the sixth and the first slots, in both
schemes (`06-color.md` §5.3); where it is one of them, the next slot that is neither is taken."""

_TEXTURES: Final[tuple[str, ...]] = (
    "M0 8L8 0M-2 2L2 -2M6 10L10 6",
    "M0 0L8 8M-2 6L2 10M6 -2L10 2",
    "M0 8L8 0M-2 2L2 -2M6 10L10 6M0 0L8 8M-2 6L2 10M6 -2L10 2",
)
"""The stripes, in an 8-pixel tile, that mark a bar or slice whose series is past the first round
of slots: 45°, then 135°, then both — drawn in the surface color over the series' own color."""

_CHART_CLASS: Final = "eulen-chart"
"""The chart's root class. Every rule of its stylesheet is scoped under it, so a chart that ever
were placed inline could restyle nothing on the page around it."""

_FORCED_PATTERNS: Final = (
    '<pattern id="ec-f1" patternUnits="userSpaceOnUse" width="6" height="6">'
    '<rect class="pb" width="6" height="6" fill="none"/>'
    '<path class="ph" d="M0 6L6 0M-1.5 1.5L1.5 -1.5M4.5 7.5L7.5 4.5" fill="none" stroke="none" '
    'stroke-width="1.5"/></pattern>'
    '<pattern id="ec-f2" patternUnits="userSpaceOnUse" width="6" height="6">'
    '<rect class="pb" width="6" height="6" fill="none"/>'
    '<path class="ph" d="M0 0L6 6M-1.5 4.5L1.5 7.5M4.5 -1.5L7.5 1.5" fill="none" stroke="none" '
    'stroke-width="1.5"/></pattern>'
    '<pattern id="ec-f3" patternUnits="userSpaceOnUse" width="6" height="6">'
    '<rect class="pb" width="6" height="6" fill="none"/>'
    '<path class="ph" d="M0 6L6 0M-1.5 1.5L1.5 -1.5M4.5 7.5L7.5 4.5M0 0L6 6M-1.5 4.5L1.5 7.5'
    'M4.5 -1.5L7.5 1.5" fill="none" stroke="none" stroke-width="1"/></pattern>'
    '<pattern id="ec-f4" patternUnits="userSpaceOnUse" width="5" height="5">'
    '<rect class="pb" width="5" height="5" fill="none"/>'
    '<circle class="pd" cx="2.5" cy="2.5" r="1.25" fill="none"/></pattern>'
)
"""The patterns a bar, slice or swatch takes in forced colors, where every series is drawn in
the one system ink: the first slot solid, then 45° and 135° hatching, crosshatching and dots,
and the sixth slot an outline (set in the stylesheet). Unused, and invisible, in every other
mode."""

_ADVANCE_EM: Final = 0.62
"""A conservative average glyph advance, as a fraction of the font size.

Only ever used to decide where to *stop* a legend label, never to place text: the drawing names
a font stack and never loads a font file, so no exact measure exists here, and erring wide
leaves a label short rather than past the edge. 0.62 em is above the average lowercase advance
of Noto Sans (about 0.5 em) and above Noto Naskh Arabic's (about 0.45 em)."""

_WIDE_ADVANCE_EM: Final = 1.0
"""The advance assumed for a glyph that may be as wide as its em: capitals like `M` and `W`,
digits set wide, and every East Asian character."""

_WIDE_GLYPHS: Final = frozenset("MWmw@%#&")


_FONT_FAMILY: Final = "Noto Sans,Noto Naskh Arabic,sans-serif"
"""The faces `export/pdf_export.py`'s stylesheet sets a document's own text in, so a chart's
labels match the prose around them — and its Arabic is set in Noto Naskh rather than in
whatever face a bare `sans-serif` resolves to on the machine rendering it (DejaVu, on a CI
runner). Comma-separated with no spaces or quotes: WeasyPrint's SVG text splits the
attribute on commas and strips quotes but not whitespace, so `'Noto Naskh Arabic'` after
a space would name no installed face."""


def _escape(text: str) -> str:
    """`text` as SVG character data, or as an attribute value.

    An SVG is XML, so the text is made XML-safe first. `ChartSpec` bounds a label's *length*
    only, and measured 2026-10-23 an escaped `U+0001` in a category left the drawing ill-formed
    (`not well-formed (invalid token)`): WeasyPrint then dropped the image without failing the
    export, so a blank figure was embedded and the source fallback that exists for exactly this
    never ran.
    """
    return (
        xml_safe(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _is_wide(char: str) -> bool:
    """Whether a glyph may be as wide as its em at legend size."""
    return char in _WIDE_GLYPHS or unicodedata.east_asian_width(char) in ("W", "F")


def _text_width(text: str) -> float:
    """A conservative estimate of `text`'s width in CSS pixels at `_LEGEND_FONT_SIZE`.

    An estimate, and only ever used to decide where to *stop* a legend label — never to place
    text. The drawing names a font stack and loads no font file, so no exact measure exists
    here; erring wide leaves a label short rather than past the canvas edge."""
    return sum(
        _LEGEND_FONT_SIZE * (_WIDE_ADVANCE_EM if _is_wide(char) else _ADVANCE_EM) for char in text
    )


def _fitted_label(text: str, width: float) -> str:
    """`text` cut to fit `width` CSS pixels, ending in an ellipsis where it was cut.

    A legend entry wider than its column is unreadable and runs over its neighbour: measured
    2026-10-23, a 49-character category in the fourth pie column reached x = 742 on a
    640-pixel canvas, and an ordinary 40-character series name already overran its column by
    2 pixels. Cut rather than wrapped, because a legend is a key: a two-line entry misaligns
    with the row it names."""
    if _text_width(text) <= width:
        return text
    kept = text
    while kept and _text_width(f"{kept}…") > width:
        kept = kept[:-1]
    return f"{kept}…" if kept else ""


def _legend_columns(count: int, width: float, item_width: float) -> int:
    """How many legend items fit on one row: at least one, never more than there are."""
    return max(1, min(count, int(width // item_width)))


def _canvas_height(chart: ChartSpec) -> int:
    """The canvas, grown by any legend row that does not fit inside the base height.

    A legend that runs past the canvas is a series or a category a student cannot see, so the
    SVG grows rather than clipping — every export scales a chart to fit wherever it places it,
    so a taller drawing costs nothing.
    """
    if chart.kind == "pie":
        columns = _legend_columns(
            len(chart.categories), _CHART_WIDTH - 2 * _MARGIN, _PIE_LEGEND_ITEM_WIDTH
        )
        rows = math.ceil(len(chart.categories) / columns)
        return max(_CHART_HEIGHT, _PIE_LEGEND_TOP + rows * _LEGEND_ROW_HEIGHT + 4)
    columns = _legend_columns(
        len(chart.series), _CHART_WIDTH - 2 * _MARGIN - 20, _LEGEND_ITEM_WIDTH
    )
    rows = math.ceil(len(chart.series) / columns)
    return _CHART_HEIGHT + max(0, rows - 1) * _LEGEND_ROW_HEIGHT


def _format_number(value: float) -> str:
    """A value-axis tick label: an integer where it is one, brief otherwise."""
    if math.isfinite(value) and abs(value) < 1e15 and value == int(value):
        return str(int(value))
    return f"{value:.3g}"


def _chart_stylesheet() -> str:
    """The stylesheet a shown chart carries: its dark colors, and its forced colors.

    The light colors are the drawing's own presentation attributes, so a renderer that reads
    no stylesheet still draws the chart correctly in light, and every rule here overrides one
    of them. `prefers-color-scheme` is matched inside an SVG image (Chromium and Firefox take
    it from the embedding element's color scheme, WebKit from the device), and so is
    `forced-colors` (Chromium) — each measured with the setting emulated. In forced colors the
    chart paints its own ground in `Canvas`, because an image's system colors need not be the
    page's (measured in Chromium), and every series is told apart by its pattern or its
    marker's shape rather than by a color.
    """
    dark = CHART_COLORS["dark"]
    root = f".{_CHART_CLASS}"
    slots = range(CHART_SLOTS)
    dark_rules = (
        f"{root} .ct{{fill:{dark.title}}}"
        f"{root} .cl{{fill:{dark.label}}}"
        f"{root} .cg{{stroke:{dark.gridline}}}"
        f"{root} .ca{{stroke:{dark.axis}}}"
        f"{root} .ck{{stroke:{dark.surface}}}"
        + "".join(
            f"{root} .f{slot}{{fill:{colour}}}{root} .o{slot}{{stroke:{colour}}}"
            for slot, colour in enumerate(dark.series)
        )
    )
    forced_rules = (
        f"{root} .cb{{fill:Canvas}}"
        f"{root} .ct,{root} .cl{{fill:CanvasText}}"
        f"{root} .cg{{stroke:GrayText}}"
        f"{root} .ca{{stroke:CanvasText}}"
        f"{root} .ck{{stroke:Canvas}}"
        + ",".join(f"{root} .o{slot}" for slot in slots)
        + "{stroke:CanvasText}"
        f"{root} .f0,{root} .x0{{fill:CanvasText}}"
        + "".join(
            f"{root} .f{slot},{root} .x{slot}{{fill:url(#ec-f{slot})}}" for slot in slots[1:-1]
        )
        + f"{root} .f{slots[-1]},{root} .x{slots[-1]}"
        "{fill:Canvas;stroke:CanvasText;stroke-width:1.5px}"
        # After the slots, so a marker of the outlined slot keeps its ring in the page's color.
        f"{root} .cm{{fill:CanvasText;stroke:Canvas}}"
        f"{root} .pb{{fill:Canvas}}{root} .ph{{stroke:CanvasText}}{root} .pd{{fill:CanvasText}}"
    )
    return (
        f"@media (prefers-color-scheme: dark){{{dark_rules}}}"
        f"@media (forced-colors: active){{{forced_rules}}}"
    )


_CHART_STYLESHEET: Final = _chart_stylesheet()


def _series_mark(index: int) -> tuple[int, int]:
    """A series' slot and round: the color it wears, and how many times the slots had come
    round before it — 0 the first time, when it needs nothing but its color."""
    return index % CHART_SLOTS, index // CHART_SLOTS


def _slice_marks(values: Sequence[float]) -> list[tuple[int, int]]:
    """Every pie slice's slot and round, by its category — `_series_mark`, except that the last
    drawn slice never wears the slot of the first drawn slice it closes the ring beside, nor of
    the drawn slice before it (`_WRAP_SLOT`). A zero share draws no wedge, so it is nobody's
    neighbour: the rule is decided on the slices that are drawn (measured 2026-11-23, deciding it
    on the last index let a zero final share put the first slot's texture beside the first
    slot)."""
    marks = [_series_mark(index) for index in range(len(values))]
    drawn = [index for index, value in enumerate(values) if value > 0]
    if len(drawn) >= 2 and marks[drawn[-1]][0] == marks[drawn[0]][0]:
        taken = {marks[drawn[0]][0], marks[drawn[-2]][0]}
        slot = next(slot for slot in (_WRAP_SLOT, *range(CHART_SLOTS)) if slot not in taken)
        marks[drawn[-1]] = (slot, marks[drawn[-1]][1])
    return marks


def _texture(laps: int) -> int:
    """Which of `_TEXTURES` marks a bar or slice in round `laps` (1 and later)."""
    return (laps - 1) % len(_TEXTURES)


def _area_paint(slot: int, laps: int) -> tuple[str, str]:
    """The class and the light fill of a bar, slice or swatch: its slot's color the first time
    round, that color under a texture after."""
    if laps == 0:
        return f"f{slot}", CHART_COLORS["light"].series[slot]
    return f"x{slot}", f"url(#ec-t{_texture(laps)}-{slot})"


def _texture_patterns(chart: ChartSpec) -> str:
    """The texture patterns this chart's bars or slices use, defined once each."""
    if chart.kind == "line":
        return ""
    if chart.kind == "pie":
        marks = set(_slice_marks(chart.series[0].values))
    else:
        marks = {_series_mark(index) for index in range(len(chart.series))}
    light = CHART_COLORS["light"]
    used = sorted({(_texture(laps), slot) for slot, laps in marks if laps > 0})
    return "".join(
        f'<pattern id="ec-t{texture}-{slot}" patternUnits="userSpaceOnUse" width="8" height="8">'
        f'<rect class="f{slot}" width="8" height="8" fill="{light.series[slot]}"/>'
        f'<path class="ck" d="{_TEXTURES[texture]}" fill="none" stroke="{light.surface}" '
        f'stroke-width="1.5"/></pattern>'
        for texture, slot in used
    )


def _marker(slot: int, x: float, y: float) -> str:
    """A slot's marker shape centred on (x, y), as path data: circle, square, diamond, triangle,
    inverted triangle, plus — about nine pixels across, so a line is named by its shape in
    grayscale and in forced colors as well as by its color."""
    if slot == 0:
        return f"M{x - 4.5:.1f} {y:.1f}a4.5 4.5 0 1 0 9 0a4.5 4.5 0 1 0 -9 0Z"
    if slot == 1:
        return f"M{x - 4:.1f} {y - 4:.1f}h8v8h-8Z"
    if slot == 2:
        return f"M{x:.1f} {y - 5.5:.1f}l5.5 5.5l-5.5 5.5l-5.5 -5.5Z"
    if slot == 3:
        return f"M{x:.1f} {y - 5:.1f}l5 9h-10Z"
    if slot == 4:
        return f"M{x:.1f} {y + 5:.1f}l5 -9h-10Z"
    return f"M{x - 1.75:.1f} {y - 5:.1f}h3.5v3.25h3.25v3.5h-3.25v3.25h-3.5v-3.25h-3.25v-3.5h3.25Z"


def _marker_indices(count: int) -> list[int]:
    """Which points of a line carry a marker: every one, up to `_MARKERS_PER_SERIES`; past
    that, that many spread evenly from the first point to the last."""
    if count <= _MARKERS_PER_SERIES:
        return list(range(count))
    last = count - 1
    steps = _MARKERS_PER_SERIES - 1
    return sorted({round(step * last / steps) for step in range(_MARKERS_PER_SERIES)})


def _line_stroke(laps: int) -> str:
    """A line's cap and dash for its round: a round cap on a solid line, and a butt cap with its
    round's dash otherwise, so every dash and gap is drawn the length `_DASHES` gives it."""
    dash = _DASHES[laps % len(_DASHES)]
    if dash is None:
        return ' stroke-linecap="round"'
    return f' stroke-linecap="butt" stroke-dasharray="{dash}"'


def _chart_svg(chart: ChartSpec, *, adaptive: bool) -> bytes:
    """The chart's SVG. `adaptive` adds the stylesheet that follows the viewer's appearance,
    the forced-colors patterns and the ground forced colors paints; without it the drawing is
    the light palette alone, which is what an export embeds."""
    body, height = _render_pie(chart) if chart.kind == "pie" else _render_cartesian(chart)
    # The stylesheet names every forced-colors pattern, so every shown chart defines them — a
    # line chart too, though its markers are drawn solid.
    defs = _texture_patterns(chart) + (_FORCED_PATTERNS if adaptive else "")
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" class="{_CHART_CLASS}" '
        f'width="{_CHART_WIDTH}" height="{height}" viewBox="0 0 {_CHART_WIDTH} {height}">'
        + (f"<style>{_CHART_STYLESHEET}</style>" if adaptive else "")
        + (f"<defs>{defs}</defs>" if defs else "")
        + ('<rect class="cb" width="100%" height="100%" fill="none"/>' if adaptive else "")
        + f'<text class="ct" fill="{CHART_COLORS["light"].title}" x="{_CHART_WIDTH / 2}" y="24" '
        f'text-anchor="middle" font-family="{_FONT_FAMILY}" font-size="16" font-weight="bold">'
        f"{_escape(chart.title)}</text>"
        f"{body}</svg>"
    )
    return svg.encode("utf-8")


def render_chart_svg(chart: ChartSpec) -> bytes:
    """Render a validated chart to SVG for a client to show — bar, line or pie, in bounded pure
    Python, in Eulen's chart colors and following the viewer's appearance (`_chart_stylesheet`).

    Simple deliberately: §16.4.1 names a *constrained* schema, and a hand-drawn chart of
    labelled categories and one or a few series is what that schema actually describes.
    Nothing here reads a font file or shells out; every glyph is the viewer's own,
    exactly as any other inline SVG text element is. The ground is transparent: the page the
    chart is shown on is its background.
    """
    return _chart_svg(chart, adaptive=True)


def render_chart(chart: ChartSpec) -> RenderedDiagram:
    """A validated chart as an export embeds it, with its layout size: the drawing
    `render_chart_svg` makes, in the light palette alone. An export is a document to print or
    share, so it does not follow the appearance of whoever made it (`06-color.md` §5.5)."""
    return RenderedDiagram(
        data=_chart_svg(chart, adaptive=False),
        media_type="image/svg+xml",
        width=_CHART_WIDTH,
        height=_canvas_height(chart),
    )


def _render_cartesian(chart: ChartSpec) -> tuple[str, int]:
    height = _canvas_height(chart)
    plot_left = _MARGIN + 20
    plot_right = _CHART_WIDTH - _MARGIN
    plot_top = _MARGIN
    plot_bottom = _CHART_HEIGHT - _MARGIN
    plot_width = plot_right - plot_left
    plot_height = plot_bottom - plot_top

    all_values = [value for series in chart.series for value in series.values]
    # A Cartesian value axis has to contain zero, because a bar's length is a magnitude
    # measured from it. Half of that rule was already here — `min(0.0, ...)` pins the floor —
    # and the ceiling was left at the data's own maximum, so an all-negative chart put zero
    # off the top of the plot and every bar was drawn from a baseline that was not zero.
    # `ChartSpec` holds at least one series of at least one value, so `all_values` is never empty.
    maximum = max(0.0, *all_values)
    minimum = min(0.0, *all_values)
    span = maximum - minimum
    if not math.isfinite(span) or span == 0.0:
        # `1e308 - (-1e308)` overflows to infinity — a span no coordinate can divide by.
        span = 1.0

    def y_of(value: float) -> float:
        position = (value - minimum) / span
        # Clamped, so a value whose span overflowed still lands on the plot rather than at a
        # coordinate — `nan` or `inf` — no SVG renderer can draw.
        position = min(max(position, 0.0), 1.0) if math.isfinite(position) else 0.0
        return plot_bottom - position * plot_height

    light = CHART_COLORS["light"]
    parts: list[str] = []
    # The value axis: gridlines and their labels, drawn first so they sit behind the data.
    for step in range(_AXIS_TICKS + 1):
        value = minimum + span * step / _AXIS_TICKS
        y = y_of(value)
        parts.append(
            f'<line x1="{plot_left}" y1="{y:.1f}" x2="{plot_right}" y2="{y:.1f}" '
            f'class="cg" stroke="{light.gridline}" stroke-width="1"/>'
        )
        parts.append(
            f'<text class="cl" fill="{light.label}" x="{plot_left - 6}" y="{y + 3:.1f}" '
            f'text-anchor="end" font-family="{_FONT_FAMILY}" font-size="10">'
            f"{_escape(_format_number(value))}</text>"
        )
    parts.append(
        # The value axis's own rule, which for a Cartesian chart is the zero line rather than
        # the bottom edge of the plot: where the data has no negatives the two coincide and
        # this is unchanged, and where it has, zero is where a bar grows from or hangs from.
        f'<line x1="{plot_left}" y1="{y_of(0.0):.1f}" x2="{plot_right}" y2="{y_of(0.0):.1f}" '
        f'class="ca" stroke="{light.axis}" stroke-width="1"/>'
    )
    parts.append(
        f'<line x1="{plot_left}" y1="{plot_top}" x2="{plot_left}" y2="{plot_bottom}" '
        f'class="ca" stroke="{light.axis}" stroke-width="1"/>'
    )

    category_count = len(chart.categories)
    slot_width = plot_width / category_count

    for index, label in enumerate(chart.categories):
        x = plot_left + slot_width * (index + 0.5)
        parts.append(
            f'<text class="cl" fill="{light.label}" x="{x:.1f}" y="{plot_bottom + 16}" '
            f'text-anchor="middle" font-family="{_FONT_FAMILY}" font-size="11">'
            f"{_escape(label)}</text>"
        )

    if chart.kind == "bar":
        series_count = len(chart.series)
        bar_group_width = slot_width * 0.7
        bar_width = bar_group_width / series_count
        # Neighbouring bars are inset from each other by the surface gap — where a bar is wide
        # enough to keep a visible body after it.
        inset = _BAR_GAP / 2 if bar_width > 2 * _BAR_GAP else 0.0
        # A bar's length is its value's magnitude, so it is measured from the zero line and
        # not from the bottom of the plot. Measured from the plot bottom, a zero drew a bar,
        # a negative drew nothing, and a positive drew its own value *plus* whatever the
        # negative part of the domain sat underneath it — every magnitude on a mixed-sign
        # chart was wrong by the same amount.
        baseline = y_of(0.0)
        for series_index, series in enumerate(chart.series):
            paint, fill = _area_paint(*_series_mark(series_index))
            for category_index, value in enumerate(series.values):
                x = (
                    plot_left
                    + slot_width * category_index
                    + slot_width * 0.15
                    + bar_width * series_index
                )
                y = y_of(value)
                top = min(y, baseline)
                bar_height = abs(y - baseline)
                parts.append(
                    f'<rect x="{x + inset:.1f}" y="{top:.1f}" width="{bar_width - 2 * inset:.1f}" '
                    f'height="{bar_height:.1f}" class="{paint}" fill="{fill}"/>'
                )
    else:  # line
        for series_index, series in enumerate(chart.series):
            slot, laps = _series_mark(series_index)
            colour = light.series[slot]
            xy = [
                (plot_left + slot_width * (index + 0.5), y_of(value))
                for index, value in enumerate(series.values)
            ]
            points = " ".join(f"{x:.1f},{y:.1f}" for x, y in xy)
            parts.append(
                f'<polyline points="{points}" class="o{slot}" fill="none" stroke="{colour}" '
                f'stroke-width="2" stroke-linejoin="round"{_line_stroke(laps)}/>'
            )
            markers = "".join(_marker(slot, *xy[index]) for index in _marker_indices(len(xy)))
            parts.append(
                f'<path class="f{slot} ck cm" d="{markers}" fill="{colour}" '
                f'stroke="{light.surface}" stroke-width="1.5"/>'
            )

    parts.append(_cartesian_legend(chart, plot_left, plot_width, plot_bottom))
    return "".join(parts), height


def _cartesian_legend(
    chart: ChartSpec, plot_left: float, plot_width: float, plot_bottom: float
) -> str:
    """The series legend, wrapped so every entry stays on the canvas.

    Row 0 sits in the top margin; any further row drops below the category labels, into the
    band `_canvas_height` grew for it. Unbounded horizontal spacing put a fifth series off the
    right edge, where no viewer could read it.

    A bar chart's key is a swatch painted as its bars are; a line chart's is its marker followed
    by a stretch of the line itself, dashed as it is.
    """
    light = CHART_COLORS["light"]
    line = chart.kind == "line"
    indent = _LINE_TEXT_INDENT if line else _LEGEND_TEXT_INDENT
    columns = _legend_columns(len(chart.series), plot_width, _LEGEND_ITEM_WIDTH)
    label_width = _LEGEND_ITEM_WIDTH - indent
    parts: list[str] = []
    for series_index, series in enumerate(chart.series):
        slot, laps = _series_mark(series_index)
        column = series_index % columns
        row = series_index // columns
        legend_x = plot_left + column * _LEGEND_ITEM_WIDTH
        legend_y = _MARGIN - 8 if row == 0 else plot_bottom + 28 + (row - 1) * _LEGEND_ROW_HEIGHT
        if line:
            key_y = legend_y - 5
            parts.append(
                f'<line x1="{legend_x:.1f}" y1="{key_y:.1f}" x2="{legend_x + _LINE_KEY_WIDTH:.1f}" '
                f'y2="{key_y:.1f}" class="o{slot}" stroke="{light.series[slot]}" stroke-width="2"'
                f"{_line_stroke(laps)}/>"
            )
            # At the key's start, so the rest of the key shows the dash whole.
            marker = _marker(slot, legend_x + 5, key_y)
            parts.append(
                f'<path class="f{slot} ck cm" d="{marker}" fill="{light.series[slot]}" '
                f'stroke="{light.surface}" stroke-width="1.5"/>'
            )
        else:
            paint, fill = _area_paint(slot, laps)
            parts.append(
                f'<rect x="{legend_x:.1f}" y="{legend_y - 10:.1f}" width="10" height="10" '
                f'class="{paint}" fill="{fill}"/>'
            )
        parts.append(
            f'<text class="cl" fill="{light.label}" x="{legend_x + indent:.1f}" '
            f'y="{legend_y - 1:.1f}" font-family="{_FONT_FAMILY}" font-size="{_LEGEND_FONT_SIZE}">'
            f"{_escape(_fitted_label(series.name, label_width))}</text>"
        )
    return "".join(parts)


def _render_pie(chart: ChartSpec) -> tuple[str, int]:
    height = _canvas_height(chart)
    centre_x = _CHART_WIDTH / 2
    centre_y = _CHART_HEIGHT / 2 + 10
    radius = min(_CHART_WIDTH, _CHART_HEIGHT) / 2 - _MARGIN - 20

    values = chart.series[0].values
    # No `or 1.0` guard: `ChartSpec` refuses a set whose total is zero or not finite, so a
    # validated pie's total is a finite positive number by construction.
    total = sum(values)
    marks = _slice_marks(values)
    light = CHART_COLORS["light"]
    parts: list[str] = []
    angle = -math.pi / 2
    for index, value in enumerate(values):
        sweep = (value / total) * 2 * math.pi
        paint, fill = _area_paint(*marks[index])
        # `ChartSpec` holds one value per category, so every share has its label.
        label = chart.categories[index]
        if sweep <= 0.0:
            # A zero share has no wedge; drawing one is a degenerate path that renders nothing.
            continue
        if sweep >= 2 * math.pi - 1e-9:
            # A single slice covers the whole circle, and a 360° arc's start and end points
            # coincide — which SVG draws as nothing — so a full pie is a circle.
            parts.append(
                f'<circle cx="{centre_x:.1f}" cy="{centre_y:.1f}" r="{radius:.1f}" '
                f'class="{paint}" fill="{fill}"><title>{_escape(label)}</title></circle>'
            )
            break
        end_angle = angle + sweep
        x1 = centre_x + radius * math.cos(angle)
        y1 = centre_y + radius * math.sin(angle)
        x2 = centre_x + radius * math.cos(end_angle)
        y2 = centre_y + radius * math.sin(end_angle)
        large_arc = 1 if sweep > math.pi else 0
        # Outlined in the surface color: the two-pixel gap between neighbouring slices.
        parts.append(
            f'<path d="M {centre_x:.1f} {centre_y:.1f} L {x1:.1f} {y1:.1f} '
            f'A {radius:.1f} {radius:.1f} 0 {large_arc} 1 {x2:.1f} {y2:.1f} Z" '
            f'class="{paint} ck" fill="{fill}" stroke="{light.surface}" stroke-width="2" '
            f'stroke-linejoin="round"><title>{_escape(label)}</title></path>'
        )
        angle = end_angle

    columns = _legend_columns(
        len(chart.categories), _CHART_WIDTH - 2 * _MARGIN, _PIE_LEGEND_ITEM_WIDTH
    )
    label_width = _PIE_LEGEND_ITEM_WIDTH - _LEGEND_TEXT_INDENT
    for index, label in enumerate(chart.categories):
        paint, fill = _area_paint(*marks[index])
        legend_x = _MARGIN + (index % columns) * _PIE_LEGEND_ITEM_WIDTH
        row = index // columns
        legend_y = _PIE_LEGEND_TOP + row * _LEGEND_ROW_HEIGHT
        parts.append(
            f'<rect x="{legend_x}" y="{legend_y}" width="10" height="10" '
            f'class="{paint}" fill="{fill}"/>'
        )
        parts.append(
            f'<text class="cl" fill="{light.label}" x="{legend_x + _LEGEND_TEXT_INDENT}" '
            f'y="{legend_y + 9}" font-family="{_FONT_FAMILY}" font-size="{_LEGEND_FONT_SIZE}">'
            f"{_escape(_fitted_label(label, label_width))}</text>"
        )
    return "".join(parts), height


# -------------------------------------------------------- diagrams in written answers ---

FENCE_LANGUAGES: Final[dict[str, DiagramFormat]] = {"mermaid": "mermaid", "chart": "chart"}
"""A fenced code block's language, as an answer marks a diagram (`eulen/inference/prompt.py`
tells the model so). Matched on the info string's first word, case-insensitively — the rule
every client applies too, published by `GET /v1/capabilities/diagrams`."""

_MARKDOWN: Final = MarkdownIt("commonmark")
"""CommonMark, as `export/message_content.py` reads a report — one parser for what is shown
and what is exported, so the two can never disagree about which blocks are diagrams."""


def fence_format(info: str) -> DiagramFormat | None:
    """The diagram format a fenced block's info string names, or `None` for ordinary code."""
    words = info.split()
    return FENCE_LANGUAGES.get(words[0].lower()) if words else None


_FENCE_OPENING: Final = re.compile(r"^(?P<prefix>(?:[ \t]*>[ \t]?)*[^`~]*?)(?P<fence>`{3,}|~{3,})")
"""The container prefix and fence run at the start of a fenced block's opening line — any
blockquote markers, then whatever indentation or list marker precedes the run."""


def fence_closed(token: Token, lines: Sequence[str]) -> bool:
    """Whether a fenced block has its closing fence — or ran to the end of the text.

    CommonMark closes an unclosed fence at the end of the document, so an answer stopped
    mid-diagram parses as a diagram whose specification simply ends early. A truncated
    flowchart can still draw — as the wrong diagram — so it is recognised here instead:
    `markdown-it` ends a closed block's line range on its closing fence, and an unclosed
    one's on its last line of content.

    **The indentation is bounded, and that is the whole point.** A closing fence may be
    indented at most three spaces past its container, so a line that is a fence run indented
    any further is still fence *content*. Measured 2026-10-23, the unbounded pattern this
    replaces (`[\\s>]*` before the run) read six-space `      ``` ` as the close of a block
    opened at two spaces: the block ended, it was reported complete, and a truncated diagram
    was drawn and exported as if it were the whole thing.
    """
    if token.map is None or not token.markup:
        return False
    start, end = token.map
    if end - 1 <= start or end > len(lines):
        return False
    opening = _FENCE_OPENING.match(lines[start])
    if opening is None:
        return False
    # A `str`, stated: typeshed types `Match.group` (and `Match[...]`) as `str | Any`, and a
    # receiver carrying `Any` makes `tools/unused_code` treat the *name* `.count` as reached
    # for every class in the project — which retired a real allowance elsewhere and failed the
    # lint gate on 2026-10-23. `lines[start]` is the opening line and the group is a `str`.
    prefix: str = opening["prefix"]
    quotes = prefix.count(">")
    indent = len(prefix) - len(prefix.rstrip())
    closing = re.compile(
        rf"(?:[ \t]*>[ \t]?){{{quotes}}}[ \t]{{0,{indent + 3}}}"
        rf"{re.escape(token.markup[0])}{{{len(token.markup)},}}[ \t]*"
    )
    return closing.fullmatch(lines[end - 1]) is not None


@dataclass(frozen=True, slots=True)
class FencedDiagram:
    """One diagram block in an answer's text, in document order."""

    format: DiagramFormat
    spec: str
    complete: bool


def fenced_diagrams(markdown: str) -> tuple[FencedDiagram, ...]:
    """Every block in `markdown` fenced as a diagram, in order, whether or not it validates."""
    lines = markdown_lines(markdown)
    found: list[FencedDiagram] = []
    for token in _MARKDOWN.parse(markdown):
        if token.type != "fence":
            continue
        diagram_format = fence_format(token.info)
        if diagram_format is not None:
            found.append(
                FencedDiagram(
                    format=diagram_format,
                    spec=token.content,
                    complete=fence_closed(token, lines),
                )
            )
    return tuple(found)


class InlineDiagram(BaseModel):
    """One diagram inside an answer's text, as a client learns whether to draw it (§16.4.1).

    **The text carries the specification; this says whether it may be drawn.** A client
    draws the `ordinal`-th diagram block of the answer — counting only blocks fenced as
    `mermaid` or `chart` — when its `status` is `valid`, and shows its source as ordinary
    code otherwise. So a specification that failed validation reaches a student as text and
    never as a drawing, which is §16.4.1's server-side guarantee for chat, where the text
    has already streamed by the time the whole answer can be judged.
    """

    model_config = ConfigDict(frozen=True)

    ordinal: int
    """Position among the answer's diagram blocks, from 0."""

    format: DiagramFormat
    status: Literal["valid", "invalid", "incomplete"]
    """`incomplete`: the answer ended — stopped, or cut short — before the block closed."""

    reason: DiagramInvalidReason | None = None
    """Why an `invalid` block failed; `None` otherwise."""

    svg: str | None = None
    """A valid chart as the SVG `render_chart_svg` draws — the drawing every export embeds, in
    colors that follow the viewer's appearance where an export's stay light. Display it as an
    image (`<img>` with a `data:` URL), never as inline markup, on a page that declares
    `color-scheme: light dark`: the image takes its color scheme from there. `None` for
    Mermaid, which the client draws with `MERMAID_VERSION` and `MERMAID_APPEARANCES`."""


MAX_ANSWER_SVG_CHARACTERS: Final = 2_000_000
"""How much drawn chart SVG one answer's diagrams may carry between them.

A single chart is bounded by its own schema — 200 categories by 20 series — but nothing
bounded their *sum*, so every diagram in a long answer drew at full size: measured
2026-10-23, ten maximal charts turned a 40-kilobyte answer into 2.6 megabytes of SVG in one
response. This holds the drawn payload to the same order as
`eulen.chat.schemas.MAX_MESSAGE_CHARACTERS`, the bound on the text that produced it. A chart
that would cross it is described as `too_large` and shown as its source — the same
degradation an invalid specification gets, and one a client needs no new behaviour for.

**[DECIDED — founders, 2026-10-24]**: this ceiling is retained, the constant stays `Final` and
independent of `document_content_max_bytes` — the two bound different resources — and
degradation stays greedy in fence order, with a refused chart carrying no charge against the
budget. Recorded as §32.102 in `EULEN_BACKEND_ARCHITECTURE.md`, together with the conditions
under which a founder would revisit it."""


def inline_diagrams(markdown: str, *, max_characters: int) -> tuple[InlineDiagram, ...]:
    """Every diagram block in an answer, validated, with each valid chart drawn."""
    described: list[InlineDiagram] = []
    drawn_characters = 0
    for ordinal, fenced in enumerate(fenced_diagrams(markdown)):
        if not fenced.complete:
            described.append(
                InlineDiagram(ordinal=ordinal, format=fenced.format, status="incomplete")
            )
            continue
        try:
            spec = validate(fenced.format, fenced.spec, max_characters=max_characters)
        except DiagramValidationError as error:
            described.append(
                InlineDiagram(
                    ordinal=ordinal, format=fenced.format, status="invalid", reason=error.reason
                )
            )
            continue
        if not isinstance(spec, ChartSpec):
            described.append(InlineDiagram(ordinal=ordinal, format=fenced.format, status="valid"))
            continue
        svg = render_chart_svg(spec).decode("utf-8")
        if drawn_characters + len(svg) > MAX_ANSWER_SVG_CHARACTERS:
            described.append(
                InlineDiagram(
                    ordinal=ordinal,
                    format=fenced.format,
                    status="invalid",
                    reason=DiagramInvalidReason.TOO_LARGE,
                )
            )
            continue
        drawn_characters += len(svg)
        described.append(
            InlineDiagram(ordinal=ordinal, format=fenced.format, status="valid", svg=svg)
        )
    return tuple(described)


# ---------------------------------------------------------------- Mermaid rendering ---

MERMAID_VERSION: Final = "11.17.2"
"""The one Mermaid release every renderer of a Eulen diagram runs — this module's, and every
client's (`GET /v1/capabilities/diagrams`).

Pinned exactly, because what a diagram looks like is decided by this number: a student who
sees a diagram in chat and then exports it must get the same drawing. 11 is the line Mermaid
maintains beside 12.0.0 (2026-09-10), which re-lays out and recolours existing flowcharts,
class and ER diagrams by default; moving to 12 is a deliberate change of how students'
diagrams look, made here — with the vendored file, both hashes and the clients' pin — never
something a dependency range or a CDN decides."""

MERMAID_NPM_INTEGRITY: Final = (
    "sha512-V6K3C8EBdEsPFZXSKMJe6ppQOENxuHARr9GvHX4hh47lAbhMRD9qf4oEK7L"
    "oaRQxULMa80/qt5gHO73aCleBBg=="
)
"""npm's published integrity for the `mermaid@11.17.2` tarball — what a client's lockfile
records for the same release, so a client's build can prove it bundles exactly this one."""

MERMAID_SCRIPT_INTEGRITY: Final = (
    "sha384-EOXBFmc3gx5mb+vn0vPvvGqACToJD24hhacX5Yx+8NUUQrHIle/Qi5Bg9o3zKwW2"
)
"""Subresource Integrity of `assets/mermaid.min.js`, byte-identical to `dist/mermaid.min.js`
in that tarball (verified 2026-09-27). `mermaid_script` refuses a file that does not match."""

_MERMAID_FONT_FAMILY: Final = '"Noto Sans", "Noto Naskh Arabic", sans-serif'

_MERMAID_FORCED_COLORS: Final = (
    "@media (forced-colors: active){"
    "rect,polygon,circle,ellipse,.node path,.cluster path"
    "{fill:Canvas !important;stroke:CanvasText !important}"
    "path,line,polyline{stroke:CanvasText !important}"
    "text,tspan{fill:CanvasText !important;stroke:none !important}"
    "marker path,marker circle{fill:CanvasText !important}"
    "marker.aggregation path,marker.extension path,marker.er path{fill:none !important}"
    "marker.er circle,marker.lollipop circle{fill:Canvas !important}"
    ".sequenceNumber{fill:Canvas !important}"
    "}"
)
"""What every appearance's Mermaid drawing does in forced colors (`06-color.md` §5.4): shapes
take the page's `Canvas` with a `CanvasText` outline, every line and every word `CanvasText`,
solid arrowheads `CanvasText` and hollow ones stay hollow. Needed because forced colors repaint
an inline SVG's HTML labels but none of its fills and strokes (measured in Chromium), which
left a label in the system's colors on a node in Eulen's. Mermaid scopes it to the one diagram,
and its `!important` outranks the colors Mermaid writes inline — except where Mermaid's own
inline style is `!important` too, which is a class diagram's note: that box keeps its
appearance's note colors, and its text, an HTML label, still takes the system's."""


def _mermaid_initialize(appearance: Appearance) -> dict[str, object]:
    """`mermaid.initialize`'s argument for one appearance: Mermaid's `base` theme (the one it
    lets a caller recolor) with every color it draws one of `06-color.md`'s neutrals (§5.4).

    Nodes and boxes are filled with `color.fill`, outlined with `color.border.control` and
    lettered with `color.text.primary`; edges, messages and arrowheads are
    `color.text.secondary`; clusters, notes and label grounds are `color.background`. No
    variable is left for Mermaid to derive, because what it derives is a new hue."""
    tokens = NEUTRALS[appearance]
    return {
        "startOnLoad": False,
        "securityLevel": "strict",
        "suppressErrorRendering": True,
        "theme": "base",
        "fontFamily": _MERMAID_FONT_FAMILY,
        "themeVariables": {
            "darkMode": appearance in ("dark", "dark_more_contrast"),
            "background": tokens.background,
            "fontFamily": _MERMAID_FONT_FAMILY,
            "primaryColor": tokens.fill,
            "primaryTextColor": tokens.text,
            "primaryBorderColor": tokens.control,
            "secondaryColor": tokens.fill,
            "secondaryTextColor": tokens.text,
            "secondaryBorderColor": tokens.control,
            "tertiaryColor": tokens.background,
            "tertiaryTextColor": tokens.text,
            "tertiaryBorderColor": tokens.control,
            "mainBkg": tokens.fill,
            "nodeBorder": tokens.control,
            "nodeTextColor": tokens.text,
            "textColor": tokens.text,
            "titleColor": tokens.text,
            "classText": tokens.text,
            "lineColor": tokens.text_secondary,
            "defaultLinkColor": tokens.text_secondary,
            "edgeLabelBackground": tokens.background,
            "clusterBkg": tokens.background,
            "clusterBorder": tokens.control,
            "noteBkgColor": tokens.background,
            "noteTextColor": tokens.text,
            "noteBorderColor": tokens.control,
            "actorBkg": tokens.fill,
            "actorBorder": tokens.control,
            "actorTextColor": tokens.text,
            "actorLineColor": tokens.control,
            "signalColor": tokens.text_secondary,
            "signalTextColor": tokens.text,
            "labelBoxBkgColor": tokens.fill,
            "labelBoxBorderColor": tokens.control,
            "labelTextColor": tokens.text,
            "loopTextColor": tokens.text,
            "activationBkgColor": tokens.fill,
            "activationBorderColor": tokens.control,
            "sequenceNumberColor": tokens.background,
            "rowOdd": tokens.background,
            "rowEven": tokens.fill,
        },
        # An entity-relationship diagram's "zero" rings are filled white by Mermaid itself, not
        # by any theme variable: hollow, they take the page's own color.
        "themeCSS": f"marker.er circle{{fill:{tokens.background}}}{_MERMAID_FORCED_COLORS}",
    }


MERMAID_APPEARANCES: Final[Mapping[Appearance, dict[str, object]]] = MappingProxyType(
    {appearance: _mermaid_initialize(appearance) for appearance in get_args(Appearance)}
)
"""`mermaid.initialize`'s argument in each appearance, for every client
(`GET /v1/capabilities/diagrams`). A client draws inline, where the page's own media queries
reach, so it initialises with the entry for the appearance it is in — `prefers-color-scheme`,
and `prefers-contrast: more` — and draws again when that changes; forced colors needs no entry
of its own (`_MERMAID_FORCED_COLORS`)."""

MERMAID_CONFIG: Final[dict[str, object]] = MERMAID_APPEARANCES["light"]
"""`mermaid.initialize`'s argument for an export — the light appearance's, because an export is
a document to print or share (`06-color.md` §5.5) — and the one a client that follows no
appearance passes.

`strict` sanitises every label and disables interactivity — defence in depth behind
`_DISALLOWED_PATTERN`. The theme and the typeface are stated rather than left to defaults,
because Mermaid's default face is Trebuchet MS: present on a student's laptop, absent from
the rendering browser, so the two drawings would differ. Noto is what the export stack
already sets a document in (`export/pdf_export.py`), carries Arabic, and is installed on the
rendering browser (`deploy/diagram-browser/Dockerfile`); a client loads the same two faces.

**The bundled sanitiser is older than its advisories, and none of them is reachable through
this configuration.** `mermaid@11.17.2` bundles DOMPurify 3.4.12; five advisories cover that
release (GHSA-cg2g-xh64-v4q7, GHSA-mrv2-3pqr-j5jr, GHSA-c6gr-qvv4-5v3f, GHSA-6688-9rhm-gjv2,
GHSA-55q2-fjhq-7xh7), and 3.4.17 is the first published outside every one of their ranges. No
Mermaid release bundles it: 11.17.2 is the newest 11.x (2026-08-25), and 12.2.0 — published
2026-10-13, the day after 3.4.17 — still ships 3.4.12 in its `dist/mermaid.min.js` (verified
2026-10-24). Each of the five needs something the *caller* supplies: `IN_PLACE`,
`SAFE_FOR_TEMPLATES` or `PARSER_MEDIA_TYPE`, two of them only in combination with a
node-removing `afterSanitize` hook. Mermaid supplies none — its call sites (`removeScript`,
`sanitizeText`, the hover tooltip) pass `DOMPurify.sanitize` no options at all, or
`{FORBID_TAGS: ["style"]}`, and this configuration adds no `dompurifyConfig`, asserted by
`tests/eulen/services/test_diagrams.py`. The exposure is theoretical for this renderer and
for a client drawing with the same release.

**Decided 2026-10-24: retain 3.4.12.** Both ways out cost more than the residual risk. Moving
to 12.x re-lays out every student's diagrams (`MERMAID_VERSION`), and patching this bundle
would fork the release clients pin and break the byte-identity both integrity constants exist
to prove. Revisit if a Mermaid release bundles 3.4.17 or later — the bump is then a
`MERMAID_VERSION` change with both constants — or if any release starts passing one of those
options."""

_MERMAID_SCRIPT: Final = resources.files("eulen.services").joinpath("assets", "mermaid.min.js")


@functools.cache
def mermaid_script() -> str:
    """The vendored Mermaid build, checked against `MERMAID_SCRIPT_INTEGRITY`.

    **Vendored rather than fetched.** The rendering browser is handed these bytes, so a
    render needs no route to the internet, no CDN's availability and no trust in one — and
    the bytes that draw a diagram are the bytes this repository reviewed. Checked on first
    use, so a file altered on disk fails loudly rather than drawing with something else.
    """
    data = _MERMAID_SCRIPT.read_bytes()
    digest = "sha384-" + base64.b64encode(hashlib.sha384(data).digest()).decode("ascii")
    if digest != MERMAID_SCRIPT_INTEGRITY:
        raise RuntimeError(
            f"the vendored Mermaid build is not {MERMAID_VERSION}: its integrity is {digest}"
        )
    return data.decode("utf-8")


_MERMAID_PAGE: Final = (
    '<!doctype html><html><head><meta charset="utf-8">'
    "<style>:root { color-scheme: light; } html, body { margin: 0; background: transparent; }"
    "</style></head>"
    '<body><div id="diagram"></div></body></html>'
)
"""The page every render draws in. It carries no specification: a diagram reaches Mermaid as
an argument to `_DRAW`, serialised by the browser protocol as data, so nothing a student or
a model wrote is ever parsed as this page's markup or script. Its ground is transparent, and so
is the picture captured from it, so the document an export embeds it in is its background."""

_INITIALISE: Final = "config => mermaid.initialize(config)"

_DRAW: Final = """async ([id, text]) => {
  const { svg } = await mermaid.render(id, text);
  const host = document.getElementById('diagram');
  host.innerHTML = svg;
  const drawn = host.querySelector('svg');
  const box = drawn.viewBox.baseVal;
  drawn.setAttribute('width', box.width);
  drawn.setAttribute('height', box.height);
  drawn.style.maxWidth = 'none';
  return [box.width, box.height];
}"""
"""Draw one specification into `#diagram` at its natural size, returning that size.

Mermaid sizes its SVG to its container (`width="100%"`), which would shrink a wide
diagram to the browser's viewport before it is captured; pinning it to its own `viewBox`
keeps every label at the size Mermaid laid it out."""


class DiagramRenderer(Protocol):
    """§16.4.1's diagram rendering as an extension point (`EULEN_MODULAR_MONOLITH.md` §3.3):
    what an export draws a validated Mermaid specification with.

    An export is handed one by the composition root, or none where this deployment has no
    browser to draw with, and then carries the diagram's labelled source in place of its
    picture (§32.44). `MermaidRenderer` is the one implementation today.
    """

    async def render(self, specs: Sequence[MermaidSpec]) -> list[RenderedDiagram | None]:
        """Each specification's picture, in order, or `None` where there is none."""
        ...


@dataclass(frozen=True, slots=True)
class MermaidRenderer:
    """Renders validated Mermaid specifications to PNG in Eulen's own diagram browser — a
    Playwright server on the private network (`deploy/diagram-browser/`), reached with
    Playwright's `connect` at `DIAGRAM_RENDER_BROWSER_URL`. The `DiagramRenderer` the
    composition root hands the export jobs.

    Never the fetch ladder's `BROWSER_CDP_URL`: that browser visits pages a turn chose on the
    open internet, and this one sits beside the database on the private network. Pointing
    the ladder here would hand arbitrary external pages a browser inside Eulen's network.
    """

    browser_url: str | None
    timeout_seconds: float

    def extension_states(self) -> dict[str, bool]:
        """The diagram extension's state for a role's startup line: whether there is a browser to
        draw in. Unavailable is never an error (§32.44): diagrams then carry their source."""
        return {DIAGRAMS_EXTENSION: self.browser_url is not None}

    async def render(self, specs: Sequence[MermaidSpec]) -> list[RenderedDiagram | None]:
        """Each specification's picture, in order, or `None` where there is none.

        **One browser per call.** The Playwright server launches a fresh browser for each
        connection, so an export's diagrams share one — Mermaid is loaded once rather than
        once per diagram (measured 2026-09-27: about 0.45 s to connect and launch, 0.8 s to
        load Mermaid, then about 0.2 s a diagram) — and no two exports, no two students'
        content, ever share a browser.

        **Never raises.** An unrenderable diagram degrades the export that would have
        embedded it to carrying its source, and a caller that could not tell "not
        configured" from "the specification broke the renderer" would have to guess which —
        this collapses both into the one honest fact a caller needs, which is that there is
        no picture. A specification Mermaid refuses costs only its own picture; a render that
        outlasts `timeout_seconds` ends the session, because a browser that has stopped
        answering will not answer the next diagram either.
        """
        if self.browser_url is None or not specs:
            return [None] * len(specs)
        drawn: list[RenderedDiagram | None] = []
        started = time.perf_counter()
        try:
            await self._render(self.browser_url, specs, drawn)
        except Exception:
            logger.warning(
                "Mermaid rendering was unavailable; the remaining diagrams embed as source",
                exc_info=True,
                extra={"diagram_count": len(specs), "diagram_rendered": len(drawn)},
            )
        logger.info(
            "Mermaid diagrams rendered",
            extra={
                "diagram_count": len(specs),
                "diagram_rendered": sum(picture is not None for picture in drawn),
                "diagram_render_seconds": round(time.perf_counter() - started, 3),
            },
        )
        return drawn + [None] * (len(specs) - len(drawn))

    async def _render(
        self, browser_url: str, specs: Sequence[MermaidSpec], drawn: list[RenderedDiagram | None]
    ) -> None:
        from playwright.async_api import async_playwright

        timeout_ms = self.timeout_seconds * 1000
        async with async_playwright() as driver:
            browser = await driver.chromium.connect(browser_url, timeout=timeout_ms)
            try:
                # Light, without more contrast and without forced colors, stated rather than
                # left to the browser: an export is drawn in the light palette (`MERMAID_CONFIG`)
                # whatever the machine rendering it prefers.
                context = await browser.new_context(
                    device_scale_factor=RASTER_SCALE,
                    color_scheme="light",
                    contrast="no-preference",
                    forced_colors="none",
                )
                page = await context.new_page()
                page.set_default_timeout(timeout_ms)
                await page.set_content(_MERMAID_PAGE)
                await page.add_script_tag(content=mermaid_script())
                await page.evaluate(_INITIALISE, MERMAID_CONFIG)
                for index, spec in enumerate(specs):
                    drawn.append(
                        await asyncio.wait_for(
                            _draw(page, index, spec), timeout=self.timeout_seconds
                        )
                    )
                await context.close()
            finally:
                await browser.close()


async def _draw(page: Page, index: int, spec: MermaidSpec) -> RenderedDiagram | None:
    """One diagram's PNG, or `None` where Mermaid refused the specification.

    Logged without the error's text: Mermaid's parse errors quote the specification, and a
    specification is a student's content (§25.1).
    """
    from playwright.async_api import Error as PlaywrightError

    try:
        width, height = await page.evaluate(_DRAW, [f"diagram-{index}", spec.text])
        png = await page.locator("#diagram > svg").screenshot(type="png", omit_background=True)
    except PlaywrightError as error:
        logger.warning(
            "A Mermaid diagram could not be rendered; it embeds as source",
            extra={"diagram_index": index, "diagram_error": type(error).__name__},
        )
        return None
    return RenderedDiagram(data=png, media_type="image/png", width=width, height=height)


__all__ = [
    "CHART_COLORS",
    "CHART_SLOTS",
    "DIAGRAMS_EXTENSION",
    "FENCE_LANGUAGES",
    "MAX_ANSWER_SVG_CHARACTERS",
    "MERMAID_APPEARANCES",
    "MERMAID_CONFIG",
    "MERMAID_DIRECTIVES",
    "MERMAID_NPM_INTEGRITY",
    "MERMAID_SCRIPT_INTEGRITY",
    "MERMAID_VERSION",
    "NEUTRALS",
    "RASTER_SCALE",
    "Appearance",
    "ChartColors",
    "ChartSeries",
    "ChartSpec",
    "ColorScheme",
    "DiagramFormat",
    "DiagramInvalidReason",
    "DiagramRenderer",
    "DiagramValidationError",
    "FencedDiagram",
    "InlineDiagram",
    "MermaidRenderer",
    "MermaidSpec",
    "Neutrals",
    "RenderedDiagram",
    "fence_closed",
    "fence_format",
    "fenced_diagrams",
    "inline_diagrams",
    "markdown_lines",
    "mermaid_script",
    "render_chart",
    "render_chart_svg",
    "scale_to_fit",
    "validate",
    "validate_chart",
    "validate_mermaid",
]
