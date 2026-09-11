"""The Firecrawl boundary: hosted-only, typed at the edge, and raw HTML by requirement.

The SDK ships no `py.typed` and its research methods return raw camelCase dicts (§10.9), so
the narrowed mypy override in `pyproject.toml` is safe only because this module is where the
untyped values stop. These tests are what hold that: every one asserts on an Eulen dataclass
rather than on an SDK object.

**The scrape-format test is the load-bearing one.** Firecrawl will happily return clean
markdown, and taking it would skip §21.4's sanitisation stage entirely — `aria-hidden`,
`<template>` and CSS-hidden elements have all been flattened into ordinary prose by the time
markdown exists. §32.60 requires *one* choke point for every externally fetched byte, so rung
2 must return bytes shaped exactly like rung 1's.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any

import pytest
from firecrawl.v2.methods.aio import research

from eulen.knowledge.external.firecrawl import (
    CHANGE_TRACKING_FORMAT,
    RAW_HTML_FORMAT,
    FirecrawlClient,
    FirecrawlUnavailableError,
)


@dataclass
class StubDocument:
    raw_html: str | None = None
    html: str | None = None
    markdown: str | None = "# markdown Eulen must not use"
    change_tracking: dict[str, Any] | None = None


@dataclass
class StubSdk:
    """Stands in for `AsyncFirecrawl`, recording what it was asked for."""

    document: Any = None
    search_data: Any = None
    map_data: Any = None
    papers: Any = None
    passages: Any = None
    scrape_calls: list[dict[str, Any]] = field(default_factory=list)

    async def scrape(self, url: str, **kwargs: Any) -> Any:
        self.scrape_calls.append({"url": url, **kwargs})
        return self.document

    async def search(self, query: str, **kwargs: Any) -> Any:
        return self.search_data

    async def map(self, url: str, **kwargs: Any) -> Any:
        return self.map_data

    async def search_papers(self, query: str, **kwargs: Any) -> Any:
        _bind_like_the_sdk(research.search_papers, query, **kwargs)
        return self.papers

    async def read_paper(self, paper_id: str, query: str, **kwargs: Any) -> Any:
        _bind_like_the_sdk(research.read_paper, paper_id, query, **kwargs)
        return self.passages


def _bind_like_the_sdk(terminal: Any, *args: Any, **kwargs: Any) -> None:
    """Fail on the keyword arguments the real SDK would fail on.

    `AsyncFirecrawl.search_papers` and `read_paper` take `**kwargs` and forward them to
    keyword-only functions in `firecrawl.v2.methods.aio.research`. A stub that accepted any
    keyword let `limit=` pass here while it raised `TypeError` on every production call —
    so the stub binds against the terminal function's *own* signature, and a wrong name
    fails in the test exactly where it would fail in the product.
    """
    inspect.signature(terminal).bind(None, *args, **kwargs)


def build(sdk: StubSdk | None) -> FirecrawlClient:
    client = FirecrawlClient("key" if sdk is not None else None, timeout_seconds=5.0)
    if sdk is not None:
        client._client = sdk
    return client


# ------------------------------------------------------------------ configuration ---


def test_an_unset_key_is_an_unavailable_rung() -> None:
    """§32.44: configuration is not availability, and its absence is a state rather than a
    failure. The ladder stops at rung 1 and the paper-passages rung is skipped and recorded."""
    assert not FirecrawlClient(None, timeout_seconds=1.0).is_configured
    assert FirecrawlClient("k", timeout_seconds=1.0).is_configured


async def test_calling_an_unconfigured_client_refuses_rather_than_returning_nothing() -> None:
    """A rung that answered "nothing found" when it was never able to look would be the
    `not_checked`-reported-as-`empty` failure §32.44 exists to prevent.

    Callers check `is_configured` first; reaching this is a wiring bug, not a runtime state.
    """
    client = FirecrawlClient(None, timeout_seconds=1.0)

    with pytest.raises(FirecrawlUnavailableError):
        await client.scrape("https://example.org/a")


def test_the_client_takes_no_base_url() -> None:
    """**Hosted API only** (§32.42, §28).

    The SDK is MIT but the server is AGPL-3.0, so self-hosting raises AGPL §13 network-use
    questions for a hosted commercial product and is architecturally excluded. A constructor
    that accepted an endpoint would be the configuration that makes self-hosting a deployment
    choice rather than a founder decision.
    """
    import inspect

    parameters = set(inspect.signature(FirecrawlClient.__init__).parameters)

    assert parameters == {"self", "api_key", "timeout_seconds"}


# ---------------------------------------------------------------------- scraping ---


async def test_scraping_asks_for_raw_html_and_never_markdown() -> None:
    """**A security requirement, not a preference.**

    Hidden-content sanitisation operates on markup. Taking Firecrawl's markdown would mean
    `aria-hidden`, `<template>` and CSS-hidden elements had already been flattened into
    ordinary prose before §21.4's pipeline ever saw them — a second route to the model that
    skips the choke point, which is exactly what §32.60 exists to make impossible.
    """
    sdk = StubSdk(document=StubDocument(raw_html="<html><body>ok</body></html>"))

    await build(sdk).scrape("https://example.org/a")

    formats = sdk.scrape_calls[0]["formats"]
    assert RAW_HTML_FORMAT in formats
    assert "markdown" not in formats


async def test_change_tracking_is_requested_only_when_asked_for() -> None:
    """§10.10's freshness signal costs a format, so it is requested by the caller that needs
    it rather than on every scrape."""
    sdk = StubSdk(document=StubDocument(raw_html="<html/>"))
    client = build(sdk)

    await client.scrape("https://example.org/a")
    await client.scrape("https://example.org/b", track_changes=True)

    plain, tracked = sdk.scrape_calls
    assert all(
        entry != {"type": CHANGE_TRACKING_FORMAT, "modes": ["git-diff"]}
        for entry in plain["formats"]
    )
    assert {"type": CHANGE_TRACKING_FORMAT, "modes": ["git-diff"]} in tracked["formats"]


async def test_a_change_status_is_normalised_onto_the_page() -> None:
    """The SDK normalises some keys and not others, so both spellings are read — a reader
    that knew only one would silently report no change tracking at all."""
    sdk = StubSdk(
        document=StubDocument(raw_html="<html/>", change_tracking={"changeStatus": "Same"})
    )

    page = await build(sdk).scrape("https://example.org/a", track_changes=True)

    assert page is not None
    assert page.change_status == "same"


async def test_html_falls_back_when_raw_html_is_absent() -> None:
    """Firecrawl returns one or the other depending on the engine that served the page."""
    sdk = StubSdk(document=StubDocument(raw_html=None, html="<html><body>x</body></html>"))

    page = await build(sdk).scrape("https://example.org/a")

    assert page is not None
    assert page.html == "<html><body>x</body></html>"


async def test_a_scrape_with_no_html_is_a_miss_rather_than_an_error() -> None:
    """A vendor that answered without content is `empty` from the caller's side; a vendor that
    failed raises, and the caller records `error` — §10.11 keeps those apart."""
    assert await build(StubSdk(document=StubDocument())).scrape("https://example.org/a") is None


def test_a_scraped_page_carries_no_text_property() -> None:
    """There is no route from a Firecrawl response to model-consumable text that does not pass
    through `boundary.extract`."""
    from eulen.knowledge.external.firecrawl import ScrapedPage

    assert not hasattr(ScrapedPage(url="u", html="<html/>"), "text")


# ------------------------------------------------------------------------ search ---


@dataclass
class StubSearchData:
    web: list[Any] | None = None


@dataclass
class StubHit:
    url: str | None
    title: str | None = None
    description: str | None = None


async def test_search_returns_urls_rather_than_content() -> None:
    """§10.9 uses `/search` *without* `scrapeOptions` here.

    Asking for both in one call scrapes every result whether or not the ranking survives, and
    the ladder exists precisely so a URL is read by the cheapest rung that can read it rather
    than by the most expensive one that happened to find it.
    """
    sdk = StubSdk(
        search_data=StubSearchData(
            web=[StubHit("https://a.test/", "A", "snippet"), StubHit(None, "no url")]
        )
    )

    hits = await build(sdk).search("photosynthesis", limit=5)

    assert len(hits) == 1
    assert hits[0].url == "https://a.test/"
    assert hits[0].title == "A"


async def test_a_search_with_no_web_results_is_empty() -> None:
    assert await build(StubSdk(search_data=StubSearchData(web=None))).search("x", limit=5) == ()


@dataclass
class StubMapData:
    links: list[Any] | None = None


@dataclass
class StubLink:
    url: str


async def test_map_returns_addresses_and_no_content() -> None:
    """Discovery rather than retrieval: nothing it produces reaches a model without going down
    the ladder and through the boundary first."""
    sdk = StubSdk(map_data=StubMapData(links=[StubLink("https://a.test/1"), "https://a.test/2"]))

    found = await build(sdk).map_site("https://a.test/", limit=10)

    assert found == ("https://a.test/1", "https://a.test/2")


async def test_an_empty_map_is_empty() -> None:
    assert (
        await build(StubSdk(map_data=StubMapData(links=None))).map_site("https://a.test/", limit=1)
        == ()
    )


# ------------------------------------------------------------ the research methods ---


async def test_paper_identifiers_are_read_from_raw_dicts() -> None:
    """§10.9 records that the research methods return raw camelCase dicts rather than typed
    models — a fact about the SDK, not a gap in it.

    Both spellings are accepted because the SDK normalises some keys and not others, and a
    reader that knew only one would silently return no papers.
    """
    sdk = StubSdk(papers=[{"paperId": "p1"}, {"paper_id": "p2"}, {"id": "p3"}, {"other": "x"}])

    assert await build(sdk).search_papers("x", limit=10) == ("p1", "p2", "p3")


async def test_a_wrapped_research_result_is_unwrapped() -> None:
    """The research surface has returned both a bare list and a wrapper carrying one."""
    sdk = StubSdk(papers={"data": [{"paperId": "p1"}]})

    assert await build(sdk).search_papers("x", limit=10) == ("p1",)


async def test_an_unrecognised_research_shape_yields_nothing() -> None:
    """A shape this module does not recognise is a rung that found nothing, not a failed turn
    (§10.1.1)."""
    assert await build(StubSdk(papers=42)).search_papers("x", limit=10) == ()


async def test_read_paper_returns_passages_with_their_paper() -> None:
    """The passage-level primitive Elicit's raw path does not provide (§10.9)."""
    sdk = StubSdk(
        passages=[
            {"text": "The relevant passage.", "title": "A paper", "url": "https://a.test/p"},
            {"passage": "A second one."},
            {"title": "no text"},
        ]
    )

    passages = await build(sdk).read_paper("p1", "does it work", limit=5)

    assert [p.text for p in passages] == ["The relevant passage.", "A second one."]
    assert passages[0].paper_id == "p1"
    assert passages[0].url == "https://a.test/p"
