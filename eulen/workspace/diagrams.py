"""Diagrams as code — schema-validated, never trusted as a rendered image (§16.4.1,
§32.70).

**Two families, one obligation each.** §16.4.1 names Mermaid for flow/sequence/class/ER
diagrams and "a constrained chart schema" for plots. Both are validated server-side
before either reaches a client — "a malformed diagram specification fails validation
server-side and never reaches a client" is §11's own verification line for this phase —
and both can be rendered server-side for export embedding.

**Mermaid is validated structurally, not executed, to decide whether it is well-formed.**
This module never runs Mermaid's own parser to check a specification; it checks the
outer shape a real diagram must have (a recognised directive keyword, a bounded length,
none of Mermaid's own interactive constructs) and leaves full syntactic validity to the
renderer that actually draws it — the same posture `eulen/knowledge/ingestion` takes
toward a file it sniffs before a real parser touches it.

**`click`/`href`/inline script constructs are refused outright**, because Mermaid supports
node-level interactivity that can carry a URL or a callback, and a diagram is content a
model wrote from a student's own conversation — the same untrusted-content posture
§21.4's retrieval-side choke point takes toward a fetched page, applied here to a
generated one. The renderer additionally runs with `securityLevel: 'strict'`, which is
defence in depth rather than the only check.

**Chart rendering needs no new dependency.** The constrained schema below is a bar, line
or pie chart over labelled data — simple enough to draw as SVG directly, in bounded, pure
Python, without a plotting library's fonts, backends and transitive weight for a shape
this small.

**What an export embeds is a `RenderedDiagram`** — SVG where the renderer drew vectors and
the format can hold them (a chart in a PDF), PNG everywhere else. DOCX cannot hold SVG
(`python-docx` embeds raster images only), so a chart bound for DOCX is rasterised by
`eulen/workspace/export/pdf_export.py`'s `rasterise` — through the same WeasyPrint the PDF
draws it with, so a chart looks the same in both files, Arabic labels included.

**Mermaid rendering is genuinely optional, and unavailable is not an error** (§32.44).
It runs the same hosted-Chromium-over-CDP pattern §32.43's rung 3 already uses
(`eulen/knowledge/external/fetch.py`), on Eulen's own `DIAGRAM_RENDER_CDP_URL` rather than
the fetch ladder's `BROWSER_CDP_URL` — the two connect to browsers for unrelated reasons
and sharing one variable would make an operator's dashboard unable to tell a rendering
outage from a retrieval one. With nothing configured, the diagram specification is still
validated and still returned to a client's own renderer; only the picture a DOCX or PDF
export would embed is what a missing value withholds, and the export carries the diagram's
labelled source in its place.

**The browser returns a PNG of the diagram, not its SVG.** Mermaid draws flowchart and class
diagram labels as HTML inside `<foreignObject>`, which only a browser lays out: WeasyPrint's
SVG renderer has no `foreignObject` at all, so an embedded Mermaid SVG would reach the PDF
as empty boxes (measured 2026-09-27: every flowchart and class-diagram label is a
`foreignObject`, none a `<text>`). Mermaid's SVG-text mode avoids that but breaks Arabic
labels under a non-browser renderer (measured the same day: resvg dropped the first letter of
each label to a line of its own). A screenshot of what Chromium drew is Mermaid rendered
exactly as the student saw it, shaped by the browser's own text engine, and it embeds
unchanged in either format.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from playwright.async_api import Page

logger = logging.getLogger(__name__)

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
    r"\bclick\b|\bhref\b|</?script|javascript:|%%\{\s*init\b", re.IGNORECASE
)
"""Mermaid's own interactivity and init-directive surface, refused outright.

`click` and `href` attach a URL or a callback to a node; `%%{init: ...}%%` can override
the renderer's own configuration, including the security level this module sets
explicitly below. None of §16.4.1's four families needs any of this to be a correct
diagram, so refusing it costs nothing a real diagram wants.

