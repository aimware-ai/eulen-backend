"""Rung 5 of §10.1.1's hierarchy: web search, behind one protocol (§4.10.1, §10.9,
§10.10, §18.2, §21.4, §32.11).

**The discovery layer, and then the ladder.** A web-search provider returns *ranked URLs*,
not content; §32.43's fetch ladder decides what each of them costs to read, and §21.4's
choke point decides what may become model-consumable text. Keeping those three separate is
what lets Eulen change search provider without touching the security boundary, and change
the fetch strategy without touching either.

**The chat provider's Search API first, then Brave, then Tavily, behind one `WebSearch`
protocol** (§32.11; **[DECIDED — founder, 2026-12-15]**). DeepSeek's Search API answers over the
credential the deployment already holds for chat, bills only a search that returns results
($0.75 per 1,000) and allows 100 searches a second. Brave and Tavily stay configured behind it in
that fixed order, so a search the first provider cannot answer — paced out, failing or empty —
still has two independent providers to ask. Brave comes before Tavily on the measurement
§33.1 item 7 took over 50 Arabic and 50 English queries: both found something readable for
almost every question, and Brave's Arabic discovery p95 was 728 ms against Tavily's 4,531 ms, on
a rung with 8 seconds to discover, read and rank. Bing's classic Search API is
retired (HTTP 410 since 2025-08-11), so it is not a candidate.

**Brave and Tavily share a policy, not a connection pool, and that is deliberate.**
`tavily-python` is used because the SDK carries the response schema and its own error
mapping, neither of which is Eulen's to maintain for a provider whose selection is still
open. It is given a **dedicated** `httpx` client rather than the shared `httpx2` one for two
measured reasons: `AsyncTavilyClient` writes its `Authorization` header into whatever client
it is handed and sets that client's `base_url`, so sharing would put Eulen's Tavily
credential on every request the backend makes to every other host (§21.1); and it catches
`httpx.TimeoutException` throughout, which is not `httpx2.TimeoutException`, so its error
mapping would silently stop firing on exactly the failure path it exists for. Brave and
DeepSeek publish no SDK and use the shared client. All three are constructed from one
`FetchPolicy`.

**Eulen's own rate ceiling, stated apart from the vendor's** (§32.11, §32.73). Discovery is one
call per turn, only for a student who enabled it, and only from the separate quota — so the
product never approaches a vendor's capacity. But "the product does not design for it" is not
the same as "it cannot happen": a burst of simultaneous turns would otherwise reach a vendor
unbounded and come back as `429`s Eulen spent nothing to earn. The ceiling now lives in
`pacing.POLICIES` with every other outbound vendor's, and is enforced by the same fleet-wide
gate rung 3 uses; the setting this rung used to own was retired so that one number cannot have
two owners, and the gate also gives this vendor a cooldown on a `429` instead of another call
next turn. A refusal is `not_checked` with `rate_limited`, and it is decided *before* the credit
reservation — Eulen declined to ask, so there is no call to charge for and §10.11's distinction
between not asking and failing holds.

**This is the one user-toggleable source** (§4.10.1, §10.9). A student who has not enabled it
gets `not_checked` with `not_entitled` — recorded, so an answer that could have been better
with the web says so rather than being quietly worse.

**It draws the separate web-search quota, not the general pool** (§18.2, §18.3). One call is
charged its exact catalogued vendor price from that pool ($0.00075 a call to the first provider
today, and a fallback's own price only when a fallback is asked), and
§18.2 shows the two budgets
independently *"so a student who is out of web search but not out of messages is never told
they are out."* A spent quota is `not_checked` with `quota_exhausted` — a rung skipped, never
a failed turn: the general pool paid for the turn and this pool paid for one optional source.

**A web result is labelled as a web result, in the passage the model reads** (§22.4).
`SourceKind.WEB_SEARCH`'s disclosure says "a general web page, not an academic source", and
§22.4's hard rule is that a non-academic source is **never** presented as an academic one —
including when Eulen falls back to general web results for an Arabic query because the
academic path returned nothing.

**The turn's language reaches every provider that takes it as a preference** (§22.1, §10.2).
**Brave applies `search_lang="en"` by default**, so an Arabic turn not told otherwise is searched
under an explicit English preference rather than under none; Tavily's SDK strips `None`, so
there an omission is neutral. DeepSeek's Search API has no preference, only the `lang:` filter,
so it is told nothing and searches the query as written. A pipeline that detects the student's
language (§10.2) and then discards it before a call that could use it is the §22.1 failure — "a
pipeline validated only in English is not validated" — a layer below where anyone would look.

**A preference, never a filter, and that distinction is the whole design.** Tavily separates
the two explicitly: `language` boosts matching-language results in ranking, and
`filter_by_language` turns the same value into a strict filter that drops everything else.
**Only `language` is ever sent.** A hard filter trades a rung that returned imperfect results
for a rung that returns none, and §10.11 has to call that `empty` — a claim that nothing on
the open web matched, made because Eulen narrowed the search and not because the web is
bare. An imperfect result the reranker can demote is worth more than an honest-looking lie
about coverage.

**What may be kept, and what may not** (§10.10, and the vendors' own terms). The vendors draw
this line in different places, and the strictest governs because any of them may answer a
given search: **Brave's Search API Terms of Use 2(b)(i) forbid storing, caching
or creating a database of Search Results "other than transient storage required for operation
of Customer Applications"**, while Tavily's Platform Terms impose no storage restriction on
Output at all. So this rung is built to the Brave line.

The distinction that makes §10.10's cross-user cache lawful under that line is **what the
cache actually holds**. A *Search Result* is what the API returned: the URL, the title, the
snippet, the ranking. The *page* at that URL is not a Search Result — Eulen fetches it from
the origin itself, and Brave's own terms say so, framing linked material as Third-Party
Content whose use "may be subject to the intellectual property rights of such Third-Party
Content's owner(s)" rather than to Brave's. `web_cache` therefore stores extracted **page
text**, keyed by a hash of the URL, with the URL kept as the pointer needed to re-fetch it and
to cite it — and citation is the licensed use, not an extra.

Three things follow, and they are requirements rather than observations:

- **No query-to-results mapping is ever persisted.** `retrieval_events` records counts and
  capability states, never URLs; nothing joins a student's query to the list a provider
  returned. That absence is what keeps the cache a page cache rather than "a database of
  Search Results", and anything that would add such a mapping needs this paragraph revisited
  first.
- **The title and the snippet are discarded at the boundary.** Discovery answers with addresses
  alone (`_addresses`): a page is called what it calls itself, and what a provider says of it
  reaches neither the corpus nor the model.
- **`web_cache_ttl_hours` is the transient window.** It is what makes the storage "transient"
  in 2(b)(i)'s sense, so raising it is a licensing decision and not only a cost one.

**An unsupported code is dropped rather than sent** (`_primary_subtag`,
`BRAVE_SEARCH_LANGUAGES`). Brave's `search_lang` is a closed enum and rejects anything
outside it with **HTTP 422** — so an unguarded pass-through would convert a working rung into
a failed one on exactly the turns that are not English or Arabic. The enum is also not ISO
639-1: Japanese is `jp` there, so a correctly-detected `ja` is *right* and still unusable. And
`language` here originates in §10.2's classifier, which is a model — `detected_language` is
whatever it emitted, not a value this codebase can guarantee. Unsupported means the parameter
is omitted and the provider behaves exactly as it does today, which is the §10.1.1 posture one
level down: a missing preference degrades ranking, never the rung.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Protocol

import httpx
import httpx2

from config.base import AppSettings, WebSearchProvider
from eulen.accounts import consent, subscriptions, web_search
from eulen.accounts.credits import CreditService, VendorUse
from eulen.accounts.ledger import Purpose, Reservation
from eulen.accounts.metering import Action
from eulen.accounts.models import User
from eulen.accounts.pricing.vendors import Vendor, billed_as
from eulen.data.engine import Database
from eulen.knowledge.charging import charger
from eulen.knowledge.external import boundary, candidate_ranking
from eulen.knowledge.external.cache import WebCache
from eulen.knowledge.external.credibility import CredibilityStore
from eulen.knowledge.external.fetch import (
    AuthenticationWallError,
    FetchLadder,
    FetchPolicy,
    ThrottledError,
)
from eulen.knowledge.external.guard import SSRFRejectedError, normalise_url
from eulen.knowledge.external.materialise import ExternalCandidate, materialise_each
from eulen.knowledge.external.models import document_identity
from eulen.knowledge.external.pacing import ProviderPacer
from eulen.knowledge.external.providers import (
    ProviderError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    raise_for_status,
)
from eulen.knowledge.external.works import paper_at
from eulen.knowledge.models import (
    CapabilityState,
    CorpusDocument,
    DocumentKind,
    NotCheckedReason,
)
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import Reranker
from eulen.knowledge.sources import (
    SourceKind,
    SourceOutcome,
    SourceRequest,
    elapsed_ms,
    principal,
)
from eulen.knowledge.text import dominant_language

logger = logging.getLogger(__name__)

DISCOVERY_TIMEOUT_MARGIN: Final = 0.4
"""The share of the time left that one provider's discovery call may take.

