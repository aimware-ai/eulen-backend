"""§33.1 item 6, measurement S6 — Exa as a *general web-search* provider, against Brave.

**A different question from the rest of item 6, asked because the founder's brief asks for
Exa's maximum useful role rather than only whether it replaces the paper rung.** §10.1.1's
hierarchy has five rungs; Exa's publication category is a candidate for rungs 3–4, and Exa's
uncategorised `/search` is a candidate for rung 5, which item 7 closed on 2026-09-17 with
Brave primary and Tavily secondary. If Exa were materially better there, the honest thing is
to say so and reopen a closed item deliberately rather than to not have looked.

**Everything that produces a number here is imported from `tools/websearch_provider.py`.**
The `Pipeline`, the extraction, the language verifier's threshold, `score`'s four metric
definitions, the paired bootstrap and the exact McNemar are that module's, called unchanged.
A second implementation of `rung_yield` would be a second definition of it, and the whole
value of this arm is that its numbers sit on the same axis as the ones that closed item 7.

`ExaSearch` below is a `WebSearch` implementation written to that protocol, not a shortcut
around it: the point is to measure what integrating Exa at rung 5 would actually be, which
means the same interface, the same `MAX_FETCHES`, and the same downstream pipeline.

```
uv run --env-file .env --env-file <keys> python -m tools.exa_websearch_arm
```
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.knowledge.external.fetch import BrowserFetcher, FetchLadder
from eulen.knowledge.external.firecrawl import FirecrawlClient
from eulen.knowledge.external.guard import normalise_url
from eulen.knowledge.external.websearch import (
    MAX_FETCHES,
    BraveSearch,
    SearchResult,
    WebSearch,
)
from eulen.knowledge.runtime import (
    build_fetch_policy,
    build_host_throttle,
    build_markup_reader,
)
from tools import clients
from tools.paper_retrieval_comparison import BOOTSTRAP, mcnemar, paired, percentile
from tools.paths import REPOSITORY_ROOT, recorded
from tools.scratch import harness_redis
from tools.spend import DevelopmentSpend
from tools.spend import recorder as spend_recorder
from tools.websearch_provider import (
    QUERIES,
    Budget,
    Cell,
    Discovery,
    Pipeline,
    RateLimiter,
    discover,
    opaque,
    score,
)

REPORT: Final = REPOSITORY_ROOT / "eval/launch/exa_websearch_arm.json"
RAW: Final = REPOSITORY_ROOT / "eval/papers/websearch-raw-v1.jsonl"
SEED: Final = 20260918
ARM: Final = "B_language_hinted"
"""Only the language-hinted arm.

