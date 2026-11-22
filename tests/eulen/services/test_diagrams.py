"""§16.4.1's diagrams-as-code obligations: schema validation, chart SVG rendering, diagram
blocks inside an answer's text, and Mermaid rendering to the PNG an export embeds.

Phase 11's verification item: *a malformed diagram specification fails validation
server-side and never reaches a client.*

**The Mermaid renders run in a real browser, reached exactly as production reaches it** — a
Playwright server behind a secret path, handed the vendored Mermaid. In CI that server is the
production image itself: `.github/workflows/ci.yml` builds `deploy/diagram-browser/`, runs it
and names it in `EULEN_TEST_DIAGRAM_BROWSER_URL` before the suite runs, so these tests render
through the container a deployment runs and cannot skip. Elsewhere they start Playwright's
own server locally, and skip, saying why, where no browser is installed to serve.

The one path that takes these renders out of a CI run is that same workflow's
`skip_diagram_browser`, for a dispatched run whose Docker registry will not complete the image:
it is refused on a push or a pull request, refused unless the run named the tests it runs, and
refused if that selection reaches this file either, so the renders are never dropped as a side
effect — only by a selection that leaves them out and says so in the log.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import itertools
import json
import os
import re
import secrets
import signal
import socket
import sys
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import astuple
from pathlib import Path
from xml.etree import ElementTree

import pytest
from PIL import Image

from eulen.services import diagrams

ASSETS = Path(diagrams.__file__).resolve().parent / "assets"

_WEDGE = '<path d="M '
"""How a pie slice's path opens — and nothing else in a chart's drawing does: a marker or a
pattern's stripes open with their class."""


def _light_only(svg: str) -> str:
    """`svg` without what only a shown chart carries — its stylesheet, its forced-colors
    patterns and the ground forced colors paints — which leaves the drawing an export embeds."""
    svg = re.sub(r"<style>.*?</style>", "", svg, flags=re.S)
    svg = svg.replace(diagrams._FORCED_PATTERNS, "").replace("<defs></defs>", "")
    return svg.replace('<rect class="cb" width="100%" height="100%" fill="none"/>', "")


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
        # Every spelling of a directive: the alias `initialize`, `wrap`, odd casing and space.
        "flowchart TD\n%%{initialize: {'theme':'dark'}}%%\nA-->B",
        "flowchart TD\n%%{ wrap }%%\nA-->B",
        "flowchart TD\n%% { init: {'securityLevel':'loose'} }%%\nA-->B",
        "sequenceDiagram\n%%{INITIALIZE: {}}%%\nA->>B: hi",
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
    assert svg.count(_WEDGE) == 3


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
    assert rendered.data.decode() == _light_only(diagrams.render_chart_svg(chart).decode())
    assert (rendered.width, rendered.height) == (640, 400)


async def test_an_unconfigured_renderer_degrades_to_none_rather_than_raising() -> None:
    renderer = diagrams.MermaidRenderer(browser_url=None, timeout_seconds=5.0)
    spec = diagrams.validate_mermaid("flowchart TD\nA-->B", max_characters=1_000)
    assert await renderer.render([spec, spec]) == [None, None]


def test_a_closing_script_tag_is_refused_at_validation_even_with_no_opening_tag() -> None:
    """A payload using only `</script>` (no literal `<script`) would close a script block in
    any renderer that ever placed the text in markup; every client's renderer is one the
    server does not control, so it is refused here."""
    payload = "flowchart TD\nA-->B</script><img src=x onerror=alert(1)>"
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_mermaid(payload, max_characters=1_000)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


def _refused_endpoint() -> str:
    """A browser URL on a local port nothing is listening on, so the connection is refused."""
    return f"ws://127.0.0.1:{_free_port()}/{secrets.token_urlsafe(32)}"


async def test_a_renderer_whose_browser_cannot_be_reached_degrades_to_none() -> None:
    """Configured is not available (§32.44): the export embeds the diagram as text rather
    than failing, and the caller is not asked to tell the two apart."""
    renderer = diagrams.MermaidRenderer(browser_url=_refused_endpoint(), timeout_seconds=10.0)
    spec = diagrams.validate_mermaid("flowchart TD\nA-->B", max_characters=1_000)

    assert await renderer.render([spec]) == [None]


async def test_rendering_nothing_opens_no_session() -> None:
    renderer = diagrams.MermaidRenderer(browser_url=_refused_endpoint(), timeout_seconds=10.0)

    assert await renderer.render([]) == []


# ------------------------------------------------------------- the vendored Mermaid ---


def test_the_vendored_mermaid_is_the_pinned_release() -> None:
    """The bytes a render hands the browser are the release every client is told to pin:
    they pass the published integrity, and they are 11.17.2's own build."""
    script = diagrams.mermaid_script()

    assert f'{{version:"{diagrams.MERMAID_VERSION}"}}' in script


def test_the_vendored_licence_is_upstreams_own_bytes() -> None:
    """The licence beside the bundle is the release's own file, byte for byte.

    Checked as bytes because it is vendored: committed with CRLF it was neither upstream's
    file nor a stable one — every pre-commit run rewrote it to LF and left the tree dirty."""
    data = (ASSETS / "MERMAID_LICENSE").read_bytes()

    assert b"\r\n" not in data
    assert hashlib.sha256(data).hexdigest() == (
        "ec9fb67dcb25eccc416ed56e1aab819222c805a2a4bfe4cb19e7556bf2ffde80"
    )


def test_the_render_configuration_enables_no_sanitiser_option() -> None:
    """The vendored Mermaid bundles DOMPurify 3.4.12, five patch releases below the one outside
    every advisory's range, and no Mermaid release — 12.2.0 included — bundles a fixed one.

    Every one of those advisories needs an option the caller must switch on (`IN_PLACE`,
    `SAFE_FOR_TEMPLATES`, `PARSER_MEDIA_TYPE`), and this configuration sets none — so the
    bundle is retained by decision (2026-10-24), not a live defect. This test is what keeps it
    that way: an option added here would have to justify itself against the advisories."""
    configured = diagrams.MERMAID_CONFIG.get("dompurifyConfig", {})

    assert isinstance(configured, dict)
    assert not {
        "ADD_ATTR",
        "ALLOWED_URI_REGEXP",
        "FORBID_TAGS",
        "IN_PLACE",
        "PARSER_MEDIA_TYPE",
        "SAFE_FOR_TEMPLATES",
        "USE_PROFILES",
    } & set(configured)


