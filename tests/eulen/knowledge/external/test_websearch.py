"""§10.9's web-search rung: the toggle, the quota, and one protocol over three providers.

Three things this rung must get right, and each fails differently:

- **The toggle** (§4.10.1). A student who has not enabled web search is `not_checked` with
  `not_entitled` — *recorded*, so an answer that could have been better with the web says so
  rather than being quietly worse.
- **The separate quota** (§18.2). One call weighs ~31.6 credits against a ~1-credit baseline
  message and draws its *own* pool, so a spent web-search budget skips a rung and **never
  fails the turn** — the general pool paid for the turn.
- **The choke point** (§21.4). Discovery returns URLs, never content, so nothing a provider
  says can reach the model without going down the ladder and through `boundary.extract`.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import httpx2
import pytest

from config import Environment, load_settings
from config.base import WebSearchProvider
from eulen.accounts.ledger import Reservation
from eulen.knowledge.external.fetch import FetchPolicy
from eulen.knowledge.external.pacing import ProviderPacer, ProviderPolicy
from eulen.knowledge.external.providers import ProviderError
from eulen.knowledge.external.websearch import (
    BraveSearch,
    DeepSeekSearch,
    SearchMeter,
    TavilySearch,
    WebSearch,
    WebSearchSource,
    bounded_query,
    build_providers,
)
from eulen.knowledge.models import CapabilityState, NotCheckedReason
from eulen.knowledge.passages import Passage
from eulen.knowledge.sources import SourceKind, SourceOutcome, SourceRequest
from tests.eulen.knowledge.external.conftest import RecordingCredits, unpaced

POLICY = FetchPolicy(
    user_agent="Eulen/1.0 (+https://eulen.ai)", timeout_seconds=5.0, max_bytes=1_000_000
)

Handler = Callable[[httpx2.Request], httpx2.Response]


def client(handler: Handler) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


def request(**overrides: object) -> SourceRequest:
    fields: dict[str, object] = {
        "query": "recent findings on photosynthesis",
        "language": "en",
        "embedding": None,
        "wanted": 8,
        "deadline_seconds": 5.0,
        "user_id": uuid.uuid4(),
    }
    fields.update(overrides)
    return SourceRequest(**fields)  # type: ignore[arg-type]


# ----------------------------------------------------------------- one protocol ---


def test_every_provider_satisfies_the_one_interface() -> None:
    """§32.11 puts every provider behind one `WebSearch` protocol, so discovery asks each the
    same way whichever answers."""
    transport = client(lambda r: httpx2.Response(200))
    deepseek: WebSearch = DeepSeekSearch(
        "k", endpoint="https://api.deepseek.com/v1/tools/search", client=transport, policy=POLICY
    )
    brave: WebSearch = BraveSearch("k", client=transport, policy=POLICY)
    tavily: WebSearch = TavilySearch("k", policy=POLICY)

    assert [provider.name for provider in (deepseek, brave, tavily)] == [
        WebSearchProvider.DEEPSEEK.value,
        WebSearchProvider.BRAVE.value,
        WebSearchProvider.TAVILY.value,
    ]
    assert deepseek.available() and brave.available() and tavily.available()
    # The chat provider bills only a search that returned results; the fallbacks bill every one.
    assert not deepseek.bills_unanswered
    assert brave.bills_unanswered and tavily.bills_unanswered


def _settings(**update: object):  # type: ignore[no-untyped-def]
    base = load_settings(Environment.TEST).model_copy(
        update={
            "inference_provider": "deepseek",
            "inference_base_url": None,
            "inference_api_key": None,
            "web_search_api_key": None,
            "web_search_fallback_api_key": None,
        }
    )
    return base.model_copy(update=update)


def test_discovery_asks_the_chat_provider_then_brave_then_tavily() -> None:
    """The decided order (§32.11, founder 2026-12-15), each provider where it is configured."""
    settings = _settings(
        inference_base_url="https://api.deepseek.com",
        inference_api_key="chat",
        web_search_api_key="brave",
        web_search_fallback_api_key="tavily",
    )

    built = build_providers(settings, client=client(lambda r: httpx2.Response(200)), policy=POLICY)

    assert [provider.name for provider in built] == ["deepseek", "brave", "tavily"]


def test_a_chat_route_elsewhere_drops_only_the_chat_providers_search() -> None:
    settings = _settings(
        inference_provider="openrouter",
        inference_base_url="https://openrouter.ai/api/v1",
        inference_api_key="chat",
        web_search_api_key="brave",
    )

    assert settings.web_search_providers == (WebSearchProvider.BRAVE,)


def test_an_unconfigured_deployment_has_no_provider() -> None:
    assert _settings().web_search_providers == ()


async def test_the_chat_providers_search_is_reached_at_the_chat_routes_origin() -> None:
    """A base URL with a path still reaches `/v1/tools/search` on the same host, so a
    deployment that moves the chat route moves its search with it."""
    seen: list[httpx2.Request] = []

    def handler(sent: httpx2.Request) -> httpx2.Response:
        seen.append(sent)
        return httpx2.Response(200, json={"results": []})

    settings = _settings(inference_base_url="https://api.deepseek.com/v1", inference_api_key="chat")
    (provider,) = build_providers(settings, client=client(handler), policy=POLICY)
    await provider.search("photosynthesis", language="en", limit=8, timeout=5.0)

    assert str(seen[0].url) == "https://api.deepseek.com/v1/tools/search"


async def test_the_chat_providers_search_sends_a_bounded_query_and_nothing_of_the_student() -> None:
    """A query inside the documented 128 characters, a count inside 1-50, the chat credential —
    and no language filter and no `localization`, which takes the student's address."""
    import json

    seen: list[httpx2.Request] = []

    def handler(sent: httpx2.Request) -> httpx2.Response:
        seen.append(sent)
        return httpx2.Response(
            200,
            json={
                "results": [
                    {"url": "https://example.org/a", "title": "A", "snippet": "s", "content": "x"},
                    {"title": "no url"},
                ]
            },
        )

    provider = DeepSeekSearch(
        "chat",
        endpoint="https://api.deepseek.com/v1/tools/search",
        client=client(handler),
        policy=POLICY,
    )
    query = " ".join(["photosynthesis"] * 40)
    results = await provider.search(query, language="ar", limit=80, timeout=5.0)

    body = json.loads(seen[0].content)
    assert set(body) == {"query", "count"}
    assert 0 < len(body["query"]) <= 128 and query.startswith(body["query"])
    assert body["count"] == 50
    assert seen[0].headers["Authorization"] == "Bearer chat"
    assert results == ("https://example.org/a",)