Named for the stage rather than for a vendor: it was `TAVILY_TIMEOUT_MARGIN` while Tavily was
primary, which stopped being accurate the moment §33.1 item 7 moved the default to Brave.

Discovery is the cheap half; the fetches that follow are what actually cost time and money.
A search allowed the whole deadline would leave nothing to read what it found, which is the
one failure shape that produces a rung reporting `empty` while having been perfectly
successful at finding URLs.

Per provider, and less than half, because the next one has to be left the time to answer and to
be read: at 0.8 a first provider that did not answer left the other two 1.6 of 8 seconds. An
answer takes 0.7 to 1.3 s (measured 2026-12-31).
"""

BRAVE_SEARCH_LANGUAGES: Final[frozenset[str]] = frozenset(
    [
        "ar",
        "eu",
        "bn",
        "bg",
        "ca",
        "zh-hans",
        "zh-hant",
        "hr",
        "cs",
        "da",
        "nl",
        "en",
        "en-gb",
        "et",
        "fi",
        "fr",
        "gl",
        "de",
        "gu",
        "he",
        "hi",
        "hu",
        "is",
        "it",
        "jp",
        "kn",
        "ko",
        "lv",
        "lt",
        "ms",
        "ml",
        "mr",
        "nb",
        "pl",
        "pt-br",
        "pt-pt",
        "pa",
        "ro",
        "ru",
        "sr",
        "sk",
        "sl",
        "es",
        "sv",
        "ta",
        "te",
        "th",
        "tr",
        "uk",
        "vi",
    ]
)
"""Every value Brave's `search_lang` accepts, because it rejects the rest with HTTP 422.

Transcribed from Brave's own published parameter schema rather than from prose, since the
prose documents neither the vocabulary nor its defaults. Three properties matter here and
none of them is guessable:

- **It is a closed enum with a default of `"en"`.** Omitting the parameter is not neutrality;
  it is English.
- **It is not ISO 639-1.** Japanese is `jp`, so a correct `ja` is not a member. Membership is
  the only safe test.
- **The multi-part members are unreachable by design.** `_primary_subtag` cuts at the first
  hyphen, so `zh-hans`, `en-gb`, `pt-br` and `pt-pt` can never match — which is right, since
  Brave has no bare `zh` or `pt` and inventing one is the exact 422. They are kept in the set
  because a reader comparing it against Brave's schema should find it complete.
"""

_SUBTAG: Final = re.compile(r"[a-z]{2,3}")
"""An ISO 639 primary subtag, which is what Brave's and Tavily's language parameters take."""

MAX_FETCHES: Final = 3
"""How many discovered URLs are actually fetched.

Each fetch is a full trip down §32.43's ladder and through §21.4's pipeline, and the ladder's
upper rungs cost real money per page (§18.9 Group F). Three is enough that one blocked or
empty page does not lose the rung, and few enough that a web-search call has a bounded cost
the separate web-search quota (§18.2) can honestly represent.
"""

READ_SHARE: Final = 0.65
"""The share of the time left after discovery that the pages are given to be read.