def test_an_altered_vendored_mermaid_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file changed on disk fails loudly rather than drawing students' diagrams with
    something nobody reviewed."""
    altered = tmp_path / "mermaid.min.js"
    altered.write_text("window.mermaid = {};", encoding="utf-8")
    monkeypatch.setattr(diagrams, "_MERMAID_SCRIPT", altered)
    diagrams.mermaid_script.cache_clear()
    try:
        with pytest.raises(RuntimeError, match=r"is not 11\.17\.2"):
            diagrams.mermaid_script()
    finally:
        diagrams.mermaid_script.cache_clear()


# ------------------------------------------------------- Mermaid, in a real browser ---

BROWSER_URL_VARIABLE = "EULEN_TEST_DIAGRAM_BROWSER_URL"
"""Where CI names the running `deploy/diagram-browser` container."""


@pytest.fixture
async def browser_endpoint() -> AsyncIterator[str]:
    """A diagram browser's endpoint: CI's production container, or a local Playwright server
    started exactly as the container starts one — a secret path, the default server mode."""
    configured = os.environ.get(BROWSER_URL_VARIABLE)
    if configured:
        yield configured
        return

    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    port = _free_port()
    token = secrets.token_urlsafe(32)
    endpoint = f"ws://127.0.0.1:{port}/{token}"
    server = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "playwright",
        "run-server",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--path",
        f"/{token}",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        assert server.stdout is not None
        listening = await asyncio.wait_for(server.stdout.readline(), timeout=60)
        if not listening.startswith(b"Listening"):
            pytest.skip(f"Playwright's server did not start: {listening!r}")
        async with async_playwright() as driver:
            try:
                probe = await driver.chromium.connect(endpoint, timeout=30_000)
            except PlaywrightError as error:
                pytest.skip(f"No local browser to render with: {error.message.splitlines()[0]}")
            await probe.close()
        yield endpoint
    finally:
        await _end_process_tree(server)


async def _end_process_tree(process: asyncio.subprocess.Process) -> None:
    """`python -m playwright` runs the server as a Node child of its own, so ending only the
    wrapper would orphan the server. The fixture starts both in a session of their own and
    ends the whole group — on Windows, by parentage, which is what `taskkill /T` follows."""
    if process.returncode is None:
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/F", "/T", "/PID", str(process.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )  # fmt: skip
            await killer.wait()
        else:
            os.kill(-process.pid, signal.SIGTERM)
    await process.wait()


async def test_a_browser_behind_another_secret_is_refused(browser_endpoint: str) -> None:
    """The diagram browser's path is its credential: a URL naming any other path renders
    nothing, and the export carries its source (§32.44)."""
    wrong = f"{browser_endpoint.rsplit('/', 1)[0]}/{secrets.token_urlsafe(32)}"
    renderer = diagrams.MermaidRenderer(browser_url=wrong, timeout_seconds=15.0)

    assert await renderer.render([_mermaid("flowchart TD\n  A --> B")]) == [None]


def _mermaid(text: str) -> diagrams.MermaidSpec:
    return diagrams.validate_mermaid(text, max_characters=20_000)


def _assert_picture(rendered: diagrams.RenderedDiagram | None) -> Image.Image:
    """A PNG `RASTER_SCALE` times the diagram's layout size, that is not blank.

    Within one CSS pixel: Mermaid lays a diagram out at fractional sizes, and Chromium snaps
    a screenshot's clip outward to whole device pixels (measured in CI: 164.0625 CSS pixels
    captured as 330 device pixels)."""
    assert rendered is not None
    assert rendered.media_type == "image/png"
    drawn = Image.open(io.BytesIO(rendered.data)).convert("RGBA")
    # The picture's ground is transparent, so its ink is read on the white of a page.
    page = Image.new("RGBA", drawn.size, "white")
    image = Image.alpha_composite(page, drawn).convert("L")
    assert abs(image.width - rendered.width * diagrams.RASTER_SCALE) <= diagrams.RASTER_SCALE
    assert abs(image.height - rendered.height * diagrams.RASTER_SCALE) <= diagrams.RASTER_SCALE
    assert min(image.tobytes()) < 128, "the diagram drew no ink"
    return image


async def test_every_family_renders_to_a_picture_in_one_session(browser_endpoint: str) -> None:
    """§16.4.1's four families, Arabic labels included, each drawn to a PNG — the labels
    Mermaid lays out as HTML (`foreignObject`) drawn by the browser rather than lost."""
    renderer = diagrams.MermaidRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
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
    renderer = diagrams.MermaidRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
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
    renderer = diagrams.MermaidRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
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
    renderer = diagrams.MermaidRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
    payload = diagrams.MermaidSpec(text='flowchart TD\n  A["</script><b>x</b>"] --> B')

    (rendered,) = await renderer.render([payload])

    _assert_picture(rendered)


# ------------------------------------------------------------- why a diagram failed ---


@pytest.mark.parametrize(
    ("diagram_format", "spec", "reason"),
    [
        ("mermaid", "   ", diagrams.DiagramInvalidReason.EMPTY),
        ("chart", "", diagrams.DiagramInvalidReason.EMPTY),
        ("mermaid", "pie title x", diagrams.DiagramInvalidReason.UNSUPPORTED_KIND),
        ("mermaid", "flowchart TD\nclick A cb", diagrams.DiagramInvalidReason.DISALLOWED_CONSTRUCT),
        ("chart", "{not json", diagrams.DiagramInvalidReason.MALFORMED),
        ("chart", "[1]", diagrams.DiagramInvalidReason.MALFORMED),
        ("chart", '{"kind": "radar"}', diagrams.DiagramInvalidReason.MALFORMED),
    ],
)
def test_a_refusal_names_its_reason(
    diagram_format: diagrams.DiagramFormat, spec: str, reason: diagrams.DiagramInvalidReason
) -> None:
    """A closed set a client writes its own copy for — never this module's sentence."""
    with pytest.raises(diagrams.DiagramValidationError) as refused:
        diagrams.validate(diagram_format, spec, max_characters=1_000)

    assert refused.value.reason is reason


@pytest.mark.parametrize("diagram_format", ["mermaid", "chart"])
def test_both_formats_are_held_to_the_length_bound(diagram_format: diagrams.DiagramFormat) -> None:
    spec = "flowchart TD\n" + "A-->B\n" * 50 if diagram_format == "mermaid" else " " * 5 + "{}" * 60

    with pytest.raises(diagrams.DiagramValidationError) as refused:
        diagrams.validate(diagram_format, spec, max_characters=100)

    assert refused.value.reason is diagrams.DiagramInvalidReason.TOO_LONG


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_a_chart_value_must_be_a_finite_number(value: str) -> None:
    """`json.loads` accepts all three, and each would put `nan` into the drawing."""
    spec = (
        f'{{"kind": "bar", "categories": ["a"], "series": [{{"name": "n", "values": [{value}]}}]}}'
    )

    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate("chart", spec, max_characters=1_000)


@pytest.mark.parametrize("values", [[-1.0, 2.0], [0.0, 0.0]])
def test_a_pie_is_made_of_shares(values: list[float]) -> None:
    """A negative share or an all-zero pie has no wedges to draw."""
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_chart(
            {"kind": "pie", "categories": ["a", "b"], "series": [{"name": "n", "values": values}]}
        )


def test_a_category_label_is_bounded() -> None:
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_chart(
            {"kind": "bar", "categories": ["x" * 101], "series": [{"name": "n", "values": [1]}]}
        )


# ------------------------------------------------------- diagrams in an answer's text ---

CHART = '{"kind": "bar", "categories": ["a"], "series": [{"name": "n", "values": [1]}]}'

ANSWER = f"""Here is the flow.

```mermaid
flowchart TD
  A --> B
```

> ```Chart extra words
> {CHART}
> ```

- A step:
  ```mermaid
  pie title not supported
  ```

```python
print("code, not a diagram")
```

~~~~mermaid
graph LR
  X --> Y
"""


def test_every_diagram_block_is_found_in_order_and_nothing_else() -> None:
    """Fenced as `mermaid` or `chart`, compared case-insensitively on the info string's first
    word — inside a quotation or a list too — and ordinary code left alone."""
    found = diagrams.fenced_diagrams(ANSWER)

    assert [(diagram.format, diagram.complete) for diagram in found] == [
        ("mermaid", True),
        ("chart", True),
        ("mermaid", True),
        ("mermaid", False),
    ]
    assert found[0].spec == "flowchart TD\n  A --> B\n"
    assert found[1].spec.strip() == CHART