async def test_the_chat_providers_refusal_carries_its_status() -> None:
    provider = DeepSeekSearch(
        "chat",
        endpoint="https://api.deepseek.com/v1/tools/search",
        client=client(lambda r: httpx2.Response(429, json={"error": {"message": "busy"}})),
        policy=POLICY,
    )

    with pytest.raises(ProviderError) as raised:
        await provider.search("photosynthesis", language="en", limit=8, timeout=5.0)

    assert raised.value.status == 429


async def test_a_search_returns_addresses_and_nothing_a_provider_says_of_them() -> None:
    """**The separation §32.60 depends on.** Text that came with an address would be a second route
    into the model, one that never passed §21.4's choke point."""
    payload = {
        "web": {
            "results": [
                {
                    "url": "https://example.org/a?x=1",
                    "title": "A page",
                    "description": "A snippet.",
                },
                {"title": "no url"},
            ]
        }
    }
    provider = BraveSearch(
        "k", client=client(lambda r: httpx2.Response(200, json=payload)), policy=POLICY
    )

    results = await provider.search("photosynthesis", language="en", limit=5, timeout=1.0)

    assert results == ("https://example.org/a?x=1",)


async def test_brave_sends_its_subscription_token_and_eulens_identity() -> None:
    """§21.4's honest identification applies to an API exactly as it applies to a page
    fetch."""
    seen: dict[str, str] = {}

    def handler(request_: httpx2.Request) -> httpx2.Response:
        seen.update({k.lower(): v for k, v in request_.headers.items()})
        return httpx2.Response(200, json={"web": {"results": []}})

    await BraveSearch("token-abc", client=client(handler), policy=POLICY).search(
        "x", language="en", limit=5, timeout=1.0
    )

    assert seen["x-subscription-token"] == "token-abc"
    assert "Eulen" in seen["user-agent"]


