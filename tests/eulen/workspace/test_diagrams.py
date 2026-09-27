"""§16.4.1's diagrams-as-code obligations: schema validation, chart SVG rendering, and
Mermaid rendering to the PNG an export embeds.

Phase 11's verification item: *a malformed diagram specification fails validation
server-side and never reaches a client.*

**The Mermaid renders run in a real Chromium, reached over CDP exactly as the hosted browser
is**, and fetch the pinned, integrity-checked Mermaid from its CDN. Where no Chromium is
installed they skip, saying why. They cannot skip in CI: `.github/workflows/ci.yml` installs
Playwright's headless Chromium and launches it as its own step before the suite runs, so a
missing browser fails the build instead of quietly dropping the only test of what a Mermaid
render actually draws.
"""

from __future__ import annotations

import asyncio
import io
import json
import socket
from collections.abc import AsyncIterator

import httpx2
import pytest
from PIL import Image

from eulen.workspace import diagrams


def test_a_flowchart_specification_validates() -> None:
    validated = diagrams.validate_mermaid("flowchart TD\nA-->B", max_characters=1_000)
    assert validated.text.startswith("flowchart")


@pytest.mark.parametrize("directive", diagrams.MERMAID_DIRECTIVES)
def test_every_named_directive_is_accepted(directive: str) -> None:
    diagrams.validate_mermaid(f"{directive}\nsomething", max_characters=1_000)


def test_an_unrecognised_directive_is_refused() -> None:
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_mermaid("pie title x\n", max_characters=1_000)


def test_an_empty_specification_is_refused() -> None:
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_mermaid("   ", max_characters=1_000)


def test_an_oversized_specification_is_refused() -> None:
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_mermaid("flowchart TD\n" + "A-->B\n" * 1_000, max_characters=100)


@pytest.mark.parametrize(
    "spec",
    [
        "flowchart TD\nclick A callback",
        'flowchart TD\nA --> B\nclick A href "https://example.com"',
        "flowchart TD\n<script>alert(1)</script>",
        "%%{init: {'theme':'dark'}}%%\nflowchart TD\nA-->B",
    ],
)
def test_interactive_and_init_constructs_are_refused(spec: str) -> None:
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_mermaid(spec, max_characters=1_000)


def test_a_bar_chart_validates() -> None:
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "title": "Scores",
            "categories": ["Q1", "Q2"],
            "series": [{"name": "2026", "values": [1.0, 2.0]}],
        }
    )
    assert chart.kind == "bar"


def test_a_series_length_mismatch_is_refused() -> None:
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_chart(
            {
                "kind": "bar",
                "categories": ["Q1", "Q2"],
                "series": [{"name": "2026", "values": [1.0]}],
            }
        )


def test_a_pie_chart_takes_exactly_one_series() -> None:
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_chart(
            {
                "kind": "pie",
                "categories": ["A", "B"],
                "series": [
                    {"name": "one", "values": [1.0, 2.0]},
                    {"name": "two", "values": [3.0, 4.0]},
                ],
            }
        )


def test_validate_dispatches_on_declared_format() -> None:
    chart_spec = json.dumps(
        {"kind": "line", "categories": ["A"], "series": [{"name": "s", "values": [1.0]}]}
    )
    parsed_chart = diagrams.validate("chart", chart_spec, max_characters=1_000)
    parsed_mermaid = diagrams.validate("mermaid", "graph TD\nA-->B", max_characters=1_000)
    assert isinstance(parsed_chart, diagrams.ChartSpec)
    assert isinstance(parsed_mermaid, diagrams.MermaidSpec)


def test_malformed_json_chart_specification_is_refused() -> None:
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate("chart", "{not json", max_characters=1_000)


def test_a_chart_specification_that_is_not_an_object_is_refused() -> None:
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate("chart", "[1, 2, 3]", max_characters=1_000)


def test_bar_chart_svg_renders_every_category_and_series() -> None:
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "title": "Enrolment",
            "categories": ["Fall", "Spring"],
            "series": [
                {"name": "2025", "values": [100.0, 120.0]},
                {"name": "2026", "values": [110.0, 130.0]},
            ],
        }
    )
    svg = diagrams.render_chart_svg(chart)
    text = svg.decode("utf-8")
    assert text.startswith("<svg")
    assert "Enrolment" in text
    assert "Fall" in text and "Spring" in text
    assert "2025" in text and "2026" in text


