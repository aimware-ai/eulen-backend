"""The Firecrawl boundary: hosted API only, typed at the edge (§10.9, §10.10, §14.3,
§28, §32.42).

**Hosted only, and that is a licence decision rather than an operational one** (§32.42,
§28). The SDK is MIT and calling the hosted API is unencumbered; **the server is AGPL-3.0**,
so self-hosting raises AGPL §13 network-use questions for a hosted commercial product.
Self-hosting is architecturally excluded, and revisiting it is a founder decision recorded
in §33 rather than an optimisation an engineer makes while reducing scraping cost. Nothing
in this module takes a base URL.

**Every value the SDK returns is converted here and travels no further untyped.** The
package ships no `py.typed`, so `mypy --strict` reads it as `Any`, and §10.9 records that
its research methods *"return raw camelCase dicts rather than typed models"* — a fact about
the SDK, not a gap in it. The narrowed mypy override in `pyproject.toml` is safe only
because this module is where the untyped values stop: a `Document`, a `SearchData` and a
research dict all become Eulen dataclasses before any caller sees them.

**Scraping asks for raw HTML, never markdown, and that is a security requirement.** Firecrawl
will happily return clean markdown, and taking it would skip §21.4's pipeline entirely:
hidden-content sanitisation operates on markup, so `aria-hidden`, `<template>` and
CSS-hidden elements have already been flattened into ordinary prose by the time markdown
exists. §32.60 requires *one* choke point for every externally fetched byte — so rung 2
returns bytes shaped exactly like rung 1's and both go through `boundary.extract`. Eulen
pays a little extra extraction CPU to keep one security control instead of two.

**`changeTracking` is Firecrawl's, not Eulen's** (§10.10). It returns `new | same | changed
| removed` per URL with snapshots that persist, at no extra credit cost for the basic mode
— so §10.10 uses it rather than a hand-rolled differ. `same` refreshes a cache TTL without
re-extracting, `changed` re-extracts, and `removed` marks an entry unusable for grounding
and is surfaced honestly rather than served stale.

**Absent configuration is an unavailable rung, never a failure** (§10.1.1, §32.44). An unset
`FIRECRAWL_API_KEY` makes `is_configured` false, the ladder stops at rung 1 and the
paper-passages rung reports `not_checked` with `source_unavailable`. No exception, no branch
anywhere else.

**`search_papers` and `read_paper` are typed all the way through, since §33.1 item 6's
redesign — not just at the two fields `papers.py` used to keep.** The raw response to
`search_papers` carries `paperId`, `primaryId`, `ids`, `title`, `abstract` and `score` per
result; measured against the shipping code, only `paperId` survived past this module, which
is why the rung above it could not treat a found-but-unread paper as evidence at all. Every
field is now read into `PaperSearchHit`. `read_paper`'s response is typed further than its
name suggests: the same endpoint that returns `passages` also returns the paper's own
record — `title`, `abstract`, `createdDate` — under `paper`, and `PaperRead` carries both,
because a read that yields no passages (measured at §33.1 item 6: roughly four in five)
still yields that record, and discarding it is exactly the defect being fixed.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Final

from firecrawl import AsyncFirecrawl
from firecrawl.v2.types import PDFParser

from eulen.knowledge.external.credibility import normalise_doi

logger = logging.getLogger(__name__)

NAME: Final = "firecrawl"
"""The vendor's name, used in §32.73's policy table and in its pacing state.

One literal rather than three: the policy table, the pacing key and the disabled-provider
list all have to agree on this string, and three copies is three chances to disagree.
"""

RAW_HTML_FORMAT: Final = "rawHtml"
"""The one scrape format Eulen asks for.

See this module's docstring: markdown would bypass §21.4's sanitisation stage, which
operates on markup. `html` — Firecrawl's own cleaned variant — is not used either, for the
same reason a security control is never delegated to a vendor's cleaning rules: they are not
written against Eulen's threat model and can change without notice.
"""

CHANGE_TRACKING_FORMAT: Final = "changeTracking"
"""§10.10's freshness signal, requested alongside the HTML."""