async def test_a_brave_http_error_is_typed_and_carries_no_body() -> None:
    provider = BraveSearch(
        "k",
        client=client(lambda r: httpx2.Response(500, text="secret internal detail")),
        policy=POLICY,
    )

    with pytest.raises(ProviderError) as raised:
        await provider.search("x", language="en", limit=5, timeout=1.0)

    assert "secret" not in str(raised.value)


async def test_an_unconfigured_provider_searches_nothing() -> None:
    assert (
        await TavilySearch(None, policy=POLICY).search("x", language="en", limit=5, timeout=1.0)
        == ()
    )
    assert (
        await BraveSearch(
            None, client=client(lambda r: httpx2.Response(200)), policy=POLICY
        ).search("x", language="en", limit=5, timeout=1.0)
        == ()
    )


async def test_a_tavily_client_is_closed_cleanly_when_never_built() -> None:
    """The SDK client is built lazily, so an unconfigured deployment never constructs one and
    shutdown must not assume it did."""
    provider = TavilySearch(None, policy=POLICY)

    await provider.aclose()


def test_tavily_is_not_handed_the_shared_client() -> None:
    """**A credential-scoping requirement, not a style choice.**

    `AsyncTavilyClient` writes its `Authorization` header into whatever client it is handed
    and sets that client's `base_url`. Handing it the shared `httpx2` client would put Eulen's
    Tavily credential on every request the backend makes to every other host (§21.1), and its
    `except httpx.TimeoutException` handlers would stop firing besides, because
    `httpx2.TimeoutException` is a different class.

    Asserted against the constructor's shape: `TavilySearch` takes no client at all.
    """
    import inspect

    parameters = set(inspect.signature(TavilySearch.__init__).parameters)

    assert parameters == {"self", "api_key", "policy"}
    assert "client" in set(inspect.signature(BraveSearch.__init__).parameters)


# ---------------------------------------------------------- the turn's language ---


def params_of(url: httpx2.URL) -> dict[str, str]:
    return dict(url.params)


async def test_brave_is_told_the_turn_is_arabic() -> None:
    """§22.1's equal-languages standard, at the one call that can act on it.

    §10.2 detects the language of every turn and this is the only outbound call in the rung
    that can use it. Brave publishes `search_lang`, so an Arabic turn says `ar`.
    """
    seen: dict[str, str] = {}

    def handler(request_: httpx2.Request) -> httpx2.Response:
        seen.update(params_of(request_.url))
        return httpx2.Response(200, json={"web": {"results": []}})

    await BraveSearch("k", client=client(handler), policy=POLICY).search(
        "التمثيل الضوئي", language="ar", limit=5, timeout=1.0
    )

    assert seen["search_lang"] == "ar"


@pytest.mark.parametrize(
    "query",
    [
        " ".join(["التمثيل الضوئي"] * 120),
        " ".join(["photosynthesis"] * 120),
        "x" * 900,
    ],
    ids=["arabic-words", "english-words", "one-long-token"],
)
async def test_a_long_turn_reaches_brave_inside_its_documented_query_bound(query: str) -> None:
    """A pasted paragraph is a real turn; Brave accepts at most 400 characters and 50 words."""
    seen: dict[str, str] = {}

    def handler(request_: httpx2.Request) -> httpx2.Response:
        seen.update(params_of(request_.url))
        return httpx2.Response(200, json={"web": {"results": []}})

    await BraveSearch("k", client=client(handler), policy=POLICY).search(
        query, language="ar", limit=5, timeout=1.0
    )

    sent = seen["q"]
    assert 0 < len(sent) <= 400
    assert len(sent.split()) <= 50
    assert query.startswith(sent)