def test_each_block_is_judged_and_each_valid_chart_is_drawn() -> None:
    judged = diagrams.inline_diagrams(ANSWER, max_characters=20_000)

    assert [(entry.ordinal, entry.status, entry.reason) for entry in judged] == [
        (0, "valid", None),
        (1, "valid", None),
        (2, "invalid", diagrams.DiagramInvalidReason.UNSUPPORTED_KIND),
        (3, "incomplete", None),
    ]
    assert judged[0].svg is None
    assert (
        judged[1].svg
        == diagrams.render_chart_svg(diagrams.validate_chart(json.loads(CHART))).decode()
    )


def test_a_diagram_cut_off_by_a_stop_is_incomplete_even_if_it_would_draw() -> None:
    """A truncated flowchart still parses — as a different diagram than the answer meant."""
    stopped = "Look:\n\n```mermaid\nflowchart TD\n  A --> B\n  B --> C"

    (judged,) = diagrams.inline_diagrams(stopped, max_characters=20_000)

    assert judged.status == "incomplete"


def test_text_with_no_diagram_has_nothing_to_judge() -> None:
    assert diagrams.inline_diagrams("Plain words.\n\n```\ncode\n```", max_characters=100) == ()


# ------------------------------------------------------ hardening and chart drawing ---


def test_a_label_containing_the_word_click_is_not_interactivity() -> None:
    """`click` is Mermaid's interactive statement only at the start of a line; a node the model
    labelled "Click to expand" is ordinary text and must validate."""
    diagrams.validate_mermaid("flowchart TD\nA[Click to expand] --> B", max_characters=1_000)


def test_an_initialize_directive_is_refused_like_init() -> None:
    """`%%{initialize: ...}%%` slipped past a pattern that named only `init`; any directive
    block is now a disallowed construct, wherever it appears."""
    with pytest.raises(diagrams.DiagramValidationError) as refused:
        diagrams.validate_mermaid(
            "flowchart TD\n%%{initialize: {'theme':'dark'}}%%\nA-->B", max_characters=1_000
        )
    assert refused.value.reason is diagrams.DiagramInvalidReason.DISALLOWED_CONSTRUCT


def test_a_directive_that_merely_starts_with_a_real_one_is_refused() -> None:
    """`graphviz` begins with `graph`; only the whole first word counts."""
    with pytest.raises(diagrams.DiagramValidationError) as refused:
        diagrams.validate_mermaid("graphviz TD\nA-->B", max_characters=1_000)
    assert refused.value.reason is diagrams.DiagramInvalidReason.UNSUPPORTED_KIND


def test_a_single_slice_pie_is_a_circle_not_a_vanishing_arc() -> None:
    chart = diagrams.validate_chart(
        {"kind": "pie", "categories": ["all"], "series": [{"name": "share", "values": [1.0]}]}
    )
    svg = diagrams.render_chart_svg(chart).decode("utf-8")
    assert "<circle cx=" in svg
    assert _WEDGE not in svg


def test_a_zero_share_draws_no_wedge() -> None:
    chart = diagrams.validate_chart(
        {
            "kind": "pie",
            "categories": ["a", "b", "c"],
            "series": [{"name": "n", "values": [1.0, 0.0, 1.0]}],
        }
    )
    assert diagrams.render_chart_svg(chart).decode("utf-8").count(_WEDGE) == 2


def test_a_span_that_overflows_never_puts_nan_in_the_drawing() -> None:
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "categories": ["a", "b"],
            "series": [{"name": "s", "values": [1e308, -1e308]}],
        }
    )
    svg = diagrams.render_chart_svg(chart).decode("utf-8")
    assert "nan" not in svg
    assert "inf" not in svg


# ------------------------------------------------------ signed values on a Cartesian chart ---

_RECT = re.compile(r'<rect x="(-?[\d.]+)" y="(-?[\d.]+)" width="([\d.]+)" height="([\d.]+)"')
_AXIS_RULE = re.compile(r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)" class="ca"')
# The series legend draws fixed 10x10 swatches after the plot has been drawn, and those are
# not bars. The plot's own rects all come before the first of them.
_LEGEND_SWATCH = 'width="10" height="10"'


def _bars(svg: str) -> list[tuple[float, float]]:
    """Every drawn bar as its top y and its height, in series-then-category order."""
    body, _, _ = svg.partition(_LEGEND_SWATCH)
    return [(float(y), float(height)) for _, y, _, height in _RECT.findall(body)]


def _zero_line(svg: str) -> float:
    """Where the value axis's rule sits — the zero a bar's length is measured from."""
    for _, y1, _, y2 in _AXIS_RULE.findall(svg):
        if y1 == y2:
            return float(y1)
    raise AssertionError("the drawing has no horizontal value axis")


def test_bar_lengths_are_magnitudes_from_zero_however_the_signs_mix() -> None:
    """A bar's length is its value's magnitude from the zero line.

    Measured from the bottom of the plot instead, a zero drew a visible bar, a negative drew
    nothing at all, and a positive drew its own value *plus* whatever the negative part of
    the domain sat underneath it — so on a mixed-sign chart every magnitude was wrong.
    """
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "categories": ["down", "up", "nil", "half"],
            "series": [{"name": "s", "values": [-5.0, 5.0, 0.0, 2.5]}],
        }
    )
    svg = diagrams.render_chart_svg(chart).decode("utf-8")
    zero = _zero_line(svg)
    down, up, nil, half = _bars(svg)

    # Equal magnitudes either side of zero are equal lengths, mirrored about the zero line.
    assert up[0] + up[1] == pytest.approx(zero), "a positive bar grows up to the zero line"
    assert down[0] == pytest.approx(zero), "a negative bar hangs down from it"
    assert up[1] == pytest.approx(down[1])
    # Half the magnitude is half the length — the property the old geometry broke by
    # measuring from the plot bottom.
    assert half[0] + half[1] == pytest.approx(zero)
    assert half[1] == pytest.approx(up[1] / 2)
    # And zero is no bar at all.
    assert nil[1] == pytest.approx(0.0)


def test_an_all_negative_chart_still_measures_its_bars_from_zero() -> None:
    """A value axis a bar is measured from has to contain zero.

    The floor was pinned to it and the ceiling was left at the data's own maximum, so an
    all-negative chart put zero off the top of the plot: the most negative value drew a
    full-height bar and the least negative one drew nothing, both measured from a baseline
    that was not zero.
    """
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "categories": ["deep", "shallow"],
            "series": [{"name": "s", "values": [-5.0, -2.0]}],
        }
    )
    svg = diagrams.render_chart_svg(chart).decode("utf-8")
    zero = _zero_line(svg)
    deep, shallow = _bars(svg)

    assert deep[0] == pytest.approx(zero), "the deepest bar starts on the zero line"
    assert shallow[0] == pytest.approx(zero)
    assert deep[1] == pytest.approx(2.5 * shallow[1]), "|-5| is 2.5 times |-2| on one scale"


def test_a_chart_with_no_negatives_draws_exactly_as_it_did() -> None:
    """Where zero is the floor of the domain the geometry is unchanged — every bar still
    stands on the axis, and the axis is still the bottom rule it always was. The fix had to
    leave this case alone, and this is what says it did."""
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "categories": ["low", "high"],
            "series": [{"name": "s", "values": [2.0, 5.0]}],
        }
    )
    svg = diagrams.render_chart_svg(chart).decode("utf-8")
    zero = _zero_line(svg)
    low, high = _bars(svg)

    assert low[0] + low[1] == pytest.approx(zero)
    assert high[0] + high[1] == pytest.approx(zero)
    assert high[1] == pytest.approx(low[1] * 2.5)