Item 7 ran two arms because it had to separate "Arabic web search is weak" from "Eulen never
told the provider the query was Arabic" — a defect that run found and fixed. The fix shipped,
so the arm that reproduces the defect is not the arm a new provider should be judged in.
"""


class ExaSearch:
    """Exa `/search` behind §32.11's `WebSearch` protocol.

    **`language` has nowhere to go, and that is the finding rather than an omission.** Both
    incumbent providers take a language preference — Tavily's `country`/`search_lang`,
    Brave's `search_lang`, whose default is `en` and whose unset default is what item 7
    caught. Exa's `/search` has no language parameter at all: the request schema exposes
    `userLocation` (a two-letter country code) and nothing else that touches language, so the
    protocol's contract is satisfied the way its docstring provides for — *"an implementation
    that genuinely has nowhere to put the value ignores it explicitly"*. It is recorded here
    because §22.1 makes a retrieval path with no language control a path whose Arabic
    behaviour is whatever the vendor's ranker happens to do.

    `type="fast"` rather than `auto`: rung 5 sits inside a turn's latency budget, and Exa's
    own playground puts `fast` at ~450 ms against `auto` at ~1 s for the same price. Using
    the slower mode would measure a configuration no sane integration would ship.
    """

    def __init__(self, api_key: str, *, client: httpx2.AsyncClient) -> None:
        self._key = api_key
        self._client = client

    @property
    def name(self) -> str:
        return "exa"

    @property
    def bills_unanswered(self) -> bool:
        """Exa bills every search request, whatever it returned."""
        return True

    def available(self) -> bool:
        return bool(self._key)

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[SearchResult, ...]:
        del language  # Exa's /search exposes no language preference. See the class docstring.
        response = await self._client.post(
            "https://api.exa.ai/search",
            json={"query": query, "numResults": limit, "type": "fast"},
            headers={"x-api-key": self._key, "Content-Type": "application/json"},
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        return tuple(
            SearchResult(
                url=str(result.get("url") or ""),
                title=str(result.get("title") or ""),
            )
            for result in (payload.get("results") or ())
            if result.get("url")
        )

    async def aclose(self) -> None:
        return None


async def run(args: argparse.Namespace) -> int:
    settings = load_settings(Environment.LOCAL)
    exa_key = settings.eval_exa_api_key or ""
    brave_key = settings.eval_brave_api_key
    if not exa_key or not brave_key:
        print("unrunnable: both EVAL_EXA_API_KEY and EVAL_BRAVE_API_KEY are required")  # noqa: T201 — this is a CLI
        return 2

    queries = json.loads(QUERIES.read_text(encoding="utf-8"))["queries"]
    if args.limit_queries:
        queries = [q for q in queries if int(q["id"].split("-")[1]) <= args.limit_queries]

    policy = build_fetch_policy(settings)
    http = clients.web()
    providers: list[WebSearch] = [
        ExaSearch(exa_key, client=http),
        BraveSearch(brave_key, client=http, policy=policy),
    ]
    redis = harness_redis(settings)
    reader = build_markup_reader(settings)
    ladder = FetchLadder(
        policy=policy,
        host_throttle=build_host_throttle(settings, redis),
        # Rungs 2 and 3 unconfigured, exactly as item 7 ran them: the comparison is of which
        # URLs a provider chose, and giving this run a fetch capability item 7's numbers were
        # produced without would make the two incomparable.
        firecrawl=FirecrawlClient(
            None,
            timeout_seconds=settings.fetch_timeout_seconds,
            pdf_max_pages=settings.firecrawl_pdf_max_pages,
        ),
        browser=BrowserFetcher(None, policy=policy),
        reader=reader,
    )
    pipeline = Pipeline(
        ladder,
        concurrency=args.fetch_concurrency,
        host_rpm=settings.fetch_host_requests_per_minute,
    )
    limiters = {"exa": RateLimiter(2.0), "brave": RateLimiter(1.0)}
    budget = Budget(limit=args.call_budget)
    started = datetime.now(UTC)
    # §18.9 Group D: this arm buys Exa and Brave requests, and §25.2 holds a vendor call as
    # a first-class cost row. Filed under item 6's activity, because that is the item this
    # measurement belongs to even though its metrics are item 7's.
    spend = spend_recorder(settings, http, Activity.PAPER_RETRIEVAL_COMPARISON)

    discoveries: list[Discovery] = []
    for provider in providers:
        for query in queries:
            discoveries.append(
                await discover(
                    provider,
                    query=query["text"],
                    language=query["language"],
                    arm=ARM,
                    query_id=query["id"],
                    limiter=limiters[provider.name],
                    budget=budget,
                    spend=spend,
                    attempts=args.attempts,
                    timeout=args.discovery_timeout,
                )
            )
        print(f"  discovery done: {provider.name} ({budget.spent} calls)", flush=True)  # noqa: T201 — this is a CLI

    urls = sorted({normalise_url(u) for d in discoveries for u in d.urls[:MAX_FETCHES]})
    print(f"  unique URLs to read: {len(urls)}", flush=True)  # noqa: T201 — this is a CLI
    await pipeline.read_all(urls)

    cells = score(discoveries, pipeline, threshold=settings.arabic_verification_ratio)

    RAW.parent.mkdir(parents=True, exist_ok=True)
    with RAW.open("w", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "_note": (
                        "Result URLs are stored as one-way SHA-256 hashes, for the reason "
                        "eval/websearch/raw-v1.jsonl gives: Brave's Search API Terms 2(b)(i) "
                        "forbid retaining a database of Search Results. The same treatment is "
                        "applied to Exa's results, because Exa's Terms of Service 4.2(a) "
                        "restrict reproducing information obtained through the Services at "
                        "least as tightly."
                    ),
                    "_item": "§33.1 item 6, measurement S6",
                    "_at": started.isoformat(),
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        for discovery in discoveries:
            row = asdict(discovery)
            row["urls"] = [opaque(u) for u in discovery.urls]
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    report = build_report(cells, discoveries, queries, started=started, budget=budget, spend=spend)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))  # noqa: T201 — this is a CLI

    await http.aclose()
    for provider in providers:
        await provider.aclose()
    await redis.close()
    await reader.close()
    return 0


def build_report(
    cells: dict[str, Cell],
    discoveries: list[Discovery],
    queries: list[dict[str, Any]],
    *,
    started: datetime,
    budget: Budget,
    spend: DevelopmentSpend,
) -> dict[str, Any]:
    """Item 7's three Tier-1 metrics, on item 7's definitions, for Exa against Brave."""
    rng = random.Random(SEED)
    summary: dict[str, Any] = {}
    for language in ("en", "ar"):
        exa = cells.get(f"exa|{ARM}|{language}", Cell())
        brave = cells.get(f"brave|{ARM}|{language}", Cell())
        summary[language] = {
            "rung_yield": {
                "exa": round(sum(exa.yielded) / len(exa.yielded), 4) if exa.yielded else None,
                "brave": round(sum(brave.yielded) / len(brave.yielded), 4)
                if brave.yielded
                else None,
                "paired_exa_minus_brave": paired(
                    [float(v) for v in exa.yielded], [float(v) for v in brave.yielded], rng
                ),
                "mcnemar": mcnemar(exa.yielded, brave.yielded),
            },
            "reachable_at_3": {
                "exa": round(sum(exa.reachable) / len(exa.reachable), 4) if exa.reachable else None,
                "brave": round(sum(brave.reachable) / len(brave.reachable), 4)
                if brave.reachable
                else None,
                "paired_exa_minus_brave": paired(
                    [float(v) for v in exa.reachable], [float(v) for v in brave.reachable], rng
                ),
            },
            "language_match_at_3": {
                "exa": round(sum(exa.matched) / len(exa.matched), 4) if exa.matched else None,
                "brave": round(sum(brave.matched) / len(brave.matched), 4)
                if brave.matched
                else None,
                "exa_abstained": exa.abstained,
                "brave_abstained": brave.abstained,
            },
            "discovery_latency_ms": {
                "exa_p50": round(percentile(exa.latencies, 0.50), 1),
                "exa_p95": round(percentile(exa.latencies, 0.95), 1),
                "brave_p50": round(percentile(brave.latencies, 0.50), 1),
                "brave_p95": round(percentile(brave.latencies, 0.95), 1),
            },
            "errors": {"exa": exa.errors, "brave": brave.errors},
            "empty_discovery": {"exa": exa.empty_discovery, "brave": brave.empty_discovery},
        }
    return {
        "item": "EULEN_BACKEND_ARCHITECTURE.md §33.1 item 6, measurement S6",
        "question": (
            "Whether Exa should replace a retrieval component other than the paper rung — "
            "specifically §10.1.1's rung 5, which §33.1 item 7 closed on 2026-09-17 with "
            "Brave primary."
        ),
        "comparability": (
            "Metric definitions, extraction pipeline, language threshold and statistics are "
            "imported from tools/websearch_provider.py unchanged, so these numbers sit on "
            "the same axis as eval/launch/websearch_provider.json. Only the language-hinted "
            "arm is run; see the ARM constant."
        ),
        "at": started.date().isoformat(),
        "queries": len(queries),
        "provider_calls": budget.spent,
        # The same spend as it reaches §18.9's register, per vendor, and flagged where a
        # unit price is not configured rather than reported as free (§25.2).
        "spend": spend.report(),
        "bootstrap_resamples": BOOTSTRAP,
        "seed": SEED,
        "raw_evidence": recorded(RAW),
        "summary": summary,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit-queries", type=int, default=0)
    parser.add_argument("--fetch-concurrency", type=int, default=6)
    parser.add_argument("--call-budget", type=int, default=440)
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--discovery-timeout", type=float, default=20.0)
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
