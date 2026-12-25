"""Diagrams as code — schema-validated, never trusted as a rendered image (§16.4.1,
§32.70).

**Two families, one obligation each.** §16.4.1 names Mermaid for flow/sequence/class/ER
diagrams and "a constrained chart schema" for plots. Both are validated server-side
before either reaches a client — "a malformed diagram specification fails validation
server-side and never reaches a client" is §11's own verification line for this phase —
and both are drawn by the server alone: as the pictures a client shows (`PictureRenderer`) and
as what an export embeds. A client never draws a diagram.

**Why it is on the platform tier** (`EULEN_MODULAR_MONOLITH.md` §3.4, B5). A chat turn draws an
answer's charts with it (`chat.turn`, `chat.streaming`), `agent` a Council session's takes
(`agent.router`), and the workspace its exports and documents — three blocks, one validator and
one renderer per family, and none of them owns it. Held in `workspace` it made `chat` and
`agent` reach sideways into a sibling block. Its one first-party dependency, `xml_safe`, came
with it (`services.xml_text`), and so did the Mermaid build it hands the browser (`assets/`);
it reads no configuration — the composition root hands `MermaidRenderer` and `PictureRenderer`
their browser and their timeout — and no block's rows, so the tier's admission rule holds.
Rendering a Mermaid specification is also §3.3's extension point: export jobs depend on
`DiagramRenderer`, and `MermaidRenderer` is what fills it.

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
draws it with, so a chart looks the same in both files. WeasyPrint sets an SVG's text a letter
at a time from the left, which breaks Arabic, so a chart with a word written from the right is
drawn by the diagram browser in every format, as Mermaid is (`written_from_the_right`).

**Every color is Eulen's** (`eulen-frontend` `docs/design/06-color.md` §5, whose values the
constants under "colors" below copy exactly), **and a client is handed pictures, never a
drawing to make.** Every diagram a student sees, a chart or Mermaid, in chat, Council or
Writer, is a pair of PNGs the server drew (`PictureRenderer`): one in the light palette and one
in the dark, each on a transparent ground, and the client shows the one for the color scheme
its page is in. PNG because the words are the server's: Chromium sets them in Noto Sans and
Noto Naskh Arabic, installed beside the diagram browser, and shapes Arabic with its own text
engine. An SVG would set the same words in whatever faces the student's device has, and
Mermaid, which sizes every box around the text it measured, would then draw words that no
longer fit their boxes. A picture cannot see `prefers-contrast`, so each scheme's colors
already clear the more-contrast floors, and forced colors does not repaint a picture, so the
client keeps it on a plate of its own ground (`06-color.md` §5.4). **An export is a document to
print or share, so it is drawn in the light palette, deliberately**: `render_chart`'s light
chart and `MermaidRenderer`'s light Mermaid, each on a transparent ground the document's own
page shows through.

**A specification's own colors are taken out before it is drawn, never out of what is
stored** (`drawable`). Mermaid lets a specification color itself: `style`, `classDef`,
`linkStyle`, `cssClass`, the `class` and `:::` assignments that apply a `classDef`, `%%{init}%%`
directives and front matter that change the theme. Each is left out of the text Mermaid is
handed, and the theme itself repaints what a specification can color without a statement (a
sequence diagram's `rect` and `box`, and markup inside a label), so every picture and every
export is in Eulen's palette, while the student's specification is kept as written and
validates as it did.

**Mermaid is drawn by Eulen's own diagram browser** — Playwright's official server on the
private network (`deploy/diagram-browser/`, `DIAGRAM_RENDER_BROWSER_URL`), handed the Mermaid
build vendored in `assets/`. Chosen over a hosted-browser vendor (2026-09-27) because a
diagram is a student's content and this keeps it inside Eulen's infrastructure, needs no
route to the internet, costs a small service rather than a per-minute plan, and runs the
exact Playwright release the client library is — see `EULEN_BACKEND_ARCHITECTURE.md`
§16.4.1. Charts are drawn there too, for a client: one text engine and one set of faces sets
every word a student sees in a figure. **The page fetches nothing**: every request it would
make, an image a label names included, is refused (`_open_page`), so a specification can never
send the browser to a host, inside Eulen's network or outside it. **Unavailable is still not
an error** (§32.44): with no browser reachable, an export carries the diagram's labelled source
in place of its picture, and a client shows the source until a picture can be drawn.

**The browser returns a PNG of the diagram, not its SVG**, for an export as for a picture.
Mermaid draws flowchart and class diagram labels as HTML inside `<foreignObject>`, which only a
browser lays out: WeasyPrint's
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
import contextlib
import functools
import hashlib
import itertools
import json
import logging
import math
import re
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from importlib import resources
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Final, Literal, Protocol, get_args

from markdown_it import MarkdownIt
from markdown_it.token import Token
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, ValidationError

from eulen.services.xml_text import xml_safe

if TYPE_CHECKING:
    from playwright.async_api import Browser, Page, Playwright, Route, WebSocketRoute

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
    r"(?im)^[ \t]*(?:click|href|links?)[ \t]+(?![ox][-=.]{2})[\w`]"  # an interactive statement
    r"|</?script"  # markup, in either direction
    r"|javascript:"  # a script URL
)
"""Mermaid's interactivity, refused outright.

