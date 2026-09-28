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
class StubMetadata:
    credits_used: Any = None
    status_code: Any = None


@dataclass
class StubDocument:
    raw_html: str | None = None
    html: str | None = None
    markdown: str | None = "# markdown Eulen must not use"
    change_tracking: dict[str, Any] | None = None
    metadata: StubMetadata | None = None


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
    client = FirecrawlClient(
        "key" if sdk is not None else None, timeout_seconds=5.0, pdf_max_pages=4
    )
    if sdk is not None:
        client._client = sdk
    return client


# ------------------------------------------------------------------ configuration ---


def test_an_unset_key_is_an_unavailable_rung() -> None:
    """§32.44: configuration is not availability, and its absence is a state rather than a
    failure. The ladder stops at rung 1 and the paper-passages rung is skipped and recorded."""
    assert not FirecrawlClient(None, timeout_seconds=1.0, pdf_max_pages=4).is_configured
    assert FirecrawlClient("k", timeout_seconds=1.0, pdf_max_pages=4).is_configured


async def test_calling_an_unconfigured_client_refuses_rather_than_returning_nothing() -> None:
    """A rung that answered "nothing found" when it was never able to look would be the
    `not_checked`-reported-as-`empty` failure §32.44 exists to prevent.

    Callers check `is_configured` first; reaching this is a wiring bug, not a runtime state.
    """
    client = FirecrawlClient(None, timeout_seconds=1.0, pdf_max_pages=4)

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

    assert parameters == {"self", "api_key", "timeout_seconds", "pdf_max_pages"}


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


async def test_a_document_with_no_html_is_empty_and_still_billed() -> None:
    """A vendor that answered without content is `empty` from the caller's side — and
    Firecrawl billed the document all the same, so its credits come back with it. A vendor
    that failed raises, and the caller records `error` — §10.11 keeps those apart."""
    page = await build(StubSdk(document=StubDocument())).scrape("https://example.org/a")

    assert page is not None
    assert page.html == ""
    assert page.credits == 1


async def test_no_document_is_no_page_and_no_charge() -> None:
    """Firecrawl bills nothing for a fetch that returned no document."""
    assert await build(StubSdk(document=None)).scrape("https://example.org/a") is None


@pytest.mark.parametrize(
    ("reported", "charged"),
    [(7, 7), (0, 0), (None, 1), ("3", 1), (-2, 1), (True, 1)],
    ids=["reported", "zero", "absent", "not-an-int", "negative", "a-bool"],
)
async def test_the_credits_are_what_firecrawl_reports_or_the_documented_one(
    reported: Any, charged: int
) -> None:
    """`metadata.credits_used` is the invoice's own unit; where it is absent or malformed, a
    returned page costs the documented one credit."""
    sdk = StubSdk(
        document=StubDocument(raw_html="<html/>", metadata=StubMetadata(credits_used=reported))
    )

    page = await build(sdk).scrape("https://example.org/a")

    assert page is not None
    assert page.credits == charged


@pytest.mark.parametrize(
    ("reported", "status"),
    [(404, 404), (403, 403), (None, 200), (99, 200), ("404", 200)],
    ids=["404", "403", "absent", "out-of-range", "not-an-int"],
)
async def test_the_origins_status_is_carried_through(reported: Any, status: int) -> None:
    """A 404 or a 403 Firecrawl fetched from the origin is that status, not a success —
    which is what the ladder's escalation and the boundary judge a page by."""
    sdk = StubSdk(
        document=StubDocument(raw_html="<html/>", metadata=StubMetadata(status_code=reported))
    )

    page = await build(sdk).scrape("https://example.org/a")

    assert page is not None
    assert page.status == status


async def test_pdf_parsing_is_capped_and_bounds_a_scrapes_credits() -> None:
    """Firecrawl bills a credit per PDF page parsed, so the parser is capped and the cap is
    what bounds a scrape's cost — the figure a billed read is held at (§18.5)."""
    sdk = StubSdk(document=StubDocument(raw_html="<html/>"))
    client = build(sdk)

    await client.scrape("https://example.org/a.pdf")

    [parser] = sdk.scrape_calls[0]["parsers"]
    assert parser.max_pages == 4
    assert client.scrape_credit_bound == 5


