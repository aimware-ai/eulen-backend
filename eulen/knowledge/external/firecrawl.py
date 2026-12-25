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
because this module is where the untyped values stop: a `Document` and a research dict
become Eulen dataclasses before any caller sees them.

**Three calls, and only three** (reconciled 2026-10-10). `scrape` is rung 2 of the fetch
ladder; `search_papers` and `read_paper` are rung 4. An earlier version also wrapped `/search`
and `/map`, for consumers (Deep Research, recurring monitoring) that were built on other
paths — web discovery is Brave/Tavily, and monitoring fetches down the ladder — so nothing
ever called them, and a wrapper nothing calls is a vendor surface kept paid for in review and
upgrade effort. They are gone; `/parse` was never wrapped. The SDK still carries all of them
should a consumer arrive.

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
re-extracting, `changed` re-extracts, and `removed` marks an entry unusable for grounding for
a bounded time (`cache.GONE_TTL`) and is surfaced honestly rather than served stale. It is
requested on **every** rung-2 scrape, not only monitoring's, and it exists only on that rung:
a page rungs 1 or 3 read carries no verdict, and the local content hash is what decides there.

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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final

import httpx
from firecrawl import AsyncFirecrawl
from firecrawl.v2.types import PDFParser
from firecrawl.v2.utils.error_handler import FirecrawlError

from eulen.knowledge.external.credibility import normalise_doi
from eulen.knowledge.external.providers import (
    ProviderError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    text_field,
)

logger = logging.getLogger(__name__)

FIRECRAWL_ATTEMPTS: Final = 3
"""The first send and two retries, which is what the SDK's own default gave. Made here rather
than in the SDK, so each scrape attempt that may have been billed is counted (§32.110)."""

BAD_GATEWAY: Final = 502
"""The one status the SDK retried, and the one retried here."""

_NEVER_SENT: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
"""Transport errors raised before a request left the process: nothing ran, so nothing billed."""


def _nothing() -> None:
    return None


