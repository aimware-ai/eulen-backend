"""§16.4.1's diagrams-as-code obligations: schema validation, and chart SVG rendering.

Phase 11's verification item: *a malformed diagram specification fails validation
server-side and never reaches a client.*
"""

from __future__ import annotations

import json

import pytest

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


async def test_an_unconfigured_renderer_renders_nothing_and_bills_nothing() -> None:
    renderer = diagrams.MermaidRenderer(cdp_url=None, timeout_seconds=5.0)
    assert renderer.is_configured is False
    spec = diagrams.validate_mermaid("flowchart TD\nA-->B", max_characters=1_000)

    rendered = await renderer.render_all({0: spec})

    assert rendered.svgs == {}
    assert rendered.minutes == 0


def test_a_renders_bound_covers_the_connection_and_every_diagram() -> None:
    """One session renders every diagram of an export, so its bound grows with them —
    each bounded by the timeout — and is billed in whole minutes (§18.5)."""
    renderer = diagrams.MermaidRenderer(cdp_url="ws://browser", timeout_seconds=10.0)

    assert renderer.minutes_bound(1) == 1
    assert renderer.minutes_bound(5) == 1
    assert renderer.minutes_bound(6) == 2


def test_a_closing_script_tag_is_refused_at_validation_even_with_no_opening_tag() -> None:
    """A payload using only `</script>` (no literal `<script`) still breaks out of the
    inline `<script>` block `_mermaid_page` builds, and must be caught here rather than
    relying solely on the embedding-time escape."""
    payload = "flowchart TD\nA-->B</script><img src=x onerror=alert(1)>"
    with pytest.raises(diagrams.DiagramValidationError):
        diagrams.validate_mermaid(payload, max_characters=1_000)


def test_a_closing_script_tag_is_neutralised_even_if_validation_were_bypassed() -> None:
    """Defence in depth: even a spec that reached `_mermaid_page` unvalidated must not
    be able to close the surrounding `<script>` block, because `MermaidSpec` is
    constructible directly and nothing forces every caller through `validate_mermaid`.
    """
    payload = "A-->B</script><img src=x onerror=alert(1)>"
    page = diagrams._mermaid_page(payload)
    assert "</script><img" not in page
    assert "\\u003c/script\\u003e" in page


def _refused_endpoint() -> str:
    """A CDP URL on a local port nothing is listening on, so the connection is refused."""
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return f"http://127.0.0.1:{port}"


async def test_an_unreachable_browser_renders_nothing_and_bills_nothing() -> None:
    """Configured is not available (§32.44): the export embeds the diagram as text rather
    than failing. No session opened, so none was billed."""
    renderer = diagrams.MermaidRenderer(cdp_url=_refused_endpoint(), timeout_seconds=10.0)
    assert renderer.is_configured is True
    spec = diagrams.validate_mermaid("flowchart TD\nA-->B", max_characters=1_000)

    rendered = await renderer.render_all({0: spec})

    assert rendered.svgs == {}
    assert rendered.minutes == 0