def test_a_query_inside_the_bound_is_sent_whole() -> None:
    assert (
        bounded_query("  how does   photosynthesis work ", characters=400, words=50)
        == "how does photosynthesis work"
    )


async def test_omitting_search_lang_was_never_neutral_for_brave() -> None:
    """**Why this change is a correction rather than an addition.**

    Brave defaults `search_lang` to `en`, so the previous behaviour — sending only `q` and
    `count` — searched every Arabic turn under an explicit English preference. The constant
    is asserted against Brave's published vocabulary so the fix cannot be read as tuning.
    """
    from eulen.knowledge.external.websearch import BRAVE_SEARCH_LANGUAGES

    assert "ar" in BRAVE_SEARCH_LANGUAGES
    assert "en" in BRAVE_SEARCH_LANGUAGES


async def test_brave_is_not_sent_a_language_it_would_reject() -> None:
    """**A guard against turning a working rung into a failed one.**

    `search_lang` is a closed enum and Brave answers anything outside it with HTTP 422. The
    value arrives from §10.2's classifier — a model — so an unchecked pass-through would fail
    the rung on exactly the turns nobody anticipated. `ja` is the sharp case: it is the correct
    ISO 639-1 code for Japanese and Brave spells that language `jp`, so a correct code is still
    not a member.
    """
    seen: dict[str, str] = {}

    def handler(request_: httpx2.Request) -> httpx2.Response:
        seen.update(params_of(request_.url))
        return httpx2.Response(200, json={"web": {"results": []}})

    for unsupported in ("ja", "zh", "klingon", ""):
        seen.clear()
        await BraveSearch("k", client=client(handler), policy=POLICY).search(
            "x", language=unsupported, limit=5, timeout=1.0
        )
        assert "search_lang" not in seen, unsupported


async def test_a_region_qualified_language_reaches_brave_as_its_primary_subtag() -> None:
    """One notion of "the language of this turn" across the codebase.

    `text.is_arabic` already normalises by casefolding and cutting at the first hyphen, so a
    Jordanian Arabic turn and a bare `ar` must not reach a provider as two different things.
    """
    seen: dict[str, str] = {}

    def handler(request_: httpx2.Request) -> httpx2.Response:
        seen.update(params_of(request_.url))
        return httpx2.Response(200, json={"web": {"results": []}})

    await BraveSearch("k", client=client(handler), policy=POLICY).search(
        "x", language="AR-JO", limit=5, timeout=1.0
    )

    assert seen["search_lang"] == "ar"


async def test_tavily_boosts_the_language_and_never_filters_by_it() -> None:
    """**The distinction the whole design turns on** (§10.11).

    Tavily splits one value across two parameters: `language` *"only boosts matching-language
    results in ranking"*, while `filter_by_language` *"strictly filter[s] out search results
    that don't match"*. The strict form is what turns a thin Arabic result set into an `empty`
    rung — a claim that nothing on the web matched, made because Eulen narrowed the search.
    So `language` is sent and `filter_by_language` never is.
    """
    seen: dict[str, object] = {}

    class RecordingClient:
        async def search(self, **kwargs: object) -> dict[str, object]:
            seen.update(kwargs)
            return {"results": []}

    provider = TavilySearch("k", policy=POLICY)
    provider._client = RecordingClient()

    await provider.search("التمثيل الضوئي", language="ar", limit=5, timeout=1.0)

    assert seen["language"] == "ar"
    assert "filter_by_language" not in seen


async def test_tavily_is_handed_nothing_when_nothing_usable_was_detected() -> None:
    """An unusable language leaves Tavily on its own default rather than inventing one.

    `None` reaches the SDK, which drops `None` entries when it builds the request body
    (`tavily/async_tavily.py` filters the payload before posting), so the call goes out
    exactly as it did before this parameter existed.
    """
    seen: dict[str, object] = {}

    class RecordingClient:
        async def search(self, **kwargs: object) -> dict[str, object]:
            seen.update(kwargs)
            return {"results": []}

    provider = TavilySearch("k", policy=POLICY)
    provider._client = RecordingClient()

    await provider.search("x", language="", limit=5, timeout=1.0)

    assert seen["language"] is None