def test_a_signed_bar_chart_is_the_same_drawing_wherever_it_is_shown() -> None:
    """Writer previews and inline charts carry `render_chart_svg`'s drawing, and exports the same
    drawing in its light colors alone (`render_chart`).

    Asserted on a signed chart specifically: a geometry fix that reached one of the three
    paths and not the others would look like a correct unit test and ship a chart whose bars
    disagree with the same numbers in an exported PDF.
    """
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "title": "Net",
            "categories": ["Q1", "Q2"],
            "series": [{"name": "s", "values": [-4.0, 6.0]}],
        }
    )
    svg = diagrams.render_chart_svg(chart).decode("utf-8")

    # What an export embeds: the same drawing, in the light palette alone.
    assert diagrams.render_chart(chart).data.decode("utf-8") == _light_only(svg)
    # What an inline chart in an answer carries.
    (inline,) = diagrams.inline_diagrams(
        "```chart\n"
        + json.dumps(
            {
                "kind": "bar",
                "title": "Net",
                "categories": ["Q1", "Q2"],
                "series": [{"name": "s", "values": [-4.0, 6.0]}],
            }
        )
        + "\n```",
        max_characters=10_000,
    )
    assert inline.status == "valid"
    assert inline.svg == svg


def test_more_series_than_fit_on_one_row_wrap_inside_the_canvas() -> None:
    """Unbounded spacing put a fifth series past the right edge; the legend wraps and the
    canvas grows so nothing is clipped."""
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "categories": ["a"],
            "series": [{"name": f"s{i}", "values": [1]} for i in range(12)],
        }
    )
    rendered = diagrams.render_chart(chart)
    svg = rendered.data.decode("utf-8")
    xs = [
        float(x) for x in re.findall(r'<rect x="([\d.]+)" y="[\d.]+" width="10" height="10"', svg)
    ]
    assert max(xs) + 10 <= 640
    assert rendered.height > 400


def test_a_cartesian_chart_draws_a_labelled_value_axis() -> None:
    chart = diagrams.validate_chart(
        {"kind": "bar", "categories": ["a", "b"], "series": [{"name": "n", "values": [0, 100]}]}
    )
    svg = diagrams.render_chart_svg(chart).decode("utf-8")
    assert ">100<" in svg


# ------------------------------------------------- defects measured on 2026-10-23 ---


def _parsed(svg: str) -> ElementTree.Element:
    """`svg` as XML, refusing a document type declaration first.

    The input is this module's own drawing, never external XML — the guard means the parse can
    only ever be a well-formedness check, never an entity expansion."""
    assert "<!DOCTYPE" not in svg and "<!ENTITY" not in svg
    return ElementTree.fromstring(svg)


@pytest.mark.parametrize("character", ["\u0001", "\x00", "\u000b", "\u001f", chr(0xFFFE)])
def test_a_character_xml_forbids_never_makes_the_drawing_ill_formed(character: str) -> None:
    """An SVG is XML. `ChartSpec` bounds a label's length only, so a control character reached
    the escaped output and left it unparseable — WeasyPrint then dropped the image without
    failing the export, embedding a blank figure."""
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "title": f"t{character}x",
            "categories": [f"c{character}x", "d"],
            "series": [{"name": f"s{character}x", "values": [1, 2]}],
        }
    )

    svg = diagrams.render_chart_svg(chart).decode("utf-8")

    _parsed(svg)
    assert "tx" in svg and "cx" in svg and "sx" in svg


def test_a_pie_whose_shares_overflow_a_float_is_refused() -> None:
    """Every share is finite, but their sum need not be: two 1e308 shares summed to `inf`,
    passed validation, and drew a sweep of 0.0 — a "valid" pie with no wedge at all."""
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_chart(
            {
                "kind": "pie",
                "categories": ["a", "b"],
                "series": [{"name": "s", "values": [1e308, 1e308]}],
            }
        )


@pytest.mark.parametrize(
    "statement",
    [
        'link Animal "https://example.test"',
        'links A "https://example.test"',
        'href A "https://example.test"',
        'click A "https://example.test"',
    ],
)
def test_every_spelling_of_an_interactive_statement_is_refused(statement: str) -> None:
    """`click` was the only spelling refused, so a class or sequence diagram could carry an
    `http(s)` link — one `securityLevel: 'strict'` leaves intact — inside a drawn diagram."""
    with pytest.raises(diagrams.DiagramValidationError) as refused:
        diagrams.validate_mermaid(
            f"classDiagram\n  class Animal\n  {statement}\n", max_characters=10_000
        )

    assert refused.value.reason is diagrams.DiagramInvalidReason.DISALLOWED_CONSTRUCT


def test_linkstyle_is_a_styling_statement_and_still_validates() -> None:
    """`linkStyle` is a styling statement, not a link: the word boundary after `link` falls
    inside it, so the interactivity pattern does not match it."""
    diagrams.validate_mermaid(
        "classDiagram\n  class A\n  linkStyle 0 stroke:#f00\n", max_characters=10_000
    )


def test_a_specification_opening_with_a_comment_validates() -> None:
    """Mermaid's comment is a `%%` line and may precede the directive; reading only the literal
    first line refused a valid diagram."""
    validated = diagrams.validate_mermaid(
        "%% Eulen drew this\n%% second line\nflowchart TD\n  A --> B\n", max_characters=10_000
    )

    assert validated.text.startswith("%%")


def test_a_specification_of_nothing_but_comments_is_still_refused() -> None:
    with pytest.raises(diagrams.DiagramValidationError) as refused:
        diagrams.validate_mermaid("%% one\n%% two\n", max_characters=10_000)

    assert refused.value.reason is diagrams.DiagramInvalidReason.UNSUPPORTED_KIND


SEPARATORS_THAT_ARE_NOT_LINE_ENDINGS = tuple(
    chr(codepoint) for codepoint in (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029)
)
"""Every character `str.splitlines()` breaks on, and CommonMark does not."""


@pytest.mark.parametrize("separator", SEPARATORS_THAT_ARE_NOT_LINE_ENDINGS)
def test_a_separator_that_is_not_a_markdown_line_ending_does_not_shift_a_fence(
    separator: str,
) -> None:
    """`str.splitlines()` breaks on eight more characters than CommonMark does, so a line read
    by the parser's own number was the wrong line: a closed block read as cut short, and a
    truncated one read as closed."""
    closed = f"first{separator}second\n\n```mermaid\ngraph TD\n  A --> B\n```\n"
    truncated = f"first{separator}second\n\n```mermaid\ngraph TD\n  A --> B\n"

    assert [block.complete for block in diagrams.fenced_diagrams(closed)] == [True]
    assert [block.complete for block in diagrams.fenced_diagrams(truncated)] == [False]


def test_a_fence_run_deeper_than_a_closing_fence_may_be_is_content() -> None:
    """A closing fence may be indented three spaces past its container, and no further. The
    unbounded pattern before it read a six-space run as the close of a block opened at none, so
    a truncated diagram was drawn and exported as the whole thing."""
    text = "```mermaid\ngraph TD\n  A --> B\n      ```\n"

    (block,) = diagrams.fenced_diagrams(text)

    assert block.complete is False
    assert "      ```" in block.spec


