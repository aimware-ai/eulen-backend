"""Diagrams as code — schema-validated, never trusted as a rendered image (§16.4.1,
§32.70).

**Two families, one obligation each.** §16.4.1 names Mermaid for flow/sequence/class/ER
diagrams and "a constrained chart schema" for plots. Both are validated server-side
before either reaches a client — "a malformed diagram specification fails validation
server-side and never reaches a client" is §11's own verification line for this phase —
and both can be rendered server-side to SVG for export embedding.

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

**Mermaid rendering is genuinely optional, and unavailable is not an error** (§32.44).
It runs the same hosted-Chromium-over-CDP pattern §32.43's rung 3 already uses
(`eulen/knowledge/external/fetch.py`), on Eulen's own `DIAGRAM_RENDER_CDP_URL` rather than
the fetch ladder's `BROWSER_CDP_URL` — the two connect to browsers for unrelated reasons
and sharing one variable would make an operator's dashboard unable to tell a rendering
outage from a retrieval one. With nothing configured, the diagram specification is still
validated and still returned to a client's own renderer; only the pre-rendered SVG a
DOCX/PDF/PPTX export would embed is what a missing value withholds.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from eulen.pricing.bounds import billed_minutes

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

`</?script` catches both directions of the tag, not only `<script`: `_mermaid_page`
embeds this text inside an inline `<script>` block, and a `</script>` substring closes
that block early regardless of the JS string context it sits inside — the failure
`_script_safe_json`'s escaping is the load-bearing defence against, with this pattern
as the second, independent layer rather than the only one.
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


# --------------------------------------------------------------- chart SVG rendering ---

_CHART_WIDTH: Final = 640
_CHART_HEIGHT: Final = 400
_MARGIN: Final = 48
_PALETTE: Final[tuple[str, ...]] = (
    "#4C72B0", "#DD8452", "#55A868", "#C44E52", "#8172B2",
    "#937860", "#DA8BC3", "#8C8C8C", "#CCB974", "#64B5CD",
)  # fmt: skip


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
        f'font-family="sans-serif" font-size="16" font-weight="bold">'
        f"{_escape(chart.title)}</text>"
        f"{body}</svg>"
    )
    return svg.encode("utf-8")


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
            f'font-family="sans-serif" font-size="11">{_escape(label)}</text>'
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
            f'<text x="{legend_x + 14}" y="{legend_y - 1}" font-family="sans-serif" '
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
            f'font-family="sans-serif" font-size="11">{_escape(label)}</text>'
        )
    return "".join(parts)


# ------------------------------------------------------------ Mermaid SVG rendering ---

_MERMAID_SCRIPT_URL: Final = "https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.min.js"
"""The one external fetch this module ever makes, and only when a Mermaid render is
actually requested with `DIAGRAM_RENDER_CDP_URL` configured. `jsdelivr` is a public CDN
rather than a paid vendor — no new provisioning, no new cost line, exactly what §32.70
requires of this feature."""


@dataclass(frozen=True, slots=True)
class RenderedDiagrams:
    """One export's Mermaid diagrams as SVG, by the caller's own key, and the hosted-browser
    minutes the session was billed for — `0` where no session was opened."""

    svgs: Mapping[int, bytes]
    minutes: int


@dataclass(frozen=True, slots=True)
class MermaidRenderer:
    """Renders validated Mermaid specifications to SVG, over a hosted Chromium reached
    by CDP — the same client `eulen/knowledge/external/fetch.py`'s rung 3 already uses,
    on Eulen's own connection rather than the fetch ladder's (see this module's
    docstring for why the two are not the same variable).

    **One session per export, however many diagrams it holds.** The hosted browser bills
    per session minute with a one-minute minimum, so a session per diagram would bill a
    ten-diagram document ten minutes for seconds of work (§18.9).
    """

    cdp_url: str | None
    timeout_seconds: float

    @property
    def is_configured(self) -> bool:
        return bool(self.cdp_url)

    def minutes_bound(self, count: int) -> int:
        """The most minutes rendering `count` diagrams can be billed: the connection and
        each diagram, every one bounded by the render timeout."""
        return billed_minutes(self.timeout_seconds * (count + 1))

    async def render_all(self, specs: Mapping[int, MermaidSpec]) -> RenderedDiagrams:
        """Every diagram that rendered, and the minutes the session was billed for.

        Never raises: an unrenderable diagram degrades the export that would have embedded
        it to its labelled source, and a caller that could not tell "not configured" from
        "the specification broke the renderer" would have to guess which. The session is
        billed from the moment it opens, whatever happens after, so its minutes are
        reported even when every diagram in it failed.
        """
        if self.cdp_url is None or not specs:
            return RenderedDiagrams(svgs={}, minutes=0)
        svgs: dict[int, bytes] = {}
        opened: list[float] = []
        try:
            async with asyncio.timeout(self.timeout_seconds * (len(specs) + 1)):
                await self._render(specs, svgs, opened)
        except Exception:
            logger.warning("Mermaid rendering failed; diagrams embed as text only", exc_info=True)
        minutes = billed_minutes(time.monotonic() - opened[0]) if opened else 0
        return RenderedDiagrams(svgs=svgs, minutes=minutes)

    async def _render(
        self, specs: Mapping[int, MermaidSpec], svgs: dict[int, bytes], opened: list[float]
    ) -> None:
        from playwright.async_api import async_playwright

        assert self.cdp_url is not None, "render_all() checks configuration before this"
        wait = self.timeout_seconds * 1000
        async with async_playwright() as driver:
            browser = await driver.chromium.connect_over_cdp(self.cdp_url, timeout=wait)
            opened.append(time.monotonic())
            try:
                context = await browser.new_context()
                page = await context.new_page()
                for key, spec in specs.items():
                    try:
                        await page.set_content(_mermaid_page(spec.text), timeout=wait)
                        await page.wait_for_selector("#diagram svg", timeout=wait)
                        svg = await page.eval_on_selector("#diagram svg", "node => node.outerHTML")
                    except Exception:
                        logger.warning(
                            "A Mermaid diagram failed to render; it embeds as text only",
                            exc_info=True,
                        )
                        continue
                    svgs[key] = str(svg).encode("utf-8")
                await context.close()
            finally:
                await browser.close()


def _script_safe_json(value: str) -> str:
    """`json.dumps`, hardened for embedding inside an inline `<script>` block.

    `json.dumps` escapes quotes and backslashes but leaves `<`, `>`, `&` and the two
    JS line-terminator code points untouched — and an HTML parser reads `</script`
    inside that string as the *tag's own* close, regardless of JS string context. A
    Mermaid specification is student-authored content reaching an execution context
    (§21.4's untrusted-content posture, applied here rather than to a fetched page), so
    this is the load-bearing escape rather than a redundant one — `_DISALLOWED_PATTERN`
    below is defence in depth on top of it, not a substitute for it.
    """
    encoded = json.dumps(value)
    return (
        encoded.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace(" ", "\u2028")
        .replace(" ", "\u2029")
    )


def _mermaid_page(spec_text: str) -> str:
    """A minimal page that loads `mermaid.js`, renders `spec_text` with a strict
    security level, and leaves the resulting `<svg>` in `#diagram` for extraction."""
    encoded = _script_safe_json(spec_text)
    return (
        '<!doctype html><html><body><div id="diagram"></div>'
        f'<script src="{_MERMAID_SCRIPT_URL}"></script>'
        "<script>"
        "mermaid.initialize({startOnLoad: false, securityLevel: 'strict'});"
        f"mermaid.render('rendered', {encoded}).then(function(result) "
        "{ document.getElementById('diagram').innerHTML = result.svg; });"
        "</script></body></html>"
    )


__all__ = [
    "MERMAID_DIRECTIVES",
    "ChartSeries",
    "ChartSpec",
    "DiagramValidationError",
    "MermaidRenderer",
    "MermaidSpec",
    "render_chart_svg",
    "validate",
    "validate_chart",
    "validate_mermaid",
]