# ------------------------------------------------------- the toggle and the quota ---


@dataclass
class StubSearch:
    """A discovery provider that answers however a test needs it to."""

    results: tuple[str, ...] = ()
    is_available: bool = True
    calls: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    vendor: str = "stub"
    raises: BaseException | None = None

    @property
    def name(self) -> str:
        return self.vendor

    @property
    def bills_unanswered(self) -> bool:
        return self.vendor != "deepseek"

    def available(self) -> bool:
        return self.is_available

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[str, ...]:
        self.calls.append(query)
        self.languages.append(language)
        if self.raises is not None:
            raise self.raises
        return self.results

    async def aclose(self) -> None:
        return None


async def test_the_rung_hands_the_provider_the_turns_language() -> None:
    """**The seam the language was actually being dropped at.**

    `SourceRequest` has carried the turn's language down the whole descent all along; what
    was missing was the last hop, from the rung into the provider. Asserted against
    `_consult` because that is where the hop happens, and a provider returning nothing lets
    it be asserted without Postgres — the rung's end-to-end path is covered by
    `test_websearch_rung.py`, which needs both real services.
    """
    provider = StubSearch()
    source = WebSearchSource(
        providers=(provider,),
        ladder=None,  # type: ignore[arg-type]
        cache=None,  # type: ignore[arg-type]
        database=None,  # type: ignore[arg-type]
        reranker=None,  # type: ignore[arg-type]
        metering=RecordingCredits().as_service(),
        pacer=unpaced(),
        english_configuration="english",
        arabic_configuration="arabic",
    )

    # The uses collected for the settlement are this test's concern elsewhere
    # (`test_vendor_attribution.py`); this asserts the language hop.
    from tests.eulen.knowledge.external.test_vendor_attribution import _meter

    arabic = request(language="ar")
    assert await source._discover(provider, arabic, _meter(arabic), time.monotonic() + 30) == ()
    assert provider.languages == ["ar"]


# ----------------------------------------------------------------- the provider chain ---


class _Chained(WebSearchSource):
    """A rung whose database-backed steps record what they were given instead.

    The consent read, the admission, each call's clearance and the settlement each need
    Postgres; what this file asserts is the order discovery asks in and what it charges.
    """

    reserved: list[str]
    approved: list[str]
    settled: list[tuple[list[str], bool]]
    consulted: tuple[str, ...] | None

    async def _permitted(self, request: SourceRequest) -> NotCheckedReason | None:
        return None

    async def _reserve(self, request: SourceRequest, provider: WebSearch) -> Reservation | None:
        self.reserved.append(provider.name)
        return cast("Reservation", object())

    async def _approved(self, meter: SearchMeter, provider: WebSearch) -> bool:
        self.approved.append(provider.name)
        return True

    async def _settle(self, request: SourceRequest, meter: SearchMeter, *, performed: bool) -> None:
        self.settled.append(([use.vendor.value for use in meter.uses], performed))

    async def _consult(
        self,
        request: SourceRequest,
        meter: SearchMeter,
        results: tuple[str, ...],
        *,
        deadline: float,
    ) -> tuple[Passage, ...]:
        self.consulted = results
        return ()


def _chain(*providers: WebSearch, pacer: ProviderPacer | None = None) -> _Chained:
    from eulen.knowledge.external.pacing import POLICIES

    policies = dict(POLICIES) | {
        provider.name: ProviderPolicy(vendor=provider.name, rate_per_second=10.0, burst=10)
        for provider in providers
        if provider.name not in POLICIES
    }
    source = _Chained(
        providers=providers,
        ladder=None,  # type: ignore[arg-type]
        cache=None,  # type: ignore[arg-type]
        database=None,  # type: ignore[arg-type]
        reranker=None,  # type: ignore[arg-type]
        metering=RecordingCredits().as_service(),
        pacer=pacer if pacer is not None else unpaced(policies=policies),
        english_configuration="english",
        arabic_configuration="arabic",
    )
    source.reserved, source.approved, source.settled, source.consulted = [], [], [], None
    return source