def test_a_closing_fence_may_be_indented_up_to_three_spaces() -> None:
    (block,) = diagrams.fenced_diagrams("```mermaid\ngraph TD\n   ```\n")

    assert block.complete is True


def test_a_legend_label_wider_than_its_column_is_cut_with_an_ellipsis() -> None:
    """A 49-character category in the fourth pie column reached x = 742 on a 640-pixel canvas.
    Cut rather than wrapped: a legend is a key, and a two-line entry misaligns with its row."""
    longest = "K" * 100
    chart = diagrams.validate_chart(
        {
            "kind": "pie",
            "categories": [longest, "b"],
            "series": [{"name": "s", "values": [1, 1]}],
        }
    )

    labels = re.findall(
        r'font-size="11">([^<]*)</text>', diagrams.render_chart_svg(chart).decode("utf-8")
    )

    assert labels[1] == "b"
    assert labels[0].startswith("KKK")
    assert labels[0].endswith("…")
    assert len(labels[0]) < len(longest)


def test_an_answer_past_its_svg_budget_carries_later_charts_as_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each chart is bounded by its schema and nothing bounded their sum: ten maximal charts
    turned a 40-kilobyte answer into 2.6 megabytes of SVG in one response."""
    one = len(diagrams.render_chart_svg(diagrams.validate_chart(json.loads(CHART))).decode())
    answer = "\n\n".join(f"```chart\n{CHART}\n```" for _ in range(3))
    monkeypatch.setattr(diagrams, "MAX_ANSWER_SVG_CHARACTERS", one + 10)

    judged = diagrams.inline_diagrams(answer, max_characters=10_000)

    assert [entry.status for entry in judged] == ["valid", "invalid", "invalid"]
    assert [entry.reason for entry in judged[1:]] == [diagrams.DiagramInvalidReason.TOO_LARGE] * 2
    assert all(entry.svg is None for entry in judged[1:])


# ------------------------------------------------------- Eulen's colors, in the drawing ---
#
# The values themselves are measured in `test_diagram_colors.py`; these prove the drawing uses
# them, and only them, and that a shown chart follows the viewer's appearance while an export
# stays light (`eulen-frontend` `docs/design/06-color.md` §5).

_GENERIC_PALETTE = (
    "#4C72B0", "#DD8452", "#55A868", "#C44E52", "#8172B2",
    "#937860", "#DA8BC3", "#8C8C8C", "#CCB974", "#64B5CD",
)  # fmt: skip
"""The plotting library's default palette the renderer used to draw with."""

_EVERY_KIND: list[dict[str, object]] = [
    {"kind": "bar", "title": "t", "categories": ["a", "b"],
     "series": [{"name": f"s{i}", "values": [i - 3, i + 1]} for i in range(20)]},
    {"kind": "line", "title": "t", "categories": [str(i) for i in range(40)],
     "series": [{"name": f"s{i}", "values": [(i * j) % 7 for j in range(40)]} for i in range(20)]},
    {"kind": "pie", "title": "t", "categories": [f"c{i}" for i in range(25)],
     "series": [{"name": "s", "values": [i + 1 for i in range(25)]}]},
    {"kind": "pie", "title": "t", "categories": ["all"], "series": [{"name": "s", "values": [1]}]},
]  # fmt: skip
"""Every chart kind, with more series or slices than there are slots — so every slot, every
round and the closing slice of a pie are all drawn."""


def _drawings(spec: dict[str, object]) -> tuple[str, str]:
    """What a client shows, and what an export embeds."""
    chart = diagrams.validate_chart(spec)
    return diagrams.render_chart_svg(chart).decode(), diagrams.render_chart(chart).data.decode()


def _painted(svg: str) -> set[str]:
    """Every color a drawing names in a `fill` or `stroke` attribute, upper-cased."""
    found: set[str] = set()
    for element in _parsed(svg).iter():
        for attribute in ("fill", "stroke"):
            value = element.get(attribute)
            if value is not None and value != "none" and not value.startswith("url(#"):
                found.add(value.upper())
    return found


def _light_roles() -> set[str]:
    light = diagrams.CHART_COLORS["light"]
    return {*light.series, light.title, light.label, light.gridline, light.axis, light.surface}


@pytest.mark.parametrize("spec", _EVERY_KIND, ids=lambda spec: str(spec["kind"]))
def test_the_generic_palette_and_the_white_ground_are_gone(spec: dict[str, object]) -> None:
    """Not one of the old palette's colors, no white or black, and no full-size painted rect,
    in what a client shows or what an export embeds."""
    for svg in _drawings(spec):
        upper = svg.upper()
        for colour in _GENERIC_PALETTE:
            assert colour not in upper
        assert 'fill="white"' not in svg and "#FFF" not in upper and "black" not in svg
        for element in _parsed(svg).iter("{http://www.w3.org/2000/svg}rect"):
            if element.get("width") == "100%":
                assert element.get("fill") == "none" and element.get("class") == "cb"


@pytest.mark.parametrize("spec", _EVERY_KIND, ids=lambda spec: str(spec["kind"]))
def test_every_color_a_chart_draws_is_one_of_eulens(spec: dict[str, object]) -> None:
    """The drawing's own attributes are the light chart colors (`CHART_COLORS["light"]`) and
    nothing else, shown or exported."""
    for svg in _drawings(spec):
        assert _painted(svg) <= _light_roles(), _painted(svg) - _light_roles()


def _stylesheet(svg: str) -> str:
    (css,) = re.findall(r"<style>(.*?)</style>", svg, flags=re.S)
    return str(css)


def _media_block(css: str, query: str) -> str:
    """The rules inside `@media <query>{...}` — the stylesheet nests one level only."""
    start = css.index(f"@media {query}{{") + len(f"@media {query}{{")
    depth, index = 1, start
    while depth:
        depth += {"{": 1, "}": -1}.get(css[index], 0)
        index += 1
    return css[start : index - 1]


def test_a_shown_chart_carries_its_dark_and_forced_colors() -> None:
    """The colors under `prefers-color-scheme: dark` are exactly the dark chart colors; the
    forced-colors rules name only system colors and the chart's own patterns; nothing is keyed
    to `prefers-contrast`, which an image never sees; and every rule is scoped to the chart's
    root, so the stylesheet could restyle nothing outside it."""
    shown, _ = _drawings(_EVERY_KIND[0])
    css = _stylesheet(shown)
    dark = diagrams.CHART_COLORS["dark"]

    dark_rules = _media_block(css, "(prefers-color-scheme: dark)")
    assert {colour.upper() for colour in re.findall(r"#[0-9A-Fa-f]{6}", dark_rules)} == {
        *dark.series,
        dark.title,
        dark.label,
        dark.gridline,
        dark.axis,
        dark.surface,
    }
    forced_rules = _media_block(css, "(forced-colors: active)")
    assert not re.findall(r"#[0-9A-Fa-f]{3,6}\b", forced_rules)
    assert set(re.findall(r"(?:fill|stroke):([A-Za-z]+)", forced_rules)) <= {
        "Canvas",
        "CanvasText",
        "GrayText",
        "url",
    }
    assert "prefers-contrast" not in css
    for rules in (dark_rules, forced_rules):
        for selectors in re.findall(r"(?:^|})([^{}]+)\{", rules):
            for selector in selectors.split(","):
                assert selector.startswith(".eulen-chart "), selector