def test_pie_chart_svg_renders_a_wedge_per_category() -> None:
    chart = diagrams.validate_chart(
        {
            "kind": "pie",
            "categories": ["A", "B", "C"],
            "series": [{"name": "share", "values": [1.0, 2.0, 3.0]}],
        }
    )
    svg = diagrams.render_chart_svg(chart).decode("utf-8")
    assert svg.count("<path") == 3


def test_line_chart_svg_renders_a_polyline_per_series() -> None:
    chart = diagrams.validate_chart(
        {
            "kind": "line",
            "categories": ["A", "B", "C"],
            "series": [
                {"name": "one", "values": [1.0, 2.0, 3.0]},
                {"name": "two", "values": [3.0, 2.0, 1.0]},
            ],
        }
    )
    svg = diagrams.render_chart_svg(chart).decode("utf-8")
    assert svg.count("<polyline") == 2


def test_chart_titles_are_escaped_against_markup_injection() -> None:
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "title": "<script>alert(1)</script>",
            "categories": ["A"],
            "series": [{"name": "s", "values": [1.0]}],
        }
    )
    svg = diagrams.render_chart_svg(chart).decode("utf-8")
    assert "<script>" not in svg
    assert "&lt;script&gt;" in svg


def test_a_chart_renders_as_its_svg_at_its_layout_size() -> None:
    chart = diagrams.validate_chart(
        {"kind": "bar", "categories": ["A"], "series": [{"name": "s", "values": [1.0]}]}
    )

    rendered = diagrams.render_chart(chart)

    assert rendered.media_type == "image/svg+xml"
    assert rendered.data == diagrams.render_chart_svg(chart)
    assert (rendered.width, rendered.height) == (640, 400)


async def test_an_unconfigured_renderer_degrades_to_none_rather_than_raising() -> None:
    renderer = diagrams.MermaidRenderer(cdp_url=None, timeout_seconds=5.0)
    spec = diagrams.validate_mermaid("flowchart TD\nA-->B", max_characters=1_000)
    assert await renderer.render([spec, spec]) == [None, None]


def test_a_closing_script_tag_is_refused_at_validation_even_with_no_opening_tag() -> None:
    """A payload using only `</script>` (no literal `<script`) still breaks out of the
    inline `<script>` block `_mermaid_page` builds, and must be caught here rather than
    relying solely on the embedding-time escape."""
    payload = "flowchart TD\nA-->B</script><img src=x onerror=alert(1)>"
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_mermaid(payload, max_characters=1_000)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


def _refused_endpoint() -> str:
    """A CDP URL on a local port nothing is listening on, so the connection is refused."""
    return f"http://127.0.0.1:{_free_port()}"


async def test_a_renderer_whose_browser_cannot_be_reached_degrades_to_none() -> None:
    """Configured is not available (§32.44): the export embeds the diagram as text rather
    than failing, and the caller is not asked to tell the two apart."""
    renderer = diagrams.MermaidRenderer(cdp_url=_refused_endpoint(), timeout_seconds=10.0)
    spec = diagrams.validate_mermaid("flowchart TD\nA-->B", max_characters=1_000)

    assert await renderer.render([spec]) == [None]


async def test_rendering_nothing_opens_no_session() -> None:
    renderer = diagrams.MermaidRenderer(cdp_url=_refused_endpoint(), timeout_seconds=10.0)

    assert await renderer.render([]) == []


# ------------------------------------------------------- Mermaid, in a real browser ---


@pytest.fixture
async def browser_endpoint() -> AsyncIterator[str]:
    """A local headless Chromium with its CDP endpoint open — what `DIAGRAM_RENDER_CDP_URL`
    names in a deployment, served here by the browser Playwright installs."""
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    async with async_playwright() as driver:
        try:
            browser = await driver.chromium.launch(args=[f"--remote-debugging-port={port}"])
        except PlaywrightError as error:
            pytest.skip(f"No local Chromium to render with: {error.message.splitlines()[0]}")
        try:
            async with httpx2.AsyncClient() as client:
                for _ in range(100):
                    try:
                        if (await client.get(f"{endpoint}/json/version")).is_success:
                            break
                    except httpx2.TransportError:
                        pass
                    await asyncio.sleep(0.1)
            yield endpoint
        finally:
            await browser.close()