@dataclass(frozen=True, slots=True)
class ScrapedPage:
    """One page as Firecrawl returned it, before §21.4's pipeline has seen it.

    Carries HTML rather than text, deliberately — see this module's docstring. There is no
    `text` on this type because there is no route from a Firecrawl response to
    model-consumable text that does not pass through `boundary.extract`.
    """

    url: str
    html: str
    status: int = 200
    change_status: str | None = None
    """`new`, `same`, `changed` or `removed` where `changeTracking` answered (§10.10)."""

    credits: int = 1
    """The Firecrawl credits this scrape consumed, as the response reports them
    (`metadata.creditsUsed`) — the unit Firecrawl bills and Eulen charges (§18.6). A
    document with no usable HTML was still billed, which is why `html` may be empty here
    rather than the whole page being `None`."""


@dataclass(frozen=True, slots=True)
class SearchHit:
    """One result from Firecrawl `/search` — a URL to consider, not content.

    §10.9 uses `/search` *"with `scrapeOptions` when content is needed, without when a
    result list suffices"*. This is the without case: discovery produces ranked URLs, and
    the fetch ladder decides what any of them costs to read.
    """

    url: str
    title: str = ""
    description: str = ""


@dataclass(frozen=True, slots=True)
class PaperPassage:
    """One passage `read_paper` found inside a paper (§10.9).

    **The passage-level primitive the academic stack's abstract-only providers do not
    provide.** `read_paper(id, question, k)` returns the passages inside a paper that
    answer a specific question, over an index of roughly 43 million abstracts — which is
    exactly what §6.2's "the passage, not just a title" promise needs and what an
    abstract-only source cannot give.

    **Measured, not assumed: `read_paper` yields at least one passage for roughly one paper
    in five** (§33.1 item 6, 2026-09-18 — 75 of 396 papers read). Coverage is otherwise
    roughly 90% biomedical and life sciences plus arXiv, which is the wrong shape for law,
    business, humanities and education, and **there is no Arabic coverage**. None of the
    three is a reason to drop a paper `read_paper` did not yield a passage for — see
    `PaperSearchHit`, which is what `papers.py` now keeps for exactly that paper instead.
    """

    paper_id: str
    text: str
    title: str = ""
    url: str = ""


@dataclass(frozen=True, slots=True)
class PaperSearchHit:
    """One candidate paper from `search_papers`, abstract-level (§10.9, §33.1 item 6).

    **What `search_papers` actually returns, kept rather than discarded down to a bare
    identifier.** The raw response is semantic search over abstracts and comes back
    already carrying the abstract, the title and a scheme-prefixed identity — everything an
    `ExternalCandidate` needs to be first-class evidence on its own, without a second call.
    `read_paper` is what *adds* to this: passage-level excerpts and a few metadata fields
    `search_papers` does not carry, for whichever of these hits are worth the extra round
    trip (`papers.MAX_PAPERS_READ` of them).
    """

    paper_id: str
    title: str = ""
    abstract: str = ""
    doi: str = ""
    """Already run through `credibility.normalise_doi`, matching every other provider in
    §10.7's stack: each one normalises at the point it converts a raw response into a typed
    value, rather than leaving a second caller to remember to."""

    external_ids: dict[str, str] = field(default_factory=dict)
    """`pmid` / `pmcid` / `arxiv`, whichever of Firecrawl's `ids` map named one, each
    stripped to its bare value the same way OpenAlex's own identifiers are (§10.7)."""

    score: float = 0.0
    """Firecrawl's own relevance ranking for this hit, carried onto `ExternalCandidate.score`
    by `papers.py`.

    Used to choose *which* hits are worth a `read_paper` call (§10.9), and — since §33.1 item
    6's redesign — also to order the rung's own candidates before the shared ranking stage.
    They are one vendor's numbers, so they are comparable with each other; they never meet
    another source's. The academic rung's spine is reciprocal-rank fusion over rank positions
    (§10.7) and `candidate_ranking.rank` composes no scores across sources, so a vendor's own
    score cannot lift its evidence above another source's for a reason unrelated to relevance.
    """