async def test_a_zero_page_cap_disables_pdf_parsing() -> None:
    sdk = StubSdk(document=StubDocument(raw_html="<html/>"))
    client = FirecrawlClient("key", timeout_seconds=5.0, pdf_max_pages=0)
    client._client = sdk

    await client.scrape("https://example.org/a.pdf")

    assert sdk.scrape_calls[0]["parsers"] == []
    assert client.scrape_credit_bound == 1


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
# §33.1 item 6's redesign: `search_papers` keeps every field a hit carries, not just its
# identifier, and `read_paper` keeps the paper's own record alongside whatever passages it
# found. Both are what `papers.py` now builds abstract-level and passage-level evidence
# from, so a field silently dropped here is evidence silently dropped from the rung.


async def test_paper_ids_are_read_from_raw_dicts_under_any_spelling() -> None:
    """§10.9 records that the research methods return raw camelCase dicts rather than typed
    models — a fact about the SDK, not a gap in it.

    Both spellings are accepted because the SDK normalises some keys and not others, and a
    reader that knew only one would silently return no papers.
    """
    sdk = StubSdk(
        papers={
            "success": True,
            "results": [
                {"paperId": "p1"},
                {"paper_id": "p2"},
                {"id": "p3"},
                {"other": "x"},
            ],
        }
    )

    hits = await build(sdk).search_papers("x", limit=10)

    assert [hit.paper_id for hit in hits] == ["p1", "p2", "p3"]


async def test_a_wrapped_research_result_is_unwrapped() -> None:
    """The research surface has returned both a bare list and a wrapper carrying one."""
    sdk = StubSdk(papers={"data": [{"paperId": "p1"}]})

    hits = await build(sdk).search_papers("x", limit=10)

    assert [hit.paper_id for hit in hits] == ["p1"]


async def test_an_unrecognised_research_shape_yields_nothing() -> None:
    """A shape this module does not recognise is a rung that found nothing, not a failed turn
    (§10.1.1)."""
    assert await build(StubSdk(papers=42)).search_papers("x", limit=10) == ()


async def test_a_search_hit_carries_title_abstract_and_score() -> None:
    """The evidence §33.1 item 6 found this endpoint already returns and the shipping code
    used to discard down to a bare identifier."""
    sdk = StubSdk(
        papers={
            "results": [
                {
                    "paperId": "p1",
                    "title": "Sleep loss disrupts learning",
                    "abstract": "Sleep supports memory consolidation.",
                    "score": 0.91,
                }
            ]
        }
    )

    hit = (await build(sdk).search_papers("x", limit=10))[0]

    assert hit.title == "Sleep loss disrupts learning"
    assert hit.abstract == "Sleep supports memory consolidation."
    assert hit.score == 0.91


async def test_a_non_numeric_score_is_not_trusted() -> None:
    """`0.0` reads as "not given" downstream — never a guess dressed as a real ranking."""
    sdk = StubSdk(papers={"results": [{"paperId": "p1", "score": "high"}]})

    hit = (await build(sdk).search_papers("x", limit=10))[0]

    assert hit.score == 0.0


async def test_the_doi_is_preferred_and_normalised() -> None:
    """DOI normalisation happens here, matching every other provider in §10.7's stack —
    each converts a raw response into a typed value at the point it reads it."""
    sdk = StubSdk(
        papers={
            "results": [
                {
                    "paperId": "p1",
                    "ids": {"doi": ["https://doi.org/10.1234/ABC"], "pmid": ["999"]},
                }
            ]
        }
    )

    hit = (await build(sdk).search_papers("x", limit=10))[0]

    assert hit.doi == "10.1234/abc"
    assert "doi" not in hit.external_ids
    assert hit.external_ids["pmid"] == "999"


async def test_other_identifiers_survive_with_no_doi() -> None:
    sdk = StubSdk(
        papers={"results": [{"paperId": "p1", "ids": {"pmcid": ["PMC123"], "arxiv": []}}]}
    )

    hit = (await build(sdk).search_papers("x", limit=10))[0]

    assert hit.doi == ""
    assert hit.external_ids == {"pmcid": "PMC123"}