def _backoff(attempt: int) -> float:
    """The SDK's own: half a second, then a second."""
    return 0.5 * 2.0**attempt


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

    landed_url: str = ""
    """Where the vendor says the page actually came from (`metadata.url`), which differs from
    `url` after a redirect the vendor followed. Empty where the response names none. The
    ladder checks it against the SSRF guard's spelling rules (`fetch.FetchLadder._scrape`):
    the vendor follows redirects on its own network, where Eulen's private addresses do not
    exist, but a page that *landed* on one is not a page to ground an answer on."""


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
    stripped to its bare value the same way OpenAlex's own identifiers are (§10.7): a PMCID is
    its number, without the `PMC`."""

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
        # One attempt per SDK call: the retries are this module's (`_retried`), so each one is
        # visible to the ledger rather than made out of sight.
        self._client: AsyncFirecrawl | None = (
            AsyncFirecrawl(api_key=api_key, max_retries=1) if api_key else None
        )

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

    async def _retried(
        self, call: Callable[[], Awaitable[Any]], unconfirmed: Callable[[], None]
    ) -> Any:
        """`call`, retried as the SDK retried it: on a `502` and on a transport error.

        An attempt that was sent and never answered may still have been finished, and billed,
        by Firecrawl, so `unconfirmed` is told of each one the moment it is known: a transport
        error after the request left, and a cancellation while it was in flight (§32.110). A
        failure Firecrawl reported is not billed: a scrape that returns no document costs no
        credits (docs.firecrawl.dev/billing).
        """
        for attempt in range(FIRECRAWL_ATTEMPTS):
            try:
                return await call()
            except asyncio.CancelledError:
                unconfirmed()
                raise
            except httpx.HTTPError as error:
                if not isinstance(error, _NEVER_SENT):
                    unconfirmed()
                if attempt + 1 == FIRECRAWL_ATTEMPTS:
                    raise
            except FirecrawlError as error:
                if error.status_code != BAD_GATEWAY or attempt + 1 == FIRECRAWL_ATTEMPTS:
                    raise
            await asyncio.sleep(_backoff(attempt))
        raise RuntimeError("Every Firecrawl attempt ended without an answer or an error.")

    async def _ask(
        self, call: Callable[[], Awaitable[Any]], unconfirmed: Callable[[], None]
    ) -> Any:
        """One call and its retries inside this client's timeout, its failures typed.

        A failure of Firecrawl's own is raised as the provider error the pacing gate reads
        (`ProviderPacer.reserve`): a refused key, a spent plan, a rate limit, a server error, no
        answer. One about the page or the paper asked for stays the SDK's `FirecrawlError`,
        because the next page may well be read. Its API gives those a `SCRAPE_…` code, on a `500`
        too.
        """
        try:
            return await asyncio.wait_for(self._retried(call, unconfirmed), timeout=self._timeout)
        except (TimeoutError, httpx.HTTPError) as error:
            raise ProviderError(NAME, type(error).__name__) from error
        except FirecrawlError as error:
            status = error.status_code
            if (error.code or "").startswith("SCRAPE_"):
                raise
            if status in (401, 402):
                raise ProviderRejectedError(NAME, status) from error
            if status == 429:
                headers = getattr(error.response, "headers", None) or {}
                raise ProviderRateLimitedError(
                    NAME, status=status, retry_after=headers.get("retry-after")
                ) from error
            if status is None or status >= 500:
                raise ProviderError(NAME, f"HTTP {status}", status=status) from error
            raise

    async def scrape(
        self,
        url: str,
        *,
        track_changes: bool = False,
        unconfirmed: Callable[[], None] = _nothing,
    ) -> ScrapedPage | None:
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
        failed raises (`_ask`), and the caller records `error` — §10.11 keeps those apart.

        `unconfirmed` is called once for every attempt that may have been billed without an
        answer (`_retried`), whether the scrape then answers, raises or is cancelled, so the
        caller can record each at the scrape's bound (§32.110).
        """
        formats: list[Any] = [RAW_HTML_FORMAT]
        if track_changes:
            formats.append({"type": CHANGE_TRACKING_FORMAT, "modes": ["git-diff"]})
        # A PDF is billed a credit per page parsed, so an uncapped parser makes one scrape's
        # cost the length of whatever document a URL happens to point at (§18.9).
        parsers = [PDFParser(max_pages=self._pdf_max_pages)] if self._pdf_max_pages else []
        client = self._require()
        try:
            document = await self._ask(
                lambda: client.scrape(url, formats=formats, parsers=parsers), unconfirmed
            )
        except FirecrawlError as error:
            logger.info(
                "Firecrawl could not read a page",
                extra={"fetch_url": url, "fetch_error": error.code or f"HTTP {error.status_code}"},
            )
            return None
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
            landed_url=_string(getattr(metadata, "url", None)),
        )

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
        # The research index bills nothing, so an unanswered attempt costs nothing either.
        client = self._require()
        raw = await self._ask(lambda: client.search_papers(query, k=limit), _nothing)
        hits: list[PaperSearchHit] = []
        for item in _sequence(raw):
            paper_id = text_field(item, "paperId", "paper_id", "id")
            if not paper_id:
                continue
            doi, external_ids = _identity(item)
            hits.append(
                PaperSearchHit(
                    paper_id=paper_id,
                    title=text_field(item, "title"),
                    abstract=text_field(item, "abstract"),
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
        client = self._require()
        raw = await self._ask(lambda: client.read_paper(paper_id, question, k=limit), _nothing)
        paper_object = _object_field(raw, "paper")
        metadata = (
            PaperMetadata(
                title=text_field(paper_object, "title", "paperTitle", "paper_title"),
                abstract=text_field(paper_object, "abstract"),
                year=_year_field(paper_object, "createdDate", "created_date"),
            )
            if paper_object is not None
            else None
        )
        passages: list[PaperPassage] = []
        for item in _sequence(raw):
            text = text_field(item, "text", "passage", "content", "snippet")
            if not text:
                continue
            passages.append(
                PaperPassage(
                    paper_id=paper_id,
                    text=text,
                    title=text_field(item, "title", "paperTitle", "paper_title"),
                    url=text_field(item, "url", "pdfUrl", "pdf_url"),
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


def _object_field(item: object, name: str) -> object | None:
    """One field of a raw research dict or object, untyped — `read_paper`'s own nested
    `paper`, say, or the number `_float_field` checks.

    `_sequence` answers "where is the list in this response"; this answers "where is the
    one field", whatever it holds.
    """
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)


def _float_field(item: object, name: str) -> float:
    """A numeric field, defensively. `0.0` for anything that is not actually a number —
    never a guess, and callers that need Firecrawl's own score to mean something treat
    `0.0` as "not given" rather than as a real ranking of zero."""
    value = _object_field(item, name)
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _year_field(item: object, *names: str) -> int | None:
    """A four-digit year from the front of an ISO date string (`createdDate`, ...).

    Firecrawl's dates are `YYYY-MM-DD`; only the year is kept because that is the only
    grain `CredibilitySignals.year` and §10.7's recency adjustment read. `None` for
    anything shorter or non-numeric, rather than a guess."""
    date = text_field(item, *names)
    if len(date) >= 4 and date[:4].isdecimal():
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
        primary = text_field(item, "primaryId", "primary_id")
        scheme, _, value = primary.partition(":")
        scheme, value = scheme.strip().casefold(), value.strip()
        if scheme == "doi" and value:
            doi = value
        elif scheme and value:
            external[scheme] = value
    if "pmcid" in external:
        external["pmcid"] = external["pmcid"].removeprefix("PMC")
    return normalise_doi(doi) or "", external


def _change_status(tracking: object) -> str | None:
    """§10.10's `new | same | changed | removed`, from whatever shape it arrived in."""
    if isinstance(tracking, dict):
        value = tracking.get("changeStatus") or tracking.get("change_status")
        if isinstance(value, str) and value.strip():
            return value.strip().casefold()
    return None


__all__ = [
    "BAD_GATEWAY",
    "CHANGE_TRACKING_FORMAT",
    "FIRECRAWL_ATTEMPTS",
    "NAME",
    "RAW_HTML_FORMAT",
    "FirecrawlClient",
    "FirecrawlUnavailableError",
    "PaperMetadata",
    "PaperPassage",
    "PaperRead",
    "PaperSearchHit",
    "ScrapedPage",
]
