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
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Final

from firecrawl import AsyncFirecrawl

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

    **The passage-level primitive Elicit's raw path does not provide.**
    `read_paper(id, question, k)` returns the passages inside a paper that answer a specific
    question, over an index of roughly 43 million abstracts — which is exactly what §6.2's
    "the passage, not just a title" promise needs and what an abstract-only source cannot
    give.

    Three caveats travel with it and are honoured by where it sits in the hierarchy rather
    than by a comment: coverage is roughly 90% biomedical and life sciences plus arXiv,
    which is the wrong shape for law, business, humanities and education; **there is no
    Arabic coverage**; and its recall against Elicit has not been measured bilingually
    (§33.1 item 6). It is therefore a *supplement* at rung 4, never a replacement for the
    academic stack at rung 3.
    """

    paper_id: str
    text: str
    title: str = ""
    url: str = ""


class FirecrawlClient:
    """The hosted Firecrawl API, as the rest of this package sees it.

    Constructed once per process. The SDK builds its own transport, which is a third HTTP
    stack in this backend alongside `httpx2` and the `openai` SDK's own — accepted because
    §32.42 fixes the vendor and the SDK is what carries the endpoint contract; the
    alternative is Eulen maintaining a hand-rolled client for an API it does not own.
    """

    def __init__(self, api_key: str | None, *, timeout_seconds: float) -> None:
        self._timeout = timeout_seconds
        self._client: AsyncFirecrawl | None = AsyncFirecrawl(api_key=api_key) if api_key else None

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

        Returns `None` where the call produced no HTML. A vendor that answered without
        content is `empty` from the caller's side; a vendor that failed raises, and the
        caller records `error` — §10.11 keeps those apart.
        """
        formats: list[Any] = [RAW_HTML_FORMAT]
        if track_changes:
            formats.append({"type": CHANGE_TRACKING_FORMAT, "modes": ["git-diff"]})
        document = await asyncio.wait_for(
            self._require().scrape(url, formats=formats), timeout=self._timeout
        )
        html = _string(getattr(document, "raw_html", None)) or _string(
            getattr(document, "html", None)
        )
        if not html:
            return None
        return ScrapedPage(
            url=url,
            html=html,
            change_status=_change_status(getattr(document, "change_tracking", None)),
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

    async def search_papers(self, query: str, *, limit: int) -> tuple[str, ...]:
        """Firecrawl `search_papers`: paper identifiers matching a query (§10.9).

        Returns identifiers rather than content, because `read_paper` is the call that
        answers a question and this one only decides which papers to ask.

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
        identifiers: list[str] = []
        for item in _sequence(raw):
            paper_id = _field(item, "paperId", "paper_id", "id")
            if paper_id:
                identifiers.append(paper_id)
        return tuple(identifiers)

    async def read_paper(
        self, paper_id: str, question: str, *, limit: int
    ) -> tuple[PaperPassage, ...]:
        """Firecrawl `read_paper`: the passages inside one paper that answer a question.

        The research methods return raw camelCase dicts (§10.9), so every field is read
        defensively through `_field` and converted before it leaves this module — both
        spellings are accepted because the SDK normalises some keys and not others, and a
        reader that knew only one would silently return empty passages.
        """
        # `k`, for the reason `search_papers` above gives: `limit` raised `TypeError`.
        raw = await asyncio.wait_for(
            self._require().read_paper(paper_id, question, k=limit), timeout=self._timeout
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
        return tuple(passages)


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
    "PaperPassage",
    "ScrapedPage",
    "SearchHit",
]