async def test_the_primary_id_is_a_fallback_when_ids_says_nothing() -> None:
    """`ids` is the structured field and is read first; `primaryId` is Firecrawl's own
    single scheme-prefixed convenience derived from it, read only where `ids` gave
    nothing at all."""
    sdk = StubSdk(
        papers={"results": [{"paperId": "p1", "ids": {}, "primaryId": "arxiv:2105.05233"}]}
    )

    hit = (await build(sdk).search_papers("x", limit=10))[0]

    assert hit.doi == ""
    assert hit.external_ids == {"arxiv": "2105.05233"}


async def test_a_doi_shaped_primary_id_falls_back_into_the_doi_field() -> None:
    sdk = StubSdk(papers={"results": [{"paperId": "p1", "ids": {}, "primaryId": "doi:10.5/x"}]})

    hit = (await build(sdk).search_papers("x", limit=10))[0]

    assert hit.doi == "10.5/x"
    assert hit.external_ids == {}


async def test_a_hit_with_no_identifier_at_all_still_has_a_paper_id() -> None:
    """Evidence with no external identity is still evidence — it simply cannot be
    cross-referenced or retraction-checked, which `papers.py` handles honestly rather than
    dropping the paper."""
    sdk = StubSdk(papers={"results": [{"paperId": "p1"}]})

    hit = (await build(sdk).search_papers("x", limit=10))[0]

    assert hit.paper_id == "p1"
    assert hit.doi == ""
    assert hit.external_ids == {}


async def test_read_paper_returns_passages_with_their_paper_id() -> None:
    """The passage-level primitive an abstract-only source cannot provide (§10.9)."""
    sdk = StubSdk(
        passages={
            "paper": None,
            "passages": [
                {"text": "The relevant passage.", "title": "A paper", "url": "https://a.test/p"},
                {"passage": "A second one."},
                {"title": "no text"},
            ],
        }
    )

    result = await build(sdk).read_paper("p1", "does it work", limit=5)

    assert [p.text for p in result.passages] == ["The relevant passage.", "A second one."]
    assert result.passages[0].paper_id == "p1"
    assert result.passages[0].url == "https://a.test/p"


async def test_read_paper_also_returns_the_papers_own_record() -> None:
    """Both halves of one response, not two — the same GET that finds a passage also
    returns the paper's own metadata, and §33.1 item 6's redesign is built on keeping it."""
    sdk = StubSdk(
        passages={
            "paper": {
                "paperId": "p1",
                "title": "Sleep loss disrupts learning",
                "abstract": "Sleep supports memory consolidation.",
                "authors": "A, B, C",
                "categories": ["neuroscience"],
                "createdDate": "2021-11-18",
                "updateDate": "2024-06-01",
            },
            "passages": [],
        }
    )

    result = await build(sdk).read_paper("p1", "does it work", limit=5)

    assert result.paper is not None
    assert result.paper.title == "Sleep loss disrupts learning"
    assert result.paper.abstract == "Sleep supports memory consolidation."
    assert result.paper.year == 2021
    assert result.passages == ()


async def test_the_year_is_not_backfilled_from_the_index_refresh_date() -> None:
    """`updateDate` is when Firecrawl's own record was last touched, not when the paper was
    published — an old paper refreshed recently must not look newly published."""
    sdk = StubSdk(passages={"paper": {"paperId": "p1", "updateDate": "2024-06-01"}, "passages": []})

    result = await build(sdk).read_paper("p1", "does it work", limit=5)

    assert result.paper is not None
    assert result.paper.year is None


async def test_a_missing_paper_object_is_none_rather_than_a_crash() -> None:
    """A response missing `paper` entirely still has real passages to offer; the paper
    field being unreadable does not cost the rung what the passages found."""
    sdk = StubSdk(passages={"passages": [{"text": "still here"}]})

    result = await build(sdk).read_paper("p1", "does it work", limit=5)

    assert result.paper is None
    assert [p.text for p in result.passages] == ["still here"]
