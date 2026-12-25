"""§16.4.1's diagrams-as-code obligations: schema validation, chart drawing, diagram blocks
inside an answer's text, a specification's own colors left out of what is drawn, and the
pictures — a client's two, and the PNG an export embeds — drawn in a real browser.

Phase 11's verification item: *a malformed diagram specification fails validation
server-side and never reaches a client.*

**The pictures are drawn in a real browser, reached exactly as production reaches it** — a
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
import calendar
import hashlib
import io
import itertools
import json
import os
import re
import secrets
import signal
import socket
import struct
import sys
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import astuple
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree

import pytest
from PIL import Image

from eulen.services import diagrams

ASSETS = Path(diagrams.__file__).resolve().parent / "assets"

_WEDGE = '<path d="M '
"""How a pie slice's path opens — and nothing else in a chart's drawing does: a marker's path
data and a pattern's stripes begin with a coordinate straight after the `M`."""


def _svg(chart: diagrams.ChartSpec, scheme: diagrams.ColorScheme = "light") -> str:
    """A chart's drawing in one scheme: what that scheme's picture is drawn from, and for light,
    what an export embeds."""
    return diagrams._chart_svg(chart, scheme).decode("utf-8")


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
    ],
)
def test_interactive_constructs_and_markup_are_refused(spec: str) -> None:
    with pytest.raises(diagrams.DiagramValidationError) as refused:
        diagrams.validate_mermaid(spec, max_characters=1_000)
    assert refused.value.reason is diagrams.DiagramInvalidReason.DISALLOWED_CONSTRUCT


_CONFIGURED = [
    "%%{init: {'theme':'dark'}}%%\nflowchart TD\nA-->B",
    "flowchart TD\n%%{initialize: {'theme':'dark'}}%%\nA-->B",
    "flowchart TD\n%%{ wrap }%%\nA-->B",
    "sequenceDiagram\n%%{INITIALIZE: {}}%%\nA->>B: hi",
    '%%{init: {\n  "theme": "forest",\n  "themeVariables": {"primaryColor": "#ff0000"}\n}}%%\n'
    "flowchart TD\nA-->B",
    "---\ntitle: Kept\nconfig:\n  theme: dark\n  themeCSS: '.node rect { fill: red; }'\n---\n"
    "flowchart TD\nA-->B",
    'flowchart TD\nA-->B\n%%{init: {"theme":"dark"}}',
]
"""A directive in every spelling — `init`, its alias `initialize`, `wrap`, odd casing, over
several lines and never closed — and front matter carrying a theme and a stylesheet."""


@pytest.mark.parametrize("spec", _CONFIGURED)
def test_a_specification_that_configures_the_renderer_still_validates(spec: str) -> None:
    """Founder decision, 2026-11-23: a directive or front matter is never a reason to refuse a
    specification, or to refuse saving the document that holds it. It is left out of what is
    drawn instead, and the specification is kept exactly as written."""
    validated = diagrams.validate_mermaid(spec, max_characters=1_000)

    assert validated.text == spec.strip()
    drawn = diagrams.drawable(validated)
    assert "%%{" not in drawn
    assert "theme" not in drawn and "config" not in drawn
    assert "A-->B" in drawn or "A->>B: hi" in drawn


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


@pytest.mark.parametrize(
    "spec",
    ["{not json", '{"kind": ' + "9" * 5_000 + "}", "[" * 50_000],
    ids=["malformed", "endless-number", "endless-nesting"],
)
def test_malformed_json_chart_specification_is_refused(spec: str) -> None:
    """In these words alone: Python's own, for such a number, name the function to call."""
    with pytest.raises(diagrams.DiagramValidationError) as refused:
        diagrams.validate("chart", spec, max_characters=100_000)

    assert str(refused.value) == "chart specification is not valid JSON"


@pytest.mark.parametrize(
    ("kind", "count", "said"),
    [("bar", 0, "series: "), ("pie", 2, "Value error, a pie chart takes exactly one series")],
    ids=["one-field", "the-whole-chart"],
)
def test_a_refused_chart_says_what_is_wrong_without_its_data(
    kind: str, count: int, said: str
) -> None:
    series = [{"name": "Ward 7 deaths", "values": [1.0]}] * count
    with pytest.raises(diagrams.DiagramValidationError) as refused:
        diagrams.validate_chart({"kind": kind, "categories": ["my cases"], "series": series})

    message = str(refused.value)
    assert message.startswith(said)
    assert not any(held in message for held in ("Ward 7", "my cases", "://"))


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
    text = _svg(chart)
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
    svg = _svg(chart)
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
    svg = _svg(chart)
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
    svg = _svg(chart)
    assert "<script>" not in svg
    assert "&lt;script&gt;" in svg


def test_a_chart_renders_as_its_svg_at_its_layout_size() -> None:
    chart = diagrams.validate_chart(
        {"kind": "bar", "categories": ["A"], "series": [{"name": "s", "values": [1.0]}]}
    )

    rendered = diagrams.render_chart(chart)

    assert rendered.media_type == "image/svg+xml"
    assert rendered.data.decode() == _svg(chart, "light")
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
    for config in diagrams.MERMAID_CONFIGS.values():
        configured = config.get("dompurifyConfig", {})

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
        assert config["securityLevel"] == "strict"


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


@pytest.mark.parametrize("path", ["//", "/nobody"])
async def test_a_refused_request_never_takes_the_browser_down(
    browser_endpoint: str, path: str
) -> None:
    """One service draws every export's pictures. A path that is not a URL and a client that
    resets its connection once refused each used to end the process, and with it the browser
    of every export under way."""
    if not os.environ.get(BROWSER_URL_VARIABLE):
        pytest.skip("the service's front door is checked on the production image")
    address = urlsplit(browser_endpoint)
    assert address.hostname is not None
    request = (
        f"GET {path} HTTP/1.1\r\nHost: browser\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n"
    )

    for _ in range(2):  # The second is answered only by a service the first left running.
        reader, writer = await asyncio.open_connection(address.hostname, address.port)
        writer.write(request.encode())
        assert (await reader.readline()).startswith(b"HTTP/1.1 404")
        connection = writer.get_extra_info("socket")
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        writer.transport.abort()
        await asyncio.sleep(0.5)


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


def test_each_block_is_judged_and_none_is_drawn_into_the_answer() -> None:
    """A client asks for a valid block's pictures as it shows it; the answer carries only the
    judgment, however many diagrams it holds."""
    judged = diagrams.inline_diagrams(ANSWER, max_characters=20_000)

    assert [(entry.ordinal, entry.status, entry.reason) for entry in judged] == [
        (0, "valid", None),
        (1, "valid", None),
        (2, "invalid", diagrams.DiagramInvalidReason.UNSUPPORTED_KIND),
        (3, "incomplete", None),
    ]
    assert set(diagrams.InlineDiagram.model_fields) == {"ordinal", "format", "status", "reason"}


def test_a_diagram_cut_off_by_a_stop_is_incomplete_even_if_it_would_draw() -> None:
    """A truncated flowchart still parses — as a different diagram than the answer meant."""
    stopped = "Look:\n\n```mermaid\nflowchart TD\n  A --> B\n  B --> C"

    (judged,) = diagrams.inline_diagrams(stopped, max_characters=20_000)

    assert judged.status == "incomplete"


def test_text_with_no_diagram_has_nothing_to_judge() -> None:
    assert diagrams.inline_diagrams("Plain words.\n\n```\ncode\n```", max_characters=100) == ()


# ------------------------------------------------------ hardening and chart drawing ---