@dataclass(frozen=True, slots=True)
class PaperMetadata:
    """A paper's own record, as `read_paper`'s response carries it alongside its passages
    (§10.9, §33.1 item 6).

    Deliberately narrow: `read_paper` also returns `authors` and `categories`, and neither
    is captured here. `ExternalCandidate` has nowhere to put them — nothing downstream of it
    renders an author list or a subject category to a student, only a document title — so
    capturing them would be a field with no reader. `year` is captured because
    `CredibilitySignals.year` already exists and is already consumed by §10.7's recency
    ranking; this is what backfills it for a paper `search_papers`' lighter record could not
    date.
    """

    title: str = ""
    abstract: str = ""
    year: int | None = None


@dataclass(frozen=True, slots=True)
class PaperRead:
    """One `read_paper` call's full result (§10.9, §33.1 item 6).

    **Both halves of one response, not two.** `read_paper`'s endpoint returns `paper` and
    `passages` together — the same GET that finds a passage also returns the paper's own
    metadata, so a caller wanting both was always one call away, not two. Keeping only
    `passages` here (as this module did before the redesign) discarded metadata already
    paid for.

    `paper` is `None` only where the response carried no recognisable paper object — a
    defect in the response, not the ordinary "no passages found" case, which is instead an
    empty `passages` tuple alongside a populated `paper`.
    """

    paper: PaperMetadata | None
    passages: tuple[PaperPassage, ...] = ()