`</?script` catches both directions of the tag, not only `<script`. A specification is
rendered by a client's own Mermaid as well as by `MermaidRenderer`, and markup that can
open or close a script block has no place in any of §16.4.1's four families. The server's
renderer never places the text in markup at all — it reaches Mermaid as a call argument —
so this pattern protects every other renderer the specification reaches, not that one.
"""


class DiagramValidationError(ValueError):
    """A diagram specification failed §16.4.1's server-side validation."""


class MermaidSpec(BaseModel):
    """A validated Mermaid specification, held as text (§16.4.1)."""

    model_config = ConfigDict(frozen=True)

    text: str


class ChartSeries(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, max_length=100)
    values: tuple[float, ...] = Field(min_length=1, max_length=200)


class ChartSpec(BaseModel):
    """§16.4.1's "constrained chart schema" — a bar, line or pie chart over labelled
    data, and nothing else."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["bar", "line", "pie"]
    title: str = Field(default="", max_length=200)
    categories: tuple[str, ...] = Field(min_length=1, max_length=200)
    series: tuple[ChartSeries, ...] = Field(min_length=1, max_length=20)

    def model_post_init(self, __context: object) -> None:
        for series in self.series:
            if len(series.values) != len(self.categories):
                raise ValueError(
                    f"series {series.name!r} has {len(series.values)} values for "
                    f"{len(self.categories)} categories"
                )
        if self.kind == "pie" and len(self.series) != 1:
            raise ValueError("a pie chart takes exactly one series")


def validate_mermaid(spec: str, *, max_characters: int) -> MermaidSpec:
    """§16.4.1's Mermaid validation: a recognised directive, bounded, and free of the
    interactive constructs a generated diagram never needs.
    """
    stripped = spec.strip()
    if not stripped:
        raise DiagramValidationError("a Mermaid specification must not be empty")
    if len(stripped) > max_characters:
        raise DiagramValidationError(
            f"the specification is {len(stripped)} characters, over the "
            f"{max_characters}-character bound"
        )
    first_line = stripped.splitlines()[0].strip()
    if not any(first_line.startswith(directive) for directive in MERMAID_DIRECTIVES):
        raise DiagramValidationError(
            f"{first_line!r} does not open with a recognised Mermaid directive"
        )
    if _DISALLOWED_PATTERN.search(stripped):
        raise DiagramValidationError(
            "the specification uses a disallowed construct (click/href/script/init)"
        )
    return MermaidSpec(text=stripped)


def validate_chart(spec: dict[str, object]) -> ChartSpec:
    """§16.4.1's chart validation, against the constrained schema above."""
    try:
        return ChartSpec.model_validate(spec)
    except Exception as error:
        raise DiagramValidationError(str(error)) from error


def validate(
    diagram_format: Literal["mermaid", "chart"],
    spec: str,
    *,
    max_characters: int,
) -> MermaidSpec | ChartSpec:
    """Validate one diagram specification, dispatching on its declared format."""
    if diagram_format == "mermaid":
        return validate_mermaid(spec, max_characters=max_characters)
    try:
        parsed = json.loads(spec)
    except ValueError as error:
        raise DiagramValidationError(f"chart specification is not valid JSON: {error}") from error
    if not isinstance(parsed, dict):
        raise DiagramValidationError("chart specification must be a JSON object")
    return validate_chart(parsed)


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


# --------------------------------------------------------------- chart SVG rendering ---

_CHART_WIDTH: Final = 640
_CHART_HEIGHT: Final = 400
_MARGIN: Final = 48
_PALETTE: Final[tuple[str, ...]] = (
    "#4C72B0", "#DD8452", "#55A868", "#C44E52", "#8172B2",
    "#937860", "#DA8BC3", "#8C8C8C", "#CCB974", "#64B5CD",
)  # fmt: skip