def _mermaid(text: str) -> diagrams.MermaidSpec:
    return diagrams.validate_mermaid(text, max_characters=20_000)


def _assert_picture(rendered: diagrams.RenderedDiagram | None) -> Image.Image:
    """A PNG `RASTER_SCALE` times the diagram's layout size, that is not blank.

    Within one CSS pixel: Mermaid lays a diagram out at fractional sizes, and Chromium snaps
    a screenshot's clip outward to whole device pixels (measured in CI: 164.0625 CSS pixels
    captured as 330 device pixels)."""
    assert rendered is not None
    assert rendered.media_type == "image/png"
    image = Image.open(io.BytesIO(rendered.data)).convert("L")
    assert abs(image.width - rendered.width * diagrams.RASTER_SCALE) <= diagrams.RASTER_SCALE
    assert abs(image.height - rendered.height * diagrams.RASTER_SCALE) <= diagrams.RASTER_SCALE
    assert min(image.tobytes()) < 128, "the diagram drew no ink"
    return image


async def test_every_family_renders_to_a_picture_in_one_session(browser_endpoint: str) -> None:
    """§16.4.1's four families, Arabic labels included, each drawn to a PNG — the labels
    Mermaid lays out as HTML (`foreignObject`) drawn by the browser rather than lost."""
    renderer = diagrams.MermaidRenderer(cdp_url=browser_endpoint, timeout_seconds=30.0)
    specs = [
        _mermaid("flowchart RL\n  A[البداية] --> B[المراجعة الأولى للنص]\n  B --> C[النهاية]"),
        _mermaid("sequenceDiagram\n  Alice->>Bob: Hello\n  Bob-->>Alice: Hi"),
        _mermaid("classDiagram\n  class Animal {\n    +name: string\n  }\n  Animal <|-- Dog"),
        _mermaid("erDiagram\n  CUSTOMER ||--o{ ORDER : places"),
    ]

    rendered = await renderer.render(specs)

    assert len(rendered) == len(specs)
    for picture in rendered:
        _assert_picture(picture)


async def test_a_specification_mermaid_refuses_costs_only_its_own_picture(
    browser_endpoint: str,
) -> None:
    """Structural validation passes it; Mermaid's parser does not. The diagrams either side
    still render — one broken diagram never takes an export's others with it."""
    renderer = diagrams.MermaidRenderer(cdp_url=browser_endpoint, timeout_seconds=30.0)
    valid = _mermaid("flowchart TD\n  A --> B")

    first, broken, last = await renderer.render([valid, _mermaid("flowchart TD\n  A -->"), valid])

    _assert_picture(first)
    assert broken is None
    _assert_picture(last)


async def test_a_wide_diagram_renders_at_its_own_size_not_the_viewports(
    browser_endpoint: str,
) -> None:
    """Mermaid sizes its SVG to its container; captured that way, a long chain shrinks to
    the viewport's width and its labels to a few pixels. It must be captured as laid out."""
    renderer = diagrams.MermaidRenderer(cdp_url=browser_endpoint, timeout_seconds=30.0)
    chain = "\n".join(
        f"  N{i}[Step number {i}] --> N{i + 1}[Step number {i + 1}]" for i in range(12)
    )

    (rendered,) = await renderer.render([_mermaid(f"flowchart LR\n{chain}")])

    image = _assert_picture(rendered)
    assert rendered is not None
    assert rendered.width > 1_280, "the diagram was shrunk to the viewport"
    assert image.height >= 50 * diagrams.RASTER_SCALE


async def test_a_specification_is_passed_to_mermaid_as_data_never_as_markup(
    browser_endpoint: str,
) -> None:
    """`MermaidSpec` is constructible directly, so nothing forces a caller through
    `validate_mermaid`. A specification that would close a `<script>` block if it were ever
    written into the page still renders as a diagram — its text a label, not markup."""
    renderer = diagrams.MermaidRenderer(cdp_url=browser_endpoint, timeout_seconds=30.0)
    payload = diagrams.MermaidSpec(text='flowchart TD\n  A["</script><b>x</b>"] --> B')

    (rendered,) = await renderer.render([payload])

    _assert_picture(rendered)