@pytest.mark.parametrize(
    "spec",
    [
        "flowchart TD\nA[Click to expand] --> B",
        "graph TD\n  Router --> Link\n  Link --> Network\n  Link o--o Port",
        "erDiagram\n  LINK ||--o{ PACKET : carries",
        "classDiagram\n  class Link\n  Link : +int cost\n  Link o-- Packet : holds\n"
        '  Link o.. Wire\n  Link "1" --> "*" Hop : crosses\n'
        "  class Page {\n    href: string\n    click() void\n  }",
    ],
)
def test_what_is_only_called_a_keyword_is_not_interactivity(spec: str) -> None:
    """`click`, `href` and `link` open a statement where a name follows them. In a label, or as
    the name of a node, an entity, a class or a member, each is the diagram's own content."""
    assert diagrams.validate_mermaid(spec, max_characters=1_000).text == spec


def test_half_an_emoji_is_left_out_of_a_specification() -> None:
    """An editor can cut an emoji in two, and JSON carries the half; it has no UTF-8 form, which
    everything that draws a diagram needs."""
    spec = diagrams.validate("mermaid", "graph TD\n  A[Exam \ud83d] --> B", max_characters=1_000)

    assert isinstance(spec, diagrams.MermaidSpec)
    assert spec.text == "graph TD\n  A[Exam ] --> B"


def test_a_specification_made_only_of_configuration_has_no_diagram() -> None:
    """A directive Mermaid reads to the end of the text, because nothing closes it, leaves no
    diagram to draw — refused as having no recognised kind, which is what it is, rather than
    for carrying a directive."""
    with pytest.raises(diagrams.DiagramValidationError) as refused:
        diagrams.validate_mermaid(
            "%%{initialize: {'theme':'dark'}\nflowchart TD\nA-->B", max_characters=1_000
        )
    assert refused.value.reason is diagrams.DiagramInvalidReason.UNSUPPORTED_KIND


def test_a_directive_that_merely_starts_with_a_real_one_is_refused() -> None:
    """`graphviz` begins with `graph`; only the whole first word counts."""
    with pytest.raises(diagrams.DiagramValidationError) as refused:
        diagrams.validate_mermaid("graphviz TD\nA-->B", max_characters=1_000)
    assert refused.value.reason is diagrams.DiagramInvalidReason.UNSUPPORTED_KIND


def test_a_single_slice_pie_is_a_circle_not_a_vanishing_arc() -> None:
    chart = diagrams.validate_chart(
        {"kind": "pie", "categories": ["all"], "series": [{"name": "share", "values": [1.0]}]}
    )
    svg = _svg(chart)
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
    assert _svg(chart).count(_WEDGE) == 2


def test_a_span_that_overflows_never_puts_nan_in_the_drawing() -> None:
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "categories": ["a", "b"],
            "series": [{"name": "s", "values": [1e308, -1e308]}],
        }
    )
    svg = _svg(chart)
    assert "nan" not in svg
    assert "inf" not in svg


# ------------------------------------------------------ signed values on a Cartesian chart ---

_RECT = re.compile(r'<rect x="(-?[\d.]+)" y="(-?[\d.]+)" width="([\d.]+)" height="([\d.]+)"')
_AXIS_RULE = re.compile(
    r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)" '
    f'stroke="{diagrams.CHART_COLORS["light"].axis}"'
)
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
    svg = _svg(chart)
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
    svg = _svg(chart)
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
    svg = _svg(chart)
    zero = _zero_line(svg)
    low, high = _bars(svg)

    assert low[0] + low[1] == pytest.approx(zero)
    assert high[0] + high[1] == pytest.approx(zero)
    assert high[1] == pytest.approx(low[1] * 2.5)


def test_a_signed_bar_chart_is_the_same_drawing_wherever_it_is_shown() -> None:
    """A client's two pictures are drawn from `_chart_svg` in each scheme, and an export embeds
    the light one (`render_chart`).

    Asserted on a signed chart specifically: a geometry fix that reached one of the paths and
    not the others would look like a correct unit test and ship a chart whose bars disagree with
    the same numbers in an exported PDF.
    """
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "title": "Net",
            "categories": ["Q1", "Q2"],
            "series": [{"name": "s", "values": [-4.0, 6.0]}],
        }
    )
    svg = _svg(chart)

    # What an export embeds: the light picture's drawing.
    assert diagrams.render_chart(chart).data.decode("utf-8") == svg
    # The dark picture: the same drawing, in the dark colors.
    assert _geometry(_svg(chart, "dark")) == _geometry(svg)
    # An answer carrying the chart judges it valid, and a client asks for those pictures.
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
    svg = _svg(chart)
    assert ">100<" in svg


@pytest.mark.parametrize(
    ("values", "ticks"),
    [
        ([12_345], ["0", "3086", "6172", "9259", "12345"]),
        ([999.6], ["0", "250", "500", "750", "1000"]),
        ([3], ["0", "0.75", "1.5", "2.25", "3"]),
        ([1e12], ["0", "2.5e+11", "5e+11", "7.5e+11", "1e+12"]),
        ([-0.3, 0.1], ["-0.3", "-0.2", "-0.1", "0", "0.1"]),
        ([-0.9, 0.3], ["-0.9", "-0.6", "-0.3", "0", "0.3"]),
    ],
)
def test_an_ordinary_number_on_the_value_axis_is_written_out(
    values: list[float], ticks: list[str]
) -> None:
    """No exponent below ten digits, whether or not the tick falls on a whole number, nor for a
    zero that floating point misses by a hair."""
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "categories": [str(value) for value in values],
            "series": [{"name": "n", "values": values}],
        }
    )

    assert re.findall(r'font-size="10">([^<]*)</text>', _svg(chart)) == ticks


_FACULTIES = (
    "Engineering and Technology",
    "Business Administration",
    "Medicine and Health Sciences",
    "Arts and Humanities",
    "الهندسة والتكنولوجيا",
)


@pytest.mark.parametrize(
    ("categories", "shown"),
    [
        (_FACULTIES, 5),
        (tuple(calendar.month_name[1:]), 12),
        (tuple(f"Week {number}" for number in range(1, 13)), 6),
        (tuple(f"2026-12-{day:02}" for day in range(1, 31)), 6),
        (("K" * 100,), 1),
        (("K" * 99 + "A", "K" * 99 + "B"), 1),
        ((" " * 100, "a"), 1),
    ],
)
def test_category_labels_are_told_apart_and_never_meet(
    categories: tuple[str, ...], shown: int
) -> None:
    """Each label is cut to its slot, and where slots are too narrow for the cut labels to be told
    apart, every nth is drawn with the room of the ones between. None reaches its neighbour or
    leaves the canvas, by the width the module allows for."""
    chart = diagrams.validate_chart(
        {
            "kind": "line",
            "categories": categories,
            "series": [{"name": "s", "values": [1] * len(categories)}],
        }
    )

    drawn = re.findall(r'x="([\d.]+)" y="368" [^>]*>([^<]*)</text>', _svg(chart))

    assert len(drawn) == shown == len({label for _, label in drawn})
    edges = [
        edge
        for x, label in drawn
        for edge in (
            float(x) - diagrams._text_width(label) / 2,
            float(x) + diagrams._text_width(label) / 2,
        )
    ]
    assert edges == sorted(edges) and edges[0] >= 0 and edges[-1] <= 640


@pytest.mark.parametrize(
    ("title", "size"),
    [("Enrolment", 16), ("Enrolment by faculty " * 3, 14), ("Enrolment " * 20, 12)],
)
def test_a_long_title_is_set_smaller_and_cut_only_past_the_smallest(title: str, size: int) -> None:
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "title": title,
            "categories": ["a"],
            "series": [{"name": "s", "values": [1]}],
        }
    )

    drawn = re.search(r'y="24" [^>]*font-size="(\d+)"[^>]*>([^<]*)</text>', _svg(chart))

    assert drawn is not None and int(drawn[1]) == size
    assert (drawn[2] == title) is (size > 12)
    assert diagrams._text_width(drawn[2], size) <= 640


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

    svg = _svg(chart)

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
        'click o-1 "https://example.test"',
        "click `My Animal` call show()",
        "link Alice: Dashboard @ https://example.test",
        'links Alice: {"Dashboard": "https://example.test"}',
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
    """`linkStyle` is a styling statement, not a link: no space follows its `link`, so the
    interactivity pattern does not match it."""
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