HIT = ("https://example.org/a",)


async def test_the_first_provider_that_answers_ends_discovery() -> None:
    first = StubSearch(vendor="deepseek", results=HIT)
    second = StubSearch(vendor="brave", results=HIT)
    source = _chain(first, second)

    await source.search(request())

    assert first.calls and not second.calls
    assert source.reserved == ["deepseek"] and source.approved == ["deepseek"]
    assert source.settled == [(["deepseek"], True)]


async def test_a_failing_provider_hands_the_search_to_the_next_and_both_are_accounted() -> None:
    """A server error at the first provider is no answer, so the next is asked, cleared
    first as every call is. The failed call is recorded only where its vendor may have billed
    it."""
    first = StubSearch(vendor="brave", raises=ProviderError("brave", "HTTP 503", status=503))
    second = StubSearch(vendor="tavily", results=HIT)
    source = _chain(first, second)

    outcome = await source.search(request())

    assert first.calls and second.calls
    assert source.reserved == ["brave"] and source.approved == ["brave", "tavily"]
    assert source.settled == [(["brave", "tavily"], True)]
    assert source.consulted == HIT
    assert outcome.state is CapabilityState.EMPTY  # the stubbed consult read nothing


async def test_an_empty_answer_hands_the_search_to_the_next_provider() -> None:
    """The chat provider's empty search costs nothing and is not the web's last word."""
    first = StubSearch(vendor="deepseek")
    second = StubSearch(vendor="brave", results=HIT)
    source = _chain(first, second)

    await source.search(request())

    assert first.calls and second.calls
    assert source.settled == [(["brave"], True)]
    assert source.consulted == HIT


async def test_every_provider_empty_is_an_empty_rung() -> None:
    source = _chain(StubSearch(vendor="deepseek"), StubSearch(vendor="brave"))

    outcome = await source.search(request())

    assert outcome.state is CapabilityState.EMPTY
    assert source.settled == [(["brave"], True)]


async def test_every_provider_failing_is_an_error_and_nothing_is_charged() -> None:
    source = _chain(
        StubSearch(vendor="deepseek", raises=ProviderError("deepseek", "HTTP 500", status=500)),
        StubSearch(vendor="brave", raises=ConnectionError("refused")),
    )

    outcome = await source.search(request())

    assert outcome.state is CapabilityState.ERROR
    assert source.settled == [([], False)]


