"""§10.9's web-search rung: the toggle, the quota, and one protocol over two providers.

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

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx2
import pytest

from config.base import WebSearchProvider
from eulen.knowledge.external.fetch import FetchPolicy
from eulen.knowledge.external.websearch import (
    BraveSearch,
    SearchResult,
    TavilySearch,
    WebSearch,
    WebSearchError,
    build_provider,
)
from eulen.knowledge.models import CapabilityState, NotCheckedReason
from eulen.knowledge.sources import SourceKind, SourceOutcome, SourceRequest

POLICY = FetchPolicy(
    user_agent="EulenBot/1.0 (+https://eulen.ai/bot)", timeout_seconds=5.0, max_bytes=1_000_000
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


def test_both_providers_satisfy_the_one_interface() -> None:
    """§32.11 puts both behind one `WebSearch` protocol so the choice is a configuration
    value — which is what lets §33.1 item 7's bilingual evaluation compare them at all."""
    tavily: WebSearch = TavilySearch("k", policy=POLICY)
    brave: WebSearch = BraveSearch(
        "k", client=client(lambda r: httpx2.Response(200)), policy=POLICY
    )

    assert tavily.name == WebSearchProvider.TAVILY.value
    assert brave.name == WebSearchProvider.BRAVE.value
    assert tavily.available() and brave.available()


def test_tavily_is_the_default_provider() -> None:
    """§32.11 makes Tavily primary: 180 ms published p50 and structured, LLM-shaped output."""
    built = build_provider(
        None, api_key="k", client=client(lambda r: httpx2.Response(200)), policy=POLICY
    )

    assert built.name == WebSearchProvider.TAVILY.value


def test_selecting_brave_returns_brave() -> None:
    built = build_provider(
        WebSearchProvider.BRAVE,
        api_key="k",
        client=client(lambda r: httpx2.Response(200)),
        policy=POLICY,
    )

    assert built.name == WebSearchProvider.BRAVE.value


def test_an_unconfigured_provider_is_a_real_object_that_says_no() -> None:
    """A `None` the caller has to branch on is how a stage gets skipped somewhere and not
    somewhere else — the same shape `rerank.build` avoids."""
    built = build_provider(
        None, api_key=None, client=client(lambda r: httpx2.Response(200)), policy=POLICY
    )

    assert not built.available()


async def test_brave_maps_its_results(monkeypatch: pytest.MonkeyPatch) -> None:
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

    results = await provider.search("photosynthesis", limit=5, timeout=1.0)

    assert results == (
        SearchResult(url="https://example.org/a?x=1", title="A page", snippet="A snippet."),
    )


async def test_brave_sends_its_subscription_token_and_eulens_identity() -> None:
    """§21.4's honest identification applies to an API exactly as it applies to a page
    fetch."""
    seen: dict[str, str] = {}

    def handler(request_: httpx2.Request) -> httpx2.Response:
        seen.update({k.lower(): v for k, v in request_.headers.items()})
        return httpx2.Response(200, json={"web": {"results": []}})

    await BraveSearch("token-abc", client=client(handler), policy=POLICY).search(
        "x", limit=5, timeout=1.0
    )

    assert seen["x-subscription-token"] == "token-abc"
    assert "EulenBot" in seen["user-agent"]


async def test_a_brave_http_error_is_typed_and_carries_no_body() -> None:
    provider = BraveSearch(
        "k",
        client=client(lambda r: httpx2.Response(500, text="secret internal detail")),
        policy=POLICY,
    )

    with pytest.raises(WebSearchError) as raised:
        await provider.search("x", limit=5, timeout=1.0)

    assert "secret" not in str(raised.value)


async def test_an_unconfigured_provider_searches_nothing() -> None:
    assert await TavilySearch(None, policy=POLICY).search("x", limit=5, timeout=1.0) == ()
    assert (
        await BraveSearch(
            None, client=client(lambda r: httpx2.Response(200)), policy=POLICY
        ).search("x", limit=5, timeout=1.0)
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


# ------------------------------------------------------- the toggle and the quota ---


@dataclass
class StubSearch:
    """A discovery provider that answers however a test needs it to."""

    results: tuple[SearchResult, ...] = ()
    is_available: bool = True
    calls: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return "stub"

    def available(self) -> bool:
        return self.is_available

    async def search(self, query: str, *, limit: int, timeout: float) -> tuple[SearchResult, ...]:
        self.calls.append(query)
        return self.results

    async def aclose(self) -> None:
        return None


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
    assert ACTION_POOL[Action.LOW_REASONING_MESSAGE] is Pool.GENERAL


def test_web_search_is_on_every_tier() -> None:
    """The differentiation is the quota, not a gate (`EULEN_UX_BLUEPRINT.md` §10.2).

    A tier gate here would refuse a capability every plan carries — which is why the
    preferences route checks nothing for this toggle.
    """
    from eulen.accounts.entitlements import MATRIX, permits
    from eulen.accounts.metering import Action

    assert all(permits(row, Action.WEB_SEARCH_CALL) for row in MATRIX.values())


def test_discovery_returns_urls_rather_than_content() -> None:
    """**The separation §32.60 depends on.**

    A provider that returned page content would be a second route into the model that never
    passed §21.4's choke point. `SearchResult` carries a URL, a title and a snippet — and the
    snippet is provider chrome that the rung never grounds on.
    """
    fields = set(SearchResult.__dataclass_fields__)

    assert fields == {"url", "title", "snippet"}
    assert not hasattr(SearchResult("https://x.test/"), "text")


def test_a_search_result_url_is_normalised_on_the_way_in() -> None:
    """So a page reached twice under two spellings is one cache entry (§10.10)."""
    from eulen.knowledge.external.websearch import _as_results

    results = _as_results(
        [{"url": "HTTPS://Example.COM:443/a#frag", "title": "t", "description": "d"}],
        url_key="url",
        title_key="title",
        snippet_key="description",
    )

    assert results[0].url == "https://example.com/a"