The rest is for what comes after them, which is database writes and the reranker (itself
bounded at three seconds). A page not read by then is dropped and the pages that were read go
on; before §32.82 the rung had one deadline for everything, and a page that ran past it took
the pages already read with it. It was 0.75, under which a search with one slow page ended 40 ms
after its eight seconds (measured 2026-12-31)."""

RERANK_SECONDS: Final = 1.0
"""What the page writes leave at the end of the rung, so that the passages are ranked and not
only cut: a page is up to dozens of passages, and unranked the first page's first ones win. Half of
what is left where that is less than two seconds: a slow discovery and a page that took its whole
time leave about one, and with all of it kept for the ranking nothing would be stored to rank."""


class WebSearch(Protocol):
    """§32.11's one interface, so every provider in discovery's order is asked the same way.

    Deliberately narrow, and deliberately returns URLs rather than text: a provider that
    returned page content would be a second route into the model that never passed §21.4's
    choke point, which is the exposure §32.60 exists to close.

    **`language` is part of the contract rather than an optional extra**, and it has no
    default here on purpose. It is spelled the way rung 3's providers already spell it
    (`providers/*.search(query, *, language, limit, timeout)`), because web search was the
    one retrieval interface in this package that took a query without the language it was
    asked in. Brave and Tavily take a language preference and Brave applies one whether or not
    it is told (`en`), and §22.1 makes an English-only retrieval path an unvalidated
    one — so a provider added later must decide what it does with the turn's language, and a
    signature with a default would let it skip that decision silently. An implementation that
    genuinely has nowhere to put the value ignores it explicitly.

    Each implementation maps it onto its own vendor's *preference* mechanism and never onto
    a strict filter: see this module's docstring for why an `empty` rung is the worse
    outcome. `None`, or a value the provider does not support, means the preference is
    omitted and the provider is left at its own default.
    """

    @property
    def name(self) -> str: ...

    @property
    def bills_unanswered(self) -> bool:
        """Whether a search that matched nothing, or failed after reaching the vendor, may be on
        the invoice (§32.110). Decides what is recorded for a search that returned no result."""
        ...

    def available(self) -> bool: ...

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[str, ...]: ...

    async def aclose(self) -> None: ...


DEEPSEEK_QUERY_CHARACTERS: Final = 128
DEEPSEEK_MAX_RESULTS: Final = 50
"""The Search API's documented bounds: a query of 1 to 128 characters and 1 to 50 results
(api-docs.deepseek.com/api/search.md)."""


class DeepSeekSearch:
    """§32.11's first provider: the chat provider's own Search API, over the shared client.

    **It answers over the credential the deployment already holds for chat**, so it adds no
    account, no key and no contract; its spend is the chat account's and counts against that
    account's fuse. A search that returns results is billed and one that returns none, or fails,
    is not (api-docs.deepseek.com/guides/search.md), which `bills_unanswered` states.

    **Only URLs and titles are kept, exactly as from the fallbacks.** The API can return a
    model-ready summary and the page's own content, and neither is asked for: page text reaches
    the model only through §21.4's choke point, after the fetch ladder has read it from its
    origin, so a provider-written summary would be a second route around that boundary.

    **The turn's language is not sent, deliberately.** The API's only language control is the
    `lang:` operator, a strict filter, and this module never narrows a search to a language
    (see the module docstring). `localization` is not sent either: it takes an IP address, and
    a student's address is not Eulen's to share.
    """

    def __init__(
        self,
        api_key: str | None,
        *,
        endpoint: str,
        client: httpx2.AsyncClient,
        policy: FetchPolicy,
    ) -> None:
        self._api_key = api_key
        self._endpoint = endpoint
        self._client = client
        self._policy = policy

    @property
    def name(self) -> str:
        return WebSearchProvider.DEEPSEEK.value

    @property
    def bills_unanswered(self) -> bool:
        return False

    def available(self) -> bool:
        return bool(self._api_key)

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[str, ...]:
        """Discover URLs. `language` has nowhere to go that is not a filter, so it is unused."""
        del language
        if not self.available() or not query.strip():
            return ()
        response = await self._client.post(
            self._endpoint,
            json={
                "query": bounded_query(query, characters=DEEPSEEK_QUERY_CHARACTERS),
                "count": max(1, min(limit, DEEPSEEK_MAX_RESULTS)),
            },
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Accept": "application/json",
                "User-Agent": self._policy.headers["User-Agent"],
            },
            timeout=timeout,
        )
        raise_for_status(self.name, response)
        payload = response.json()
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            return ()
        return _addresses(results)

    async def aclose(self) -> None:
        """Nothing to close. The shared client's lifetime belongs to the process."""


