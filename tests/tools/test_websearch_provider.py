"""§33.1 item 7's web-search comparison harness, run end to end without the network.

Discovery is Brave's real client over recorded responses; the shared pipeline is the real
`FetchLadder` and `boundary.extract`, with only the ladder's first rung scripted (the same
seam `test_fetch.py` uses) and DNS answered in-process. What these hold is the harness: both
arms asked, the language sent only in arm B, retries bounded and a credential refusal not
retried, every URL read once and judged by the shared pipeline, the raw evidence written with
hashed URLs only, and `--provider-rps` capping the production ceiling rather than being
ignored.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest

from config.base import AppSettings
from eulen.knowledge.external.boundary import RawResponse
from eulen.knowledge.external.fetch import FetchLadder, ThrottledError
from eulen.knowledge.external.websearch import SearchResult
from tests.tools.recorded import RecordedWeb, install
from tools import websearch_provider as harness
from tools.paper_retrieval_comparison import mcnemar, paired, percentile
from tools.spend import recorder

ENGLISH_PAGE = (
    "<html><body><article><p>"
    + "Photosynthesis converts light energy into chemical energy in chloroplasts. " * 20
    + "</p></article></body></html>"
)
ARABIC_PAGE = (
    '<html lang="ar"><body><article><p>'
    + "البناء الضوئي عملية تحول فيها النباتات الطاقة الضوئية إلى طاقة كيميائية. " * 20
    + "</p></article></body></html>"
)
SHORT_ARABIC_PAGE = '<html lang="ar"><body><article><p>نص قصير</p></article></body></html>'


class ScriptedRung:
    """The ladder's first rung, answering by host."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def fetch(self, pinned: Any) -> RawResponse:
        self.seen.append(pinned.url)
        host = pinned.url.split("/")[2]
        if host == "raises.example":
            raise ConnectionResetError("reset")
        body, status = {
            "english.example": (ENGLISH_PAGE, 200),
            "arabic.example": (ARABIC_PAGE, 200),
            "short.example": (SHORT_ARABIC_PAGE, 200),
            "gone.example": ("", 404),
            "empty.example": ("<html><body></body></html>", 200),
        }[host]
        return RawResponse(url=pinned.url, status=status, headers={}, body=body, rung="impersonate")


def _brave(web: RecordedWeb, *, refuse_after: int | None = None) -> RecordedWeb:
    answered = 0

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal answered
        answered += 1
        assert request.headers["X-Subscription-Token"] == "brave-recorded"
        if refuse_after is not None and answered > refuse_after:
            return httpx2.Response(401)
        arabic = "search_lang" in request.url.params and request.url.params["search_lang"] == "ar"
        hosts = (
            ["arabic.example", "short.example", "english.example"]
            if arabic
            else ["english.example", "gone.example", "raises.example", "empty.example"]
        )
        return httpx2.Response(
            200,
            json={
                "web": {
                    "results": [
                        {"url": f"https://{host}/{request.url.params['q'][:3]}", "title": host}
                        for host in hosts
                    ]
                }
            },
        )

    web.extra["api.search.brave.com"] = respond
    return web