@pytest.mark.parametrize("spec", _EVERY_KIND[:3], ids=lambda spec: str(spec["kind"]))
def test_an_export_is_the_light_drawing_alone(spec: dict[str, object]) -> None:
    """No stylesheet, no media query and no forced-colors ground: a document to print or share
    is drawn in the light palette, deliberately — and it is the shown chart's own drawing."""
    shown, exported = _drawings(spec)

    assert "<style" not in exported and "@media" not in exported
    assert 'class="cb"' not in exported and "ec-f" not in exported
    assert exported == _light_only(shown)


def test_every_pattern_a_chart_refers_to_is_defined() -> None:
    for spec in _EVERY_KIND:
        for svg in _drawings(spec):
            defined = set(re.findall(r'<pattern id="([^"]+)"', svg))
            assert set(re.findall(r"url\(#([^)]+)\)", svg)) <= defined


def test_series_past_the_sixth_are_textured_or_dashed() -> None:
    """Twenty series, the schema's most, and no two drawn alike: a bar's round is its texture,
    a line's its dash."""
    bars, _ = _drawings(_EVERY_KIND[0])
    lines, _ = _drawings(_EVERY_KIND[1])

    paints = re.findall(r'width="10" height="10" class="([^"]+)" fill="([^"]+)"', bars)
    assert len(paints) == 20 and len(set(paints)) == 20
    assert paints[0] == ("f0", diagrams.CHART_COLORS["light"].series[0])
    assert paints[6] == ("x0", "url(#ec-t0-0)")
    keys = re.findall(r'<line [^>]*class="(o\d)"[^>]*?(?: stroke-dasharray="([^"]+)")?/>', lines)
    assert len(keys) == 20 and len(set(keys)) == 20
    assert {dash for _, dash in keys} == {"", "6 4", "2 3", "8 3 2 3"}


def test_a_dash_is_drawn_the_length_it_is_given() -> None:
    """Every dashed stroke has a butt cap, so its gaps stay open; a round cap would add the
    stroke's width to every dash and close "2 3" into a chain of pills. Solid lines keep their
    round caps."""
    lines, _ = _drawings(_EVERY_KIND[1])
    strokes = re.findall(r"<(?:polyline|line) [^>]*?/>", lines)
    dashed = [stroke for stroke in strokes if "stroke-dasharray" in stroke]
    solid = [stroke for stroke in strokes if 'class="o' in stroke and stroke not in dashed]

    assert dashed and solid
    assert all('stroke-linecap="butt"' in stroke for stroke in dashed)
    assert all('stroke-linecap="round"' in stroke for stroke in solid)


def test_a_line_carries_its_slots_marker_and_spaces_them_out() -> None:
    """Each line names itself by a marker shape as well as a color — the shape its legend key
    shows too — with at most `_MARKERS_PER_SERIES` on a line, its last point always among them."""
    lines, _ = _drawings(_EVERY_KIND[1])
    markers = re.findall(r'<path class="f(\d) ck cm" d="([^"]+)"', lines)
    plotted = [marker for marker in markers if marker[1].count("M") > 1]
    keyed = [marker for marker in markers if marker[1].count("M") == 1]

    def shape(path: str) -> str:
        return re.sub(r"M[-\d.]+ [-\d.]+", "M", path.split("Z")[0])

    assert len(plotted) == 20 and len(keyed) == 20
    for _, path in plotted:
        assert path.count("M") == diagrams._MARKERS_PER_SERIES
    assert len({shape(path) for _, path in plotted[:6]}) == 6, "every slot has its own shape"
    assert [(slot, shape(path)) for slot, path in keyed] == [
        (slot, shape(path)) for slot, path in plotted
    ], "each legend key carries its own line's marker"
    assert diagrams._marker_indices(1) == [0]
    assert diagrams._marker_indices(20) == list(range(20))
    for count in (21, 40, 199, 200):
        chosen = diagrams._marker_indices(count)
        assert len(chosen) == diagrams._MARKERS_PER_SERIES
        assert chosen[0] == 0 and chosen[-1] == count - 1


def test_the_slice_closing_a_pie_never_matches_the_first() -> None:
    """Seven slices: the seventh would wear the first slot beside the first slice, and wears
    `_WRAP_SLOT` — textured, so it is still told from that slot's own slice."""
    chart = diagrams.validate_chart(
        {
            "kind": "pie",
            "categories": [f"c{i}" for i in range(7)],
            "series": [{"name": "s", "values": [1] * 7}],
        }
    )
    svg = diagrams.render_chart_svg(chart).decode()
    wedges = re.findall(r'<path d="M [^"]+" class="([^"]+) ck"', svg)

    assert wedges[0] == "f0"
    assert wedges[-1] == f"x{diagrams._WRAP_SLOT}"
    assert wedges[diagrams._WRAP_SLOT] == f"f{diagrams._WRAP_SLOT}"


@pytest.mark.parametrize(
    "values",
    [
        [1, 1, 1, 1, 1, 1, 1, 0],
        [0, 1, 1, 1, 1, 1, 1, 1],
        [1, 0, 0, 0, 0, 0, 1],
        [1, 1, 1, 1, 1, 0, 0, 1],
    ],
)
def test_the_ring_closes_on_the_slices_that_are_drawn(values: list[int]) -> None:
    """A zero share draws no wedge, so it is no slice's neighbour: the last drawn slice never
    wears the slot of the first drawn slice, nor of the drawn slice before it."""
    chart = diagrams.validate_chart(
        {
            "kind": "pie",
            "categories": [f"c{i}" for i in range(len(values))],
            "series": [{"name": "s", "values": values}],
        }
    )
    svg = diagrams.render_chart_svg(chart).decode()
    slots = [paint[1:] for paint in re.findall(r'<path d="M [^"]+" class="([^"]+) ck"', svg)]

    assert len(slots) == sum(1 for value in values if value)
    assert slots[-1] != slots[0] and slots[-1] != slots[-2]


def test_neighbouring_bars_keep_a_gap_between_them() -> None:
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "categories": ["a"],
            "series": [{"name": "s", "values": [1]}, {"name": "t", "values": [2]}],
        }
    )
    svg = diagrams.render_chart_svg(chart).decode()
    first, second = (
        (float(x), float(width))
        for x, _, width, _ in _RECT.findall(svg.partition(_LEGEND_SWATCH)[0])
    )

    assert second[0] - (first[0] + first[1]) == pytest.approx(diagrams._BAR_GAP, abs=0.11)


# --------------------------------------------------- the appearances, in a real browser ---

_PAGE = (
    "<!doctype html><meta charset=utf-8><style>"
    ":root{{color-scheme:light dark;--bg:{light}}}"
    "@media (prefers-color-scheme: dark){{:root{{--bg:{dark}}}}}"
    "@media (prefers-color-scheme: dark) and (prefers-contrast: more){{:root{{--bg:{darker}}}}}"
    "body{{margin:0;background:var(--bg)}} img{{display:block}}</style>"
    '<img id="chart" src="data:image/svg+xml;base64,{data}">'
)
"""A page as Eulen's is built — `color-scheme: light dark`, its background `color.background`
in each appearance — showing a chart the way the contract says, as an image."""

_EMULATIONS: dict[diagrams.Appearance, dict[str, str]] = {
    "light": {"color_scheme": "light", "contrast": "no-preference", "forced_colors": "none"},
    "dark": {"color_scheme": "dark", "contrast": "no-preference", "forced_colors": "none"},
    "light_more_contrast": {"color_scheme": "light", "contrast": "more", "forced_colors": "none"},
    "dark_more_contrast": {"color_scheme": "dark", "contrast": "more", "forced_colors": "none"},
}