@pytest.mark.parametrize(
    "text",
    [
        "```mermaid\ngraph TD\n   ```\n",
        "- ```mermaid\n  graph TD\n  ```\n",
        "1. Step\n   - ```mermaid\n     graph TD\n     ```\n",
        "> 1. Step\n>    - ```mermaid\n>      graph TD\n>      ```\n",
    ],
)
def test_a_closing_fence_may_be_indented_up_to_three_spaces_past_its_container(text: str) -> None:
    """The container's own indentation, a nested list item's included, is not the fence's."""
    (block,) = diagrams.fenced_diagrams(text)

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

    labels = re.findall(r'font-size="11">([^<]*)</text>', _svg(chart))

    assert labels[1] == "b"
    assert labels[0].startswith("KKK")
    assert labels[0].endswith("…")
    assert len(labels[0]) < len(longest)


def test_a_picture_is_drawn_at_twice_its_size_until_that_is_too_large() -> None:
    """`RASTER_SCALE` while the picture stays within `MAX_PICTURE_SIDE` and `MAX_PICTURE_PIXELS`,
    one device pixel per CSS pixel past that, and `too_large` past even that."""
    assert diagrams._picture_scale(640, 400) == diagrams.RASTER_SCALE
    assert diagrams._picture_scale(2_048, 2_048) == diagrams.RASTER_SCALE
    assert diagrams._picture_scale(2_049, 2_048) == 1
    assert diagrams._picture_scale(5_000, 300) == 1
    assert diagrams._picture_scale(8_192, 2_048) == 1
    for width, height in ((8_193, 100), (4_097, 4_097)):
        with pytest.raises(diagrams.DiagramValidationError) as refused:
            diagrams._picture_scale(width, height)
        assert refused.value.reason is diagrams.DiagramInvalidReason.TOO_LARGE


# ------------------------------------------------------- Eulen's colors, in the drawing ---
#
# The values themselves are measured in `test_diagram_colors.py`; these prove the drawing uses
# them, and only them: each scheme's drawing its own scheme's colors, and an export the light
# drawing (`eulen-frontend` `docs/design/06-color.md` §5).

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
    """The light picture's drawing, which an export embeds too, and the dark picture's."""
    chart = diagrams.validate_chart(spec)
    return _svg(chart, "light"), _svg(chart, "dark")


_COLOR_ATTRIBUTE = re.compile(r'(fill|stroke)="(#[0-9A-Fa-f]{6})"')


def _geometry(svg: str) -> str:
    """A drawing with every color it names blanked: what it draws, and where."""
    return _COLOR_ATTRIBUTE.sub(r'\1=""', svg)


def _painted(svg: str) -> set[str]:
    """Every color a drawing names in a `fill` or `stroke` attribute, upper-cased."""
    found: set[str] = set()
    for element in _parsed(svg).iter():
        for attribute in ("fill", "stroke"):
            value = element.get(attribute)
            if value is not None and value != "none" and not value.startswith("url(#"):
                found.add(value.upper())
    return found


def _roles(scheme: diagrams.ColorScheme) -> list[str]:
    """Every color a chart of `scheme` may draw, in role order."""
    colors = diagrams.CHART_COLORS[scheme]
    return [
        *colors.series,
        colors.title,
        colors.label,
        colors.gridline,
        colors.axis,
        colors.surface,
    ]


@pytest.mark.parametrize("spec", _EVERY_KIND, ids=lambda spec: str(spec["kind"]))
def test_the_generic_palette_and_the_white_ground_are_gone(spec: dict[str, object]) -> None:
    """Not one of the old palette's colors, no white or black, and no painted ground at all, in
    either picture's drawing or what an export embeds."""
    for svg in _drawings(spec):
        upper = svg.upper()
        for colour in _GENERIC_PALETTE:
            assert colour not in upper
        assert 'fill="white"' not in svg and "#FFF" not in upper and "black" not in svg
        for element in _parsed(svg).iter("{http://www.w3.org/2000/svg}rect"):
            assert element.get("width") != "100%"


@pytest.mark.parametrize("spec", _EVERY_KIND, ids=lambda spec: str(spec["kind"]))
def test_every_color_a_chart_draws_is_one_of_its_schemes(spec: dict[str, object]) -> None:
    """Each drawing's attributes are its own scheme's chart colors and nothing else."""
    schemes: tuple[diagrams.ColorScheme, ...] = ("light", "dark")
    for scheme, svg in zip(schemes, _drawings(spec), strict=True):
        assert _painted(svg) <= set(_roles(scheme)), _painted(svg) - set(_roles(scheme))


@pytest.mark.parametrize("spec", _EVERY_KIND, ids=lambda spec: str(spec["kind"]))
def test_the_dark_picture_is_the_light_one_in_the_dark_colors(spec: dict[str, object]) -> None:
    """One drawing in two palettes: every light role swapped for its dark counterpart turns the
    light drawing into the dark one exactly, so the two pictures can never disagree about the
    data. And no stylesheet, media query or class: nothing in a drawing is left to whatever
    shows it."""
    light, dark = _drawings(spec)
    swap = dict(zip(_roles("light"), _roles("dark"), strict=True))

    assert len(swap) == len(_roles("light")), "every light role is its own color"
    assert _COLOR_ATTRIBUTE.sub(lambda m: f'{m[1]}="{swap[m[2]]}"', light) == dark
    for svg in (light, dark):
        assert "<style" not in svg and "@media" not in svg and "class=" not in svg


@pytest.mark.parametrize("spec", _EVERY_KIND[:3], ids=lambda spec: str(spec["kind"]))
def test_an_export_is_the_light_drawing(spec: dict[str, object]) -> None:
    """A document to print or share is drawn in the light palette, deliberately — the light
    picture's own drawing, as vectors."""
    light, _ = _drawings(spec)

    assert diagrams.render_chart(diagrams.validate_chart(spec)).data.decode() == light


def _paint(fill: str, scheme: diagrams.ColorScheme = "light") -> str:
    """A bar, slice or swatch's paint as `f<slot>` for a slot's own color, or `x<slot>` for that
    slot under a texture."""
    textured = re.fullmatch(r"url\(#ec-t\d-(\d)\)", fill)
    if textured is not None:
        return f"x{textured[1]}"
    return f"f{diagrams.CHART_COLORS[scheme].series.index(fill)}"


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

    paints = re.findall(r'width="10" height="10" fill="([^"]+)"', bars)
    assert len(paints) == 20 and len(set(paints)) == 20
    assert paints[0] == diagrams.CHART_COLORS["light"].series[0]
    assert paints[6] == "url(#ec-t0-0)"
    keys = re.findall(
        r'<line [^>]*stroke="([^"]+)" stroke-width="2"[^>]*?(?: stroke-dasharray="([^"]+)")?/>',
        lines,
    )
    assert len(keys) == 20 and len(set(keys)) == 20
    assert {dash for _, dash in keys} == {"", "6 4", "2 3", "8 3 2 3"}


def test_a_dash_is_drawn_the_length_it_is_given() -> None:
    """Every dashed stroke has a butt cap, so its gaps stay open; a round cap would add the
    stroke's width to every dash and close "2 3" into a chain of pills. Solid lines keep their
    round caps."""
    lines, _ = _drawings(_EVERY_KIND[1])
    strokes = re.findall(r"<(?:polyline|line) [^>]*?/>", lines)
    dashed = [stroke for stroke in strokes if "stroke-dasharray" in stroke]
    solid = [stroke for stroke in strokes if 'stroke-width="2"' in stroke and stroke not in dashed]

    assert dashed and solid
    assert all('stroke-linecap="butt"' in stroke for stroke in dashed)
    assert all('stroke-linecap="round"' in stroke for stroke in solid)