class FirecrawlClient:
    """The hosted Firecrawl API, as the rest of this package sees it.

    Constructed once per process. The SDK builds its own transport, which is a third HTTP
    stack in this backend alongside `httpx2` and the `openai` SDK's own — accepted because
    §32.42 fixes the vendor and the SDK is what carries the endpoint contract; the
    alternative is Eulen maintaining a hand-rolled client for an API it does not own.
    """

    def __init__(self, api_key: str | None, *, timeout_seconds: float, pdf_max_pages: int) -> None:
        self._timeout = timeout_seconds
        self._pdf_max_pages = pdf_max_pages
        self._client: AsyncFirecrawl | None = AsyncFirecrawl(api_key=api_key) if api_key else None

    @property
    def scrape_credit_bound(self) -> int:
        """The most credits one scrape can consume: one for the page, and one per PDF page
        parsed, which the parser is capped at (`FIRECRAWL_PDF_MAX_PAGES`). Every other modifier that
        costs credits — JSON, extraction, screenshots — is never requested."""
        return 1 + self._pdf_max_pages

    @property
    def is_configured(self) -> bool:
        """Whether this deployment has a Firecrawl plan. No I/O, no claim about
        reachability (§32.44)."""
        return self._client is not None

    def _require(self) -> AsyncFirecrawl:
        if self._client is None:
            raise FirecrawlUnavailableError
        return self._client

    async def scrape(self, url: str, *, track_changes: bool = False) -> ScrapedPage | None:
        """Rung 2 of §32.43's ladder: JS rendering, anti-bot handling and proxy rotation.

        **The buy-rather-than-build layer.** What Firecrawl supplies is not extraction —
        Eulen does that itself, with `trafilatura`, because the extraction has to be inside
        the security boundary — it is the infrastructure that gets a page at all when a
        plain request cannot: a headless browser fleet, residential egress, and challenge
        handling. None of that is Eulen's to operate.

        Returns `None` only where Firecrawl returned no document, which it does not bill. A
        document it returned is billed whatever it held — an error page, a page with no
        markup — so it comes back with its `credits` and an `html` that may be empty; the
        caller reads an empty `html` as `empty` and still charges the credits. A vendor that
        failed raises, and the caller records `error` — §10.11 keeps those apart.
        """
        formats: list[Any] = [RAW_HTML_FORMAT]
        if track_changes:
            formats.append({"type": CHANGE_TRACKING_FORMAT, "modes": ["git-diff"]})
        # A PDF is billed a credit per page parsed, so an uncapped parser makes one scrape's
        # cost the length of whatever document a URL happens to point at (§18.9).
        parsers = [PDFParser(max_pages=self._pdf_max_pages)] if self._pdf_max_pages else []
        document = await asyncio.wait_for(
            self._require().scrape(url, formats=formats, parsers=parsers),
            timeout=self._timeout,
        )
        if document is None:
            return None
        html = _string(getattr(document, "raw_html", None)) or _string(
            getattr(document, "html", None)
        )
        metadata = getattr(document, "metadata", None)
        return ScrapedPage(
            url=url,
            html=html,
            status=_status(metadata),
            change_status=_change_status(getattr(document, "change_tracking", None)),
            credits=_credits_used(metadata),
        )

    async def search(self, query: str, *, limit: int) -> tuple[SearchHit, ...]:
        """Firecrawl `/search`, without `scrapeOptions` — a result list, not content (§10.9).

        Without content deliberately: asking for both in one call scrapes every result
        whether or not the ranking survives, and the ladder exists precisely so a URL is
        read by the cheapest rung that can read it rather than by the most expensive one
        that happened to find it.
        """
        data = await asyncio.wait_for(
            self._require().search(query, limit=limit), timeout=self._timeout
        )
        hits: list[SearchHit] = []
        for item in getattr(data, "web", None) or ():
            url = _string(getattr(item, "url", None))
            if not url:
                continue
            hits.append(
                SearchHit(
                    url=url,
                    title=_string(getattr(item, "title", None)),
                    description=_string(getattr(item, "description", None)),
                )
            )
        return tuple(hits)

    async def map_site(self, url: str, *, limit: int) -> tuple[str, ...]:
        """Firecrawl `/map`: the URLs a site exposes (§10.9).

        Discovery rather than retrieval — it returns addresses and no content, so nothing it
        produces reaches a model without going down the ladder and through the boundary
        first. Phase 10's Deep Research and §14.3's recurring monitoring are its consumers;
        it is built here because the client is this phase's deliverable.
        """
        data = await asyncio.wait_for(self._require().map(url, limit=limit), timeout=self._timeout)
        found: list[str] = []
        for link in getattr(data, "links", None) or ():
            address = _string(getattr(link, "url", None)) or _string(link)
            if address:
                found.append(address)
        return tuple(found)

    async def search_papers(self, query: str, *, limit: int) -> tuple[PaperSearchHit, ...]:
        """Firecrawl `search_papers`: abstract-level candidate papers matching a query
        (§10.9, §33.1 item 6).

        **Every field the response carries, not just an identifier.** The raw response is
        semantic search over abstracts and returns the abstract and title with each hit
        already — this used to be narrowed to `paperId` alone, which is why a paper found
        here and never separately read by `read_paper` contributed nothing at all. It now
        contributes everything §10.9's abstract-level evidence needs on its own.

        **`k`, not `limit`, and the difference was fatal.** The SDK's public method takes
        `**kwargs` and forwards them to `firecrawl.v2.methods.aio.research.search_papers`,
        whose parameters are keyword-only and name the count `k`. Passing `limit` therefore
        cleared the outer signature and raised `TypeError` one frame down — on every call,
        before any request left the process — so this rung could never have returned a
        paper. Found by §33.1 item 6; `limit` stays this module's own name for the count.
        """
        raw = await asyncio.wait_for(
            self._require().search_papers(query, k=limit), timeout=self._timeout
        )
        hits: list[PaperSearchHit] = []
        for item in _sequence(raw):
            paper_id = _field(item, "paperId", "paper_id", "id")
            if not paper_id:
                continue
            doi, external_ids = _identity(item)
            hits.append(
                PaperSearchHit(
                    paper_id=paper_id,
                    title=_field(item, "title"),
                    abstract=_field(item, "abstract"),
                    doi=doi,
                    external_ids=external_ids,
                    score=_float_field(item, "score"),
                )
            )
        return tuple(hits)

    async def read_paper(self, paper_id: str, question: str, *, limit: int) -> PaperRead:
        """Firecrawl `read_paper`: the paper's own record, and whatever passages inside it
        answer a question (§10.9, §33.1 item 6).

        The research methods return raw camelCase dicts (§10.9), so every field is read
        defensively through `_field` and converted before it leaves this module — both
        spellings are accepted because the SDK normalises some keys and not others, and a
        reader that knew only one would silently return empty passages. `paper` is read the
        same defensive way; a response missing it entirely yields `PaperRead(paper=None,
        passages=passages)` rather than raising, because the passages are still real
        evidence even where the paper object was malformed.
        """
        # `k`, for the reason `search_papers` above gives: `limit` raised `TypeError`.
        raw = await asyncio.wait_for(
            self._require().read_paper(paper_id, question, k=limit), timeout=self._timeout
        )
        paper_object = _object_field(raw, "paper")
        metadata = (
            PaperMetadata(
                title=_field(paper_object, "title", "paperTitle", "paper_title"),
                abstract=_field(paper_object, "abstract"),
                year=_year_field(paper_object, "createdDate", "created_date"),
            )
            if paper_object is not None
            else None
        )
        passages: list[PaperPassage] = []
        for item in _sequence(raw):
            text = _field(item, "text", "passage", "content", "snippet")
            if not text:
                continue
            passages.append(
                PaperPassage(
                    paper_id=paper_id,
                    text=text,
                    title=_field(item, "title", "paperTitle", "paper_title"),
                    url=_field(item, "url", "pdfUrl", "pdf_url"),
                )
            )
        return PaperRead(paper=metadata, passages=tuple(passages))