_SIX_BARS: dict[str, object] = {
    "kind": "bar",
    "title": "",
    "categories": ["a"],
    "series": [{"name": f"s{i}", "values": [6]} for i in range(6)],
}


def _hex(pixel: object) -> str:
    assert isinstance(pixel, tuple)
    return "#{:02X}{:02X}{:02X}".format(*pixel[:3])


def _chart_page(svg: bytes) -> str:
    return _PAGE.format(
        light=diagrams.NEUTRALS["light"].background,
        dark=diagrams.NEUTRALS["dark"].background,
        darker=diagrams.NEUTRALS["dark_more_contrast"].background,
        data=base64.b64encode(svg).decode(),
    )


async def _screenshot(
    browser_endpoint: str, html: str, emulation: dict[str, str], height: int = 400
) -> Image.Image:
    from playwright.async_api import async_playwright

    async with async_playwright() as driver:
        browser = await driver.chromium.connect(browser_endpoint, timeout=30_000)
        try:
            context = await browser.new_context(
                viewport={"width": 700, "height": height + 60},
                device_scale_factor=1,
                color_scheme=emulation["color_scheme"],  # type: ignore[arg-type]
                contrast=emulation["contrast"],  # type: ignore[arg-type]
                forced_colors=emulation["forced_colors"],  # type: ignore[arg-type]
            )
            page = await context.new_page()
            await page.set_content(html)
            await page.wait_for_function("document.getElementById('chart').complete")
            shot = await page.screenshot(clip={"x": 0, "y": 0, "width": 640, "height": height})
        finally:
            await browser.close()
    return Image.open(io.BytesIO(shot)).convert("RGB")


def _bar_centres(svg: str) -> list[tuple[int, int]]:
    return [
        (round(float(x) + float(width) / 2), round(float(y) + float(height) / 2))
        for x, y, width, height in _RECT.findall(svg.partition(_LEGEND_SWATCH)[0])
    ]


@pytest.mark.parametrize("appearance", list(_EMULATIONS))
async def test_a_shown_chart_follows_the_appearance_it_is_seen_in(
    browser_endpoint: str, appearance: diagrams.Appearance
) -> None:
    """Shown as an image on a page as Eulen's is built, each bar is its slot's color for the
    page's color scheme — on the dark more-contrast page too, whose chart is the dark one — and
    the empty plot is the page's own background, through the chart's transparent ground."""
    svg = diagrams.render_chart_svg(diagrams.validate_chart(_SIX_BARS))
    scheme: diagrams.ColorScheme = "dark" if appearance.startswith("dark") else "light"

    image = await _screenshot(browser_endpoint, _chart_page(svg), _EMULATIONS[appearance])

    bars = [_hex(image.getpixel(centre)) for centre in _bar_centres(svg.decode())]
    assert bars == list(diagrams.CHART_COLORS[scheme].series)
    assert _hex(image.getpixel((600, 380))) == diagrams.NEUTRALS[appearance].background


@pytest.mark.parametrize("scheme", ["light", "dark"])
async def test_in_forced_colors_a_chart_tells_its_series_apart_without_color(
    browser_endpoint: str, scheme: str
) -> None:
    """Every series in the system's ink, on the system's ground the chart paints itself: the
    first slot solid, the next four in their own patterns, the sixth an outline — six bars no
    two of which look alike, and not one of Eulen's colors left anywhere."""
    svg = diagrams.render_chart_svg(diagrams.validate_chart(_SIX_BARS))
    emulation = {"color_scheme": scheme, "contrast": "no-preference", "forced_colors": "active"}

    image = await _screenshot(browser_endpoint, _chart_page(svg), emulation)

    used = {_hex(image.getpixel((x, y))) for x in range(0, 640, 2) for y in range(0, 400, 2)}
    series = {*diagrams.CHART_COLORS["light"].series, *diagrams.CHART_COLORS["dark"].series}
    assert not used & series
    centres = _bar_centres(svg.decode())
    textures = [
        tuple(_hex(image.getpixel((x + dx, y + dy))) for dx in range(-6, 6) for dy in range(-6, 6))
        for x, y in centres
    ]
    assert len(set(textures)) == 6, "every slot's pattern is its own"
    assert len(set(textures[0])) == 1, "the first slot is solid ink"
    assert textures[5][0] != textures[0][0], "the sixth slot is an outline around the ground"


@pytest.mark.parametrize("forced", ["none", "active"])
async def test_lines_that_share_a_slot_have_legend_keys_told_apart(
    browser_endpoint: str, forced: str
) -> None:
    """Series 1, 7, 13 and 19 share a color and a marker; their keys must still differ, by the
    dash each key shows past its marker — with colors and in forced colors alike."""
    chart = diagrams.validate_chart(
        {
            "kind": "line",
            "title": "",
            "categories": ["a", "b"],
            "series": [{"name": f"s{i}", "values": [i, i + 1]} for i in range(19)],
        }
    )
    svg = diagrams.render_chart_svg(chart)
    rendered = diagrams.render_chart(chart)
    emulation = {"color_scheme": "light", "contrast": "no-preference", "forced_colors": forced}

    image = await _screenshot(
        browser_endpoint, _chart_page(svg), emulation, height=int(rendered.height)
    )

    keys = re.findall(
        r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="[\d.]+" class="o(\d)"',
        svg.decode(),
    )
    assert len(keys) == 19
    crops = []
    for index in (0, 6, 12, 18):
        x1, y1, x2, slot = keys[index]
        assert slot == "0"
        left, top, right = round(float(x1)), round(float(y1)) - 4, round(float(x2))
        crops.append(
            [image.getpixel((x, y)) for x in range(left, right) for y in range(top, top + 9)]
        )
    for a, b in itertools.combinations(crops, 2):
        assert sum(pa != pb for pa, pb in zip(a, b, strict=True)) >= 15


# Mermaid: every color a drawing paints, in the browser — shapes' fill and stroke, SVG text, and
# the HTML labels Mermaid lays out inside `foreignObject` — skipping unused marker definitions.
_PAINTED = """() => {
  const root = document.querySelector('#diagram svg');
  const shapes = new Set(['rect','circle','ellipse','polygon','path','line','polyline']);
  const used = new Set();
  for (const el of root.querySelectorAll('*')) {
    const cs = getComputedStyle(el);
    for (const v of [cs.markerStart, cs.markerEnd, cs.markerMid]) {
      const m = v && v !== 'none' && v.match(/#([^"')]+)/);
      if (m) used.add(m[1]);
    }
  }
  const out = [];
  for (const el of root.querySelectorAll('*')) {
    const cs = getComputedStyle(el);
    const marker = el.closest('marker');
    if ((marker && !used.has(marker.id)) || el.closest('symbol')) continue;
    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') continue;
    const tag = el.tagName.toLowerCase();
    const where = (el.closest('[id]') || {id: ''}).id + ' ' + tag + '.'
      + (el.getAttribute('class') || '');
    const direct = Array.from(el.childNodes).some(n => n.nodeType === 3 && n.textContent.trim());
    if (shapes.has(tag)) {
      let area = tag !== 'line';
      try {
        const box = el.getBBox();
        area = area && box.width > 0.01 && box.height > 0.01;
      } catch (e) {}
      if (area && cs.fill !== 'none' && cs.fillOpacity !== '0') out.push(['fill', cs.fill, where]);
      if (cs.stroke !== 'none' && parseFloat(cs.strokeWidth) > 0 && cs.strokeOpacity !== '0')
        out.push(['stroke', cs.stroke, where]);
    } else if ((tag === 'text' || tag === 'tspan') && direct) {
      out.push(['text', cs.fill, where]);
    } else if (el.namespaceURI === 'http://www.w3.org/1999/xhtml') {
      if (direct) out.push(['text', cs.color, where]);
      if (el.getBoundingClientRect().width > 0) out.push(['ground', cs.backgroundColor, where]);
    }
  }
  return out;
}"""