_FONT_FAMILY: Final = "Noto Sans,Noto Naskh Arabic,sans-serif"
"""The faces `export/pdf_export.py`'s stylesheet sets a document's own text in, so a chart's
labels match the prose around them — and its Arabic is set in Noto Naskh rather than in
whatever face a bare `sans-serif` resolves to on the machine rendering it (DejaVu, on a CI
runner). Comma-separated with no spaces or quotes: WeasyPrint's SVG text splits the
attribute on commas and strips quotes but not whitespace, so `'Noto Naskh Arabic'` after
a space would name no installed face."""


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def render_chart_svg(chart: ChartSpec) -> bytes:
    """Render a validated chart to SVG — bar, line or pie, in bounded pure Python.

    Simple deliberately: §16.4.1 names a *constrained* schema, and a hand-drawn chart of
    labelled categories and one or a few series is what that schema actually describes.
    Nothing here reads a font file or shells out; every glyph is the viewer's own,
    exactly as any other inline SVG text element is.
    """
    body = _render_pie(chart) if chart.kind == "pie" else _render_cartesian(chart)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{_CHART_WIDTH}" '
        f'height="{_CHART_HEIGHT}" viewBox="0 0 {_CHART_WIDTH} {_CHART_HEIGHT}">'
        f'<rect width="100%" height="100%" fill="white"/>'
        f'<text x="{_CHART_WIDTH / 2}" y="24" text-anchor="middle" '
        f'font-family="{_FONT_FAMILY}" font-size="16" font-weight="bold">'
        f"{_escape(chart.title)}</text>"
        f"{body}</svg>"
    )
    return svg.encode("utf-8")


def render_chart(chart: ChartSpec) -> RenderedDiagram:
    """A validated chart as the SVG `render_chart_svg` draws, with its layout size."""
    return RenderedDiagram(
        data=render_chart_svg(chart),
        media_type="image/svg+xml",
        width=_CHART_WIDTH,
        height=_CHART_HEIGHT,
    )


def _render_cartesian(chart: ChartSpec) -> str:
    plot_left = _MARGIN + 20
    plot_right = _CHART_WIDTH - _MARGIN
    plot_top = _MARGIN
    plot_bottom = _CHART_HEIGHT - _MARGIN
    plot_width = plot_right - plot_left
    plot_height = plot_bottom - plot_top

    all_values = [value for series in chart.series for value in series.values]
    maximum = max(all_values) if all_values else 0.0
    minimum = min(0.0, min(all_values) if all_values else 0.0)
    span = (maximum - minimum) or 1.0

    def y_of(value: float) -> float:
        return plot_bottom - (value - minimum) / span * plot_height

    parts: list[str] = [
        f'<line x1="{plot_left}" y1="{plot_bottom}" x2="{plot_right}" y2="{plot_bottom}" '
        f'stroke="black" stroke-width="1"/>',
        f'<line x1="{plot_left}" y1="{plot_top}" x2="{plot_left}" y2="{plot_bottom}" '
        f'stroke="black" stroke-width="1"/>',
    ]

    category_count = len(chart.categories)
    slot_width = plot_width / category_count

    for index, label in enumerate(chart.categories):
        x = plot_left + slot_width * (index + 0.5)
        parts.append(
            f'<text x="{x:.1f}" y="{plot_bottom + 16}" text-anchor="middle" '
            f'font-family="{_FONT_FAMILY}" font-size="11">{_escape(label)}</text>'
        )

    if chart.kind == "bar":
        series_count = len(chart.series)
        bar_group_width = slot_width * 0.7
        bar_width = bar_group_width / series_count
        for series_index, series in enumerate(chart.series):
            colour = _PALETTE[series_index % len(_PALETTE)]
            for category_index, value in enumerate(series.values):
                x = (
                    plot_left
                    + slot_width * category_index
                    + slot_width * 0.15
                    + bar_width * series_index
                )
                y = y_of(value)
                height = plot_bottom - y
                parts.append(
                    f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_width:.1f}" '
                    f'height="{height:.1f}" fill="{colour}"/>'
                )
    else:  # line
        for series_index, series in enumerate(chart.series):
            colour = _PALETTE[series_index % len(_PALETTE)]
            points = " ".join(
                f"{plot_left + slot_width * (index + 0.5):.1f},{y_of(value):.1f}"
                for index, value in enumerate(series.values)
            )
            parts.append(
                f'<polyline points="{points}" fill="none" stroke="{colour}" stroke-width="2"/>'
            )

    legend_y = _MARGIN - 8
    for series_index, series in enumerate(chart.series):
        colour = _PALETTE[series_index % len(_PALETTE)]
        legend_x = plot_left + series_index * 120
        parts.append(
            f'<rect x="{legend_x}" y="{legend_y - 10}" width="10" height="10" fill="{colour}"/>'
        )
        parts.append(
            f'<text x="{legend_x + 14}" y="{legend_y - 1}" font-family="{_FONT_FAMILY}" '
            f'font-size="11">{_escape(series.name)}</text>'
        )
    return "".join(parts)