class FirecrawlUnavailableError(RuntimeError):
    """A Firecrawl call was attempted with no API key configured.

    Raised rather than silently returning nothing, for the reason `UnavailableSource` does
    the same one layer up: a rung that answered "nothing found" when it was never able to
    look would be the `not_checked`-reported-as-`empty` failure §32.44 exists to prevent.
    Callers check `is_configured` first; reaching this is a wiring bug, not a runtime state.
    """

    def __init__(self) -> None:
        super().__init__(
            "Firecrawl is not configured. Check `is_configured` before calling — an "
            "unconfigured rung is skipped and recorded, never searched."
        )


def _credits_used(metadata: object) -> int:
    """The credits a returned document consumed: its own `credits_used` where the response
    reports one, and otherwise the documented one credit a returned page costs."""
    reported = getattr(metadata, "credits_used", None)
    if isinstance(reported, int) and not isinstance(reported, bool) and reported >= 0:
        return reported
    return 1


def _status(metadata: object) -> int:
    """The origin's status as Firecrawl reports it, `200` where it reports none."""
    reported = getattr(metadata, "status_code", None)
    if isinstance(reported, int) and not isinstance(reported, bool) and 100 <= reported < 600:
        return reported
    return 200


def _string(value: object) -> str:
    """A field the SDK typed as optional, as a string. Never `None`, never a repr."""
    return value.strip() if isinstance(value, str) else ""