**Every interactivity keyword is refused, in every family's spelling.** Mermaid attaches a URL
or a callback to a node through a statement whose first word is `click` (flowchart), `href`
(flowchart's URL form), or `link`/`links` (class and sequence diagrams — `link Animal
"https://…"` is the class-diagram statement, `links` the sequence-diagram one). Measured
2026-10-23: the pattern this replaces named only `click`, so `link`/`links`/`href` statements
passed validation while this module's docstring promised interactivity was refused. Under
`securityLevel: 'strict'` Mermaid's `sanitizeUrl` neutralises `javascript:`, `data:` and
`vbscript:` but returns an `http(s)` link intact, so what got through was a clickable external
link inside a diagram.

**A keyword is a statement where a name follows it**: the node, class or actor it attaches to.
One *called* `Link` is content, because an arrow follows it (`Link --> Network`,
`LINK ||--o{ PACKET : carries`; `o--` and `x--` are arrows that open with a letter, where `o-1` is
a name), and so is `linkStyle`, a styling statement with no URL. Looked for at the start of a
line alone. A flowchart's statement may follow a `;` too, but so may the words `click here` in a
label, and what is drawn is a picture, with nothing in it to click.

**A `%%{ ... }%%` directive or front matter is not refused** (founder decision, 2026-11-23). Each
can reconfigure the renderer, its theme above all, so `drawable` leaves both out of the text
Mermaid is handed, and a specification that carries one still validates, and a document holding
it still saves. Mermaid itself keeps `securityLevel` among the keys no directive may set, and
this module sets it to `strict`.

`</?script` catches both directions of the tag, not only `<script`. Markup that can open or
close a script block has no place in any of §16.4.1's four families, and a specification is
shown to a student as code wherever it has no picture, as well as handed to the renderer. The
renderer never places the text in markup at all — it reaches Mermaid as a call argument — so
this pattern guards every other place the text is read, not that one.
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
    """Interactivity or markup (`_DISALLOWED_PATTERN`)."""

    TOO_LARGE = "too_large"
    """A valid diagram whose picture would be larger than any picture is drawn
    (`MAX_PICTURE_SIDE`, `MAX_PICTURE_PIXELS`). Known only once it is laid out.

    A member of its own, decided 2026-10-24, rather than `MALFORMED` or `TOO_LONG`: either
    would describe a valid diagram falsely, and the client writes per-reason copy."""

    MALFORMED = "malformed"
    """A chart that is not JSON, or not the constrained schema; or a Mermaid specification
    Mermaid's own parser refuses, which is known only when it is drawn."""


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
    directive = _kind(stripped)
    if directive not in MERMAID_DIRECTIVES:
        raise DiagramValidationError(
            DiagramInvalidReason.UNSUPPORTED_KIND,
            f"{directive!r} is not a recognised Mermaid directive",
        )
    if _DISALLOWED_PATTERN.search(stripped):
        raise DiagramValidationError(
            DiagramInvalidReason.DISALLOWED_CONSTRUCT,
            "the specification uses a disallowed construct (click/href/script)",
        )
    return MermaidSpec(text=stripped)


_FRONT_MATTER: Final = re.compile(r"\A---[ \t]*\n(?P<body>.*?)\n---[ \t]*(?:\n|\Z)", re.S)
"""Mermaid's front matter, opening the specification: a `---` line, YAML that may carry a
`title` and a `config` with a theme, its variables and its stylesheet, and a closing `---`
line. Matched on text whose line endings are already `\n` (`_lines`)."""

_TOP_LEVEL_KEY: Final = re.compile(r"""^(?P<key>"[^"]*"|'[^']*'|[^\s#"'][^:]*):""")
"""A line that opens one of the front matter's top-level keys: at the first column, a key and a
colon."""

_CONFIGURATION_DIRECTIVE: Final = re.compile(r"%%\{\s*\w.*?(?:\}%%|\Z)", re.S)
"""A `%%{ ... }%%` directive: `init`, its alias `initialize`, `wrap` and any other. As Mermaid
reads one: `%%{` and a word, then everything to the next `}%%` across lines, or to the end of the
text where nothing closes it, applied wherever it stands. `%%{` with no word after it is text
(`A["50%%{"]`), and stays."""


def _lines(text: str) -> str:
    """`text` with every line ending `\n`, as Mermaid reads it."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _front_matter_title(body: str) -> str | None:
    """The front matter's `title`, exactly as written — its key's line and every line that
    continues it (indented, or blank), so a folded or quoted title over several lines is kept
    whole — and nothing else: every other top-level key is configuration."""
    kept: list[str] = []
    keeping = False
    for line in body.split("\n"):
        key = _TOP_LEVEL_KEY.match(line)
        if key is not None:
            keeping = key["key"].strip("\"'") == "title"
        elif line[:1] not in ("", " ", "\t"):
            keeping = False
        if keeping:
            kept.append(line)
    return "\n".join(kept) if kept else None


def _split_front_matter(text: str) -> tuple[str, str]:
    """`text`'s front matter reduced to its title, and the diagram after it. Mermaid reads the
    front matter before anything else, so a directive inside it is not a directive."""
    matched = _FRONT_MATTER.match(text)
    if matched is None:
        return "", text
    title = _front_matter_title(matched["body"])
    return (f"---\n{title}\n---\n" if title is not None else ""), text[matched.end() :]


def _without_configuration(text: str) -> tuple[str, str]:
    """`text` as Mermaid is to read it, configured by Eulen alone: its front matter keeping only
    its `title`, which is content (a heading drawn over the diagram), and the diagram after it
    with every `%%{ ... }%%` directive left out."""
    front, diagram = _split_front_matter(_lines(text))
    return front, _CONFIGURATION_DIRECTIVE.sub("", diagram)


def _kind(text: str) -> str:
    """The specification's diagram kind: the first word of its first line that is neither blank
    nor a comment, once its front matter and directives are set aside.

    Mermaid's own comment is a line beginning `%%` and it may precede the kind — a specification
    opening with one is a valid diagram, and reading only the literal first line refused it
    (measured 2026-10-23). The whole first word, not a prefix of it: `startswith` accepted
    `graphviz` because it begins with `graph`, letting a diagram through that Mermaid cannot
    parse."""
    _, diagram = _without_configuration(text)
    opening = next(
        (
            candidate
            for line in diagram.split("\n")
            if (candidate := line.strip()) and not candidate.startswith("%%")
        ),
        "",
    )
    return opening.split(maxsplit=1)[0] if opening else ""


MAX_PROBLEM_CHARACTERS: Final = 300
"""The most `problem_in` says: what it names can be the client's own word, as long as it likes."""


def problem_in(error: ValidationError) -> str:
    """Where the first problem `error` holds is, and what was expected there.

    Never `str(error)`, which lists every problem with the value at fault and a link to the
    validating library: 635 kilobytes for one document a client had built wrongly (2026-12-25).
    """
    first = error.errors(include_url=False, include_context=False, include_input=False)[0]
    where = ".".join(str(part) for part in first["loc"])
    return (f"{where}: {first['msg']}" if where else first["msg"])[:MAX_PROBLEM_CHARACTERS]


def validate_chart(spec: dict[str, object]) -> ChartSpec:
    """§16.4.1's chart validation, against the constrained schema above."""
    try:
        return ChartSpec.model_validate(spec)
    except ValidationError as error:
        raise DiagramValidationError(DiagramInvalidReason.MALFORMED, problem_in(error)) from error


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
    except (ValueError, RecursionError) as error:
        raise DiagramValidationError(
            DiagramInvalidReason.MALFORMED, f"chart specification is not valid JSON: {error}"
        ) from error
    if not isinstance(parsed, dict):
        raise DiagramValidationError(
            DiagramInvalidReason.MALFORMED, "chart specification must be a JSON object"
        )
    return validate_chart(parsed)


def _bounded(spec: str, *, max_characters: int) -> str:
    # Half an emoji, where an editor cut one in two, has no UTF-8 form to hand a renderer.
    stripped = xml_safe(spec).strip()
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
"""The four appearances a client is shown in (`06-color.md` §1.2): the device's color scheme,
and whether it asks for more contrast. Forced colors is not one of them — it overrides every
appearance with the system's own colors (`06-color.md` §4, rule 9)."""

ColorScheme = Literal["light", "dark"]
"""What a picture is drawn for. A client shows the picture for the color scheme its page is in;
nothing in a picture can follow `prefers-contrast`, so one picture per scheme serves both of its
appearances (`06-color.md` §5)."""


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

PICTURE_NEUTRALS: Final[Mapping[ColorScheme, Neutrals]] = MappingProxyType(
    {
        # The more-contrast secondary text, in the light picture: a picture cannot see the
        # contrast preference, and the ordinary secondary text (6.52:1) is short of the 7:1
        # floor that preference sets. The dark one (9.05:1) already clears it.
        "light": replace(
            NEUTRALS["light"], text_secondary=NEUTRALS["light_more_contrast"].text_secondary
        ),
        "dark": NEUTRALS["dark"],
    }
)
"""The neutrals every picture is drawn in, one set per color scheme (`06-color.md` §5.2, §5.4):
each value clears its floor in both appearances of its scheme, more contrast included."""


@dataclass(frozen=True, slots=True)
class ChartColors:
    """One color scheme's chart colors (`06-color.md` §5.1–§5.2)."""

    series: tuple[str, ...]
    """The categorical slots, in their fixed order: Royal Blue first, `color.brand` itself in
    the scheme's ordinary appearance, because the chart is Eulen's own drawing. Every series past
    the last slot takes the slots again, with a texture (bars and slices) or a dash (lines) for
    each further round, so no two series look alike."""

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


def _chart_colors(scheme: ColorScheme, series: tuple[str, ...]) -> ChartColors:
    """A scheme's chart colors: its series, and every structural role a picture neutral."""
    neutrals = PICTURE_NEUTRALS[scheme]
    return ChartColors(
        series=series,
        title=neutrals.text,
        label=neutrals.text_secondary,
        gridline=neutrals.hairline,
        axis=neutrals.control,
        surface=neutrals.background,
    )


CHART_COLORS: Final[Mapping[ColorScheme, ChartColors]] = MappingProxyType(
    {
        "light": _chart_colors(
            "light", ("#0035D0", "#D36495", "#521E8D", "#6189F0", "#7E2F80", "#9E76BB")
        ),
        "dark": _chart_colors(
            "dark", ("#4F90F5", "#C3518D", "#CD99FE", "#2663C9", "#D56FCB", "#7C5792")
        ),
    }
)
"""`06-color.md` §5's chart colors. The series are the only values new to the spec, and the
first of each is `color.brand`; every other role is a neutral token of §1.2."""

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
_TITLE_FONT_SIZES: Final = (16, 14, 12)
"""The sizes a title may be set in, in CSS pixels: the largest it fits the canvas at, and the
smallest, cut, where it fits at none."""

_LABEL_FONT_SIZE: Final = 11
"""The size a category label and a legend entry are set in, in CSS pixels."""

_LABEL_GAP: Final = 4
"""The space, in CSS pixels, kept between two neighbouring category labels."""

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

_ADVANCE_EM: Final = 0.62
"""A conservative average glyph advance, as a fraction of the font size.

Only ever used to decide where to *stop* a label, never to place text: the drawing names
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
    """Whether a glyph may be as wide as its em."""
    return char in _WIDE_GLYPHS or unicodedata.east_asian_width(char) in ("W", "F")


def _text_width(text: str, size: int = _LABEL_FONT_SIZE) -> float:
    """A conservative estimate of `text`'s width in CSS pixels, set at `size` (`_ADVANCE_EM`)."""
    return sum(size * (_WIDE_ADVANCE_EM if _is_wide(char) else _ADVANCE_EM) for char in text)


def _fitted_label(text: str, width: float, size: int = _LABEL_FONT_SIZE) -> str:
    """`text` cut to fit `width` CSS pixels at `size`, ending in an ellipsis where it was cut.

    A legend entry wider than its column is unreadable and runs over its neighbour: measured
    2026-10-23, a 49-character category in the fourth pie column reached x = 742 on a
    640-pixel canvas, and an ordinary 40-character series name already overran its column by
    2 pixels. Cut rather than wrapped, because a legend is a key: a two-line entry misaligns
    with the row it names."""
    if _text_width(text, size) <= width:
        return text
    room = width - _text_width("…", size)
    reached = itertools.accumulate(_text_width(char, size) for char in text)
    kept = text[: sum(end <= room for end in reached)].rstrip()
    return f"{kept}…" if kept else ""


def _category_labels(categories: Sequence[str], slot_width: float) -> dict[int, str]:
    """The category labels to draw, by position, each cut to the room it has: every one, or
    every nth where labels cut to a single slot could no longer be told apart — twelve weeks all
    cut to `Wee…` name none of them, and every other week in full names them all."""
    step = 1
    while True:
        # Centred under its own slot, a label may reach the canvas edge and no further.
        room = min(step * slot_width, slot_width + 2 * _MARGIN) - _LABEL_GAP
        shown = range(0, len(categories), step)
        labels = {index: _fitted_label(categories[index], room) for index in shown}
        # The blank in both: a label cut to nothing names nothing.
        told_apart = len({"", *labels.values()}) == len({"", *(categories[i] for i in shown)})
        if told_apart or len(shown) == 1:
            return labels
        step += 1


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
    """A value-axis tick label: three significant digits, or the whole number where that is
    longer — up to ten digits, which is as many as fit beside the axis."""
    return f"{value:.0f}" if 100 <= abs(value) < 1e10 else f"{value:.3g}"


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


def _area_paint(slot: int, laps: int, colors: ChartColors) -> str:
    """The fill of a bar, slice or swatch: its slot's color the first time round, that color
    under a texture after."""
    if laps == 0:
        return colors.series[slot]
    return f"url(#ec-t{_texture(laps)}-{slot})"


def _texture_patterns(chart: ChartSpec, colors: ChartColors) -> str:
    """The texture patterns this chart's bars or slices use, defined once each."""
    if chart.kind == "line":
        return ""
    if chart.kind == "pie":
        marks = set(_slice_marks(chart.series[0].values))
    else:
        marks = {_series_mark(index) for index in range(len(chart.series))}
    used = sorted({(_texture(laps), slot) for slot, laps in marks if laps > 0})
    return "".join(
        f'<pattern id="ec-t{texture}-{slot}" patternUnits="userSpaceOnUse" width="8" height="8">'
        f'<rect width="8" height="8" fill="{colors.series[slot]}"/>'
        f'<path d="{_TEXTURES[texture]}" fill="none" stroke="{colors.surface}" '
        f'stroke-width="1.5"/></pattern>'
        for texture, slot in used
    )


def _marker(slot: int, x: float, y: float) -> str:
    """A slot's marker shape centred on (x, y), as path data: circle, square, diamond, triangle,
    inverted triangle, plus — about nine pixels across, so a line is named by its shape in
    grayscale as well as by its color."""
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


def _chart_svg(chart: ChartSpec, scheme: ColorScheme) -> bytes:
    """Render a validated chart to SVG in one color scheme's colors — bar, line or pie, in
    bounded pure Python.

    Simple deliberately: §16.4.1 names a *constrained* schema, and a hand-drawn chart of
    labelled categories and one or a few series is what that schema actually describes.
    Nothing here reads a font file or shells out: the drawing names its faces, and whatever
    draws it sets them — the diagram browser for a picture (`PictureRenderer`), WeasyPrint for
    an export, each with Noto installed. The ground is transparent: the page or the document
    the chart is shown on is its background.
    """
    colors = CHART_COLORS[scheme]
    if chart.kind == "pie":
        body, height = _render_pie(chart, colors)
    else:
        body, height = _render_cartesian(chart, colors)
    defs = _texture_patterns(chart, colors)
    room = _CHART_WIDTH - _MARGIN
    title_size = next(
        (size for size in _TITLE_FONT_SIZES if _text_width(chart.title, size) <= room),
        _TITLE_FONT_SIZES[-1],
    )
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{_CHART_WIDTH}" height="{height}" viewBox="0 0 {_CHART_WIDTH} {height}">'
        + (f"<defs>{defs}</defs>" if defs else "")
        + f'<text fill="{colors.title}" x="{_CHART_WIDTH / 2}" y="24" '
        f'text-anchor="middle" font-family="{_FONT_FAMILY}" font-size="{title_size}" '
        f'font-weight="bold">{_escape(_fitted_label(chart.title, room, title_size))}</text>'
        f"{body}</svg>"
    )
    return svg.encode("utf-8")


def render_chart(chart: ChartSpec) -> RenderedDiagram:
    """A validated chart as an export embeds it, with its layout size: the light picture's
    drawing, as vectors. An export is a document to print or share, so it does not follow the
    appearance of whoever made it (`06-color.md` §5.5)."""
    return RenderedDiagram(
        data=_chart_svg(chart, "light"),
        media_type="image/svg+xml",
        width=_CHART_WIDTH,
        height=_canvas_height(chart),
    )


def written_from_the_right(chart: ChartSpec) -> bool:
    """Whether any of `chart`'s words holds a right-to-left letter, which WeasyPrint cannot set in
    an SVG."""
    words = (chart.title, *chart.categories, *(series.name for series in chart.series))
    return any(unicodedata.bidirectional(char) in ("AL", "R") for char in "".join(words))


def _render_cartesian(chart: ChartSpec, colors: ChartColors) -> tuple[str, int]:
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

    parts: list[str] = []
    # The value axis: gridlines and their labels, drawn first so they sit behind the data.
    for step in range(_AXIS_TICKS + 1):
        rise = span * step / _AXIS_TICKS
        # Zero is written as zero, not as what rounding leaves of it (`5.55e-17`).
        value = 0.0 if math.isclose(rise, -minimum) else minimum + rise
        y = y_of(value)
        parts.append(
            f'<line x1="{plot_left}" y1="{y:.1f}" x2="{plot_right}" y2="{y:.1f}" '
            f'stroke="{colors.gridline}" stroke-width="1"/>'
        )
        parts.append(
            f'<text fill="{colors.label}" x="{plot_left - 6}" y="{y + 3:.1f}" '
            f'text-anchor="end" font-family="{_FONT_FAMILY}" font-size="10">'
            f"{_escape(_format_number(value))}</text>"
        )
    parts.append(
        # The value axis's own rule, which for a Cartesian chart is the zero line rather than
        # the bottom edge of the plot: where the data has no negatives the two coincide and
        # this is unchanged, and where it has, zero is where a bar grows from or hangs from.
        f'<line x1="{plot_left}" y1="{y_of(0.0):.1f}" x2="{plot_right}" y2="{y_of(0.0):.1f}" '
        f'stroke="{colors.axis}" stroke-width="1"/>'
    )
    parts.append(
        f'<line x1="{plot_left}" y1="{plot_top}" x2="{plot_left}" y2="{plot_bottom}" '
        f'stroke="{colors.axis}" stroke-width="1"/>'
    )

    category_count = len(chart.categories)
    slot_width = plot_width / category_count

    for index, label in _category_labels(chart.categories, slot_width).items():
        x = plot_left + slot_width * (index + 0.5)
        parts.append(
            f'<text fill="{colors.label}" x="{x:.1f}" y="{plot_bottom + 16}" '
            f'text-anchor="middle" font-family="{_FONT_FAMILY}" font-size="{_LABEL_FONT_SIZE}">'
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
            fill = _area_paint(*_series_mark(series_index), colors)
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
                    f'height="{bar_height:.1f}" fill="{fill}"/>'
                )
    else:  # line
        for series_index, series in enumerate(chart.series):
            slot, laps = _series_mark(series_index)
            colour = colors.series[slot]
            xy = [
                (plot_left + slot_width * (index + 0.5), y_of(value))
                for index, value in enumerate(series.values)
            ]
            points = " ".join(f"{x:.1f},{y:.1f}" for x, y in xy)
            parts.append(
                f'<polyline points="{points}" fill="none" stroke="{colour}" '
                f'stroke-width="2" stroke-linejoin="round"{_line_stroke(laps)}/>'
            )
            markers = "".join(_marker(slot, *xy[index]) for index in _marker_indices(len(xy)))
            parts.append(
                f'<path d="{markers}" fill="{colour}" '
                f'stroke="{colors.surface}" stroke-width="1.5"/>'
            )

    parts.append(_cartesian_legend(chart, colors, plot_left, plot_width, plot_bottom))
    return "".join(parts), height


def _cartesian_legend(
    chart: ChartSpec, colors: ChartColors, plot_left: float, plot_width: float, plot_bottom: float
) -> str:
    """The series legend, wrapped so every entry stays on the canvas.

    Row 0 sits in the top margin; any further row drops below the category labels, into the
    band `_canvas_height` grew for it. Unbounded horizontal spacing put a fifth series off the
    right edge, where no viewer could read it.

    A bar chart's key is a swatch painted as its bars are; a line chart's is its marker followed
    by a stretch of the line itself, dashed as it is.
    """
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
                f'y2="{key_y:.1f}" stroke="{colors.series[slot]}" stroke-width="2"'
                f"{_line_stroke(laps)}/>"
            )
            # At the key's start, so the rest of the key shows the dash whole.
            marker = _marker(slot, legend_x + 5, key_y)
            parts.append(
                f'<path d="{marker}" fill="{colors.series[slot]}" '
                f'stroke="{colors.surface}" stroke-width="1.5"/>'
            )
        else:
            fill = _area_paint(slot, laps, colors)
            parts.append(
                f'<rect x="{legend_x:.1f}" y="{legend_y - 10:.1f}" width="10" height="10" '
                f'fill="{fill}"/>'
            )
        parts.append(
            f'<text fill="{colors.label}" x="{legend_x + indent:.1f}" '
            f'y="{legend_y - 1:.1f}" font-family="{_FONT_FAMILY}" font-size="{_LABEL_FONT_SIZE}">'
            f"{_escape(_fitted_label(series.name, label_width))}</text>"
        )
    return "".join(parts)


def _render_pie(chart: ChartSpec, colors: ChartColors) -> tuple[str, int]:
    height = _canvas_height(chart)
    centre_x = _CHART_WIDTH / 2
    centre_y = _CHART_HEIGHT / 2 + 10
    radius = min(_CHART_WIDTH, _CHART_HEIGHT) / 2 - _MARGIN - 20

    values = chart.series[0].values
    # No `or 1.0` guard: `ChartSpec` refuses a set whose total is zero or not finite, so a
    # validated pie's total is a finite positive number by construction.
    total = sum(values)
    marks = _slice_marks(values)
    parts: list[str] = []
    angle = -math.pi / 2
    for index, value in enumerate(values):
        sweep = (value / total) * 2 * math.pi
        fill = _area_paint(*marks[index], colors)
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
                f'fill="{fill}"><title>{_escape(label)}</title></circle>'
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
            f'fill="{fill}" stroke="{colors.surface}" stroke-width="2" '
            f'stroke-linejoin="round"><title>{_escape(label)}</title></path>'
        )
        angle = end_angle

    columns = _legend_columns(
        len(chart.categories), _CHART_WIDTH - 2 * _MARGIN, _PIE_LEGEND_ITEM_WIDTH
    )
    label_width = _PIE_LEGEND_ITEM_WIDTH - _LEGEND_TEXT_INDENT
    for index, label in enumerate(chart.categories):
        fill = _area_paint(*marks[index], colors)
        legend_x = _MARGIN + (index % columns) * _PIE_LEGEND_ITEM_WIDTH
        row = index // columns
        legend_y = _PIE_LEGEND_TOP + row * _LEGEND_ROW_HEIGHT
        parts.append(f'<rect x="{legend_x}" y="{legend_y}" width="10" height="10" fill="{fill}"/>')
        parts.append(
            f'<text fill="{colors.label}" x="{legend_x + _LEGEND_TEXT_INDENT}" '
            f'y="{legend_y + 9}" font-family="{_FONT_FAMILY}" font-size="{_LABEL_FONT_SIZE}">'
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
    # A list marker is as wide as the indentation its item's later lines have in its place.
    indent = len(prefix.rpartition(">")[2])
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
    """One diagram inside an answer's text, as a client learns whether to show its picture
    (§16.4.1).

    **The text carries the specification; this says whether it may be drawn.** A client shows
    the `ordinal`-th diagram block of the answer — counting only blocks fenced as `mermaid` or
    `chart` — as its picture when its `status` is `valid`, asking `POST /v1/diagrams/preview`
    for the pictures, and shows its source as ordinary code otherwise. So a specification that
    failed validation reaches a student as text and never as a drawing, which is §16.4.1's
    server-side guarantee for chat, where the text has already streamed by the time the whole
    answer can be judged.
    """

    model_config = ConfigDict(frozen=True)

    ordinal: int
    """Position among the answer's diagram blocks, from 0."""

    format: DiagramFormat
    status: Literal["valid", "invalid", "incomplete"]
    """`incomplete`: the answer ended — stopped, or cut short — before the block closed."""

    reason: DiagramInvalidReason | None = None
    """Why an `invalid` block failed; `None` otherwise."""


def inline_diagrams(markdown: str, *, max_characters: int) -> tuple[InlineDiagram, ...]:
    """Every diagram block in an answer, validated. Nothing is drawn here: a client asks for each
    valid diagram's pictures when it shows them (`POST /v1/diagrams/preview`)."""
    described: list[InlineDiagram] = []
    for ordinal, fenced in enumerate(fenced_diagrams(markdown)):
        if not fenced.complete:
            described.append(
                InlineDiagram(ordinal=ordinal, format=fenced.format, status="incomplete")
            )
            continue
        try:
            validate(fenced.format, fenced.spec, max_characters=max_characters)
        except DiagramValidationError as error:
            described.append(
                InlineDiagram(
                    ordinal=ordinal, format=fenced.format, status="invalid", reason=error.reason
                )
            )
            continue
        described.append(InlineDiagram(ordinal=ordinal, format=fenced.format, status="valid"))
    return tuple(described)


# ---------------------------------------------------------------- Mermaid rendering ---

MERMAID_VERSION: Final = "11.17.2"
"""The one Mermaid release that draws a Eulen diagram — `assets/mermaid.min.js`, for every
picture a client shows and every export.

Pinned exactly, because what a diagram looks like is decided by this number: a student who
sees a diagram in chat and then exports it must get the same drawing. 11 is the line Mermaid
maintains beside 12.0.0 (2026-09-10), which re-lays out and recolours existing flowcharts,
class and ER diagrams by default; moving to 12 is a deliberate change of how students'
diagrams look, made here — with the vendored file and its hash — never something a
dependency range or a CDN decides."""

MERMAID_SCRIPT_INTEGRITY: Final = (
    "sha384-EOXBFmc3gx5mb+vn0vPvvGqACToJD24hhacX5Yx+8NUUQrHIle/Qi5Bg9o3zKwW2"
)
"""Subresource Integrity of `assets/mermaid.min.js`, byte-identical to `dist/mermaid.min.js`
in npm's `mermaid@11.17.2` tarball (verified 2026-09-27). `mermaid_script` refuses a file that
does not match."""

_MERMAID_FONT_FAMILY: Final = '"Noto Sans", "Noto Naskh Arabic", sans-serif'

_LABEL_MARKUP_COLORS: Final = (
    "span.nodeLabel *,span.edgeLabel *{color:inherit!important;background:none!important;"
    "border-color:currentColor!important;outline-color:currentColor!important;"
    "text-decoration-color:currentColor!important;-webkit-text-fill-color:currentColor!important;"
    "-webkit-text-stroke-color:currentColor!important;fill:currentColor!important;"
    "box-shadow:none!important;text-shadow:none!important;filter:none!important;"
    "appearance:none!important}"
)
"""What markup inside a label is drawn in: the label's own color, on no ground of its own.

Mermaid keeps a label's markup (a `<span style="color:…">`, a `<font color>`, a `<mark>`, a
link, a table, a heading) and the browser paints each its own way, measured 2026-11-23 in a
flowchart's nodes and edges and an entity-relationship diagram's relationships. Everything a
specification writes in a label sits inside the span Mermaid sets the label in (`span.nodeLabel`,
`span.edgeLabel`), whose own ground, and the label's frame around it, stay Mermaid's: the
ground behind an edge label is the span's, so the paragraph inside it can lose its own.
`!important` outranks both a browser default and a style written inline."""


def _mermaid_initialize(scheme: ColorScheme) -> dict[str, object]:
    """`mermaid.initialize`'s argument for one color scheme: Mermaid's `base` theme (the one it
    lets a caller recolor) with every color it draws one of the picture neutrals (§5.4).

    Nodes and boxes are filled with `color.fill`, outlined with `color.border.control` and
    lettered with `color.text.primary`; edges, messages and arrowheads are the secondary text;
    clusters, notes, label grounds and a sequence diagram's `rect` and `box` regions are
    `color.background`. No variable is left for Mermaid to derive, because what it derives is
    a new hue."""
    tokens = PICTURE_NEUTRALS[scheme]
    return {
        "startOnLoad": False,
        "securityLevel": "strict",
        "suppressErrorRendering": True,
        "theme": "base",
        "fontFamily": _MERMAID_FONT_FAMILY,
        "themeVariables": {
            "darkMode": scheme == "dark",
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
        "themeCSS": (
            # An entity-relationship diagram's "zero" rings are filled white by Mermaid itself,
            # not by any theme variable: hollow, they take the page's own color.
            f"marker.er circle{{fill:{tokens.background}}}"
            # A sequence diagram's `rect` and `box` take the color the specification names, as
            # an attribute no theme variable reaches; they are regions, drawn as a cluster is.
            f"rect.rect{{fill:{tokens.background}!important;stroke:{tokens.control}!important}}"
            f"{_LABEL_MARKUP_COLORS}"
        ),
    }


MERMAID_CONFIGS: Final[Mapping[ColorScheme, dict[str, object]]] = MappingProxyType(
    {scheme: _mermaid_initialize(scheme) for scheme in get_args(ColorScheme)}
)
"""`mermaid.initialize`'s argument for each color scheme's picture. An export takes the light
one, because an export is a document to print or share (`06-color.md` §5.5).

`strict` sanitises every label and disables interactivity — defence in depth behind
`_DISALLOWED_PATTERN`. The theme and the typeface are stated rather than left to defaults,
because Mermaid's default face is Trebuchet MS, absent from the rendering browser. Noto is what
the export stack already sets a document in (`export/pdf_export.py`), carries Arabic, and is
installed on the rendering browser (`deploy/diagram-browser/Dockerfile`).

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
`tests/eulen/services/test_diagrams.py`. The exposure is theoretical for this renderer, which
runs in Eulen's own browser on a page that fetches nothing and holds nothing but the diagram.

**Decided 2026-10-24: retain 3.4.12.** Both ways out cost more than the residual risk. Moving
to 12.x re-lays out every student's diagrams (`MERMAID_VERSION`), and patching this bundle
would break the byte-identity `MERMAID_SCRIPT_INTEGRITY` exists to prove. Revisit if a Mermaid
release bundles 3.4.17 or later — the bump is then a `MERMAID_VERSION` change with the vendored
file and its hash — or if any release starts passing one of those options."""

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


_STYLE_STATEMENTS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "flowchart": frozenset({"style", "classDef", "class", "linkStyle"}),
        "graph": frozenset({"style", "classDef", "class", "linkStyle"}),
        "classDiagram": frozenset({"style", "classDef", "cssClass"}),
        "erDiagram": frozenset({"style", "classDef", "class"}),
        "sequenceDiagram": frozenset(),
    }
)
"""The statements that color a diagram, by its kind: each names its parts and the colors to paint
them, or applies a `classDef`'s. Matched as Mermaid matches them, as a statement's whole first
word and case-sensitively (`Style A fill:red` is a parse error, measured 2026-11-23). A class
diagram's `class` is not among them: there it declares a class, which is content."""

_CLASS_SHORTHAND: Final = re.compile(r":::[A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)*")
"""`:::name`, which applies a `classDef` to the node, class or entity it follows. A hyphen joins
two parts of a name and never ends one, so `A:::hot-->B` keeps its arrow."""

_SHORTHAND_KINDS: Final = frozenset({"flowchart", "graph", "classDiagram", "erDiagram"})
"""The kinds whose grammar has `:::`. In a sequence diagram the same three colons are words."""

_BODY_KINDS: Final = frozenset({"classDiagram", "erDiagram"})
"""The kinds whose classes and entities have a body over several lines (`Car {` … `}`), whose
lines are members and attributes: a member named `style` is content, never a statement."""

_EDGE_TEXT_OPENINGS: Final = ("--", "==", "-.")
"""What opens a flowchart edge's text (`A -- text --> B`, `A == text ==> B`, `A -. text .-> B`)
when what follows is not more of an arrow (`_ARROW_CONTINUATIONS`)."""

_ARROW_CONTINUATIONS: Final = frozenset("->=.ox|&")

_EDGE_TEXT_CLOSINGS: Final = ("-->", "---", "--x", "--o", "==>", "===", "==x", "==o", ".->", ".-")
"""What closes a flowchart edge's text: the rest of its arrow."""


def drawable(spec: MermaidSpec) -> str:
    """The text Mermaid is handed for `spec`: everything the student or the model wrote, without
    the statements and configuration that would color it (founder decision, 2026-11-23).

    Left out: `style`, `classDef`, `linkStyle` and `cssClass` statements, the `class` statements
    and `:::` shorthands that apply a `classDef` (`_STYLE_STATEMENTS`), every `%%{ ... }%%`
    directive, every front matter key but its `title`, and comments, which Mermaid ignores
    anyway. Every node, edge, label, title and member is kept, so the diagram is drawn with the
    content and structure it was written with, in Eulen's palette. **Only at render time**: the
    stored specification is never changed, and validation is unaffected, so a document holding
    these statements saves.

    A statement is found as Mermaid's grammar finds one: at the start of a line or, in a
    flowchart, after a `;`; outside quoted text, a bracketed label, an edge's text, and a class
    or entity body. A shorthand is a `:::name` straight after a node, class or entity — never one
    inside a label, an edge's text or a member. The front matter is never read for either.
    """
    front, diagram = _without_configuration(spec.text)
    kind = _kind(diagram)
    statements = _STYLE_STATEMENTS.get(kind, frozenset())
    flowchart = kind in ("flowchart", "graph")
    shorthand = kind in _SHORTHAND_KINDS
    kept: list[str] = []
    quoted = False
    body = False
    for line in diagram.split("\n"):
        stripped = line.strip()
        if body:
            kept.append(line)
            # Mermaid closes a body on a `}` of its own or at the end of its last member.
            body = not stripped.endswith("}")
            continue
        if not quoted and stripped.startswith("%%"):
            continue
        # Only a flowchart has a string that runs over several lines (a Markdown label); in
        # every other kind a stray quote is a character, and must not hide the lines after it.
        opened_quoted = quoted if flowchart else False
        line, quoted = _without_styling(
            line, opened_quoted, statements, flowchart=flowchart, shorthand=shorthand
        )
        kept.append(line)
        body = (
            kind in _BODY_KINDS
            and not quoted
            and stripped.endswith("{")
            and stripped.split(maxsplit=1)[0] != "namespace"
        )
    return front + "\n".join(kept)


def _without_styling(
    line: str, quoted: bool, statements: frozenset[str], *, flowchart: bool, shorthand: bool
) -> tuple[str, bool]:
    """One line without its styling statements and `:::` shorthands, and whether a quoted string
    is still open at its end. `quoted` says whether one was open at its start: a flowchart's
    Markdown label may run over several lines, and a line that starts inside one starts no
    statement."""
    opening, closing = ("[({", "])}") if flowchart else ("[(", "])")
    segments: list[tuple[str, bool]] = []
    current: list[str] = []
    starts = not quoted
    depth = 0
    piped = False
    edge_text = False
    labelled = False
    index = 0
    while index < len(line):
        char = line[index]
        before = line[index - 1] if index else " "
        if char == '"':
            quoted = not quoted
        elif quoted:
            pass
        elif flowchart and char == "|":
            piped = not piped
        elif piped:
            pass
        elif edge_text:
            closing_run = next(
                (run for run in _EDGE_TEXT_CLOSINGS if line.startswith(run, index)), None
            )
            if closing_run is not None:
                edge_text = False
                current.append(closing_run)
                index += len(closing_run)
                continue
        elif char in opening or (flowchart and char == ">" and (before.isalnum() or before == "_")):
            # `A>text]` is a flowchart's asymmetric node; an arrow's `>` follows `-`, `=` or `.`.
            depth += 1
        elif char in closing:
            depth = max(0, depth - 1)
        elif depth:
            pass
        elif flowchart and before not in "-=." and line.startswith(_EDGE_TEXT_OPENINGS, index):
            following = line[index + 2 : index + 3]
            edge_text = following not in _ARROW_CONTINUATIONS and following != ""
            current.append(line[index : index + 2])
            index += 2
            continue
        elif flowchart and char == ";":
            current.append(char)
            segments.append(("".join(current), starts))
            current, starts = [], True
            index += 1
            continue
        elif (
            shorthand
            and not labelled
            and (before.isalnum() or before in "_])}~")
            and (applied := _CLASS_SHORTHAND.match(line, index))
        ):
            index = applied.end()
            continue
        elif not flowchart and char == ":" and not line.startswith(":::", index):
            # A class diagram's member or label, or a relationship's label, runs to the end of
            # the line: words, where three colons are words too.
            labelled = True
        current.append(char)
        index += 1
    segments.append(("".join(current), starts))
    kept = (
        segment
        for segment, starting in segments
        if not (starting and (words := segment.split(maxsplit=1)) and words[0] in statements)
    )
    return "".join(kept), quoted


_MERMAID_PAGE: Final = (
    '<!doctype html><html><head><meta charset="utf-8">'
    "<style>:root { color-scheme: light; } html, body { margin: 0; background: transparent; }"
    " text, foreignObject * { unicode-bidi: plaintext; }</style></head>"
    '<body><div id="diagram"></div></body></html>'
)
"""The page every picture is drawn in. It carries no specification: a diagram reaches Mermaid as
an argument to `_DRAW`, serialised by the browser protocol as data, so nothing a student or a
model wrote is ever parsed as this page's markup or script. Its ground is transparent, and so is
every picture captured from it, so the page or document it is shown on is its background.

Every label, a chart's and Mermaid's alike, runs the way its own words do: `unicode-bidi:
plaintext` takes a line's direction from its first strong letter, the rule an export's paragraphs
follow (`workspace/export/bidi.py`), so an Arabic label holding an English term reads from the
right with the term in its place. A label in English is set as it always would be."""

_DRAW: Final = """async ([id, text, config]) => {
  const host = document.getElementById('diagram');
  host.replaceChildren();
  mermaid.initialize(config);
  let svg;
  try {
    ({ svg } = await mermaid.render(id, text));
  } catch (error) {
    return /limit exceeded|maximum text size/i.test(String(error && error.message))
      ? 'too_large'
      : 'malformed';
  }
  host.innerHTML = svg;
  const drawn = host.querySelector('svg');
  const box = drawn.viewBox.baseVal;
  drawn.setAttribute('width', box.width);
  drawn.setAttribute('height', box.height);
  drawn.style.maxWidth = 'none';
  return [box.width, box.height];
}"""
"""Draw one specification into `#diagram` at its natural size, returning that size — or, where
Mermaid refuses it, why: `too_large` for one of Mermaid's own limits (`maxEdges`, `maxTextSize`),
`malformed` for anything else its parser refuses. Either is a verdict on the specification rather
than a failure of the browser, and Mermaid's message is never returned: it quotes the
specification.

The host is emptied first, so whatever is captured after a draw is that draw's and never the
previous one's. Mermaid sizes its SVG to its container (`width="100%"`), which would shrink a
wide diagram to the browser's viewport before it is captured; pinning it to its own `viewBox`
keeps every label at the size Mermaid laid it out."""

_PLACE: Final = """svg => {
  document.getElementById('diagram').innerHTML = svg;
}"""
"""Place a chart's drawing in `#diagram`. The drawing is this module's own (`_chart_svg`), every
word in it escaped."""


async def _refuse(route: Route) -> None:
    await route.abort()


async def _refuse_socket(socket: WebSocketRoute) -> None:
    await socket.close()


async def _open_page(browser: Browser, timeout_seconds: float) -> Page:
    """A page in a context of its own, ready to draw: Mermaid loaded, the network refused.

    Light, without more contrast and without forced colors, stated rather than left to the
    browser: every color a picture carries is one this module chose (`MERMAID_CONFIGS`,
    `CHART_COLORS`), whatever the machine rendering it prefers. **Every request the page would
    make is refused**, WebSockets included: the page needs none, since it is set as content and
    Mermaid is handed as a script, while a label may name an image, and a browser on Eulen's
    private network must never fetch an address a specification chose."""
    timeout_ms = timeout_seconds * 1000
    context = await browser.new_context(
        device_scale_factor=RASTER_SCALE,
        color_scheme="light",
        contrast="no-preference",
        forced_colors="none",
    )
    try:
        await context.route("**/*", _refuse)
        await context.route_web_socket("**/*", _refuse_socket)
        page = await context.new_page()
        page.set_default_timeout(timeout_ms)
        await page.set_content(_MERMAID_PAGE)
        await page.add_script_tag(content=mermaid_script())
    except BaseException:
        with contextlib.suppress(Exception):
            await context.close()
        raise
    return page


async def _draw_mermaid(
    page: Page, name: str, text: str, scheme: ColorScheme
) -> tuple[float, float]:
    """Draw Mermaid `text` on `page` in `scheme`, returning its layout size. Raises
    `DiagramValidationError` where Mermaid refused it."""
    size = await page.evaluate(_DRAW, [name, text, MERMAID_CONFIGS[scheme]])
    if isinstance(size, str):
        reason = (
            DiagramInvalidReason.TOO_LARGE
            if size == "too_large"
            else DiagramInvalidReason.MALFORMED
        )
        raise DiagramValidationError(reason, "Mermaid refused the specification")
    width, height = size
    return float(width), float(height)


async def _capture(page: Page, *, device: bool) -> bytes:
    """What `#diagram` holds, as a PNG with a transparent ground: at `RASTER_SCALE` device pixels
    per CSS pixel, or at one where `device` is false."""
    return await page.locator("#diagram > svg").screenshot(
        type="png", omit_background=True, scale="device" if device else "css"
    )


class DiagramRenderer(Protocol):
    """§16.4.1's diagram rendering as an extension point (`EULEN_MODULAR_MONOLITH.md` §3.3):
    what an export draws Mermaid with, and a chart `written_from_the_right`.

    An export is handed one by the composition root, or none where this deployment has no
    browser to draw with, and then carries the diagram's labelled source in place of its
    picture (§32.44). `MermaidRenderer` is the one implementation today.
    """

    async def render(
        self, specs: Sequence[MermaidSpec | ChartSpec]
    ) -> list[RenderedDiagram | None]:
        """Each specification's picture, in order, or `None` where there is none."""
        ...


@dataclass(frozen=True, slots=True)
class MermaidRenderer:
    """Renders validated specifications to PNG in Eulen's own diagram browser — a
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

    async def render(
        self, specs: Sequence[MermaidSpec | ChartSpec]
    ) -> list[RenderedDiagram | None]:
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
        self,
        browser_url: str,
        specs: Sequence[MermaidSpec | ChartSpec],
        drawn: list[RenderedDiagram | None],
    ) -> None:
        from playwright.async_api import async_playwright

        async with async_playwright() as driver:
            browser = await driver.chromium.connect(
                browser_url, timeout=self.timeout_seconds * 1000
            )
            try:
                page = await asyncio.wait_for(
                    _open_page(browser, self.timeout_seconds), timeout=self.timeout_seconds
                )
                for index, spec in enumerate(specs):
                    drawn.append(
                        await asyncio.wait_for(
                            _export_picture(page, index, spec), timeout=self.timeout_seconds
                        )
                    )
            finally:
                await browser.close()


async def _export_picture(
    page: Page, index: int, spec: MermaidSpec | ChartSpec
) -> RenderedDiagram | None:
    """One diagram's light PNG for an export, or `None` where Mermaid refused the specification.

    Logged without the specification: it is a student's content (§25.1).
    """
    if isinstance(spec, ChartSpec):
        chart = render_chart(spec)
        await page.evaluate(_PLACE, chart.data.decode("utf-8"))
        return replace(chart, data=await _capture(page, device=True), media_type="image/png")
    try:
        size = await _draw_mermaid(page, f"diagram-{index}", drawable(spec), "light")
    except DiagramValidationError as refused:
        logger.warning(
            "A Mermaid diagram could not be rendered; it embeds as source",
            extra={"diagram_index": index, "diagram_reason": refused.reason.value},
        )
        return None
    png = await _capture(page, device=True)
    return RenderedDiagram(data=png, media_type="image/png", width=size[0], height=size[1])


MAX_PICTURE_SIDE: Final = 8_192
"""The longest side of a picture, in device pixels: within what every current browser decodes
and lays out, and twice the width of the widest screen a diagram is likely shown on."""

MAX_PICTURE_PIXELS: Final = 4_096 * 4_096
"""The most pixels one picture holds: a diagram 2,048 CSS pixels square at `RASTER_SCALE`. A
larger one is drawn at one device pixel per CSS pixel instead, and one too large even for that is
`too_large` — a diagram that size is not one a student can read on any screen."""

PICTURE_PAGES: Final = 2
"""Pages each process keeps ready to draw on, Mermaid already loaded: how many pictures it draws
at once. Two, so one slow diagram never holds up every other; each costs one renderer process
in the diagram browser, and a browser's connection limit is shared with the export workers
(`DIAGRAM_BROWSER_MAX_CLIENTS`)."""

_PAGE_DRAWS: Final = 200
"""How many diagrams a kept page draws before it is closed and a fresh one opened: whatever a
long-lived page accumulates — Mermaid's own state, anything a drawing left behind — is bounded,
for the price of one Mermaid load every couple of hundred pictures."""

_PICTURE_CACHE_BYTES: Final = 64 * 1024 * 1024
"""How many bytes of pictures a process keeps, most recently drawn first: the same diagram, shown
again, is not drawn again by this process. In memory and never in Redis, which holds queues and
credit buckets under `noeviction` and must never fill with pictures (`OPERATIONS.md`)."""

_REFUSED_ENTRY_BYTES: Final = 64
"""What a remembered refusal counts against `_PICTURE_CACHE_BYTES`: a reason, not a picture."""

_RECONNECT_SECONDS: Final = 5.0
"""How long a process waits, after failing to reach the diagram browser — refused, unanswered
or timed out — before trying again. Meanwhile every request answers at once that no picture can
be drawn, rather than each waiting out its own connection timeout against a browser that is
down, and a client is told to ask again after the wait (`retry_after`)."""


class _UnavailableError(Exception):
    """No picture can be drawn now: the browser is down, busy past the timeout, or waiting out
    `_RECONNECT_SECONDS`."""


@dataclass(frozen=True, slots=True)
class DiagramPictures:
    """One diagram as a client shows it: a PNG for each color scheme, at one layout size.

    `width` and `height` are CSS pixels, what the diagram occupies; each PNG holds `RASTER_SCALE`
    times as many in each dimension, or as many where that would be too large
    (`_picture_scale`). Both are drawn on a transparent ground."""

    light: bytes
    dark: bytes
    width: float
    height: float

    @property
    def size(self) -> int:
        """The bytes both pictures hold."""
        return len(self.light) + len(self.dark)


def _picture_scale(width: float, height: float) -> int:
    """The device pixels per CSS pixel a picture of this layout size is drawn at."""
    for scale in (RASTER_SCALE, 1):
        across, down = math.ceil(width * scale), math.ceil(height * scale)
        if max(across, down) <= MAX_PICTURE_SIDE and across * down <= MAX_PICTURE_PIXELS:
            return scale
    raise DiagramValidationError(
        DiagramInvalidReason.TOO_LARGE,
        f"the diagram lays out at {width:.0f} by {height:.0f} CSS pixels, too large to draw",
    )


def _entry_size(outcome: DiagramPictures | DiagramInvalidReason) -> int:
    """What a remembered outcome counts against `_PICTURE_CACHE_BYTES`."""
    return outcome.size if isinstance(outcome, DiagramPictures) else _REFUSED_ENTRY_BYTES


def _picture_key(spec: MermaidSpec | ChartSpec) -> bytes:
    """What identifies a diagram's pictures: its format and its whole validated specification."""
    if isinstance(spec, ChartSpec):
        payload = "chart\0" + spec.model_dump_json()
    else:
        payload = "mermaid\0" + spec.text
    return hashlib.sha256(payload.encode("utf-8")).digest()


_Outcome = DiagramPictures | DiagramInvalidReason | None
"""What one drawing ends in: its pictures, a refusal, or no picture now."""


@dataclass(slots=True)
class _KeptPage:
    """A page ready to draw on, and how many diagrams it has drawn."""

    page: Page
    draws: int = 0


class PictureRenderer:
    """Draws every diagram a client shows — charts and Mermaid alike — as `DiagramPictures`, in
    Eulen's diagram browser (`MermaidRenderer`'s browser and timeout, handed in by the composition
    root).

    **One connection per process, kept open, with `PICTURE_PAGES` pages ready.** A picture is
    asked for while a student waits, so it cannot pay for a browser launch and a Mermaid load
    each time (about 1.3 s, `MermaidRenderer.render`) on top of the drawing itself (about 0.1 to
    0.25 s a scheme, measured 2026-11-23). A page is reused only after a draw that finished: the
    host is emptied before every draw, a page whose draw failed, outlasted its timeout or was
    cancelled is closed with its context rather than trusted again, and every page is replaced
    after `_PAGE_DRAWS` drawings. The connection is re-made when it drops, and the Playwright
    driver too if it died.

    **Bounded waits.** Waiting for a free page, connecting and opening a page, and each step of a
    drawing are each bounded by the timeout; a connection that fails in any way — refused,
    unanswered, timed out — starts `_RECONNECT_SECONDS` of answering at once.

    **Drawn once.** Two requests for the same diagram while it is being drawn share the one
    drawing. Both outcomes of a drawing are remembered (`_PICTURE_CACHE_BYTES`), so neither is
    drawn again by this process.

    **Never a client's failure.** `pictures` returns `None` where no picture can be drawn now —
    no browser configured, the browser unreachable or busy, a draw that timed out — and raises
    `DiagramValidationError` only for a verdict on the specification itself: Mermaid refused it
    (`malformed`), or it is larger than any picture (`too_large`).
    """

    __slots__ = (
        "_browser",
        "_browser_url",
        "_cache",
        "_cached_bytes",
        "_drawing",
        "_driver",
        "_idle",
        "_lock",
        "_names",
        "_pages",
        "_retry_at",
        "_timeout_seconds",
    )

    def __init__(self, *, browser_url: str | None, timeout_seconds: float) -> None:
        self._browser_url = browser_url
        self._timeout_seconds = timeout_seconds
        self._lock = asyncio.Lock()
        self._pages = asyncio.Semaphore(PICTURE_PAGES)
        self._idle: list[_KeptPage] = []
        self._driver: Playwright | None = None
        self._browser: Browser | None = None
        self._retry_at = 0.0
        self._names = itertools.count()
        self._cache: OrderedDict[bytes, DiagramPictures | DiagramInvalidReason] = OrderedDict()
        self._cached_bytes = 0
        self._drawing: dict[bytes, asyncio.Future[_Outcome]] = {}

    def extension_states(self) -> dict[str, bool]:
        """The diagram extension's state for a role's startup line, as `MermaidRenderer` reports
        it: whether there is a browser to draw in."""
        return {DIAGRAMS_EXTENSION: self._browser_url is not None}

    def retry_after(self) -> float | None:
        """After `pictures` returned `None`: how many seconds until asking again could draw, or
        `None` where it never will (no browser is configured)."""
        if self._browser_url is None:
            return None
        return max(self._retry_at - time.monotonic(), _RECONNECT_SECONDS)

    async def pictures(
        self,
        spec: MermaidSpec | ChartSpec,
        *,
        admit: Callable[[], Awaitable[None]] | None = None,
    ) -> DiagramPictures | None:
        """`spec`'s pictures, or `None` where none can be drawn now.

        `admit` is awaited before a drawing is actually made — not for a remembered one, not for
        one already being drawn, and not when no browser can be reached — so a caller can count
        only the work it causes against a limit; whatever it raises propagates, and a request
        that was to share the drawing is answered `None`.
        """
        key = _picture_key(spec)
        remembered = self._cache.get(key)
        if remembered is not None:
            self._cache.move_to_end(key)
            return _answer(remembered)
        if self._browser_url is None or time.monotonic() < self._retry_at:
            return None
        drawing = self._drawing.get(key)
        if drawing is not None:
            return _answer(await asyncio.shield(drawing))
        # Registered before `admit`, which waits: a request that arrives meanwhile shares this one.
        drawing = asyncio.get_running_loop().create_future()
        self._drawing[key] = drawing
        try:
            if admit is not None:
                await admit()
            outcome = await self._outcome(self._browser_url, spec)
        except BaseException:
            drawing.set_result(None)
            raise
        else:
            drawing.set_result(outcome)
        finally:
            del self._drawing[key]
        if outcome is not None:
            self._remember(key, outcome)
        return _answer(outcome)

    async def close(self) -> None:
        """Close the connection and the Playwright driver; the process is shutting down."""
        async with self._lock:
            self._idle.clear()
            browser, driver = self._browser, self._driver
            self._browser = self._driver = None
            if browser is not None:
                with contextlib.suppress(Exception):
                    await browser.close()
            if driver is not None:
                with contextlib.suppress(Exception):
                    await driver.stop()

    async def _outcome(self, browser_url: str, spec: MermaidSpec | ChartSpec) -> _Outcome:
        """One drawing's outcome, logged — the pictures, a refusal, or `None` where none could be
        drawn now. Never logs the specification, a student's content (§25.1): Mermaid's own
        messages, which quote it, never leave the page (`_DRAW`)."""
        diagram_format = "chart" if isinstance(spec, ChartSpec) else "mermaid"
        started = time.perf_counter()
        try:
            drawn = await self._render(browser_url, spec)
        except DiagramValidationError as refused:
            logger.info(
                "A diagram was refused when drawn",
                extra={"diagram_format": diagram_format, "diagram_reason": refused.reason.value},
            )
            return refused.reason
        except _UnavailableError:
            logger.info(
                "No diagram pictures can be drawn now; the client shows its source",
                extra={"diagram_format": diagram_format},
            )
            return None
        except Exception:
            logger.warning(
                "A diagram's pictures could not be drawn; the client shows its source",
                exc_info=True,
                extra={"diagram_format": diagram_format},
            )
            return None
        logger.info(
            "Diagram pictures drawn",
            extra={
                "diagram_format": diagram_format,
                "diagram_picture_bytes": drawn.size,
                "diagram_render_seconds": round(time.perf_counter() - started, 3),
            },
        )
        return drawn

    def _remember(self, key: bytes, outcome: DiagramPictures | DiagramInvalidReason) -> None:
        """Keep `outcome`, forgetting the least recently shown pictures past the budget."""
        size = _entry_size(outcome)
        if size > _PICTURE_CACHE_BYTES:
            return
        replaced = self._cache.pop(key, None)
        if replaced is not None:
            self._cached_bytes -= _entry_size(replaced)
        self._cache[key] = outcome
        self._cached_bytes += size
        while self._cached_bytes > _PICTURE_CACHE_BYTES:
            _, forgotten = self._cache.popitem(last=False)
            self._cached_bytes -= _entry_size(forgotten)

    async def _render(self, browser_url: str, spec: MermaidSpec | ChartSpec) -> DiagramPictures:
        try:
            await asyncio.wait_for(self._pages.acquire(), timeout=self._timeout_seconds)
        except TimeoutError as error:
            raise _UnavailableError("every page stayed busy past the timeout") from error
        try:
            try:
                kept = await asyncio.wait_for(
                    self._ready_page(browser_url), timeout=self._timeout_seconds
                )
            except _UnavailableError:
                raise
            except Exception:
                await self._reset()
                raise
            try:
                drawn = await self._draw(kept.page, spec)
            except DiagramValidationError:
                await self._keep(kept)
                raise
            except BaseException as error:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(kept.page.context.close(), timeout=self._timeout_seconds)
                if isinstance(error, Exception) and not _timed_out(error):
                    await self._reset()
                raise
            await self._keep(kept)
            return drawn
        finally:
            self._pages.release()

    async def _reset(self) -> None:
        """Drop the connection and the driver after a failure that may have left either dead — a
        browser whose driver died can still say it is connected — and wait `_RECONNECT_SECONDS`
        before making both again. A drawing that merely took too long resets nothing: one heavy
        diagram must not take every other student's pictures with it."""
        async with self._lock:
            self._retry_at = time.monotonic() + _RECONNECT_SECONDS
            self._idle.clear()
            browser, driver = self._browser, self._driver
            self._browser = self._driver = None
        if browser is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(browser.close(), timeout=self._timeout_seconds)
        if driver is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(driver.stop(), timeout=self._timeout_seconds)

    async def _keep(self, kept: _KeptPage) -> None:
        """Put a page back to draw on again, or retire it after `_PAGE_DRAWS` drawings."""
        kept.draws += 1
        if kept.draws < _PAGE_DRAWS:
            self._idle.append(kept)
            return
        with contextlib.suppress(Exception):
            await asyncio.wait_for(kept.page.context.close(), timeout=self._timeout_seconds)

    async def _ready_page(self, browser_url: str) -> _KeptPage:
        """An idle page of the live connection, or a new one."""
        browser = await self._connected(browser_url)
        while self._idle:
            kept = self._idle.pop()
            if not kept.page.is_closed():
                return kept
        return _KeptPage(await _open_page(browser, self._timeout_seconds))

    async def _connected(self, browser_url: str) -> Browser:
        """The live connection, made — or made again, with a new driver if the last one died —
        if there is none. Any failure, cancellation by the caller's timeout included, starts
        `_RECONNECT_SECONDS` of answering at once."""
        async with self._lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            if time.monotonic() < self._retry_at:
                raise _UnavailableError("waiting before reaching the diagram browser again")
            self._idle.clear()
            self._browser = None
            connected = False
            try:
                if self._driver is None:
                    from playwright.async_api import async_playwright

                    self._driver = await async_playwright().start()
                self._browser = await self._driver.chromium.connect(
                    browser_url, timeout=self._timeout_seconds * 1000
                )
                connected = True
            finally:
                if not connected:
                    self._retry_at = time.monotonic() + _RECONNECT_SECONDS
                    driver, self._driver = self._driver, None
                    if driver is not None:
                        with contextlib.suppress(Exception):
                            await driver.stop()
            return self._browser

    async def _draw(self, page: Page, spec: MermaidSpec | ChartSpec) -> DiagramPictures:
        """Both pictures of `spec`, each step bounded by the timeout."""
        timeout = self._timeout_seconds
        captured: dict[ColorScheme, bytes] = {}
        if isinstance(spec, ChartSpec):
            width, height = float(_CHART_WIDTH), float(_canvas_height(spec))
            device = _picture_scale(width, height) == RASTER_SCALE
            for scheme in get_args(ColorScheme):
                svg = _chart_svg(spec, scheme).decode("utf-8")
                await asyncio.wait_for(page.evaluate(_PLACE, svg), timeout=timeout)
                captured[scheme] = await asyncio.wait_for(
                    _capture(page, device=device), timeout=timeout
                )
        else:
            text = drawable(spec)
            name = f"picture-{next(self._names)}"
            width = height = 0.0
            device = True
            for scheme in get_args(ColorScheme):
                size = await asyncio.wait_for(
                    _draw_mermaid(page, name, text, scheme), timeout=timeout
                )
                if scheme == "light":
                    width, height = size
                    device = _picture_scale(width, height) == RASTER_SCALE
                captured[scheme] = await asyncio.wait_for(
                    _capture(page, device=device), timeout=timeout
                )
        return DiagramPictures(
            light=captured["light"], dark=captured["dark"], width=width, height=height
        )


def _timed_out(error: Exception) -> bool:
    """Whether a drawing failed by taking too long — the timeout this module set, or one of
    Playwright's own — rather than because the browser broke."""
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError

    return isinstance(error, TimeoutError | PlaywrightTimeoutError)


def _answer(outcome: _Outcome) -> DiagramPictures | None:
    """A drawing's outcome as `pictures` answers it: the pictures, `None`, or the refusal raised."""
    if isinstance(outcome, DiagramInvalidReason):
        raise DiagramValidationError(outcome, "the diagram was refused when drawn")
    return outcome


__all__ = [
    "CHART_COLORS",
    "CHART_SLOTS",
    "DIAGRAMS_EXTENSION",
    "FENCE_LANGUAGES",
    "MAX_PICTURE_PIXELS",
    "MAX_PICTURE_SIDE",
    "MAX_PROBLEM_CHARACTERS",
    "MERMAID_CONFIGS",
    "MERMAID_DIRECTIVES",
    "MERMAID_SCRIPT_INTEGRITY",
    "MERMAID_VERSION",
    "NEUTRALS",
    "PICTURE_NEUTRALS",
    "PICTURE_PAGES",
    "RASTER_SCALE",
    "Appearance",
    "ChartColors",
    "ChartSeries",
    "ChartSpec",
    "ColorScheme",
    "DiagramFormat",
    "DiagramInvalidReason",
    "DiagramPictures",
    "DiagramRenderer",
    "DiagramValidationError",
    "FencedDiagram",
    "InlineDiagram",
    "MermaidRenderer",
    "MermaidSpec",
    "Neutrals",
    "PictureRenderer",
    "RenderedDiagram",
    "drawable",
    "fence_closed",
    "fence_format",
    "fenced_diagrams",
    "inline_diagrams",
    "markdown_lines",
    "mermaid_script",
    "problem_in",
    "render_chart",
    "scale_to_fit",
    "validate",
    "validate_chart",
    "validate_mermaid",
    "written_from_the_right",
]