def _render_pie(chart: ChartSpec) -> str:
    import math

    centre_x = _CHART_WIDTH / 2
    centre_y = _CHART_HEIGHT / 2 + 10
    radius = min(_CHART_WIDTH, _CHART_HEIGHT) / 2 - _MARGIN - 20

    values = chart.series[0].values
    total = sum(values) or 1.0
    parts: list[str] = []
    angle = -math.pi / 2
    for index, value in enumerate(values):
        sweep = (value / total) * 2 * math.pi
        end_angle = angle + sweep
        x1 = centre_x + radius * math.cos(angle)
        y1 = centre_y + radius * math.sin(angle)
        x2 = centre_x + radius * math.cos(end_angle)
        y2 = centre_y + radius * math.sin(end_angle)
        large_arc = 1 if sweep > math.pi else 0
        colour = _PALETTE[index % len(_PALETTE)]
        label = chart.categories[index] if index < len(chart.categories) else ""
        parts.append(
            f'<path d="M {centre_x:.1f} {centre_y:.1f} L {x1:.1f} {y1:.1f} '
            f'A {radius:.1f} {radius:.1f} 0 {large_arc} 1 {x2:.1f} {y2:.1f} Z" '
            f'fill="{colour}"><title>{_escape(label)}</title></path>'
        )
        angle = end_angle

    legend_y = _CHART_HEIGHT - _MARGIN + 8
    for index, label in enumerate(chart.categories):
        colour = _PALETTE[index % len(_PALETTE)]
        legend_x = _MARGIN + (index % 4) * 140
        row = index // 4
        parts.append(
            f'<rect x="{legend_x}" y="{legend_y + row * 14}" width="10" height="10" '
            f'fill="{colour}"/>'
        )
        parts.append(
            f'<text x="{legend_x + 14}" y="{legend_y + row * 14 + 9}" '
            f'font-family="{_FONT_FAMILY}" font-size="11">{_escape(label)}</text>'
        )
    return "".join(parts)


# ---------------------------------------------------------------- Mermaid rendering ---

_MERMAID_VERSION: Final = "11.17.2"
"""The Mermaid release every server-side render runs, pinned exactly.

A floating tag would change what a render draws with no change to this repository, and an
integrity hash cannot be stated for a file that moves. 11 is the line Mermaid maintains
beside 12.0.0 (2026-09-10), which re-lays out and recolours existing flowcharts, class and
ER diagrams by default; a move to 12 is a deliberate change of how students' diagrams
look, made here with a new hash, not something a CDN decides."""

_MERMAID_SCRIPT_URL: Final = (
    f"https://cdn.jsdelivr.net/npm/mermaid@{_MERMAID_VERSION}/dist/mermaid.min.js"
)
"""The one external fetch a render makes, from the hosted browser rather than from Eulen,
and only when a Mermaid render is actually requested with `DIAGRAM_RENDER_CDP_URL`
configured. `jsdelivr` is a public CDN rather than a paid vendor — no new provisioning, no
new cost line, exactly what §32.70 requires of this feature."""

_MERMAID_SCRIPT_INTEGRITY: Final = (
    "sha384-EOXBFmc3gx5mb+vn0vPvvGqACToJD24hhacX5Yx+8NUUQrHIle/Qi5Bg9o3zKwW2"
)
"""Subresource Integrity for `_MERMAID_SCRIPT_URL`: the browser refuses to run a script
whose bytes differ, so a compromised or altered CDN copy fails the render — and the export
carries the diagram's source — rather than executing. Computed from the file, which is
byte-identical to `dist/mermaid.min.js` in the npm tarball whose `sha512` npm publishes for
11.17.2."""