def test_a_line_carries_its_slots_marker_and_spaces_them_out() -> None:
    """Each line names itself by a marker shape as well as a color — the shape its legend key
    shows too — with at most `_MARKERS_PER_SERIES` on a line, its last point always among them."""
    lines, _ = _drawings(_EVERY_KIND[1])
    series = diagrams.CHART_COLORS["light"].series
    markers = [
        (str(series.index(fill)), path)
        for path, fill in re.findall(
            r'<path d="(M[^" ][^"]*)" fill="([^"]+)" stroke="[^"]+" stroke-width="1.5"/>', lines
        )
    ]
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
    svg = _svg(chart)
    wedges = [_paint(fill) for fill in re.findall(r'<path d="M [^"]+" fill="([^"]+)"', svg)]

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
    svg = _svg(chart)
    slots = [_paint(fill)[1:] for fill in re.findall(r'<path d="M [^"]+" fill="([^"]+)"', svg)]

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
    svg = _svg(chart)
    first, second = (
        (float(x), float(width))
        for x, _, width, _ in _RECT.findall(svg.partition(_LEGEND_SWATCH)[0])
    )

    assert second[0] - (first[0] + first[1]) == pytest.approx(diagrams._BAR_GAP, abs=0.11)


# ----------------------------------------------------------- pictures, in a real browser ---

_SIX_BARS: dict[str, object] = {
    "kind": "bar",
    "title": "",
    "categories": ["a"],
    "series": [{"name": f"s{i}", "values": [6]} for i in range(6)],
}


def _hex(pixel: object) -> str:
    assert isinstance(pixel, tuple)
    return "#{:02X}{:02X}{:02X}".format(*pixel[:3])


def _image(png: bytes) -> Image.Image:
    return Image.open(io.BytesIO(png)).convert("RGBA")


def _alpha(image: Image.Image, x: int, y: int) -> int:
    pixel = image.getpixel((x, y))
    assert isinstance(pixel, tuple)
    return int(pixel[3])


def _opaque(image: Image.Image) -> Counter[str]:
    """How often each fully opaque color is painted: anti-aliased edges are partly transparent,
    so this is what the picture paints solid."""
    return Counter(
        _hex(pixel)
        for x in range(image.width)
        for y in range(image.height)
        if isinstance(pixel := image.getpixel((x, y)), tuple) and pixel[3] == 255
    )


def _channels(colour: str) -> tuple[int, int, int]:
    return int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)


def _blended_from(colour: str, palette: set[str], tolerance: int = 3) -> bool:
    """Whether `colour` is one of `palette`, or lies between two of them — what an edge drawn
    over another of them blends to — each channel within `tolerance`."""
    target = _channels(colour)
    for a, b in itertools.combinations_with_replacement(sorted(palette), 2):
        start, end = _channels(a), _channels(b)
        span = [e - s for s, e in zip(start, end, strict=True)]
        reach = sum(d * d for d in span)
        t = (
            0.0
            if reach == 0
            else max(
                0.0,
                min(
                    1.0,
                    sum((c - s) * d for c, s, d in zip(target, start, span, strict=True)) / reach,
                ),
            )
        )
        if all(
            abs(c - (s + t * d)) <= tolerance for c, s, d in zip(target, start, span, strict=True)
        ):
            return True
    return False


def _bar_centres(svg: str) -> list[tuple[int, int]]:
    return [
        (round(float(x) + float(width) / 2), round(float(y) + float(height) / 2))
        for x, y, width, height in _RECT.findall(svg.partition(_LEGEND_SWATCH)[0])
    ]


async def _pictures(
    browser_endpoint: str, spec: diagrams.MermaidSpec | diagrams.ChartSpec
) -> diagrams.DiagramPictures:
    renderer = diagrams.PictureRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
    try:
        drawn = await renderer.pictures(spec)
    finally:
        await renderer.close()
    assert drawn is not None
    return drawn


async def test_a_chart_is_drawn_as_a_picture_for_each_scheme(browser_endpoint: str) -> None:
    """Each bar is its slot's color for the picture's scheme, at `RASTER_SCALE` times the
    chart's layout size, and nothing is painted around the drawing: the page is its ground."""
    chart = diagrams.validate_chart(_SIX_BARS)

    drawn = await _pictures(browser_endpoint, chart)

    height = diagrams._canvas_height(chart)
    assert (drawn.width, drawn.height) == (640.0, height)
    pictures: tuple[tuple[diagrams.ColorScheme, bytes], ...] = (
        ("light", drawn.light),
        ("dark", drawn.dark),
    )
    for scheme, png in pictures:
        image = _image(png)
        assert image.size == (640 * diagrams.RASTER_SCALE, height * diagrams.RASTER_SCALE)
        assert _alpha(image, 2, 2) == 0, "the ground is transparent"
        bars = [
            _hex(image.getpixel((x * diagrams.RASTER_SCALE, y * diagrams.RASTER_SCALE)))
            for x, y in _bar_centres(_svg(chart))
        ]
        assert bars == list(diagrams.CHART_COLORS[scheme].series)


async def test_every_chart_kind_and_diagram_family_is_drawn_in_both_schemes(
    browser_endpoint: str,
) -> None:
    """Every chart kind at its most series, and every Mermaid family, Arabic included: two
    pictures each, at the diagram's layout size, each painting its own scheme's colors: every
    color painted over at least a fifth of a percent of a picture's solid pixels is one of its
    scheme's, or the blend of two of them that an anti-aliased edge or a texture's stripe
    makes. Each drawing's exact colors are asserted where they are named, in `_chart_svg` and
    in the browser's computed styles. One renderer draws them all on its kept pages."""
    renderer = diagrams.PictureRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
    specs: list[diagrams.MermaidSpec | diagrams.ChartSpec] = [
        *(diagrams.validate_chart(spec) for spec in _EVERY_KIND),
        *(_mermaid(text) for text in _CORPUS),
    ]
    try:
        for spec in specs:
            drawn = await renderer.pictures(spec)
            assert drawn is not None, spec
            pictures: tuple[tuple[diagrams.ColorScheme, bytes], ...] = (
                ("light", drawn.light),
                ("dark", drawn.dark),
            )
            for scheme, png in pictures:
                image = _image(png)
                scale = diagrams._picture_scale(drawn.width, drawn.height)
                assert abs(image.width - drawn.width * scale) <= scale
                assert abs(image.height - drawn.height * scale) <= scale
                assert _alpha(image, 0, 0) == 0, "the ground is transparent"
                if isinstance(spec, diagrams.ChartSpec):
                    own = set(_roles(scheme))
                else:
                    own = set(astuple(diagrams.PICTURE_NEUTRALS[scheme]))
                painted = _opaque(image)
                assert painted, "the picture drew nothing"
                floor = sum(painted.values()) * 0.002
                solid = {colour for colour, count in painted.items() if count >= floor}
                assert all(_blended_from(colour, own) for colour in solid), (scheme, solid - own)
    finally:
        await renderer.close()