_CORPUS = [
    "flowchart TD\n  subgraph S[Plan]\n    A[Read] --> B{Clear?}\n  end\n  B -->|yes| C(Practice)\n"
    "  B -.->|no| D[(Notes)]\n  C ==> E((Exam))\n  D --o F[/Ask/]\n  F --x G[[Review]]\n"
    "  G --- H{{Hex}}\n  H --> I>Flag]",
    "flowchart RL\n  A[البداية] --> B[المراجعة الأولى للنص]\n  B --> C[النهاية]",
    "sequenceDiagram\n  actor U as Student\n  participant E as Eulen\n  autonumber\n  U->>E: Ask\n"
    "  activate E\n  Note right of E: Reads\n  loop Each source\n    E-->>E: Read\n  end\n"
    "  alt Found\n    E->>U: Answer\n  else Not found\n    E-xU: Say so\n  end\n"
    "  par Both\n    E-)U: Later\n  end\n  deactivate E",
    "classDiagram\n  class Animal {\n    +String name\n    +eat() void\n  }\n"
    "  <<interface>> Animal\n  Animal <|-- Dog\n  Animal *-- Leg\n  Animal o-- Tail\n"
    "  Animal --> Food : eats\n  Animal ..> Water\n  Animal ..|> Living\n  Animal -- Bone",
    "erDiagram\n  CUSTOMER ||--o{ ORDER : places\n  ORDER ||--|{ LINE : contains\n"
    "  CUSTOMER }|..|{ ADDRESS : uses\n  CUSTOMER |o--o| CARD : holds\n"
    "  CUSTOMER {\n    string name\n    int id PK\n  }",
]
"""Every family, and the shapes, edges, arrowheads and boxes a model is likely to write — and
none of Mermaid's styling statements, whose colors are the specification's own."""


def _rgb(value: str) -> str | None:
    """A computed color as upper-case hex, or `None` where it paints nothing."""
    channels = re.findall(r"[\d.]+", value)
    if len(channels) == 4 and float(channels[3]) == 0:
        return None
    return "#" + "".join(f"{round(float(c)):02X}" for c in channels[:3])


async def _paint_corpus(
    browser_endpoint: str, config: dict[str, object], emulation: dict[str, str]
) -> tuple[list[list[str]], tuple[str, str]]:
    """Every color the corpus paints, drawn inline with `config` under `emulation`, and the
    page's own `Canvas` and `CanvasText`."""
    from playwright.async_api import async_playwright

    async with async_playwright() as driver:
        browser = await driver.chromium.connect(browser_endpoint, timeout=30_000)
        try:
            context = await browser.new_context(
                color_scheme=emulation["color_scheme"],  # type: ignore[arg-type]
                contrast=emulation["contrast"],  # type: ignore[arg-type]
                forced_colors=emulation["forced_colors"],  # type: ignore[arg-type]
            )
            page = await context.new_page()
            await page.set_content(
                diagrams._MERMAID_PAGE.replace("color-scheme: light;", "color-scheme: light dark;")
            )
            await page.add_script_tag(content=diagrams.mermaid_script())
            await page.evaluate(diagrams._INITIALISE, config)
            painted: list[list[str]] = []
            for index, text in enumerate(_CORPUS):
                await page.evaluate(diagrams._DRAW, [f"corpus-{index}", text])
                painted.extend(await page.evaluate(_PAINTED))
            canvas, canvas_text = await page.evaluate(
                "() => { const d = document.body; d.style.color = 'Canvas';"
                " const a = getComputedStyle(d).color; d.style.color = 'CanvasText';"
                " return [a, getComputedStyle(d).color]; }"
            )
        finally:
            await browser.close()
    return painted, (canvas, canvas_text)


@pytest.mark.parametrize("appearance", list(_EMULATIONS))
async def test_mermaid_paints_only_its_appearances_neutrals(
    browser_endpoint: str, appearance: diagrams.Appearance
) -> None:
    """Drawn in a real browser with the appearance's configuration, every fill, stroke, word
    and label ground of every family is one of that appearance's neutrals — nothing Mermaid
    derived, and none of its default lavender, yellow or grey."""
    allowed = set(astuple(diagrams.NEUTRALS[appearance]))

    painted, _ = await _paint_corpus(
        browser_endpoint, diagrams.MERMAID_APPEARANCES[appearance], _EMULATIONS[appearance]
    )

    assert painted
    strays = {
        (kind, colour, where)
        for kind, value, where in painted
        if (colour := _rgb(value)) is not None and colour not in allowed
    }
    assert not strays, sorted(strays)[:10]


@pytest.mark.parametrize("appearance", ["light", "dark"])
async def test_mermaid_in_forced_colors_paints_only_the_systems_colors(
    browser_endpoint: str, appearance: diagrams.Appearance
) -> None:
    """In forced colors every color a diagram paints is the system's `Canvas` or `CanvasText`,
    whichever appearance's configuration the client drew with — a class diagram's note aside,
    which this corpus leaves out because Mermaid writes its colors inline with `!important`
    (`_MERMAID_FORCED_COLORS`)."""
    emulation = dict(_EMULATIONS[appearance], forced_colors="active")

    painted, (canvas, canvas_text) = await _paint_corpus(
        browser_endpoint, diagrams.MERMAID_APPEARANCES[appearance], emulation
    )

    system = {_rgb(canvas), _rgb(canvas_text)}
    strays = {
        (kind, colour, where)
        for kind, value, where in painted
        if (colour := _rgb(value)) is not None and colour not in system
    }
    assert not strays, sorted(strays)[:10]
    # Words are ink, except a sequence diagram's step numbers, set in the ground's color on an
    # ink disc.
    words = {_rgb(value) for kind, value, _ in painted if kind == "text"}
    assert words <= system and _rgb(canvas_text) in words


async def test_an_exported_mermaid_diagram_is_light_on_a_transparent_ground(
    browser_endpoint: str,
) -> None:
    """The picture an export embeds: drawn in the light palette — its nodes `color.fill`
    outlined in `color.border.control` — with nothing painted around the diagram, so the
    document's own page is its ground."""
    renderer = diagrams.MermaidRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)

    (rendered,) = await renderer.render([_mermaid("flowchart LR\n  A[One] --> B[Two]")])

    _assert_picture(rendered)
    assert rendered is not None
    image = Image.open(io.BytesIO(rendered.data)).convert("RGBA")
    corner = image.getpixel((0, 0))
    assert isinstance(corner, tuple) and corner[3] == 0, "the corner is transparent"
    opaque = Counter(
        _hex(pixel)
        for x in range(image.width)
        for y in range(image.height)
        if isinstance(pixel := image.getpixel((x, y)), tuple) and pixel[3] == 255
    )
    light, dark = diagrams.NEUTRALS["light"], diagrams.NEUTRALS["dark"]
    # The nodes' fill is the most of what is painted, and their outline is there too. Nothing
    # is darker than the light text — the anti-aliased edges of letters are lighter — so the
    # dark ground cannot appear at all.
    assert opaque.most_common(1)[0][0] == light.fill
    assert light.control in opaque
    assert dark.background not in opaque