_MERMAID_PAGE: Final = (
    '<!doctype html><html><head><meta charset="utf-8">'
    "<style>html, body { margin: 0; background: white; }</style></head>"
    '<body><div id="diagram"></div>'
    f'<script src="{_MERMAID_SCRIPT_URL}" integrity="{_MERMAID_SCRIPT_INTEGRITY}" '
    'crossorigin="anonymous"></script></body></html>'
)
"""The page every render draws in. It carries no specification: a diagram reaches Mermaid as
an argument to `_DRAW`, serialised by the browser protocol as data, so nothing a student or
a model wrote is ever parsed as this page's markup or script."""

_INITIALISE: Final = (
    "mermaid.initialize({startOnLoad: false, securityLevel: 'strict', "
    "suppressErrorRendering: true})"
)
"""`strict` sanitises every label and disables interactivity — defence in depth behind
`_DISALLOWED_PATTERN`. Evaluated rather than written into the page so that a script the
integrity check refused fails here, once, as the whole session being unavailable, instead
of once per diagram."""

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


@dataclass(frozen=True, slots=True)
class MermaidRenderer:
    """Renders validated Mermaid specifications to PNG, over a hosted Chromium reached by
    CDP — the same client `eulen/knowledge/external/fetch.py`'s rung 3 already uses, on
    Eulen's own connection rather than the fetch ladder's (see this module's docstring for
    why the two are not the same variable).
    """

    cdp_url: str | None
    timeout_seconds: float

    async def render(self, specs: Sequence[MermaidSpec]) -> list[RenderedDiagram | None]:
        """Each specification's picture, in order, or `None` where there is none.

        **One browser session per call.** An export's diagrams share it, so the pinned
        Mermaid is fetched once rather than once per diagram (measured 2026-09-27: about a
        second and a half to connect and load, then about 0.15 s a diagram), and the session
        belongs to one export — one student's content — as rung 3's per-fetch session does.

        **Never raises.** An unrenderable diagram degrades the export that would have
        embedded it to carrying its source, and a caller that could not tell "not
        configured" from "the specification broke the renderer" would have to guess which —
        this collapses both into the one honest fact a caller needs, which is that there is
        no picture. A specification Mermaid refuses costs only its own picture; a render that
        outlasts `timeout_seconds` ends the session, because a browser that has stopped
        answering will not answer the next diagram either.
        """
        if self.cdp_url is None or not specs:
            return [None] * len(specs)
        drawn: list[RenderedDiagram | None] = []
        try:
            await self._render(self.cdp_url, specs, drawn)
        except Exception:
            logger.warning(
                "Mermaid rendering was unavailable; the remaining diagrams embed as source",
                exc_info=True,
                extra={"diagram_count": len(specs), "diagram_rendered": len(drawn)},
            )
        return drawn + [None] * (len(specs) - len(drawn))

    async def _render(
        self, cdp_url: str, specs: Sequence[MermaidSpec], drawn: list[RenderedDiagram | None]
    ) -> None:
        from playwright.async_api import async_playwright

        timeout_ms = self.timeout_seconds * 1000
        async with async_playwright() as driver:
            browser = await driver.chromium.connect_over_cdp(cdp_url, timeout=timeout_ms)
            try:
                context = await browser.new_context(device_scale_factor=RASTER_SCALE)
                page = await context.new_page()
                page.set_default_timeout(timeout_ms)
                await page.set_content(_MERMAID_PAGE)
                await page.evaluate(_INITIALISE)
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
        png = await page.locator("#diagram > svg").screenshot(type="png")
    except PlaywrightError as error:
        logger.warning(
            "A Mermaid diagram could not be rendered; it embeds as source",
            extra={"diagram_index": index, "diagram_error": type(error).__name__},
        )
        return None
    return RenderedDiagram(data=png, media_type="image/png", width=width, height=height)


__all__ = [
    "MERMAID_DIRECTIVES",
    "RASTER_SCALE",
    "ChartSeries",
    "ChartSpec",
    "DiagramValidationError",
    "MermaidRenderer",
    "MermaidSpec",
    "RenderedDiagram",
    "render_chart",
    "render_chart_svg",
    "validate",
    "validate_chart",
    "validate_mermaid",
]