async def test_lines_that_share_a_slot_have_legend_keys_told_apart(
    browser_endpoint: str,
) -> None:
    """Series 1, 7, 13 and 19 share a color and a marker; their keys must still differ, by the
    dash each key shows past its marker."""
    chart = diagrams.validate_chart(
        {
            "kind": "line",
            "title": "",
            "categories": ["a", "b"],
            "series": [{"name": f"s{i}", "values": [i, i + 1]} for i in range(19)],
        }
    )
    first = diagrams.CHART_COLORS["light"].series[0]

    image = _image((await _pictures(browser_endpoint, chart)).light)

    keys = re.findall(
        r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="[\d.]+" stroke="([^"]+)" '
        r'stroke-width="2"',
        _svg(chart),
    )
    assert len(keys) == 19
    scale = diagrams.RASTER_SCALE
    crops = []
    for index in (0, 6, 12, 18):
        x1, y1, x2, stroke = keys[index]
        assert stroke == first
        left, top, right = round(float(x1)), round(float(y1)) - 4, round(float(x2))
        crops.append(
            [
                image.getpixel((x * scale, y * scale))
                for x in range(left, right)
                for y in range(top, top + 9)
            ]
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

_WORDS = """() => Array.from(
  document.querySelectorAll('#diagram svg text, #diagram svg foreignObject')
).map(e => e.textContent.trim()).filter(Boolean)"""

# Where each word of every label starts, in the order it is written, and the label's left edge.
_LABELS = """() => {
  const root = document.querySelector('#diagram svg');
  const origin = root.getBoundingClientRect().x;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const labels = [];
  for (let node; (node = walker.nextNode());) {
    if (!node.data.trim() || node.parentElement.closest('style, title')) continue;
    const box = (from, to) => {
      const range = document.createRange();
      range.setStart(node, from);
      range.setEnd(node, to);
      return range.getBoundingClientRect();
    };
    const words = [...node.data.matchAll(/\\S+/g)];
    labels.push([
      words.map(word => box(word.index, word.index + word[0].length).x),
      box(0, node.data.length).x - origin,
    ]);
  }
  return labels;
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
    "  Animal --> Food : eats\n  Animal ..> Water\n  Animal ..|> Living\n  Animal -- Bone\n"
    '  note for Dog "A note"',
    "erDiagram\n  CUSTOMER ||--o{ ORDER : places\n  ORDER ||--|{ LINE : contains\n"
    "  CUSTOMER }|..|{ ADDRESS : uses\n  CUSTOMER |o--o| CARD : holds\n"
    "  CUSTOMER {\n    string name\n    int id PK\n  }",
]
"""Every family, and the shapes, edges, arrowheads, boxes and notes a model is likely to write."""

_STYLED: dict[str, tuple[str, tuple[str, ...]]] = {
    "style": (
        "flowchart TD\n  A[Start] --> B[End]\n  style A fill:#f9f,stroke:#333,stroke-width:4px,"
        "color:#f00",
        ("Start", "End"),
    ),
    "classDef and class": (
        "flowchart TD\n  A[Start] --> B[End]\n  classDef hot fill:#f96,stroke:#0f0,color:#00f\n"
        "  class A hot",
        ("Start", "End"),
    ),
    "classDef default": (
        "flowchart TD\n  A[Start] --> B[End]\n  classDef default fill:#f96,stroke:#0f0",
        ("Start", "End"),
    ),
    "shorthand": (
        "flowchart TD\n  A[Start]:::hot --> B:::hot-->C\n  classDef hot fill:#f96",
        ("Start", "B", "C"),
    ),
    "linkStyle": (
        "flowchart TD\n  A --> B\n  B --> C\n  linkStyle 0 stroke:#ff3,stroke-width:4px,color:red\n"
        "  linkStyle default stroke:#0f0",
        ("A", "B", "C"),
    ),
    "after a semicolon": (
        "graph TD\n  A-->B; style A fill:#f00\n  B-->C; linkStyle 0 stroke:#0f0",
        ("A", "B", "C"),
    ),
    "a styled subgraph": (
        "flowchart TD\n  subgraph S[Group]\n    A-->B\n  end\n  style S fill:#f0f,stroke:#0ff",
        ("Group", "A", "B"),
    ),
    "markup in labels": (
        "flowchart TD\n  A[\"<span style='color:#f00;background:#ff0'>red</span>\"] -->"
        '|"<font color=red>edge</font>"| B["<mark>marked</mark> <a href=\'https://e.test\'>'
        'link</a>"]',
        ("red", "edge", "marked link"),
    ),
    "class diagram": (
        'classDiagram\n  class Animal:::hot\n  class Car {\n    style\n  }\n  cssClass "Car" hot\n'
        "  classDef hot fill:#f96\n  style Animal fill:#f9f,stroke:#333",
        ("Animal", "Car", "style"),
    ),
    "entity-relationship diagram": (
        "erDiagram\n  CUSTOMER:::hot ||--o{ ORDER:::cold : places\n  CUSTOMER {\n    string style\n"
        "  }\n  classDef hot fill:#f96\n  classDef cold fill:#0ff\n  class ORDER hot\n"
        "  style CUSTOMER fill:#f9f,stroke:#f00\n  ORDER ||--o{ LINE : \"<span style='color:#f00'>"
        'has</span>"',
        ("CUSTOMER", "ORDER", "places", "style", "has"),
    ),
    "sequence regions": (
        "sequenceDiagram\n  box Purple Group\n    participant A\n    participant B\n  end\n"
        "  rect rgb(255, 0, 0)\n    A->>B: hi\n    rect rgba(0, 0, 255, 0.5)\n      B->>A: back\n"
        "    end\n  end",
        ("Group", "hi", "back"),
    ),
    "directives": (
        '%%{init: {"theme": "dark", "themeVariables": {"primaryColor": "#ff0000"}}}%%\n'
        "flowchart TD\n  %%{initialize: {'theme': 'forest'}}%%\n  A --> B\n"
        '%%{init: {"theme": "neutral"}}',
        ("A", "B"),
    ),
    "front matter": (
        "---\ntitle: Kept title\nconfig:\n  theme: forest\n  themeCSS: '.node rect { fill: #ff0000 "
        "!important; }'\n  themeVariables:\n    primaryColor: '#00ff00'\n---\nflowchart TD\n"
        "  A --> B",
        ("Kept title", "A", "B"),
    ),
    "a stray quote in a class diagram": (
        'classDiagram\n  Pipe --> Fitting : 5" bore\n  style Pipe fill:#f00\n'
        '  classDef hot fill:#0f0\n  cssClass "Fitting" hot',
        ("Pipe", "Fitting", '5" bore'),
    ),
    "a stray quote in the title": (
        '---\ntitle: The 12" ruler\n---\nflowchart TD\n  A --> B\n  style A fill:#f00\n'
        "  classDef hot fill:#0f0\n  class B hot",
        ('The 12" ruler', "A", "B"),
    ),
    "a body closed on its last member": (
        "classDiagram\n  class Car {\n    +drive() }\n  style Car fill:#f00",
        ("Car", "+drive()"),
    ),
    "an entity body closed on its last attribute": (
        "erDiagram\n  CUSTOMER {\n    string name }\n  style CUSTOMER fill:#f00",
        ("CUSTOMER", "name"),
    ),
    "block markup and effects in labels": (
        "flowchart TD\n  A[\"<table style='background:#f00'><tr><td style='color:#0f0'>cell</td>"
        '</tr></table>"] --> B["<h1 style=\'color:#f00\'>head</h1>"]\n'
        "  B --> C[\"<span style='filter:drop-shadow(2px 2px 0 #f00);"
        "-webkit-text-stroke:2px #f00'>glow</span>\"]",
        ("cell", "head", "glow"),
    ),
    "everything at once": (
        '---\ntitle: Combined\nconfig:\n  theme: dark\n---\n%%{init: {"theme": "forest"}}%%\n'
        'flowchart LR\n  %% a comment with a " quote\n  A[Start]:::hot --> B(Next):::cold\n'
        "  B -->|go| C{Choose}\n  subgraph G[Group]\n    C --> D\n  end\n"
        "  classDef hot fill:#f96,stroke:#f00\n  classDef cold fill:#0ff\n"
        "  classDef default fill:#ff0\n  class C,D hot\n  style G fill:#f0f\n"
        "  linkStyle 0,1 stroke:#0f0\n  linkStyle default stroke:#00f; style D fill:#123456",
        ("Combined", "Start", "Next", "go", "Choose", "Group", "D"),
    ),
}
"""Every way a specification can color itself, each form and all of them together, with the
words each must still show."""


def _rgb(value: str) -> str | None:
    """A computed color as upper-case hex, or `None` where it paints nothing."""
    channels = re.findall(r"[\d.]+", value)
    if len(channels) == 4 and float(channels[3]) == 0:
        return None
    return "#" + "".join(f"{round(float(c)):02X}" for c in channels[:3])


async def _draw_corpus(
    browser_endpoint: str, scheme: diagrams.ColorScheme, specs: list[str]
) -> list[tuple[list[list[str]], list[str]]]:
    """Every color each specification paints, and the words it shows, drawn as its picture is:
    the drawable text, in `scheme`'s configuration, on the renderer's own page."""
    from playwright.async_api import async_playwright

    async with async_playwright() as driver:
        browser = await driver.chromium.connect(browser_endpoint, timeout=30_000)
        try:
            page = await diagrams._open_page(browser, 30.0)
            drawn: list[tuple[list[list[str]], list[str]]] = []
            for index, text in enumerate(specs):
                size = await diagrams._draw_mermaid(
                    page, f"painted-{index}", diagrams.drawable(_mermaid(text)), scheme
                )
                assert size is not None, text
                drawn.append((await page.evaluate(_PAINTED), await page.evaluate(_WORDS)))
        finally:
            await browser.close()
    return drawn


def _strays(painted: list[list[str]], allowed: set[str]) -> set[tuple[str, str, str]]:
    return {
        (kind, colour, where)
        for kind, value, where in painted
        if (colour := _rgb(value)) is not None and colour not in allowed
    }


@pytest.mark.parametrize("scheme", ["light", "dark"])
async def test_mermaid_paints_only_its_pictures_neutrals(
    browser_endpoint: str, scheme: diagrams.ColorScheme
) -> None:
    """Every fill, stroke, word and label ground of every family is one of the picture's
    neutrals — nothing Mermaid derived, and none of its default lavender, yellow or grey."""
    allowed = set(astuple(diagrams.PICTURE_NEUTRALS[scheme]))

    for painted, _ in await _draw_corpus(browser_endpoint, scheme, _CORPUS):
        assert painted
        assert not _strays(painted, allowed), sorted(_strays(painted, allowed))[:10]


@pytest.mark.parametrize("scheme", ["light", "dark"])
async def test_a_specifications_own_colors_never_reach_a_picture(
    browser_endpoint: str, scheme: diagrams.ColorScheme
) -> None:
    """Founder decision, 2026-11-23: `style`, `classDef`, `linkStyle`, `cssClass`, `class` and
    `:::`, directives and front matter, alone and all together, and the colors a sequence
    diagram's regions and a label's markup name — drawn, every color is one of the picture's
    neutrals, and every word the specification wrote is still there."""
    allowed = set(astuple(diagrams.PICTURE_NEUTRALS[scheme]))
    forms = list(_STYLED)

    drawn = await _draw_corpus(browser_endpoint, scheme, [_STYLED[form][0] for form in forms])

    for form, (painted, words) in zip(forms, drawn, strict=True):
        assert not _strays(painted, allowed), (form, sorted(_strays(painted, allowed))[:6])
        shown = " | ".join(words)
        for word in _STYLED[form][1]:
            assert word in shown, (form, word, shown)


async def test_an_arabic_label_reads_from_the_right_with_its_english_in_place(
    browser_endpoint: str,
) -> None:
    """§22.1 inside a drawing: a label takes the direction of its first strong letter — a chart's
    title, category and series, and Mermaid's labels, whether HTML or SVG text — and a legend's
    entry still starts where its key ends."""
    from playwright.async_api import async_playwright

    label = "مقارنة بين TCP و UDP"
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "title": label,
            "categories": [label],
            "series": [{"name": "بروتوكول TCP", "values": [1]}],
        }
    )
    async with async_playwright() as driver:
        browser = await driver.chromium.connect(browser_endpoint, timeout=30_000)
        try:
            page = await diagrams._open_page(browser, 30.0)
            await page.evaluate(diagrams._PLACE, _svg(chart))
            drawn = [await page.evaluate(_LABELS)]
            for index, text in enumerate(
                (
                    f"flowchart TD\n  A[{label}] -->|{label}| B[TCP]",
                    f"sequenceDiagram\n  participant A as {label}\n  A->>A: {label}",
                )
            ):
                await diagrams._draw_mermaid(page, f"direction-{index}", text, "light")
                drawn.append(await page.evaluate(_LABELS))
        finally:
            await browser.close()

    for labels in drawn:
        mixed = [words for words, _ in labels if len(words) > 1]
        assert len(mixed) >= 2
        for words in mixed:
            assert words == sorted(words, reverse=True), "each word is left of the one before it"
    (legend,) = [left for words, left in drawn[0] if len(words) == 2]
    assert legend == pytest.approx(82, abs=1)


async def test_a_page_fetches_nothing_a_specification_names(browser_endpoint: str) -> None:
    """A label may name an image, at any address; the browser sits on Eulen's private network,
    so every request the drawing page would make is refused before it leaves (`_open_page`)."""
    from playwright.async_api import async_playwright

    attempted: list[str] = []
    failed: list[str] = []
    async with async_playwright() as driver:
        browser = await driver.chromium.connect(browser_endpoint, timeout=30_000)
        try:
            page = await diagrams._open_page(browser, 30.0)
            page.on("request", lambda request: attempted.append(request.url))
            page.on("requestfailed", lambda request: failed.append(request.url))
            text = (
                "flowchart TD\n  A[\"<img src='http://diagram-test.invalid/a.png'> words\"] --> "
                "B[\"<img src='http://127.0.0.1:9/b.png'>\"]"
            )
            size = await diagrams._draw_mermaid(page, "fetching", text, "light")
            await page.wait_for_timeout(500)
        finally:
            await browser.close()

    assert size is not None
    assert attempted, "the label's images were asked for"
    assert sorted(failed) == sorted(attempted), "and every request was refused"


async def test_the_browser_sets_every_word_in_the_faces_it_is_drawn_in(
    browser_endpoint: str,
) -> None:
    """A picture's words are the browser's alone, so the production image must hold Noto Sans
    and Noto Naskh Arabic: a face it lacks falls back, which measures differently. Asserted on
    the production image only — a development machine's own browser has whatever faces it
    has."""
    if not os.environ.get(BROWSER_URL_VARIABLE):
        pytest.skip("the production image's faces are checked against the production image")
    from playwright.async_api import async_playwright

    async with async_playwright() as driver:
        browser = await driver.chromium.connect(browser_endpoint, timeout=30_000)
        try:
            page = await diagrams._open_page(browser, 30.0)
            widths = await page.evaluate(
                """() => {
                  const context = document.createElement('canvas').getContext('2d');
                  const measure = (face, text) => {
                    context.font = `32px ${face}`;
                    return context.measureText(text).width;
                  };
                  return {
                    latin: [measure('"Noto Sans", monospace', 'Eulen draws'),
                            measure('monospace', 'Eulen draws')],
                    arabic: [measure('"Noto Naskh Arabic", monospace', 'المراجعة الأولى'),
                             measure('monospace', 'المراجعة الأولى')],
                  };
                }"""
            )
        finally:
            await browser.close()

    for face, (named, fallback) in widths.items():
        assert named != fallback, f"the {face} face is not installed"


async def test_a_diagram_is_drawn_once_and_remembered(browser_endpoint: str) -> None:
    """The same specification asked for again is answered from memory: `admit` — what the route
    counts a drawing against the account's limit with — is awaited for the drawing alone. A
    specification Mermaid refuses is remembered as refused, so it is not drawn again either."""
    renderer = diagrams.PictureRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
    admitted: list[None] = []

    async def admit() -> None:
        admitted.append(None)

    try:
        spec = _mermaid("flowchart TD\n  A --> B")
        first = await renderer.pictures(spec, admit=admit)
        second = await renderer.pictures(spec, admit=admit)
        broken = _mermaid("flowchart TD\n  A -->")
        for _ in range(2):
            with pytest.raises(diagrams.DiagramValidationError) as refused:
                await renderer.pictures(broken, admit=admit)
            assert refused.value.reason is diagrams.DiagramInvalidReason.MALFORMED
        after = await renderer.pictures(_mermaid("flowchart TD\n  B --> C"), admit=admit)
    finally:
        await renderer.close()

    assert first is not None and second is first
    assert after is not None, "a refusal leaves the page fit to draw the next diagram"
    assert len(admitted) == 3


async def test_a_diagram_too_wide_for_twice_its_size_is_drawn_at_its_own(
    browser_endpoint: str,
) -> None:
    """A long chain lays out wider than `MAX_PICTURE_SIDE` allows at `RASTER_SCALE`, and is
    drawn at one device pixel per CSS pixel instead — at its own size, never the viewport's."""
    chain = "\n".join(
        f"  N{i}[Step number {i}] --> N{i + 1}[Step number {i + 1}]" for i in range(25)
    )

    drawn = await _pictures(browser_endpoint, _mermaid(f"flowchart LR\n{chain}"))

    assert diagrams._picture_scale(drawn.width, drawn.height) == 1
    assert drawn.width * diagrams.RASTER_SCALE > diagrams.MAX_PICTURE_SIDE
    for png in (drawn.light, drawn.dark):
        image = _image(png)
        assert abs(image.width - drawn.width) <= 1


async def test_no_browser_means_no_picture_and_nothing_counted() -> None:
    """Unconfigured, or unreachable: `None`, never an error, and `admit` is not awaited — a
    drawing that cannot happen is not charged. After a failed connection the renderer waits
    `_RECONNECT_SECONDS` before trying again, answering at once meanwhile."""
    admitted: list[None] = []

    async def admit() -> None:
        admitted.append(None)

    spec = _mermaid("flowchart TD\n  A --> B")
    unconfigured = diagrams.PictureRenderer(browser_url=None, timeout_seconds=5.0)
    assert await unconfigured.pictures(spec, admit=admit) is None

    unreachable = diagrams.PictureRenderer(browser_url=_refused_endpoint(), timeout_seconds=5.0)
    try:
        assert await unreachable.pictures(spec, admit=admit) is None
        started = asyncio.get_running_loop().time()
        assert await unreachable.pictures(spec, admit=admit) is None
        assert asyncio.get_running_loop().time() - started < 0.5
    finally:
        await unreachable.close()

    assert len(admitted) == 1, "only the attempt that reached for a browser was admitted"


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
    image = _image(rendered.data)
    assert _alpha(image, 0, 0) == 0, "the corner is transparent"
    opaque = _opaque(image)
    light, dark = diagrams.NEUTRALS["light"], diagrams.NEUTRALS["dark"]
    # The nodes' fill is the most of what is painted, and their outline is there too. Nothing
    # is darker than the light text — the anti-aliased edges of letters are lighter — so the
    # dark ground cannot appear at all.
    assert opaque.most_common(1)[0][0] == light.fill
    assert light.control in opaque
    assert dark.background not in opaque


async def test_an_exported_arabic_chart_is_the_light_picture_a_client_is_shown(
    browser_endpoint: str,
) -> None:
    """Its letters join and its words run from the right, as they do on screen."""
    chart = diagrams.validate_chart(
        {
            "kind": "bar",
            "title": "درجات الطلاب",
            "categories": ["الفصل الأول", "الفصل الثاني"],
            "series": [{"name": "مادة TCP", "values": [3.0, 5.0]}],
        }
    )
    renderer = diagrams.MermaidRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)

    (rendered,) = await renderer.render([chart])

    shown = await _pictures(browser_endpoint, chart)
    assert rendered == diagrams.RenderedDiagram(
        data=shown.light, media_type="image/png", width=shown.width, height=shown.height
    )