def _sequence(value: object) -> tuple[Any, ...]:
    """A research method's result, as something iterable.

    The research surface returns raw dicts and has returned both a bare list and a wrapper
    carrying one, so both are accepted. Anything else yields nothing rather than raising:
    a shape this module does not recognise is a rung that found nothing, not a failed turn
    (§10.1.1).
    """
    if isinstance(value, (list, tuple)):
        return tuple(value)
    for attribute in ("data", "results", "papers", "passages"):
        nested = getattr(value, attribute, None)
        if nested is None and isinstance(value, dict):
            nested = value.get(attribute)
        if isinstance(nested, (list, tuple)):
            return tuple(nested)
    return ()


def _field(item: object, *names: str) -> str:
    """One field of a raw research dict, under whichever of `names` it arrived as."""
    for name in names:
        value = item.get(name) if isinstance(item, dict) else getattr(item, name, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _object_field(item: object, name: str) -> object | None:
    """A nested *object* field — `read_paper`'s own `paper`, not a list.

    `_sequence` answers "where is the list in this response"; this answers "where is the
    one nested object", which `paper` needs and nothing else in this module has needed
    before it.
    """
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)


def _float_field(item: object, name: str) -> float:
    """A numeric field, defensively. `0.0` for anything that is not actually a number —
    never a guess, and callers that need Firecrawl's own score to mean something treat
    `0.0` as "not given" rather than as a real ranking of zero."""
    value = item.get(name) if isinstance(item, dict) else getattr(item, name, None)
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _year_field(item: object, *names: str) -> int | None:
    """A four-digit year from the front of an ISO date string (`createdDate`, ...).

    Firecrawl's dates are `YYYY-MM-DD`; only the year is kept because that is the only
    grain `CredibilitySignals.year` and §10.7's recency adjustment read. `None` for
    anything shorter or non-numeric, rather than a guess."""
    date = _field(item, *names)
    if len(date) >= 4 and date[:4].isdigit():
        return int(date[:4])
    return None


def _identity(item: object) -> tuple[str, dict[str, str]]:
    """A research result's canonical identity: a normalised DOI, and whatever else is left.

    **`ids` first, `primaryId` only where `ids` said nothing at all.** Firecrawl's own
    contract names `ids` as the structured, multi-scheme map and `primaryId` as a single
    scheme-prefixed convenience derived from it (`"pmid:31072562"`); reading the structured
    field first and falling back to parsing the derived one is the same preference every
    provider in §10.7's stack applies to its own richest-available identifier field.

    A scheme's value is taken as a list because `ids` documents one, even though every
    response observed against this endpoint has carried exactly one value per scheme; the
    first is kept, matching how a multi-valued identifier field is treated everywhere else
    in this stack.
    """
    raw_ids = _object_field(item, "ids")
    external: dict[str, str] = {}
    if isinstance(raw_ids, dict):
        for scheme, values in raw_ids.items():
            if not isinstance(scheme, str):
                continue
            candidates = values if isinstance(values, list) else [values]
            for value in candidates:
                if isinstance(value, str) and value.strip():
                    external[scheme.strip().casefold()] = value.strip()
                    break
    doi = external.pop("doi", "")
    if not doi and not external:
        primary = _field(item, "primaryId", "primary_id")
        scheme, _, value = primary.partition(":")
        scheme, value = scheme.strip().casefold(), value.strip()
        if scheme == "doi" and value:
            doi = value
        elif scheme and value:
            external[scheme] = value
    return normalise_doi(doi) or "", external


def _change_status(tracking: object) -> str | None:
    """§10.10's `new | same | changed | removed`, from whatever shape it arrived in."""
    if isinstance(tracking, dict):
        value = tracking.get("changeStatus") or tracking.get("change_status")
        if isinstance(value, str) and value.strip():
            return value.strip().casefold()
    return None


__all__ = [
    "CHANGE_TRACKING_FORMAT",
    "NAME",
    "RAW_HTML_FORMAT",
    "FirecrawlClient",
    "FirecrawlUnavailableError",
    "PaperMetadata",
    "PaperPassage",
    "PaperRead",
    "PaperSearchHit",
    "ScrapedPage",
    "SearchHit",
]
