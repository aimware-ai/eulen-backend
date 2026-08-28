"""Rung 5 of §10.1.1's hierarchy: web search, behind one protocol (§4.10.1, §10.9,
§10.10, §18.2, §21.4, §32.11).

**The discovery layer, and then the ladder.** A web-search provider returns *ranked URLs*,
not content; §32.43's fetch ladder decides what each of them costs to read, and §21.4's
choke point decides what may become model-consumable text. Keeping those three separate is
what lets Eulen change search provider without touching the security boundary, and change
the fetch strategy without touching either.

**Tavily primary, Brave secondary, one `WebSearch` protocol** (§32.11). Tavily publishes an
explicit 180 ms p50 and returns structured, chunked, LLM-shaped output; Brave publishes
50 req/s on its raw Search tier with a genuine raw-results mode. Bing's classic Search API is
retired (HTTP 410 since 2025-08-11) and its Azure replacement is an agent-shaped platform
commitment rather than a drop-in, so it is not a candidate. **Neither provider is chosen
finally until both are evaluated in Arabic as well as English** (§33.1 item 7) — semantic
search quality is language-dependent and §22.1 makes an English-only evaluation insufficient
by definition.

**The two implementations share a policy, not a connection pool, and that is deliberate.**
`tavily-python` is used because the SDK carries the response schema and its own error
mapping, neither of which is Eulen's to maintain for a provider whose selection is still
open. It is given a **dedicated** `httpx` client rather than the shared `httpx2` one for two
measured reasons: `AsyncTavilyClient` writes its `Authorization` header into whatever client
it is handed and sets that client's `base_url`, so sharing would put Eulen's Tavily
credential on every request the backend makes to every other host (§21.1); and it catches
`httpx.TimeoutException` throughout, which is not `httpx2.TimeoutException`, so its error
mapping would silently stop firing on exactly the failure path it exists for. Brave publishes
no SDK and uses the shared client. Both are constructed from one `FetchPolicy`, which is what
§33.1 item 7's "scored on the same measure" actually requires.

**This is the one user-toggleable source** (§4.10.1, §10.9). A student who has not enabled it
gets `not_checked` with `not_entitled` — recorded, so an answer that could have been better
with the web says so rather than being quietly worse.

**It draws the separate web-search quota, not the general pool** (§18.2, §18.3). One call
weighs ~31.6 credits against a ~1-credit baseline message, and §18.2 shows the two budgets
independently *"so a student who is out of web search but not out of messages is never told
they are out."* A spent quota is `not_checked` with `quota_exhausted` — a rung skipped, never
a failed turn: the general pool paid for the turn and this pool paid for one optional source.

**A web result is labelled as a web result, in the passage the model reads** (§22.4).
`SourceKind.WEB_SEARCH`'s disclosure says "a general web page, not an academic source", and
§10.7.2's hard rule is that a non-academic source is **never** presented as an academic one —
including when Eulen falls back to general web results for an Arabic query because the
academic path returned nothing.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Protocol

import httpx
import httpx2

from config.base import WebSearchProvider
from eulen.accounts import subscriptions
from eulen.accounts.credits import CreditService
from eulen.accounts.metering import Action
from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.knowledge.external import boundary
from eulen.knowledge.external.cache import WebCache
from eulen.knowledge.external.fetch import (
    AuthenticationWallError,
    FetchLadder,
    FetchPolicy,
    ThrottledError,
)
from eulen.knowledge.external.guard import SSRFRejectedError, normalise_url
from eulen.knowledge.external.materialise import ExternalCandidate, materialise_all
from eulen.knowledge.models import CapabilityState, DocumentKind, NotCheckedReason
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.sources import SourceKind, SourceOutcome, SourceRequest

logger = logging.getLogger(__name__)

TAVILY_TIMEOUT_MARGIN: Final = 0.8
"""The share of a rung's deadline a discovery call may take.

Discovery is the cheap half; the fetches that follow are what actually cost time and money.
A search allowed the whole deadline would leave nothing to read what it found, which is the
one failure shape that produces a rung reporting `empty` while having been perfectly
successful at finding URLs.
"""

MAX_FETCHES: Final = 3
"""How many discovered URLs are actually fetched.