@pytest.mark.parametrize("place", ["title", "categories", "series"])
def test_a_chart_is_written_from_the_right_wherever_its_arabic_is(place: str) -> None:
    english: dict[str, object] = {
        "kind": "bar",
        "title": "Marks",
        "categories": ["First"],
        "series": [{"name": "2026", "values": [3.0]}],
    }
    arabic: dict[str, object] = {
        "title": "Marks (درجات)",
        "categories": ["الفصل الأول"],
        "series": [{"name": "الشعبة", "values": [3.0]}],
    }

    assert not diagrams.written_from_the_right(diagrams.validate_chart(english))
    chart = diagrams.validate_chart(english | {place: arabic[place]})
    assert diagrams.written_from_the_right(chart)


async def test_an_export_is_drawn_without_the_specifications_colors(
    browser_endpoint: str,
) -> None:
    """Exports leave a specification's own colors out exactly as pictures do (`drawable`)."""
    renderer = diagrams.MermaidRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
    text, _ = _STYLED["everything at once"]

    (rendered,) = await renderer.render([_mermaid(text)])

    _assert_picture(rendered)
    assert rendered is not None
    opaque = _opaque(_image(rendered.data))
    for foreign in ("#FF9966", "#FF0000", "#00FFFF", "#FFFF00", "#FF00FF", "#123456", "#00FF00"):
        assert foreign not in opaque
    light = set(astuple(diagrams.PICTURE_NEUTRALS["light"]))
    assert {colour for colour, _ in opaque.most_common(3)} <= light