class TavilySearch:
    """§32.11's second fallback, through `tavily-python`.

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

    @property
    def bills_unanswered(self) -> bool:
        return True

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

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[str, ...]:
        """Discover URLs, with the turn's language as a ranking preference (§22.1, §10.2).

        **`language` is passed and `filter_by_language` is not.** They are two parameters
        over one value in Tavily's API: `language` *"only boosts matching-language results
        in ranking"*, while `filter_by_language` *"strictly filter[s] out search results
        that don't match"*. The strict form is what turns a thin Arabic result set into an
        `empty` rung, so it is never sent — see this module's docstring.

        `None` is passed straight through rather than branched on, because the SDK drops
        `None` entries when it builds the request body (verified in `tavily/async_tavily.py`,
        which filters the payload dict before posting). An unknown language costs a boost,
        not a call: Tavily takes ISO 639-1 codes and treats the value as a ranking hint, so
        there is nothing here matching Brave's 422.

        The SDK's refusals become the ones `raise_for_status` gives the other two, so that the
        pacing gate reads them; its `ForbiddenError` is also a plan with nothing left (432, 433).
        """
        if not self.available() or not query.strip():
            return ()
        from tavily.errors import ForbiddenError, InvalidAPIKeyError, UsageLimitExceededError

        try:
            payload = await asyncio.wait_for(
                self._resolve().search(
                    query=query.strip(),
                    max_results=limit,
                    language=_primary_subtag(language),
                    # Named rather than left to the server's default: a basic search is one
                    # credit and an advanced one two, and the charge is one (§18.6).
                    search_depth="basic",
                ),
                timeout=timeout,
            )
        except UsageLimitExceededError as error:
            raise ProviderRateLimitedError(self.name, status=429, retry_after=None) from error
        except InvalidAPIKeyError as error:
            raise ProviderRejectedError(self.name, 401) from error
        except ForbiddenError as error:
            raise ProviderRejectedError(self.name, 403) from error
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            return ()
        return _addresses(results)

    async def aclose(self) -> None:
        if self._transport is not None:
            await self._transport.aclose()
            self._transport = None
            self._client = None


BRAVE_QUERY_CHARACTERS: Final = 400
BRAVE_QUERY_WORDS: Final = 50
"""Brave's documented bound on `q`: 1-400 characters and at most 50 words
(https://github.com/brave/brave-search-skills, `skills/web-search/SKILL.md`)."""


def bounded_query(query: str, *, characters: int, words: int | None = None) -> str:
    """`query` inside a provider's bound, whole words from the start.

    A turn's query can be the student's whole message, pasted text included. Sent unbounded,
    a provider refuses it and the web rung reports an error on exactly the turns that needed
    it; the corpus rungs bound their lexical query for the same reason. Only a single word
    longer than the whole bound is cut inside itself.
    """
    kept: list[str] = []
    length = 0
    for word in query.split()[:words]:
        added = len(word) + (1 if kept else 0)
        if length + added > characters:
            break
        kept.append(word)
        length += added
    return " ".join(kept) if kept else query.strip()[:characters]


class BraveSearch:
    """§32.11's first fallback, over the shared `httpx2` client.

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

    @property
    def bills_unanswered(self) -> bool:
        return True

    def available(self) -> bool:
        return bool(self._api_key)

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[str, ...]:
        """Discover URLs, with the turn's language as `search_lang` (§22.1, §10.2).

        **Sending it is a correction, not an addition.** Brave defaults `search_lang` to
        `"en"`, so omitting it never meant "no language preference" — it meant English, on
        Arabic turns included. Setting `ar` replaces a wrong value with the right one rather
        than narrowing an open search, which is why this cannot cost the rung results the
        way a filter would.

        **Membership is checked before the value is sent, and that guard is load-bearing.**
        `search_lang` is a closed enum; Brave answers anything outside it with HTTP 422. Since
        the value reaches here from a model (§10.2's classifier), an unchecked pass-through
        would fail the rung on precisely the turns Eulen did not anticipate. Unsupported means
        omitted, which leaves Brave on the default it would have used anyway.

        `country` is deliberately not sent, though it defaults to `US`. It is a locale
        question rather than a language one — §10.5's silo is a university and a major, not
        a place — and §33.1 item 7 holds it fixed so its measurement reads as language.
        """
        if not self.available() or not query.strip():
            return ()
        params: dict[str, str | int] = {
            "q": bounded_query(query, characters=BRAVE_QUERY_CHARACTERS, words=BRAVE_QUERY_WORDS),
            "count": limit,
        }
        search_lang = _primary_subtag(language)
        if search_lang is not None and search_lang in BRAVE_SEARCH_LANGUAGES:
            params["search_lang"] = search_lang
        response = await self._client.get(
            self.ENDPOINT,
            params=params,
            headers={
                "X-Subscription-Token": self._api_key or "",
                "Accept": "application/json",
                "User-Agent": self._policy.headers["User-Agent"],
            },
            timeout=timeout,
        )
        raise_for_status(self.name, response)
        payload = response.json()
        web = payload.get("web") if isinstance(payload, dict) else None
        results = web.get("results") if isinstance(web, dict) else None
        if not isinstance(results, list):
            return ()
        return _addresses(results)

    async def aclose(self) -> None:
        """Nothing to close. The shared client's lifetime belongs to the process."""


SERVER_ERROR: Final = 500
_NEVER_SENT: Final = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx2.ConnectError,
    httpx2.ConnectTimeout,
    httpx2.PoolTimeout,
)


def _did_not_answer(error: Exception) -> bool:
    """Whether a discovery call that failed is worth making again: a timeout, a broken connection
    or a server error, and not a refusal or a request to slow down, which stand."""
    return (
        isinstance(error, ProviderError)
        and not isinstance(error, (ProviderRateLimitedError, ProviderRejectedError))
        and (error.status is None or error.status >= SERVER_ERROR)
    )


def may_have_been_billed(error: BaseException) -> bool:
    """Whether a discovery call that raised may still be on the vendor's invoice (§32.110).

    Brave's and Tavily's pages say nothing about failed searches, so one that reached the
    vendor and ended in a server error, a timeout or a broken connection is taken to have been
    billed. A refusal (`4xx`) and a request that never left ran nothing.
    """
    if isinstance(error, ProviderError):
        return error.status is not None and error.status >= SERVER_ERROR
    if isinstance(error, _NEVER_SENT):
        return False
    if isinstance(error, (TimeoutError, asyncio.CancelledError, httpx.HTTPError, httpx2.HTTPError)):
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", None)
        return not isinstance(status, int) or status >= SERVER_ERROR
    status = getattr(getattr(error, "response", None), "status_code", None)
    return isinstance(status, int) and status >= SERVER_ERROR


def _primary_subtag(language: str) -> str | None:
    """A BCP-47 language as the primary subtag a search API will take, or `None`.

    Normalises the way `text.is_arabic` already does — casefold, then cut at the first
    hyphen — so `"ar-JO"` and `"AR"` both reach a provider as the `"ar"` Brave and Tavily
    publish. One notion of "the language of this turn" across the codebase, rather than a
    second one that disagrees with the stemmer's at the margins.

    **The shape check is not defensiveness about impossible input.** `SourceRequest.language`
    carries §10.2's `detected_language` where the classifier answered, and that classifier is
    a model: the field is documented as a two-letter code, which is a description of intent
    rather than a guarantee about a generated string. Anything that is not a plain two- or
    three-letter subtag is treated as nothing detected, which is what the callers already
    handle well.
    """
    subtag = language.strip().casefold().split("-")[0]
    return subtag if _SUBTAG.fullmatch(subtag) else None


def _addresses(results: Sequence[Any]) -> tuple[str, ...]:
    """The address of each result, in the provider's order, without those that have none."""
    found: list[str] = []
    for result in results:
        url = result.get("url") if isinstance(result, dict) else None
        if isinstance(url, str) and url.strip():
            with suppress(SSRFRejectedError):
                found.append(normalise_url(url))
    return tuple(found)


class WebSearchSource:
    """§10.1.1's rung 5: discovery, then the ladder, then the boundary (§10.9, §18.2, §32.73).

    Holds the providers in discovery's order, the fetch ladder, the shared cache, the metering
    service and §32.73's pacing gate. The metering is here rather than in the descent because
    §18.2's quota is a property of *this rung* — no other source in the hierarchy draws a pool
    of its own — and putting it in the descent would make the descent know which rungs cost
    money.

    **One search, however many providers it asks** (§32.11). Discovery asks each provider in
    order and stops at the first that returns results; one that is paced out, failing or empty
    hands the search to the next. The search starts while the web-search pool has something
    left (§18.5) and is charged exactly the calls that were made, once it has ended. Each
    billed call after the first is asked for just before it is made (`SearchMeter.approve`):
    one the 31-day cost ceiling has no room for is not made, and the search stops there.
    """

    def __init__(
        self,
        *,
        providers: Sequence[WebSearch],
        ladder: FetchLadder,
        cache: WebCache,
        database: Database,
        reranker: Reranker,
        metering: CreditService,
        pacer: ProviderPacer,
        english_configuration: str,
        arabic_configuration: str,
        disabled: frozenset[str] = frozenset(),
    ) -> None:
        self._providers = tuple(providers)
        self._ladder = ladder
        self._cache = cache
        self._database = database
        self._reranker = reranker
        self._credits = metering
        self._pacer = pacer
        self._english = english_configuration
        self._arabic = arabic_configuration
        self._disabled = disabled

    @property
    def kind(self) -> SourceKind:
        return SourceKind.WEB_SEARCH

    def available(self) -> bool:
        """Whether any discovery provider is configured (§32.44).

        The student's own toggle is *not* checked here, and that separation is deliberate:
        `available()` answers "can this deployment do web search at all", which is
        configuration, while the toggle answers "may Eulen do it for this student", which is
        consent. Collapsing them would record a student's switched-off preference as
        `source_unavailable` — a claim about Eulen's plumbing rather than about their choice.

        **An operator's disabled list is checked here and not folded into the provider.** The
        four keyless academic providers report `available()` unconditionally, so before
        `DISABLED_RETRIEVAL_PROVIDERS` existed there was no configuration fact that could stop
        Eulen calling a vendor — no incident, no legal takedown, no vendor request. This is
        that fact, and it lives in the rung because §32.44 makes availability a source's own
        answer.

        **And a provider Eulen cannot price is not available** (§18.3). A student is charged
        exactly what their search cost, which needs a catalogued rate for the provider that
        bills it; without one the rung is `absent` rather than a search nobody can charge
        for.
        """
        return bool(self._usable(datetime.now(UTC)))

    def _usable(self, at: datetime) -> tuple[WebSearch, ...]:
        """The providers discovery may ask at `at`, in order: configured, not disabled, priced."""
        return tuple(
            provider
            for provider in self._providers
            if provider.available()
            and provider.name not in self._disabled
            and self._priced(provider, at)
        )

    def _priced(self, provider: WebSearch, at: datetime) -> bool:
        vendor = billed_as(provider.name)
        return vendor is None or self._credits.prices_vendor(vendor, at)

    async def search(self, request: SourceRequest) -> SourceOutcome:
        """Discover, meter, fetch, extract, rank (§10.9, §18.2, §21.4, §32.73).

        **Each provider's vendor ceiling is taken before the search is admitted for it, and its
        call runs inside that gate** (§32.11, §18.5). A call Eulen paced itself out of never reaches
        the vendor, so it has nothing to charge for, and the next provider is asked instead.
        Holding the gate open across the call is what lets a provider's `429` or rejected
        credential cool it down, because the exception passes through the gate before discovery
        moves on. Only when every provider is paced out is the rung `rate_limited`.

        **A provider with no other behind it is asked once more** if it did not answer, in what
        time is left: production has one (2026-12-31), and its single timeout was the whole web.
        """
        started = time.monotonic()
        permission = await self._permitted(request)
        if permission is not None:
            return self._not_checked(permission)

        deadline = started + request.deadline_seconds
        meter: SearchMeter | None = None
        paced_out = False
        performed = False
        passages: tuple[Passage, ...] = ()
        try:
            answered: tuple[str, ...] | None = None
            asking = list(self._usable(datetime.now(UTC)))
            for provider in asking:
                if time.monotonic() >= deadline:
                    break
                try:
                    async with self._pacer.reserve(
                        provider.name,
                        timeout_seconds=max(0.0, deadline - time.monotonic()),
                        background=request.background,
                        unanswered=request.unanswered,
                    ) as decision:
                        if not decision.allowed:
                            paced_out = True
                            logger.info(
                                "Discovery is at Eulen's own ceiling for this provider; the next "
                                "one is asked",
                                extra={
                                    "retrieval_source": self.kind.value,
                                    "provider_vendor": provider.name,
                                    "provider_refusal": (
                                        decision.refusal.value
                                        if decision.refusal is not None
                                        else ""
                                    ),
                                },
                            )
                            continue
                        if meter is None:
                            reservation = await self._reserve(request, provider)
                            if reservation is None:
                                return self._not_checked(NotCheckedReason.QUOTA_EXHAUSTED)
                            meter = SearchMeter(
                                credits=self._credits,
                                database=self._database,
                                request=request,
                                reservation=reservation,
                            )
                        if not await self._approved(meter, provider):
                            continue
                        results = await self._discover(provider, request, meter, deadline)
                except Exception as error:
                    if len(asking) == 1 and _did_not_answer(error):
                        asking.append(provider)
                    logger.warning(
                        "A web-search provider failed; the next one is asked",
                        exc_info=True,
                        extra={
                            "retrieval_source": self.kind.value,
                            "provider_vendor": provider.name,
                        },
                    )
                    continue
                answered = results
                if results:
                    break
            if meter is not None and answered is not None:
                passages = await asyncio.wait_for(
                    self._consult(request, meter, answered, deadline=deadline),
                    timeout=max(0.0, deadline - time.monotonic()),
                )
                performed = True
        except TimeoutError:
            logger.warning(
                "Web-search rung timed out; recorded as error rather than empty",
                extra={"retrieval_source": self.kind.value},
            )
        except Exception:
            logger.warning(
                "Web-search rung failed; the descent continues",
                exc_info=True,
                extra={"retrieval_source": self.kind.value},
            )
        finally:
            # §18.6: charged exactly what the search and its reads cost. A search that failed
            # after reaching a vendor was still billed, and whether the failure was Eulen's or
            # the provider's, the student is not charged for it (§20.5): it is released, and
            # what it had cost is recorded as Eulen's.
            if meter is not None:
                await self._settle(request, meter, performed=performed)

        if meter is None:
            return self._not_checked(
                NotCheckedReason.RATE_LIMITED if paced_out else NotCheckedReason.SOURCE_UNAVAILABLE
            )
        if not performed:
            return self._outcome(CapabilityState.ERROR, (), started)
        if not passages:
            return self._outcome(CapabilityState.EMPTY, (), started)
        return self._outcome(CapabilityState.OK, passages, started)

    def _not_checked(self, reason: NotCheckedReason) -> SourceOutcome:
        return SourceOutcome(
            source=self.kind, rung=0, state=CapabilityState.NOT_CHECKED, not_checked_reason=reason
        )

    def _outcome(
        self, state: CapabilityState, passages: tuple[Passage, ...], started: float
    ) -> SourceOutcome:
        return SourceOutcome(
            source=self.kind,
            rung=0,
            state=state,
            passages=passages,
            latency_ms=elapsed_ms(started, time.monotonic()),
        )

    async def _permitted(self, request: SourceRequest) -> NotCheckedReason | None:
        """Whether this source is on for the student (`accounts.web_search`, §10.9).

        A turn with no principal is not permitted: `user_id` is absent on the evaluation
        harness's own requests and on anything that is not a student's turn, and the safe
        reading of a missing principal is that nobody consented.
        """
        user_id = principal(request)
        if user_id is None:
            return NotCheckedReason.NOT_ENTITLED
        async with self._database.session() as session:
            user = await session.get(User, user_id)
            enabled = user is not None and web_search.is_on(
                user, await consent.standing(session, user_id)
            )
        return None if enabled else NotCheckedReason.NOT_ENTITLED

    async def _reserve(self, request: SourceRequest, provider: WebSearch) -> Reservation | None:
        """Admit one search against §18.2's separate pool (§18.5).

        It starts while both of the pool's windows have something left, and needs room under
        the cost ceiling for the first asked provider's discovery call at its catalogued price
        and nothing more: a fallback provider and every billed read the search goes on to make
        are asked for just before they are made (`SearchMeter`). A refusal is not an error and
        does not surface as one: the rung is skipped with `quota_exhausted` and the descent
        carries on.
        """
        user_id = principal(request)
        if user_id is None:  # pragma: no cover — a metered search always has its student
            return None
        now = datetime.now(UTC)
        async with self._database.session() as session:
            subscription = await subscriptions.resolve(session, user_id)
        admission = await self._credits.reserve(
            subscription,
            action=Action.WEB_SEARCH_CALL,
            now=now,
            room=self._discovery_credits(provider, now),
        )
        if admission.reservation is None:
            logger.info(
                "This web search was not admitted; the rung is skipped",
                extra={"retrieval_source": self.kind.value, "refusal": str(admission.refusal)},
            )
        return admission.reservation

    def _discovery_credits(self, provider: WebSearch, at: datetime) -> Decimal:
        """What one discovery call costs, in credits: one request or one basic-search credit at
        the provider's catalogued price, and nothing where the provider bills nothing."""
        vendor = billed_as(provider.name)
        return Decimal(0) if vendor is None else self._credits.vendor_credits(vendor, 1, at)

    async def _approved(self, meter: SearchMeter, provider: WebSearch) -> bool:
        """Whether the search may make one call to `provider`."""
        vendor = billed_as(provider.name)
        return vendor is None or await meter.approve(vendor, 1)

    async def _settle(self, request: SourceRequest, meter: SearchMeter, *, performed: bool) -> None:
        """Charge the search exactly, or release it (§18.5, §18.6). Either way the clearances
        its calls were given close with it: what they cost is what `meter.uses` says."""
        user_id = principal(request)
        if user_id is None:  # pragma: no cover — a metered search always has its student
            return
        try:
            async with self._database.session() as session:
                subscription = await subscriptions.resolve(session, user_id)
                if performed and meter.uses:
                    await self._credits.settle(
                        session,
                        subscription,
                        reservation=meter.reservation,
                        vendor=meter.uses,
                        at=datetime.now(UTC),
                        resolved=meter.cleared,
                    )
                else:
                    await self._credits.release(
                        session,
                        subscription,
                        reservation=meter.reservation,
                        vendor=meter.uses,
                        at=datetime.now(UTC),
                        resolved=meter.cleared,
                    )
        except Exception:
            # Metering must not fail a turn that has already run, which is the same posture
            # §25.2's cost stream takes: measuring work is not allowed to gate it.
            logger.warning(
                "Web-search reservation could not be settled",
                exc_info=True,
                extra={"retrieval_source": self.kind.value},
            )

    async def _discover(
        self, provider: WebSearch, request: SourceRequest, meter: SearchMeter, deadline: float
    ) -> tuple[str, ...]:
        """One provider's discovery call, recorded as its vendor bills it (§32.110)."""
        vendor = billed_as(provider.name)
        allowed = max(0.0, deadline - time.monotonic()) * DISCOVERY_TIMEOUT_MARGIN
        try:
            results = await asyncio.wait_for(
                provider.search(
                    request.for_the_web,
                    language=request.language,
                    limit=max(MAX_FETCHES, request.wanted),
                    timeout=allowed,
                ),
                timeout=allowed,
            )
        except BaseException as error:
            # A refusal is not an invoice. A search that reached a vendor that bills unanswered
            # calls and ended without an answer may be one, so it is on the record at its one
            # request (§32.110).
            if vendor is not None and provider.bills_unanswered and may_have_been_billed(error):
                meter.record(vendor, 1, estimated=True)
            if isinstance(error, Exception) and not isinstance(error, ProviderError):
                # A timeout or a broken connection, as the type the pacing gate counts.
                raise ProviderError(provider.name, type(error).__name__) from error
            raise
        # Recorded after the provider returns and before anything is read from the result. A
        # provider that bills a search that matched nothing exactly as one that matched ten is
        # recorded either way; one that bills only results is recorded only when it returned some.
        if vendor is not None and (results or provider.bills_unanswered):
            meter.record(vendor, 1)
        return results

    async def _consult(
        self,
        request: SourceRequest,
        meter: SearchMeter,
        results: tuple[str, ...],
        *,
        deadline: float,
    ) -> tuple[Passage, ...]:
        if not results:
            return ()

        now = datetime.now(UTC)
        documents = await self._read(
            results[:MAX_FETCHES],
            now=now,
            meter=meter,
            background=request.background,
            budget_seconds=(deadline - time.monotonic()) * READ_SHARE,
        )
        documents = await self._admissible(documents, request)
        if not documents:
            return ()

        candidates = tuple(
            ExternalCandidate(
                canonical_id=f"url:{document.url}",
                title=document.title,
                text=document.text,
                # The page's own language and not the question's, because it chooses the
                # configuration the page is indexed under for everyone (§10.7.1).
                language=dominant_language(document.text) or request.language,
                kind=DocumentKind.WEB,
                url=document.url,
            )
            for document in documents
        )
        # Best result first, each in its own transaction, so the pages written when the time runs
        # out are used and the paper rungs asked beside this one get the corpus's lock in between.
        passages = await materialise_each(
            self._database,
            candidates,
            until=deadline - min(RERANK_SECONDS, (deadline - time.monotonic()) / 2),
            disclosure=self.kind.disclosure,
            english_configuration=self._english,
            arabic_configuration=self._arabic,
            now=now,
        )
        reranked = await self._reranker.rerank(
            request.query, passages, charge=charger(self._credits, request), deadline=deadline
        )
        return tuple(reranked[: max(1, request.wanted)])

    async def _admissible(
        self, documents: tuple[boundary.ExtractedDocument, ...], request: SourceRequest
    ) -> tuple[boundary.ExtractedDocument, ...]:
        """`documents` without the pages of papers known to be retracted (§32.40).

        A page is known for a paper's by its address alone (`works.paper_at`), so a copy on a site
        that numbers it another way is not. One whose paper another source of this turn is told
        about later is left out by the descent (`PapersMet`). One the student saved is kept, and the
        descent says of it that it was retracted (§32.166).
        """
        pages = {document_identity(f"url:{page.url}"): page for page in documents}
        papers = {
            page_id: readings for page_id, page in pages.items() if (readings := paper_at(page.url))
        }
        if not papers:
            return documents
        met = request.papers
        async with self._database.session() as session:
            await candidate_ranking.look_up(session, CredibilityStore(), papers, met=met)
            await candidate_ranking.learn_saved(session, papers, request.library_of, met=met)
        retracted = met.retracted() - met.saved
        return tuple(page for page_id, page in pages.items() if page_id not in retracted)

    async def _read(
        self,
        results: Sequence[str],
        *,
        now: datetime,
        meter: SearchMeter,
        background: bool,
        budget_seconds: float,
    ) -> tuple[boundary.ExtractedDocument, ...]:
        """Cache, then ladder, then boundary — for each discovered URL (§10.10, §21.4).

        **The cache is consulted before the ladder**, which is the whole of §4.10.2's
        saving: a page another student's turn already fetched costs nothing to reuse, and the
        text it stores has already been through §21.4's pipeline. It stores no title, which is
        the page's document's, so a page whose turn ended before that was written is read again.

        **The pages that are not cached are read at the same time, and the read has its own
        deadline** (`budget_seconds`, §32.82). They used to be read one after another under the
        rung's single deadline, so three pages cost the sum of three fetches and a third page
        that ran long took the first two with it: over 284 real pages (median fetch 0.46 s,
        95th percentile 1.8 s, 0.9 s to extract at the 95th) the rung was lost outright in 6.5%
        of searches at a five-second read budget and 13% at four, and the median read phase was
        2.5 s against 1.3 s. A page still unfinished at the deadline is cancelled; the pages
        that finished are used. Results keep the provider's order, and two that lead to one page
        are one document.

        Every failure is per URL. A blocked page, an SSRF rejection, a throttled host or a
        login wall costs that result and not the rung — §10.1.1's tolerance for a missing
        source, one level down.
        """
        slots: list[boundary.ExtractedDocument | None] = [None] * len(results)
        pending: dict[asyncio.Task[boundary.ExtractedDocument | None], int] = {}
        fetched: list[int] = []
        try:
            for index, url in enumerate(results):
                stored: CorpusDocument | None = None
                async with self._database.session() as session:
                    cached = await self._cache.get(session, url, now=now)
                    if cached is not None:
                        stored = await session.get(
                            CorpusDocument, document_identity(f"url:{cached.url}")
                        )
                if cached is not None and cached.usable and stored is not None:
                    slots[index] = boundary.ExtractedDocument(
                        url=cached.url,
                        title=stored.title,
                        text=cached.text,
                        chunks=boundary.chunk_text(cached.text),
                        rung="cache",
                    )
                    continue
                if cached is not None and not cached.usable:
                    # §10.10: a page the origin recently said is gone is not served stale and not
                    # asked for again straight away. `WebCache.get` stops returning it once
                    # `GONE_TTL` has passed, and the next turn's fetch then decides.
                    continue
                task = asyncio.create_task(self._fetch(url, meter, background=background, now=now))
                pending[task] = index

            if pending:
                done, unfinished = await asyncio.wait(pending, timeout=budget_seconds)
                if unfinished:
                    logger.warning(
                        "Pages still being read at the read deadline were dropped",
                        extra={
                            "retrieval_source": self.kind.value,
                            "read_unfinished": len(unfinished),
                            "read_budget_seconds": round(budget_seconds, 2),
                        },
                    )
                    if not any(slots) and not any(task.result() for task in done):
                        # Nothing came back and something was still being read: that is a rung
                        # that did not finish, which §10.11 records as an error and not as a web
                        # with nothing on it.
                        raise TimeoutError("no page finished within the read deadline")
                for task in done:
                    document = task.result()
                    if document is not None:
                        slots[pending[task]] = document
                        fetched.append(pending[task])
        finally:
            # However the read ended, no page goes on being fetched, and paid for, after it: a
            # Stop ends this coroutine, and `asyncio.wait` leaves its tasks running.
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

        for index in sorted(fetched):
            document = slots[index]
            if document is not None:
                async with self._database.session() as session:
                    await self._cache.store(session, results[index], document, now=now)
        return tuple({page.url: page for page in slots if page is not None}.values())

    async def _fetch(
        self, url: str, meter: SearchMeter, *, background: bool, now: datetime
    ) -> boundary.ExtractedDocument | None:
        """One URL, down the ladder and through the choke point.

        Every exception class here is a different honest outcome, and none of them is worth
        raising to the caller: a wall is a page Eulen may not read, a throttle is a host Eulen
        chose not to ask, a rejection is a URL that should never have been fetched, and a
        block is a challenge that must not enter context (§21.4). All four mean this result
        contributes nothing, and the rung continues.
        """
        try:
            response = await self._ladder.fetch(url, meter=meter, background=background)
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

        if boundary.disposition(response) is boundary.Disposition.GONE:
            # The origin said the page is not there. If Eulen holds a copy, that is worth
            # withdrawing for a while (`WebCache.mark_removed`); if it does not, there is
            # nothing to withdraw and nothing is recorded — an absent page is not worth a row.
            async with self._database.session() as session:
                await self._cache.mark_removed(session, url, now=now)
            return None

        try:
            # Every page the ladder returns was read in a reader process (`FetchLadder._read`)
            # and arrives judged, so this returns at once; a response that arrives unjudged is
            # not a page, and goes no further than the gate. In a thread all the same, because
            # the gate reads up to five megabytes of markup.
            return await asyncio.to_thread(boundary.extract, response)
        except boundary.BlockedContentError as error:
            logger.info(
                "A result was a block page and will not enter context",
                extra={
                    "fetch_url": url,
                    "block_tier": error.verdict.tier.value if error.verdict.tier else None,
                },
            )
            return None
        except boundary.UnreadablePageError as error:
            logger.info(
                "A result was too large to read and will not enter context",
                extra={"fetch_url": url, "fetch_refusal": error.reason},
            )
            return None


@dataclass(slots=True)
class SearchMeter:
    """One search's billed calls, each asked for before it is made, and everything it consumed
    (§18.5, §18.6) — the `LadderMeter` the fetch ladder asks before each billed rung.

    Nothing is taken for a call before it is made. It is cleared at its bound —
    `FirecrawlClient.scrape_credit_bound` credits, `FetchLadder.browser_bound` minutes — as a
    model call is (`CreditService.open_call`), so one that is approved counts against whatever
    is asked next until the search closes. One the student's 31-day cost ceiling has no room
    for, or whose vendor account has reached its daily ceiling, is never made: the ladder
    stops beneath it. What each call consumed is recorded as it happens, so a search that
    raises halfway is still charged, or released, for exactly what it reached.
    """

    credits: CreditService
    database: Database
    request: SourceRequest
    reservation: Reservation
    uses: list[VendorUse] = field(default_factory=list)
    cleared: list[uuid.UUID] = field(default_factory=list)

    async def approve(self, vendor: Vendor, bound: int) -> bool:
        user_id = principal(self.request)
        if user_id is None:  # pragma: no cover — a metered search always has its student
            return False
        now = datetime.now(UTC)
        if await self.credits.fuse.closed(vendor.value, now):
            logger.info(
                "A billed rung's account has reached its daily spend ceiling; the ladder "
                "stops beneath it",
                extra={"provider_vendor": vendor.value},
            )
            return False
        async with self.database.session() as session:
            subscription = await subscriptions.resolve(session, user_id)
        clearance = await self.credits.open_call(
            subscription,
            reservation_id=self.reservation.id,
            bound=self.credits.vendor_credits(vendor, bound, now),
            absorbed=False,
            now=now,
        )
        if clearance.exposure is not None:
            self.cleared.append(clearance.exposure)
        if not clearance.allowed:
            logger.info(
                "The cost ceiling has no room for another billed read; the ladder stops beneath it",
                extra={"provider_vendor": vendor.value},
            )
        return clearance.allowed

    def record(self, vendor: Vendor, units: int, *, estimated: bool = False) -> None:
        if units > 0:
            self.uses.append(
                VendorUse(
                    vendor=vendor,
                    units=units,
                    purpose=Purpose.CHAT,
                    occurred_at=datetime.now(UTC),
                    step_key=uuid.uuid4().hex,
                    estimated=estimated,
                )
            )


DEEPSEEK_SEARCH_PATH: Final = "/v1/tools/search"


def build_providers(
    settings: AppSettings, *, client: httpx2.AsyncClient, policy: FetchPolicy
) -> tuple[WebSearch, ...]:
    """The configured discovery providers, in the order discovery asks them (§32.11).

    `AppSettings.web_search_providers` decides which are configured and the order. The chat
    provider's Search API is reached at the chat route's own origin, so a deployment that
    points the chat route elsewhere moves its search with it rather than splitting the two.
    """
    providers: list[WebSearch] = []
    for selected in settings.web_search_providers:
        match selected:
            case WebSearchProvider.DEEPSEEK:
                origin = httpx2.URL(settings.inference_base_url or "").copy_with(
                    path="/", query=None, fragment=None
                )
                providers.append(
                    DeepSeekSearch(
                        settings.inference_api_key,
                        endpoint=str(origin.join(DEEPSEEK_SEARCH_PATH)),
                        client=client,
                        policy=policy,
                    )
                )
            case WebSearchProvider.BRAVE:
                providers.append(
                    BraveSearch(settings.web_search_api_key, client=client, policy=policy)
                )
            case WebSearchProvider.TAVILY:
                providers.append(TavilySearch(settings.web_search_fallback_api_key, policy=policy))
    return tuple(providers)


__all__ = [
    "BRAVE_SEARCH_LANGUAGES",
    "DISCOVERY_TIMEOUT_MARGIN",
    "MAX_FETCHES",
    "BraveSearch",
    "DeepSeekSearch",
    "TavilySearch",
    "WebSearch",
    "WebSearchSource",
    "bounded_query",
    "build_providers",
]