Each fetch is a full trip down §32.43's ladder and through §21.4's pipeline, and the ladder's
upper rungs cost real money per page (§18.9 Group F). Three is enough that one blocked or
empty page does not lose the rung, and few enough that a web-search call has a bounded cost
the ~31.6-credit weight (§18.3) can honestly represent.
"""


@dataclass(frozen=True, slots=True)
class SearchResult:
    """One ranked URL from a discovery provider. Never content."""

    url: str
    title: str = ""
    snippet: str = ""


class WebSearch(Protocol):
    """§32.11's one interface, so the provider choice is a configuration value.

    Deliberately narrow, and deliberately returns URLs rather than text: a provider that
    returned page content would be a second route into the model that never passed §21.4's
    choke point, which is the exposure §32.60 exists to close.
    """

    @property
    def name(self) -> str: ...

    def available(self) -> bool: ...

    async def search(
        self, query: str, *, limit: int, timeout: float
    ) -> tuple[SearchResult, ...]: ...

    async def aclose(self) -> None: ...


class TavilySearch:
    """§32.11's primary provider, through `tavily-python`.

    **Its own `httpx` client, and that is a security requirement rather than a style
    choice.** See this module's docstring: `AsyncTavilyClient` mutates the client it is given
    — writing its `Authorization` header and setting `base_url` — so handing it the shared
    client would leak Eulen's Tavily credential to every other host the backend talks to
    (§21.1). The dedicated client is built from the same `FetchPolicy` Brave uses, so the two
    are governed identically for §33.1 item 7's comparison.
    """

    def __init__(self, api_key: str | None, *, policy: FetchPolicy) -> None:
        self._api_key = api_key
        self._policy = policy
        self._client: Any | None = None
        self._transport: httpx.AsyncClient | None = None

    @property
    def name(self) -> str:
        return WebSearchProvider.TAVILY.value

    def available(self) -> bool:
        return bool(self._api_key)

    def _resolve(self) -> Any:
        """The SDK client, built once, on first use.

        Lazily, for the reason `rerank.py` loads its model lazily: constructing a client
        must not be what fails at import, and a deployment with no key never builds one at
        all.
        """
        if self._client is None:
            from tavily import AsyncTavilyClient

            self._transport = httpx.AsyncClient(
                headers={"User-Agent": self._policy.headers["User-Agent"]},
                timeout=self._policy.timeout_seconds,
            )
            self._client = AsyncTavilyClient(api_key=self._api_key, client=self._transport)
        return self._client

    async def search(self, query: str, *, limit: int, timeout: float) -> tuple[SearchResult, ...]:
        if not self.available() or not query.strip():
            return ()
        payload = await asyncio.wait_for(
            self._resolve().search(query=query.strip(), max_results=limit), timeout=timeout
        )
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            return ()
        return _as_results(results, url_key="url", title_key="title", snippet_key="content")

    async def aclose(self) -> None:
        if self._transport is not None:
            await self._transport.aclose()
            self._transport = None
            self._client = None


class BraveSearch:
    """§32.11's secondary provider, over the shared `httpx2` client.

    No first-party SDK exists, so this is raw HTTP — and because it takes the shared client
    it inherits that client's connection pool, which is the ordinary arrangement for every
    other outbound call in this backend (§27). The timeout and identification come from the
    same `FetchPolicy` Tavily's client is built from.
    """

    ENDPOINT: Final = "https://api.search.brave.com/res/v1/web/search"

    def __init__(
        self, api_key: str | None, *, client: httpx2.AsyncClient, policy: FetchPolicy
    ) -> None:
        self._api_key = api_key
        self._client = client
        self._policy = policy

    @property
    def name(self) -> str:
        return WebSearchProvider.BRAVE.value

    def available(self) -> bool:
        return bool(self._api_key)

    async def search(self, query: str, *, limit: int, timeout: float) -> tuple[SearchResult, ...]:
        if not self.available() or not query.strip():
            return ()
        response = await self._client.get(
            self.ENDPOINT,
            params={"q": query.strip(), "count": limit},
            headers={
                "X-Subscription-Token": self._api_key or "",
                "Accept": "application/json",
                "User-Agent": self._policy.headers["User-Agent"],
            },
            timeout=timeout,
        )
        if response.status_code >= 400:
            raise WebSearchError(self.name, f"HTTP {response.status_code}")
        payload = response.json()
        web = payload.get("web") if isinstance(payload, dict) else None
        results = web.get("results") if isinstance(web, dict) else None
        if not isinstance(results, list):
            return ()
        return _as_results(results, url_key="url", title_key="title", snippet_key="description")

    async def aclose(self) -> None:
        """Nothing to close. The shared client's lifetime belongs to the process."""