def test_remembered_pictures_stay_within_their_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same diagram drawn twice at once is counted once, and past the budget the least
    recently shown outcome is forgotten first — a refusal counting for little, a picture for its
    bytes."""
    monkeypatch.setattr(diagrams, "_PICTURE_CACHE_BYTES", 150)
    renderer = diagrams.PictureRenderer(browser_url=None, timeout_seconds=1.0)

    def drawn(size: int) -> diagrams.DiagramPictures:
        return diagrams.DiagramPictures(light=b"l" * size, dark=b"d" * size, width=1.0, height=1.0)

    renderer._remember(b"a", drawn(20))
    renderer._remember(b"a", drawn(20))
    assert renderer._cached_bytes == 40
    renderer._remember(b"b", diagrams.DiagramInvalidReason.MALFORMED)
    renderer._remember(b"c", drawn(20))
    assert renderer._cached_bytes == 80 + diagrams._REFUSED_ENTRY_BYTES
    renderer._remember(b"d", drawn(10))
    assert list(renderer._cache) == [b"b", b"c", b"d"]
    assert renderer._cached_bytes == diagrams._REFUSED_ENTRY_BYTES + 60
    renderer._remember(b"huge", drawn(80))
    assert b"huge" not in renderer._cache


# ------------------------------------------------- what drawable keeps, as Mermaid reads it ---


@pytest.mark.parametrize(
    ("spec", "kept"),
    [
        # `%%{` with no word after it is text to Mermaid, not a directive.
        ('flowchart TD\n  A["50%%{"] --> B\n  B --> C[Kept]', ('A["50%%{"]', "C[Kept]")),
        # A `;` inside an asymmetric node's text is text.
        ("flowchart TD\n  A>Note; class B] --> C", ("A>Note; class B]",)),
        # Three colons in an edge's text, and in a member, are words.
        ("flowchart TD\n  A -- ratio 1:::2 --> B", ("ratio 1:::2",)),
        ("classDiagram\n  Animal : +ns:::Type value", ("+ns:::Type value",)),
        # The front matter is never read for statements or shorthands, and its title is kept as
        # written, a folded one over several lines included.
        ("---\ntitle: Ratio 1:::2\n---\nflowchart TD\n  A --> B", ("title: Ratio 1:::2",)),
        (
            "---\ntitle: >\n  Folded title\n  over two lines\nconfig:\n  theme: dark\n---\n"
            "flowchart TD\n  A --> B",
            ("title: >\n  Folded title\n  over two lines\n---",),
        ),
        # A longer open link is an arrow, not the start of an edge's text.
        ("flowchart TD\n  A ---- B; style B fill:#f00", ("A ---- B;",)),
    ],
)
def test_drawable_keeps_what_mermaid_reads_as_content(spec: str, kept: tuple[str, ...]) -> None:
    drawn = diagrams.drawable(_mermaid(spec))

    for content in kept:
        assert content in drawn, (content, drawn)
    assert "style" not in drawn.split("---")[-1] and "config" not in drawn


@pytest.mark.parametrize(
    ("spec", "removed"),
    [
        ('classDiagram\n  Pipe --> Fitting : 5" bore\n  style Pipe fill:#f00', "style Pipe"),
        ('---\ntitle: The 12" ruler\n---\nflowchart TD\n  A --> B\n  style A fill:#f00', "style A"),
        ("classDiagram\n  class Car {\n    +drive() }\n  style Car fill:#f00", "style Car"),
        (
            "erDiagram\n  CUSTOMER {\n    string name }\n  style CUSTOMER fill:#f00",
            "style CUSTOMER",
        ),
        ("flowchart TD\n  A -- go --> B:::hot\n  classDef hot fill:#f00", ":::hot"),
        ("classDiagram\n  class Square~Shape~:::hot\n  classDef hot fill:#f00", ":::hot"),
    ],
)
def test_drawable_finds_every_statement_after_what_once_hid_it(spec: str, removed: str) -> None:
    """A stray quote outside a flowchart, a body closed on its last member, a shorthand after an
    edge's text or a generic: none of them hides a statement from `drawable` any more."""
    assert removed not in diagrams.drawable(_mermaid(spec))