@pytest.mark.parametrize("vendor", ["deepseek", "brave", "tavily"])
@pytest.mark.parametrize(
    ("answer", "read_as"),
    [(429, "signal"), (401, "rejected"), (500, "failure"), (None, "failure")],
    ids=["rate-limited", "refused-key", "server-error", "no-answer"],
)
async def test_the_pacing_gate_reads_a_failed_search_as_the_vendors_own(
    vendor: str, answer: int | None, read_as: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate cools a vendor down for `ProviderError` and its kin alone (§32.73), so a client
    that raised anything else would have the vendor that refused it asked again every turn. The
    one that did not answer is asked twice (§32.161), and that is one failure to everybody else."""
    import httpx
    from tavily import AsyncTavilyClient

    def respond(_request: Any) -> Any:
        library = httpx if vendor == "tavily" else httpx2
        if answer is None:
            raise library.ReadTimeout("no answer")
        return library.Response(answer, json={"detail": {"error": "refused"}})

    provider: WebSearch
    if vendor == "deepseek":
        provider = DeepSeekSearch(
            "k", endpoint="https://api.deepseek.com/x", client=client(respond), policy=POLICY
        )
    elif vendor == "brave":
        provider = BraveSearch("k", client=client(respond), policy=POLICY)
    else:
        provider = TavilySearch("k", policy=POLICY)
        transport = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        provider._client = AsyncTavilyClient("k", client=transport)

    reported: list[tuple[str, str]] = []

    async def report(policy: ProviderPolicy, outcome: str, **_: object) -> None:
        reported.append((policy.vendor, outcome))

    pacer = unpaced()
    monkeypatch.setattr(pacer, "_report", report)

    outcome = await _chain(provider, pacer=pacer).search(request())

    assert outcome.state is CapabilityState.ERROR
    assert reported == [
        (vendor, read_as),
        *([(vendor, "cancelled")] if read_as == "failure" else []),
    ]


async def test_a_provider_paced_out_is_skipped_before_anything_is_held_for_it() -> None:
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from eulen.knowledge.external.pacing import PacingDecision

    class RefusesDeepSeek:
        def reserve(self, vendor: str, **_: object) -> object:
            @asynccontextmanager
            async def decided() -> AsyncIterator[PacingDecision]:
                yield PacingDecision(allowed=vendor != "deepseek")

            return decided()

    first = StubSearch(vendor="deepseek", results=HIT)
    second = StubSearch(vendor="brave", results=HIT)
    source = _chain(first, second, pacer=cast("ProviderPacer", RefusesDeepSeek()))

    await source.search(request())

    assert not first.calls and second.calls
    assert source.reserved == ["brave"] and source.approved == ["brave"]


async def test_every_provider_paced_out_is_rate_limited_and_nothing_is_admitted() -> None:
    from tests.eulen.knowledge.external.test_papers import _AlwaysRefusesPacer

    source = _chain(
        StubSearch(vendor="deepseek"),
        StubSearch(vendor="brave"),
        pacer=cast("ProviderPacer", _AlwaysRefusesPacer()),
    )

    outcome = await source.search(request())

    assert outcome.state is CapabilityState.NOT_CHECKED
    assert outcome.not_checked_reason is NotCheckedReason.RATE_LIMITED
    assert source.reserved == [] and source.settled == []


def test_the_rung_reports_its_own_kind_and_disclosure() -> None:
    """§22.4's rule as the string the model reads: a general web page is never presented as
    an academic source, including when Eulen falls back to the web for an Arabic query because
    the academic path returned nothing (§10.7.2)."""
    assert SourceKind.WEB_SEARCH.disclosure == "a general web page, not an academic source"


def test_a_disabled_toggle_is_recorded_rather_than_omitted() -> None:
    """§10.11: a rung the student switched off is `not_checked` with `not_entitled`.

    Recorded rather than absent, so an answer that could have been better with web search says
    so instead of being quietly worse.
    """
    assert NotCheckedReason.NOT_ENTITLED.value == "not_entitled"


def test_a_spent_quota_has_its_own_reason() -> None:
    """**§10.11's discipline applied to metering.**

    "Your plan does not include this" and "your plan includes this and you have used this
    window's allowance" are two different truths with two different remedies — an upgrade, or
    a wait or an overage purchase (§18.7). Collapsing them would tell a paying student their
    plan lacks something it has.
    """
    values = {reason.value for reason in NotCheckedReason}

    assert {"not_entitled", "quota_exhausted"} <= values
    assert len(values) == len(NotCheckedReason)


def test_a_self_imposed_pace_has_its_own_reason() -> None:
    """**§10.11's distinction, one layer out from metering.**

    §32.11's provider ceiling is a third truth: not the student's allowance
    (`quota_exhausted`), not a source this deployment cannot reach (`source_unavailable`), but
    a promise Eulen made to a vendor that it expects to clear within seconds. `error` would
    blame a vendor that was never called, and `empty` would claim the web had nothing when
    Eulen never looked.
    """
    assert NotCheckedReason.RATE_LIMITED.value == "rate_limited"


def test_a_skipped_rung_is_not_a_failed_turn() -> None:
    """The general pool paid for the turn; this pool paid for one optional source.

    §10.1.1's descent continues past a rung it could not afford exactly as it continues past
    one that was unavailable — so a spent quota is a `not_checked` **reason**, and there is no
    capability state named for it. `SourceOutcome` refuses the other pairing: a reason on any
    state but `not_checked` fails at construction.
    """
    assert "quota_exhausted" not in {state.value for state in CapabilityState}

    with pytest.raises(ValueError):
        SourceOutcome(
            source=SourceKind.WEB_SEARCH,
            rung=5,
            state=CapabilityState.ERROR,
            not_checked_reason=NotCheckedReason.QUOTA_EXHAUSTED,
        )


def test_web_search_draws_its_own_pool() -> None:
    """§18.2's two pools, asserted where the mapping actually lives.

    The UI shows two independent budgets *"so a student who is out of web search but not out
    of messages is never told they are out"*, and that is only true if the action maps to the
    separate pool.
    """
    from eulen.accounts.metering import ACTION_POOL, Action, Pool

    assert ACTION_POOL[Action.WEB_SEARCH_CALL] is Pool.WEB_SEARCH
    assert ACTION_POOL[Action.REASONING_MESSAGE] is Pool.GENERAL


def test_web_search_is_on_every_tier() -> None:
    """The differentiation is the quota, not a gate (`EULEN_UX_BLUEPRINT.md` §10.2).

    A tier gate here would refuse a capability every plan carries — which is why the
    preferences route checks nothing for this toggle.
    """
    from eulen.accounts.entitlements import MATRIX, permits
    from eulen.accounts.metering import Action

    assert all(permits(row, Action.WEB_SEARCH_CALL) for row in MATRIX.values())


def test_a_search_result_url_is_normalised_on_the_way_in() -> None:
    """So a page reached twice under two spellings is one cache entry (§10.10)."""
    from eulen.knowledge.external.websearch import _addresses

    assert _addresses([{"url": "HTTPS://Example.COM:443/a#frag"}]) == ("https://example.com/a",)


# ------------------------------------------------------ what a provider hands back ---


@pytest.mark.parametrize(
    "payload",
    [[], {"web": []}, {"web": {"results": {}}}],
    ids=["not-an-object", "web-not-an-object", "results-not-a-list"],
)
async def test_a_brave_answer_of_the_wrong_shape_is_no_results(payload: object) -> None:
    provider = BraveSearch(
        "k", client=client(lambda r: httpx2.Response(200, json=payload)), policy=POLICY
    )

    assert await provider.search("q", language="en", limit=5, timeout=1.0) == ()


async def test_a_result_without_an_address_that_can_be_read_is_skipped() -> None:
    payload = {
        "web": {
            "results": [
                "a bare string",
                {"url": "   ", "title": "blank"},
                {"url": "https://[::1/p", "title": "malformed"},
                {"url": "https://example.org/kept", "title": "Kept"},
            ]
        }
    }
    provider = BraveSearch(
        "k", client=client(lambda r: httpx2.Response(200, json=payload)), policy=POLICY
    )

    results = await provider.search("q", language="en", limit=5, timeout=1.0)

    assert results == ("https://example.org/kept",)


@pytest.mark.parametrize("payload", [["a list"], {"results": "not a list"}])
async def test_a_tavily_answer_of_the_wrong_shape_is_no_results(payload: object) -> None:
    class RecordingClient:
        async def search(self, **_kwargs: object) -> object:
            return payload

    provider = TavilySearch("k", policy=POLICY)
    provider._client = RecordingClient()

    assert await provider.search("q", language="en", limit=5, timeout=1.0) == ()


async def test_a_built_tavily_client_releases_its_pool_on_close() -> None:
    """The SDK client is built lazily on first use, over a pool this provider owns — so
    closing the provider closes that pool and forgets the client."""
    provider = TavilySearch("k", policy=POLICY)
    built = provider._resolve()
    transport = provider._transport

    assert built is provider._resolve()
    assert transport is not None

    await provider.aclose()

    assert transport.is_closed
    assert provider._client is None