@pytest.fixture
def isolated(
    settings: AppSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[AppSettings, ScriptedRung]:
    configured = settings.model_copy(
        update={
            "eval_brave_api_key": "brave-recorded",
            "eval_tavily_api_key": None,
            "fetch_host_requests_per_minute": 60_000,
            "redis_url": None,
        }
    )
    monkeypatch.setattr(harness, "load_settings", lambda environment: configured)
    monkeypatch.setattr(harness, "RAW", tmp_path / "raw.jsonl")
    monkeypatch.setattr(harness, "REPORT", tmp_path / "report.json")
    rung = ScriptedRung()

    def ladder(**parts: Any) -> FetchLadder:
        built = FetchLadder(**parts, resolver=lambda host, port: ("93.184.216.34",))
        built._impersonating = rung  # type: ignore[assignment]
        return built

    monkeypatch.setattr(harness, "FetchLadder", ladder)

    async def no_wait(_seconds: float) -> None:
        """Backoff and pacing are real; the test need not sit through them."""

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    return configured, rung


def test_both_arms_are_measured_through_the_shared_pipeline(
    isolated: tuple[AppSettings, ScriptedRung], monkeypatch: pytest.MonkeyPatch
) -> None:
    _settings, rung = isolated
    web = _brave(RecordedWeb())
    install(monkeypatch, web)

    assert harness.main(["--limit-queries", "1", "--provider-rps", "0.5"]) == 0

    brave = [r for r in web.requests if r.url.host == "api.search.brave.com"]
    # Two queries under two arms; only arm B tells Brave the language.
    assert len(brave) == 4
    assert sum(1 for r in brave if "search_lang" in r.url.params) == 2
    # Every URL read once, however many discoveries returned it.
    assert len(rung.seen) == len(set(rung.seen))

    lines = harness.RAW.read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0]) == harness.RAW_HEADER
    rows = [json.loads(line) for line in lines[1:]]
    stored = [url for row in rows for url in row.get("urls", [])]
    stored += [row["extraction"]["url"] for row in rows if "extraction" in row]
    assert stored and all(url.startswith("sha256:") for url in stored)
    assert "example" not in "\n".join(lines[1:])

    report = json.loads(harness.REPORT.read_text(encoding="utf-8"))
    assert report["providers_measured"] == ["brave"]
    assert report["reproducibility"]["query_set"] == "eval/websearch/queries-v1.json"
    assert report["reproducibility"]["settings"]["provider_rps"] == 0.5
    cells = report["summary"]["cells"]
    assert set(cells) == {
        f"brave|{arm}|{language}" for arm in harness.ARMS for language in ("en", "ar")
    }
    # Arm B's Arabic results: an Arabic page, a page too short to extract, an English page.
    hinted_ar = cells["brave|B_language_hinted|ar"]
    assert hinted_ar["rung_yield"] == 1.0
    assert hinted_ar["reachable_at_3"] == 2.0
    assert hinted_ar["language_match_at_3"] == 0.5
    # Arm A never told Brave the query was Arabic, and got English back.
    assert cells["brave|A_as_integrated|ar"]["language_match_at_3"] == 0.0
    english = cells["brave|A_as_integrated|en"]
    assert english["reachable_at_3"] == 1.0
    assert english["language_match_at_3"] == 1.0
    assert report["summary"]["arm_contrasts"]["brave|ar"]["contrast"].startswith("B_language")
    assert report["summary"]["provider_contrasts"] == {}
    assert report["pipeline"]["unique_urls_read"] == len(rung.seen)
    assert report["spend"]["provider_calls"] == 4


def test_no_vendor_key_is_refused(
    isolated: tuple[AppSettings, ScriptedRung], monkeypatch: pytest.MonkeyPatch
) -> None:
    configured, _rung = isolated
    unkeyed = configured.model_copy(update={"eval_brave_api_key": None})
    monkeypatch.setattr(harness, "load_settings", lambda environment: unkeyed)
    with pytest.raises(SystemExit, match="Neither EVAL_TAVILY_API_KEY nor EVAL_BRAVE_API_KEY"):
        harness.main([])


def _tavily(requests: list[dict[str, Any]]) -> Any:
    """`TavilySearch` as the harness builds it, its SDK client over a recorded transport.

    Arabic queries find nothing; English ones find an English page and a URL naming a
    private address, which the ladder's guard must refuse rather than read.
    """
    import httpx
    from tavily import AsyncTavilyClient

    from eulen.knowledge.external.websearch import TavilySearch

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if any("\u0600" <= character <= "\u06ff" for character in body["query"]):
            return httpx.Response(200, json={"results": []})
        results = [
            {"url": "https://english.example/tavily", "title": "t", "content": "c"},
            {"url": "https://10.0.0.1/private", "title": "p", "content": "c"},
        ]
        return httpx.Response(200, json={"results": results})

    def build(api_key: str, *, policy: Any) -> TavilySearch:
        provider = TavilySearch(api_key, policy=policy)
        provider._transport = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        provider._client = AsyncTavilyClient(api_key=api_key, client=provider._transport)
        return provider

    return build