# ------------------------------------------------------ the renderer under strain ---


async def test_a_browser_that_never_answers_costs_one_timeout_then_answers_at_once() -> None:
    """A browser that accepts the connection and never completes it — down, or at its client
    limit. The first request waits out the timeout; it starts the back-off, so the requests
    queued behind it and every one after answer at once, with a wait to tell the client."""
    accepted: list[asyncio.StreamWriter] = []

    async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        accepted.append(writer)

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    renderer = diagrams.PictureRenderer(
        browser_url=f"ws://127.0.0.1:{port}/{secrets.token_urlsafe(16)}", timeout_seconds=1.0
    )
    loop = asyncio.get_running_loop()
    try:
        started = loop.time()
        answers = await asyncio.gather(
            *(renderer.pictures(_mermaid(f"flowchart TD\n  A --> N{i}")) for i in range(6))
        )
        spent = loop.time() - started
        retry = renderer.retry_after()
        again = loop.time()
        assert await renderer.pictures(_mermaid("flowchart TD\n  B --> C")) is None
        assert loop.time() - again < 0.2
    finally:
        await renderer.close()
        for writer in accepted:
            writer.close()
        server.close()
        await server.wait_closed()

    assert answers == [None] * 6
    assert spent < 3.0, "the queue did not wait out a timeout per request"
    assert retry is not None and 0 < retry <= diagrams._RECONNECT_SECONDS


async def test_mermaids_own_limits_are_too_large_not_malformed(browser_endpoint: str) -> None:
    """Five hundred and one edges, inside Eulen's length bound, past Mermaid's `maxEdges`."""
    edges = "\n".join(f"  A{i} --> A{i + 1}" for i in range(501))
    renderer = diagrams.PictureRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
    try:
        with pytest.raises(diagrams.DiagramValidationError) as refused:
            await renderer.pictures(_mermaid(f"flowchart TD\n{edges}"))
    finally:
        await renderer.close()

    assert refused.value.reason is diagrams.DiagramInvalidReason.TOO_LARGE


async def test_a_picture_too_large_to_draw_is_refused_and_remembered(
    browser_endpoint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(diagrams, "MAX_PICTURE_SIDE", 100)
    renderer = diagrams.PictureRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
    admitted: list[None] = []

    async def admit() -> None:
        admitted.append(None)

    try:
        for _ in range(2):
            with pytest.raises(diagrams.DiagramValidationError) as refused:
                await renderer.pictures(_mermaid("flowchart LR\n  A[One] --> B[Two]"), admit=admit)
            assert refused.value.reason is diagrams.DiagramInvalidReason.TOO_LARGE
    finally:
        await renderer.close()

    assert len(admitted) == 1


async def test_the_same_diagram_asked_for_at_once_is_drawn_once(browser_endpoint: str) -> None:
    """Though the first is still being counted against its limit when the others arrive."""
    renderer = diagrams.PictureRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
    admitted: list[None] = []

    async def admit() -> None:
        await asyncio.sleep(0)
        admitted.append(None)

    spec = _mermaid("flowchart TD\n  A --> B")
    try:
        first, second, third = await asyncio.gather(
            *(renderer.pictures(spec, admit=admit) for _ in range(3))
        )
    finally:
        await renderer.close()

    assert first is not None and first is second is third
    assert len(admitted) == 1


async def test_the_renderer_reconnects_and_replaces_a_dead_driver(
    browser_endpoint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dropped connection is made again on the next request; a driver that died is replaced
    once the back-off has passed, rather than failing every request until the process restarts.
    Pages are replaced after `_PAGE_DRAWS` drawings along the way."""
    monkeypatch.setattr(diagrams, "_RECONNECT_SECONDS", 0.2)
    monkeypatch.setattr(diagrams, "_PAGE_DRAWS", 1)
    renderer = diagrams.PictureRenderer(browser_url=browser_endpoint, timeout_seconds=30.0)
    try:
        assert await renderer.pictures(_mermaid("flowchart TD\n  A --> B")) is not None
        assert renderer._idle == [], "a page that reached its drawings is retired"
        assert renderer._browser is not None
        await renderer._browser.close()
        assert await renderer.pictures(_mermaid("flowchart TD\n  B --> C")) is not None

        assert renderer._driver is not None
        await renderer._driver.stop()
        assert await renderer.pictures(_mermaid("flowchart TD\n  C --> D")) is None
        await asyncio.sleep(0.3)
        assert await renderer.pictures(_mermaid("flowchart TD\n  D --> E")) is not None
    finally:
        await renderer.close()


async def test_a_page_opens_no_websocket(browser_endpoint: str) -> None:
    """The page's WebSockets are refused too: even script running on the page — which nothing a
    specification can write gets to do — could not reach a host through one. Checked against a
    listener the browser can reach where it runs on this machine; in CI's container the address
    is the container's own, and the page's own view (the socket never opens to a server) is what
    is checked there."""
    from playwright.async_api import async_playwright

    connected: list[bytes] = []

    async def listen(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connected.append(await reader.read(64))
        writer.close()

    server = await asyncio.start_server(listen, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with async_playwright() as driver:
            browser = await driver.chromium.connect(browser_endpoint, timeout=30_000)
            try:
                page = await diagrams._open_page(browser, 30.0)
                received = await page.evaluate(
                    """url => new Promise(done => {
                      const socket = new WebSocket(url);
                      socket.onmessage = () => done('message');
                      socket.onclose = () => done('closed');
                      socket.onerror = () => done('error');
                      setTimeout(() => done('timeout'), 3000);
                    })""",
                    f"ws://127.0.0.1:{port}/socket",
                )
            finally:
                await browser.close()
    finally:
        server.close()
        await server.wait_closed()

    assert received in ("closed", "error")
    assert connected == []