class WebSearchError(RuntimeError):
    """A discovery call failed. Carries no response body, for `ProviderError`'s reason."""

    def __init__(self, provider: str, detail: str) -> None:
        self.provider = provider
        super().__init__(f"{provider} search failed: {detail}.")


def _as_results(
    items: Sequence[Any], *, url_key: str, title_key: str, snippet_key: str
) -> tuple[SearchResult, ...]:
    found: list[SearchResult] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get(url_key)
        if not isinstance(url, str) or not url.strip():
            continue
        found.append(
            SearchResult(
                url=normalise_url(url),
                title=str(item.get(title_key) or "").strip(),
                snippet=str(item.get(snippet_key) or "").strip(),
            )
        )
    return tuple(found)


class WebSearchSource:
    """§10.1.1's rung 5: discovery, then the ladder, then the boundary (§10.9, §18.2).

    Holds the provider, the fetch ladder, the shared cache and the metering service. The
    metering is here rather than in the descent because §18.2's quota is a property of *this
    rung* — no other source in the hierarchy draws a pool of its own — and putting it in the
    descent would make the descent know which rungs cost money.
    """

    def __init__(
        self,
        *,
        provider: WebSearch,
        ladder: FetchLadder,
        cache: WebCache,
        database: Database,
        reranker: Reranker,
        metering: CreditService,
        english_configuration: str,
        arabic_configuration: str,
    ) -> None:
        self._provider = provider
        self._ladder = ladder
        self._cache = cache
        self._database = database
        self._reranker = reranker
        self._credits = metering
        self._english = english_configuration
        self._arabic = arabic_configuration

    @property
    def kind(self) -> SourceKind:
        return SourceKind.WEB_SEARCH

    def available(self) -> bool:
        """Whether a discovery provider is configured (§32.44).

        The student's own toggle is *not* checked here, and that separation is deliberate:
        `available()` answers "can this deployment do web search at all", which is
        configuration, while the toggle answers "may Eulen do it for this student", which is
        consent. Collapsing them would record a student's switched-off preference as
        `source_unavailable` — a claim about Eulen's plumbing rather than about their choice.
        """
        return self._provider.available()

    async def search(self, request: SourceRequest) -> SourceOutcome:
        """Discover, meter, fetch, extract, rank (§10.9, §18.2, §21.4)."""
        started = time.monotonic()
        permission = await self._permitted(request)
        if permission is not None:
            return SourceOutcome(
                source=self.kind,
                rung=0,
                state=CapabilityState.NOT_CHECKED,
                not_checked_reason=permission,
            )

        reservation = await self._reserve(request)
        if reservation is None:
            return SourceOutcome(
                source=self.kind,
                rung=0,
                state=CapabilityState.NOT_CHECKED,
                not_checked_reason=NotCheckedReason.QUOTA_EXHAUSTED,
            )

        performed = False
        try:
            passages = await asyncio.wait_for(
                self._consult(request), timeout=request.deadline_seconds
            )
            performed = True
        except TimeoutError:
            logger.warning(
                "Web-search rung timed out; recorded as error rather than empty",
                extra={"retrieval_source": self.kind.value},
            )
            passages = ()
        except Exception:
            logger.warning(
                "Web-search rung failed; the descent continues",
                exc_info=True,
                extra={"retrieval_source": self.kind.value},
            )
            passages = ()
        finally:
            # §18.5: a failed call releases its reservation minus work performed, and a call
            # that never reached a provider performed none. A completed search is settled at
            # its full weight, because for a non-model action the weight *is* the cost —
            # there are no tokens to reconcile against (§18.3, §18.6).
            await self._settle(request, reservation, performed=performed)

        if not performed:
            return self._outcome(CapabilityState.ERROR, (), started)
        if not passages:
            return self._outcome(CapabilityState.EMPTY, (), started)
        return self._outcome(CapabilityState.OK, passages, started)

    def _outcome(
        self, state: CapabilityState, passages: tuple[Passage, ...], started: float
    ) -> SourceOutcome:
        return SourceOutcome(
            source=self.kind,
            rung=0,
            state=state,
            passages=passages,
            latency_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    async def _permitted(self, request: SourceRequest) -> NotCheckedReason | None:
        """Whether the student has switched this source on (§4.10.1, §10.9).

        A turn with no principal is not permitted: `user_id` is absent on the evaluation
        harness's own requests and on anything that is not a student's turn, and the safe
        reading of a missing principal is that nobody consented.
        """
        user_id = _principal(request)
        if user_id is None:
            return NotCheckedReason.NOT_ENTITLED
        async with self._database.session() as session:
            user = await session.get(User, user_id)
            enabled = bool(user is not None and user.web_search_enabled)
        return None if enabled else NotCheckedReason.NOT_ENTITLED

    async def _reserve(self, request: SourceRequest) -> Any:
        """Reserve one web-search call against §18.2's separate pool.

        Reserved before the work, per §18.5, so the cost is bounded by admission rather than
        discovered at settle time. A refusal is not an error and does not surface as one: the
        rung is skipped with `quota_exhausted` and the descent carries on.
        """
        user_id = _principal(request)
        if user_id is None:
            return None
        async with self._database.session() as session:
            subscription = await subscriptions.resolve(session, user_id)
            admission = await self._credits.reserve(
                session,
                subscription,
                action=Action.WEB_SEARCH_CALL,
                now=datetime.now(UTC),
            )
        if admission.reservation is None:
            logger.info(
                "Web-search quota is spent for this window; the rung is skipped",
                extra={"retrieval_source": self.kind.value},
            )
        return admission.reservation

    async def _settle(self, request: SourceRequest, reservation: Any, *, performed: bool) -> None:
        """Close the reservation out (§18.5, §18.6).

        `performed_credits` is the whole reservation on success and zero on failure. There is
        no middle value and no token reconciliation, because a web-search call is not a model
        call: §18.3 gives it a fixed weight, and that weight is what it costs when it happens.
        """
        user_id = _principal(request)
        if user_id is None:
            return
        try:
            async with self._database.session() as session:
                subscription = await subscriptions.resolve(session, user_id)
                await self._credits.release(
                    session,
                    subscription,
                    reservation=reservation,
                    performed_credits=reservation.credits if performed else Decimal(0),
                    at=datetime.now(UTC),
                )
        except Exception:
            # Metering must not fail a turn that has already run, which is the same posture
            # §25.2's cost stream takes: measuring work is not allowed to gate it.
            logger.warning(
                "Web-search reservation could not be settled",
                exc_info=True,
                extra={"retrieval_source": self.kind.value},
            )

    async def _consult(self, request: SourceRequest) -> tuple[Passage, ...]:
        query = request.hint.strip() if request.hint else request.query
        results = await self._provider.search(
            query,
            limit=max(MAX_FETCHES, request.wanted),
            timeout=request.deadline_seconds * TAVILY_TIMEOUT_MARGIN,
        )
        if not results:
            return ()

        now = datetime.now(UTC)
        documents = await self._read(results[:MAX_FETCHES], now=now)
        if not documents:
            return ()

        candidates = tuple(
            ExternalCandidate(
                canonical_id=f"url:{document.url}",
                title=document.title,
                text=document.text,
                language=request.language,
                kind=DocumentKind.WEB,
                url=document.url,
            )
            for document in documents
        )
        async with self._database.session() as session:
            passages = await materialise_all(
                session,
                candidates,
                disclosure=self.kind.disclosure,
                english_configuration=self._english,
                arabic_configuration=self._arabic,
                now=now,
            )
        if not passages:
            return ()
        reranked = await self._reranker.rerank(request.query, passages)
        return tuple(reranked[: max(1, request.wanted)])

    async def _read(
        self, results: Sequence[SearchResult], *, now: datetime
    ) -> tuple[boundary.ExtractedDocument, ...]:
        """Cache, then ladder, then boundary — for each discovered URL (§10.10, §21.4).

        **The cache is consulted before the ladder**, which is the whole of §4.10.2's
        saving: a page another student's turn already fetched costs nothing to reuse, and the
        text it stores has already been through §21.4's pipeline.

        Every failure is per URL. A blocked page, an SSRF rejection, a throttled host or a
        login wall costs that result and not the rung — §10.1.1's tolerance for a missing
        source, one level down.
        """
        documents: list[boundary.ExtractedDocument] = []
        for result in results:
            async with self._database.session() as session:
                cached = await self._cache.get(session, result.url, now=now)
            if cached is not None and cached.usable:
                documents.append(
                    boundary.ExtractedDocument(
                        url=cached.url,
                        title=result.title or cached.url,
                        text=cached.text,
                        chunks=boundary.chunk_text(cached.text),
                        rung="cache",
                    )
                )
                continue
            if cached is not None and not cached.usable:
                # §10.10: a `removed` page is not served stale and not silently refetched.
                continue

            document = await self._fetch(result.url)
            if document is None:
                continue
            documents.append(document)
            async with self._database.session() as session:
                await self._cache.store(session, document, now=now)
        return tuple(documents)

    async def _fetch(self, url: str) -> boundary.ExtractedDocument | None:
        """One URL, down the ladder and through the choke point.

        Every exception class here is a different honest outcome, and none of them is worth
        raising to the caller: a wall is a page Eulen may not read, a throttle is a host Eulen
        chose not to ask, a rejection is a URL that should never have been fetched, and a
        block is a challenge that must not enter context (§21.4). All four mean this result
        contributes nothing, and the rung continues.
        """
        try:
            response = await self._ladder.fetch(url)
        except AuthenticationWallError:
            logger.info("A result is behind authentication; not bypassed", extra={"fetch_url": url})
            return None
        except ThrottledError:
            logger.info("A result's host is throttled; skipped", extra={"fetch_url": url})
            return None
        except SSRFRejectedError as error:
            logger.warning(
                "A search result was refused before fetching",
                extra={"fetch_url": url, "ssrf_reason": error.reason},
            )
            return None
        except Exception:
            logger.info("A result could not be fetched", exc_info=True, extra={"fetch_url": url})
            return None

        try:
            return boundary.extract(response)
        except boundary.BlockedContentError as error:
            logger.info(
                "A result was a block page and will not enter context",
                extra={
                    "fetch_url": url,
                    "block_tier": error.verdict.tier.value if error.verdict.tier else None,
                },
            )
            return None


def _principal(request: SourceRequest) -> uuid.UUID | None:
    """The student this turn belongs to, as the identifier it actually is.

    `SourceRequest` types its scope identifiers as `object` so the protocol stays readable by
    rungs that do not scope (§10.1.1); this is where the descent's own value comes back to
    the type it was. `None` for anything that is not a student's turn — the evaluation
    harness, a fixture — and the safe reading of a missing principal is that nobody consented
    to reaching the open web on their behalf.
    """
    return request.user_id if isinstance(request.user_id, uuid.UUID) else None


def build_provider(
    selected: WebSearchProvider | None,
    *,
    api_key: str | None,
    client: httpx2.AsyncClient,
    policy: FetchPolicy,
) -> WebSearch:
    """The configured discovery provider (§32.11).

    Tavily is the default where a key is set and no provider was named, because §32.11 makes
    it primary. An unset provider *and* an unset key produce a Tavily implementation that
    reports unavailable — a real object that answers honestly, rather than a `None` the
    caller has to branch on (the same shape `rerank.build` uses).
    """
    if selected is WebSearchProvider.BRAVE:
        return BraveSearch(api_key, client=client, policy=policy)
    return TavilySearch(api_key, policy=policy)


__all__ = [
    "MAX_FETCHES",
    "TAVILY_TIMEOUT_MARGIN",
    "BraveSearch",
    "SearchResult",
    "TavilySearch",
    "WebSearch",
    "WebSearchError",
    "WebSearchSource",
    "build_provider",
]