def test_two_providers_are_measured_head_to_head_including_what_failed(
    isolated: tuple[AppSettings, ScriptedRung], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both vendors keyed: Brave's credential lapses part-way, Tavily finds nothing in
    Arabic and hands back a private address in English. Each is a measurement — an error
    cell, an empty discovery, a refused read — and the two providers are still contrasted."""
    configured, rung = isolated
    both = configured.model_copy(update={"eval_tavily_api_key": "tavily-recorded"})
    monkeypatch.setattr(harness, "load_settings", lambda environment: both)
    tavily_requests: list[dict[str, Any]] = []
    monkeypatch.setattr(harness, "TavilySearch", _tavily(tavily_requests))
    install(monkeypatch, _brave(RecordedWeb(), refuse_after=2))

    assert harness.main(["--limit-queries", "1", "--attempts", "2"]) == 0

    report = json.loads(harness.REPORT.read_text(encoding="utf-8"))
    assert report["providers_measured"] == ["brave", "tavily"]
    assert len(tavily_requests) == 4
    cells = report["summary"]["cells"]
    # Brave answered its first two calls (arm A) and refused the rest with a 401.
    assert cells["brave|B_language_hinted|en"]["discovery_errors"] == 1
    assert cells["brave|B_language_hinted|ar"]["rung_yield"] == 0.0
    assert cells["tavily|A_as_integrated|ar"]["empty_discovery"] == 1
    assert set(report["summary"]["provider_contrasts"]) == {
        f"{language}|{arm}" for language in ("ar", "en") for arm in harness.ARMS
    }
    # The private address was refused by the ladder's guard, never fetched.
    assert not any("10.0.0.1" in url for url in rung.seen)
    rows = [json.loads(line) for line in harness.RAW.read_text(encoding="utf-8").splitlines()]
    failures = {row["extraction"]["failure"] for row in rows if "extraction" in row}
    assert "SSRFRejectedError" in failures


class _Flaky:
    """A provider that fails in a scripted way, for `discover`'s retry discipline."""

    name = "brave"

    def __init__(self, failures: list[Exception]) -> None:
        self._failures = failures
        self.calls = 0

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[SearchResult, ...]:
        self.calls += 1
        if self._failures:
            raise self._failures.pop(0)
        return (SearchResult(url="https://english.example/x", title="t", snippet=""),)


async def _discover(provider: Any, *, attempts: int, settings: AppSettings) -> Any:
    async with httpx2.AsyncClient() as http:
        from eulen.accounts.events.activity import Activity

        spend = recorder(settings, http, Activity.WEB_SEARCH_EVALUATION)
        found = await harness.discover(
            provider,
            query="q",
            language="ar",
            arm="A_as_integrated",
            query_id="ar-01",
            limiter=harness.RateLimiter(1000.0),
            budget=harness.Budget(limit=10),
            spend=spend,
            attempts=attempts,
            timeout=1.0,
        )
        return found, spend


async def test_a_transport_fault_is_retried_and_the_success_is_billed(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_wait(_seconds: float) -> None:
        """No backoff wait in a test."""

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    provider = _Flaky([ConnectionError("reset")])
    found, spend = await _discover(provider, attempts=3, settings=settings)
    assert provider.calls == 2
    assert found.error is None
    assert found.urls == ("https://english.example/x",)
    assert [(v["vendor"], v["units"]) for v in spend.report()["vendors"]] == [("brave", 1)]


async def test_a_credential_refusal_is_not_retried(settings: AppSettings) -> None:
    from eulen.knowledge.external.websearch import WebSearchError

    provider = _Flaky([WebSearchError("brave", "HTTP 401"), ConnectionError("unused")])
    found, _spend = await _discover(provider, attempts=3, settings=settings)
    assert provider.calls == 1
    assert found.urls == ()
    assert found.error is not None and "HTTP 401" in found.error
    assert found.latency_ms != found.latency_ms  # NaN: no call was timed


def test_the_budget_is_a_hard_ceiling() -> None:
    budget = harness.Budget(limit=1)
    budget.take()
    with pytest.raises(RuntimeError, match="budget of 1 is exhausted"):
        budget.take()


def test_two_providers_are_contrasted_per_language_and_arm() -> None:
    discoveries = [
        harness.Discovery(p, arm, lang, f"{lang}-01", (), 1.0)
        for p in ("brave", "tavily")
        for arm in harness.ARMS
        for lang in ("ar", "en")
    ]
    cells = {
        f"{d.provider}|{d.arm}|{d.language}": harness.Cell(
            yielded=[1 if d.provider == "brave" else 0], reachable=[1], latencies=[1.0]
        )
        for d in discoveries
    }
    pipeline = harness.Pipeline(object(), concurrency=1, host_rpm=60)  # type: ignore[arg-type]
    budget = harness.Budget(limit=0)
    args = argparse.Namespace(fetch_concurrency=1, attempts=1, discovery_timeout=1.0, call_budget=0)

    async def build() -> dict[str, Any]:
        async with httpx2.AsyncClient() as http:
            from config import Environment, load_settings
            from eulen.accounts.events.activity import Activity

            spend = recorder(load_settings(Environment.TEST), http, Activity.WEB_SEARCH_EVALUATION)
            return harness.build_report(
                cells,
                discoveries,
                pipeline,
                [],
                started=datetime.now(UTC),
                budget=budget,
                spend=spend,
                provider_rps=1.0,
                args=args,
            )

    report = asyncio.run(build())
    contrasts = report["summary"]["provider_contrasts"]
    assert set(contrasts) == {f"{lang}|{arm}" for lang in ("ar", "en") for arm in harness.ARMS}
    assert contrasts["ar|A_as_integrated"]["mcnemar_rung_yield"]["only_a"] == 1


def test_a_cell_that_was_never_measured_has_no_contrast() -> None:
    """A comparison needs both sides present.

    `build_report` omits a `(provider, arm, language)` cell that was never measured rather
    than contrasting it against `None` — for the provider-versus-provider contrasts and the
    arm-versus-arm contrasts alike. A halted run produces exactly such a gap.
    """
    discoveries = [
        harness.Discovery(p, arm, lang, f"{lang}-01", (), 1.0)
        for p in ("brave", "tavily")
        for arm in harness.ARMS
        for lang in ("ar", "en")
    ]
    cells = {
        f"{d.provider}|{d.arm}|{d.language}": harness.Cell(
            yielded=[1 if d.provider == "brave" else 0], reachable=[1], latencies=[1.0]
        )
        for d in discoveries
    }
    del cells["tavily|A_as_integrated|ar"]  # a cell the run never reached
    pipeline = harness.Pipeline(object(), concurrency=1, host_rpm=60)  # type: ignore[arg-type]
    budget = harness.Budget(limit=0)
    args = argparse.Namespace(fetch_concurrency=1, attempts=1, discovery_timeout=1.0, call_budget=0)

    async def build() -> dict[str, Any]:
        async with httpx2.AsyncClient() as http:
            from config import Environment, load_settings
            from eulen.accounts.events.activity import Activity

            spend = recorder(load_settings(Environment.TEST), http, Activity.WEB_SEARCH_EVALUATION)
            return harness.build_report(
                cells,
                discoveries,
                pipeline,
                [],
                started=datetime.now(UTC),
                budget=budget,
                spend=spend,
                provider_rps=1.0,
                args=args,
            )

    report = asyncio.run(build())

    assert "ar|A_as_integrated" not in report["summary"]["provider_contrasts"]
    assert "tavily|ar" not in report["summary"]["arm_contrasts"]
    # The complete cells still contrast, so the omission is the gap and not the loop.
    assert "ar|B_language_hinted" in report["summary"]["provider_contrasts"]
    assert "brave|ar" in report["summary"]["arm_contrasts"]


def test_a_page_too_short_to_judge_is_an_abstention_not_a_verdict() -> None:
    pipeline = harness.Pipeline(object(), concurrency=1, host_rpm=60)  # type: ignore[arg-type]
    pipeline.cache["https://a.example/"] = harness.Extraction("https://a.example/", True, 12, 1.0)
    discovery = harness.Discovery(
        "brave", "B_language_hinted", "ar", "ar-01", ("https://a.example/",), 1.0
    )
    (cell,) = harness.score([discovery], pipeline, threshold=0.25).values()
    assert cell.abstained == 1
    assert cell.matched == []
    assert cell.yielded == [1]


async def test_a_throttled_host_is_counted_rather_than_merely_skipped() -> None:
    """`Pipeline.read_all` paces each host, yet a host can still refuse. The harness reports
    that refusal as `throttled_after_pacing` — the number §33.1 item 7 reads to argue the
    shared ladder was fair to both providers — so it is a measured fact, not a silent skip.
    """

    class ThrottlingLadder:
        async def fetch(self, url: str, *, meter: object) -> RawResponse:
            raise ThrottledError("host is cooling")

    ladder = ThrottlingLadder()
    pipeline = harness.Pipeline(ladder, concurrency=1, host_rpm=60_000)  # type: ignore[arg-type]

    await pipeline.read_all(["https://throttled.example/1"])

    assert pipeline.throttled == 1
    assert pipeline.cache["https://throttled.example/1"].failure == "ThrottledError"


def test_the_statistics_handle_their_edges() -> None:
    assert mcnemar([1, 0], [1, 0]) == {
        "only_a": 0,
        "only_b": 0,
        "discordant": 0,
        "p_value": 1.0,
    }
    assert paired([], [], random.Random(1))["n"] == 0
    assert percentile([], 0.5) != percentile([], 0.5)
    assert percentile([3.0, 1.0, 2.0], 0.5) == 2.0
    assert harness.opaque("https://a.example/") == harness.opaque("https://a.example/")
    assert len(harness.opaque("https://a.example/")) == len("sha256:") + 32
