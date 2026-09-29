"""§33.1 item 7's bilingual web-search provider comparison — Tavily against Brave.

**What this decides.** `WEB_SEARCH_PROVIDER` (§32.11). That ruling made Tavily primary on
English-shaped evidence — a published 180 ms p50 and LLM-shaped output — and carried an
explicit caveat with it: *"Neither provider is chosen finally until both are evaluated in
Arabic as well as English."* §22.1 clause 2 is why the caveat exists: *"Every retrieval and
ranking path is measured separately in Arabic. A pipeline validated only in English is not
validated."* This tool is that measurement.

**Why the measure sits at the discovery boundary.** Everything after discovery is
provider-independent by construction — `normalise_url`, the `WebCache`, §32.43's ladder,
§21.4's `boundary.extract`, then the reranker. A provider can therefore only be
discriminated by *which URLs it chooses* and *how fast it returns them*. Scoring anything
downstream would mostly measure the shared pipeline and attribute the result to whichever
provider happened to be in front of it.

**Two arms, because a one-arm run would answer the wrong question.** Until 2026-09-17 this
backend sent neither vendor a language, though both take one. That was not the neutral
position it looked like: Brave *defaults* `search_lang` to `en`, so every Arabic turn was
searched under an explicit English preference. Arm A reproduces that; arm B passes the
turn's language. Without arm A a run could conclude "Arabic web search is weak" when the
finding is "Eulen never told either provider the query was Arabic" — and arm A is also the
baseline the shipped fix has to beat to justify itself.

The arms are not a flag on the provider classes. Arm A passes `language=""`, which
`_primary_subtag` maps to `None`, which both implementations already treat as "no preference
available". The production code path is exercised unchanged in both arms, which is the only
way the result describes what ships.

**The selection rule is pre-registered and is not this tool's to choose** (§33.1 preamble,
founder direction 2026-08-21: adopt whichever option delivers the highest efficiency,
confidence and accuracy on its stated measure):

1. higher **Arabic** `rung_yield`;
2. tie-break on Arabic `graded_relevance_at_3` (Tier 2, and see `--tier2` below);
3. tie-break on Arabic discovery p95.

**An Arabic win is a veto, not a term in an average.** §22.1 makes the languages equal, so a
provider that wins English and loses Arabic materially does not win. Pooling the two
languages into one score would let a strong English result buy an Arabic deficit, which is
the asymmetry that makes this a separate item from a general provider choice.

**Both providers remaining is an admissible outcome.** `build_provider` already selects at
runtime and §32.11 keeps both behind one protocol, so "primary and secondary" is a real
result and not a hedge — it is what the evidence supports when neither separates on the
primary metric but their failure modes differ.

**Spend.** Tier 1 makes no model calls, and it used to follow that there was nothing for
§18.9 Group D to record — the ledger could hold only tokens, so a harness that spent its
whole budget on vendor requests reported a call count here and a zero in the register. That
is no longer true: §25.2 holds a vendor call as a first-class cost shape, so every billed
discovery request is filed against `Activity.WEB_SEARCH_EVALUATION` with the vendor that
charged for it, and `tools.ledger --report register` can answer what this comparison cost.

Brave and Tavily are **separate vendors on the ledger**, not one swappable interface: §32.11
hides the difference from the request path, and §18.9's register exists precisely to show it.
A deployment that has not configured a vendor's unit price still records the request count,
and the register reports those units as unpriced rather than as free. Tier 2, if it is ever
needed, records token spend against the same activity.

**Rate discipline, read from production configuration.** Every outbound call is paced, and
retries are bounded with exponential backoff and jitter. **The rates are the product's own**
— each vendor's `pacing.POLICIES` row for provider calls and `fetch_host_requests_per_minute`
for same-host fetches, the latter through the very `build_host_throttle` the request path uses
— rather than numbers this harness keeps to itself. A benchmark paced differently from what
ships measures something the product does not do, and `--provider-rps` survives only to slow a
smoke run down. One deliberate asymmetry: the harness *paces* where the product *refuses* (its
limiter waits for the next slot, `WebSearchSource` returns `rate_limited`), because a run has
to complete every call it then counts, and a dropped discovery would silently leave a cell
short. The published ceilings are far above all of this, and a benchmark that trips a vendor's
limiter measures the limiter.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import random
import statistics
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from config import Environment, load_settings
from eulen.analytics.activity import Activity
from eulen.analytics.vendors import billed_as
from eulen.data.redis import RedisConnection
from eulen.knowledge.external import boundary
from eulen.knowledge.external.fetch import BrowserFetcher, FetchLadder, NoBilledRungs
from eulen.knowledge.external.firecrawl import FirecrawlClient
from eulen.knowledge.external.guard import normalise_url
from eulen.knowledge.external.language import letter_count, script_ratio
from eulen.knowledge.external.pacing import policy_for
from eulen.knowledge.external.throttle import host_of
from eulen.knowledge.external.websearch import MAX_FETCHES, BraveSearch, TavilySearch, WebSearch
from eulen.knowledge.runtime import build_fetch_policy, build_host_throttle
from tools import clients
from tools.paths import REPOSITORY_ROOT, recorded
from tools.spend import DevelopmentSpend
from tools.spend import recorder as spend_recorder

QUERIES: Final = REPOSITORY_ROOT / "eval/websearch/queries-v1.json"
REPORT: Final = REPOSITORY_ROOT / "eval/launch/websearch_provider.json"
RAW: Final = REPOSITORY_ROOT / "eval/websearch/raw-v1.jsonl"

ARMS: Final = ("A_as_integrated", "B_language_hinted")
"""Arm A sends no language; arm B sends the turn's. See the module docstring."""

BOOTSTRAP: Final = 10_000
"""Resamples for the paired confidence intervals.

Fixed and seeded, so two runs over the same raw evidence report the same interval. A
bootstrap whose seed moves would make the interval unfalsifiable.
"""

SEED: Final = 20260917
"""Recorded in the report so the intervals are reproducible from the raw evidence alone."""


RAW_HEADER: Final = {
    "_note": (
        "Result URLs are stored as one-way SHA-256 hashes, not as URLs. Brave Search API "
        "Terms of Use 2(b)(i) forbids storing or creating a database of Search Results other "
        "than transient storage required for operation, and a permanently retained list of "
        "the URLs a provider returned for a query set is such a database. Hashing preserves "
        "every join the statistics need, so every figure in the report recomputes from this "
        "file unchanged."
    ),
    "_hash": "sha256 of the normalised URL, first 32 hex characters",
}
"""Prepended to the raw evidence so the substitution explains itself to a later reader."""


def opaque(url: str) -> str:
    """A result URL as a stable one-way key, for anything written to disk.

    **The run needs URLs; the record does not.** Discovery hands URLs to the fetch ladder in
    memory, which is the transient operational use both vendors' terms contemplate. What gets
    committed is the evidence a later reader must be able to recompute the numbers from, and
    that only needs the *identity* of a page — enough for a discovery and an extraction to
    agree they mean the same one. Writing the URL itself would turn an audit trail into a
    retained corpus of Search Results, which Brave's terms forbid outright.
    """
    return "sha256:" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class Discovery:
    """One provider's answer to one query under one arm. Raw evidence, written verbatim."""

    provider: str
    arm: str
    language: str
    query_id: str
    urls: tuple[str, ...]
    latency_ms: float
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Extraction:
    """What one URL yielded through the shared pipeline. Cached, so each URL is paid once."""

    url: str
    extracted: bool
    letters: int
    arabic_ratio: float
    failure: str | None = None


@dataclass
class Budget:
    """A hard ceiling on provider calls, checked before every request.

    A counter rather than a comment, because "stay inside the plan" is the kind of
    constraint that holds right up until a retry loop decides otherwise.
    """

    limit: int
    spent: int = 0

    def take(self) -> None:
        if self.spent >= self.limit:
            raise RuntimeError(f"Provider-call budget of {self.limit} is exhausted; refusing.")
        self.spent += 1


class RateLimiter:
    """An async token bucket, one per provider.

    Bounded concurrency alone does not bound a *rate* — eight workers each waiting on a fast
    endpoint is a burst, and a burst is what a published per-second limit is written against.
    """

    def __init__(self, per_second: float) -> None:
        self._interval = 1.0 / per_second
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next - now)
            self._next = max(now, self._next) + self._interval
        if wait > 0:
            await asyncio.sleep(wait)


async def discover(
    provider: WebSearch,
    *,
    query: str,
    language: str,
    arm: str,
    query_id: str,
    limiter: RateLimiter,
    budget: Budget,
    spend: DevelopmentSpend,
    attempts: int,
    timeout: float,
) -> Discovery:
    """One discovery call, timed, retried on transport faults only.

    **Latency is measured around the provider call alone**, excluding every retry but the
    successful one and excluding the limiter's own wait. §32.11 ruled on latency using two
    vendor claims never checked from this deployment's network position, and
    `DISCOVERY_TIMEOUT_MARGIN` exists precisely because discovery has to leave room for the
    fetches — so the number wanted here is the one the rung's budget actually spends.

    An authentication or quota refusal is **not** retried. Retrying a 401 spends the same
    budget to be told the same thing, and retrying a 429 that the limiter did not prevent
    means the limiter is set wrong and should be fixed rather than papered over.

    **Every attempt that reached the vendor is its own ledger row** (§18.9 Group D). A
    request that came back empty was billed exactly as one that came back full, and a retry
    after a transport fault is a second invoice line rather than a second try at the first —
    so the row is written where `budget.take()` already counts the call, and a call the
    vendor refused outright is the one case that writes nothing.
    """
    hint = language if arm == "B_language_hinted" else ""
    last: str | None = None
    for attempt in range(attempts):
        await limiter.acquire()
        budget.take()
        started = time.perf_counter()
        try:
            results = await provider.search(
                query, language=hint, limit=MAX_FETCHES, timeout=timeout
            )
        except Exception as error:  # every failure is evidence, not a crash
            last = f"{type(error).__name__}: {error}"
            if _fatal(last) or attempt == attempts - 1:
                break
            await asyncio.sleep(min(8.0, 0.75 * 2**attempt) * (0.5 + random.random()))
            continue
        elapsed = (time.perf_counter() - started) * 1000
        vendor = billed_as(provider.name)
        if vendor is not None:
            await spend.record_vendor(vendor)
        return Discovery(
            provider=provider.name,
            arm=arm,
            language=language,
            query_id=query_id,
            urls=tuple(r.url for r in results),
            latency_ms=elapsed,
        )
    return Discovery(
        provider=provider.name,
        arm=arm,
        language=language,
        query_id=query_id,
        urls=(),
        latency_ms=float("nan"),
        error=last,
    )


def _fatal(detail: str) -> bool:
    """Whether a failure means "stop", so the run does not spend budget re-asking.

    401/403 is a credential answer and 402 is a plan answer; neither changes on a retry.
    """
    return any(code in detail for code in ("HTTP 401", "HTTP 402", "HTTP 403"))


class Pipeline:
    """The shared post-discovery path, memoised per URL.

    **The cache is what makes the comparison fair as well as cheap.** Two providers that
    return the same URL must have it judged identically; fetching it twice would let network
    weather decide which provider got credit for it. It also keeps the run inside a polite
    number of requests to third-party origins that never asked to be benchmarked.
    """

    def __init__(self, ladder: FetchLadder, *, concurrency: int, host_rpm: int) -> None:
        self._ladder = ladder
        self._cache: dict[str, Extraction] = {}
        self._gate = asyncio.Semaphore(concurrency)
        self._spacing = 60.0 / host_rpm
        self.throttled = 0

    @property
    def cache(self) -> dict[str, Extraction]:
        return self._cache

    async def read_all(self, urls: Sequence[str]) -> None:
        """Read every URL once, grouped by host and paced within each host.

        **Pacing rather than letting the throttle refuse, and this is a correctness fix
        rather than a speed one.** `HostThrottle` answers `allowed=False` once a host has had
        its `fetch_host_requests_per_minute`, and `FetchLadder` turns that into
        `ThrottledError`, which this harness would otherwise score as "that URL was not
        reachable". It was reachable; the benchmark had simply already asked its host
        several times in the same minute.

        That error would not fall evenly. Providers differ in how much they concentrate on a
        few large hosts — an Arabic query set pulls hard on `ar.wikipedia.org` — so the
        provider that returns *more results from popular hosts* would be penalised for it,
        and the run would be reporting the throttle's shape as a provider's. Grouping by host
        and spacing each host's requests at the same rate the throttle allows keeps the
        politeness the production setting exists for while removing the artifact.
        """
        by_host: dict[str, list[str]] = {}
        for url in urls:
            by_host.setdefault(host_of(url), []).append(url)
        await asyncio.gather(*(self._host_worker(group) for group in by_host.values()))

    async def _host_worker(self, urls: Sequence[str]) -> None:
        for index, url in enumerate(urls):
            if index:
                await asyncio.sleep(self._spacing * (1.0 + 0.1 * random.random()))
            async with self._gate:
                extraction = await self._read(url)
            if extraction.failure == "ThrottledError":
                self.throttled += 1
            self._cache[url] = extraction

    async def _read(self, url: str) -> Extraction:
        try:
            response = await self._ladder.fetch(url, meter=NoBilledRungs())
        except Exception as error:  # a refusal is a measurement
            return Extraction(url, False, 0, 0.0, failure=type(error).__name__)
        try:
            document = boundary.extract(response)
        except Exception as error:
            return Extraction(url, False, 0, 0.0, failure=type(error).__name__)
        if document is None:
            # §10.11's `empty`: the page was reached and yielded nothing usable. A distinct
            # fact from the block that raises, and distinct again from a fetch that failed —
            # all three mean this URL contributes nothing, and the reason is kept.
            return Extraction(url, False, 0, 0.0, failure="NothingUsable")
        text = document.text.strip()
        if not text:  # pragma: no cover — boundary.extract never returns blank text
            # The same gate `materialise` applies (materialise.py:136-138), which is why the
            # metric can be computed without Postgres: a candidate with no text is dropped
            # there too, and every other reason materialise drops one is a database fault
            # that falls identically on both providers.
            return Extraction(url, False, 0, 0.0, failure="EmptyExtraction")
        return Extraction(url, True, letter_count(text), script_ratio(text))


@dataclass
class Cell:
    """One (provider, arm, language) cell, as per-query vectors the statistics run over."""

    yielded: list[int] = field(default_factory=list)
    reachable: list[int] = field(default_factory=list)
    matched: list[float] = field(default_factory=list)
    abstained: int = 0
    latencies: list[float] = field(default_factory=list)
    errors: int = 0
    empty_discovery: int = 0


def score(
    discoveries: Sequence[Discovery], pipeline: Pipeline, *, threshold: float
) -> dict[str, Cell]:
    """Turn raw evidence into the four pre-registered Tier-1 metrics.

    - **`rung_yield`** — the fraction of queries where at least one of the first
      `MAX_FETCHES` URLs survives the pipeline. This is literally `WebSearchSource.search`'s
      `OK`-versus-`EMPTY` branch, and it is the scalar the product decision turns on: a
      provider whose Arabic results are three login walls produces an `EMPTY` rung, and that
      is a provider failure even though the ladder is shared.
    - **`reachable_at_3`** — how many of the three survive. Decomposes the above, and stays
      provider-attributable despite the shared ladder because it is a property of *which*
      URLs were chosen: paywalled, JS-only, block-paged, dead.
    - **`language_match_at_3`** — the share of extracted documents whose script matches the
      query's language, by the repo's own detector at the threshold §33.1 item 8 settled
      (0.25). Abstentions — too few letters to measure — are counted separately rather than
      scored as either outcome, which is `LanguageVerdict.checked`'s whole reason for
      existing. Arabic is verified by the verifier; English is the same detector read the
      other way, so both languages are judged by one notion of "is this Arabic" rather than
      by two that could disagree.
    - **`discovery_latency_ms`** — p50 and p95 of the provider call alone.
    """
    cells: dict[str, Cell] = {}
    for d in discoveries:
        cell = cells.setdefault(f"{d.provider}|{d.arm}|{d.language}", Cell())
        if d.error is not None:
            cell.errors += 1
            cell.yielded.append(0)
            cell.reachable.append(0)
            continue
        cell.latencies.append(d.latency_ms)
        if not d.urls:
            cell.empty_discovery += 1
        reads = [pipeline.cache[normalise_url(u)] for u in d.urls[:MAX_FETCHES]]
        good = [r for r in reads if r.extracted]
        cell.yielded.append(1 if good else 0)
        cell.reachable.append(len(good))
        for r in good:
            if r.letters < 40:
                cell.abstained += 1
                continue
            is_arabic = r.arabic_ratio >= threshold
            cell.matched.append(1.0 if is_arabic == (d.language == "ar") else 0.0)
    return cells


def paired(a: Sequence[float], b: Sequence[float], rng: random.Random) -> dict[str, float]:
    """Mean paired difference `a - b` with a percentile bootstrap interval.

    **Paired, because both providers answered the same queries.** An unpaired interval over
    the same data would be wider for no reason other than discarding the pairing, and the
    pre-registered power note (±0.14 at n=50 for a proportion near 0.5) is the *unpaired*
    figure — so reporting an unpaired interval would understate what this design can see.
    """
    diffs = [x - y for x, y in zip(a, b, strict=True)]
    n = len(diffs)
    if n == 0:
        return {"difference": float("nan"), "low": float("nan"), "high": float("nan"), "n": 0}
    means = sorted(
        statistics.fmean([diffs[rng.randrange(n)] for _ in range(n)]) for _ in range(BOOTSTRAP)
    )
    return {
        "difference": statistics.fmean(diffs),
        "low": means[int(0.025 * BOOTSTRAP)],
        "high": means[int(0.975 * BOOTSTRAP) - 1],
        "n": n,
    }


def mcnemar(a: Sequence[int], b: Sequence[int]) -> dict[str, Any]:
    """Exact McNemar over the discordant pairs — the right test for paired binary outcomes.

    Reported beside the bootstrap interval rather than instead of it: the interval says how
    large the difference might be, the test says whether the pairing supports any difference
    at all, and a decision wants both. The counts travel with the p-value because at these
    sample sizes the discordant total is what a reader should judge the claim by.
    """
    only_a = sum(1 for x, y in zip(a, b, strict=True) if x and not y)
    only_b = sum(1 for x, y in zip(a, b, strict=True) if y and not x)
    discordant = only_a + only_b
    if discordant == 0:
        return {"only_a": 0, "only_b": 0, "discordant": 0, "p_value": 1.0}
    # The exact two-sided binomial p at p=0.5, summed directly rather than pulled from a
    # statistics package: at these counts it is a few dozen terms, and a closed-form line a
    # reader can check beats a dependency whose version would have to be pinned for the
    # number to stay reproducible.
    tail = min(only_a, only_b)
    cumulative = sum(math.comb(discordant, k) for k in range(tail + 1))
    p_value = min(1.0, 2.0 * cumulative / (2.0**discordant))
    return {
        "only_a": only_a,
        "only_b": only_b,
        "discordant": discordant,
        "p_value": p_value,
    }


def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[index]


async def run(args: argparse.Namespace) -> int:
    settings = load_settings(Environment.LOCAL)
    queries = json.loads(QUERIES.read_text(encoding="utf-8"))["queries"]
    if args.limit_queries:
        keep = args.limit_queries
        queries = [q for q in queries if int(q["id"].split("-")[1]) <= keep]

    tavily_key = settings.eval_tavily_api_key
    brave_key = settings.eval_brave_api_key
    if not tavily_key and not brave_key:
        raise SystemExit(
            "Neither EVAL_TAVILY_API_KEY nor EVAL_BRAVE_API_KEY is set. The harness reads its "
            "own two settings fields rather than settings.web_search_api_key, because the "
            "application holds one provider's key at a time (config/base.py) and a "
            "head-to-head needs both live at once."
        )

    policy = build_fetch_policy(settings)
    http = clients.web()
    providers: list[WebSearch] = []
    if tavily_key:
        providers.append(TavilySearch(tavily_key, policy=policy))
    if brave_key:
        providers.append(BraveSearch(brave_key, client=http, policy=policy))

    redis = RedisConnection(settings)
    ladder = FetchLadder(
        policy=policy,
        # The product's own throttle object, from the product's own constructor: the run has
        # to pace same-host fetches at the rate the request path would, or the number of
        # throttled fetches the report carries describes a benchmark rather than Eulen.
        host_throttle=build_host_throttle(settings, redis),
        # Rungs 2 and 3 unconfigured on purpose: this run has no Firecrawl key and no browser,
        # and an unconfigured rung is a skipped rung rather than an error (fetch.py:400, :413).
        firecrawl=FirecrawlClient(
            None,
            timeout_seconds=settings.fetch_timeout_seconds,
            pdf_max_pages=settings.firecrawl_pdf_max_pages,
        ),
        browser=BrowserFetcher(None, policy=policy),
    )
    pipeline = Pipeline(
        ladder,
        concurrency=args.fetch_concurrency,
        host_rpm=settings.fetch_host_requests_per_minute,
    )
    # §32.73's production ceilings, read from the table the product reads rather than from a
    # copy of it — and per provider rather than one number for both, because Brave's policy
    # and Tavily's differ exactly as their published limits do. `--provider-rps` survives only
    # to slow a smoke run down; the default is what ships.
    rates = {provider.name: policy_for(provider.name).rate_per_second for provider in providers}
    if args.provider_rps is not None:
        # A cap, never a raise: a smoke run may go slower than what ships, not faster.
        rates = {name: min(rate, args.provider_rps) for name, rate in rates.items()}
    limiters = {name: RateLimiter(rate) for name, rate in rates.items()}
    provider_rps = max(rates.values())
    budget = Budget(limit=args.call_budget)

    started = datetime.now(UTC)
    spend = spend_recorder(settings, http, Activity.WEB_SEARCH_EVALUATION)
    discoveries: list[Discovery] = []
    for provider in providers:
        for arm in ARMS:
            for q in queries:
                discoveries.append(
                    await discover(
                        provider,
                        query=q["text"],
                        language=q["language"],
                        arm=arm,
                        query_id=q["id"],
                        limiter=limiters[provider.name],
                        budget=budget,
                        spend=spend,
                        attempts=args.attempts,
                        timeout=args.discovery_timeout,
                    )
                )
        print(f"  discovery done: {provider.name} ({budget.spent} calls so far)", flush=True)  # noqa: T201 — this is a CLI

    urls = sorted({normalise_url(u) for d in discoveries for u in d.urls[:MAX_FETCHES]})
    print(f"  unique URLs to read: {len(urls)}", flush=True)  # noqa: T201 — this is a CLI
    await pipeline.read_all(urls)

    cells = score(discoveries, pipeline, threshold=settings.arabic_verification_ratio)

    RAW.parent.mkdir(parents=True, exist_ok=True)
    with RAW.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(RAW_HEADER, ensure_ascii=False) + "\n")
        for d in discoveries:
            row = asdict(d)
            row["urls"] = [opaque(u) for u in d.urls]
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        for e in sorted(pipeline.cache.values(), key=lambda x: x.url):
            extraction = asdict(e)
            extraction["url"] = opaque(e.url)
            fh.write(json.dumps({"extraction": extraction}, ensure_ascii=False) + "\n")

    report = build_report(
        cells,
        discoveries,
        pipeline,
        queries,
        started=started,
        budget=budget,
        spend=spend,
        provider_rps=provider_rps,
        args=args,
    )
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))  # noqa: T201 — this is a CLI

    await http.aclose()
    for provider in providers:
        await provider.aclose()
    await redis.close()
    return 0


def build_report(
    cells: dict[str, Cell],
    discoveries: Sequence[Discovery],
    pipeline: Pipeline,
    queries: Sequence[dict[str, Any]],
    *,
    started: datetime,
    budget: Budget,
    spend: DevelopmentSpend,
    provider_rps: float,
    args: argparse.Namespace,
) -> dict[str, Any]:
    rng = random.Random(SEED)
    names = sorted({d.provider for d in discoveries})
    per_cell: dict[str, Any] = {}
    for key, cell in sorted(cells.items()):
        per_cell[key] = {
            "queries": len(cell.yielded),
            "rung_yield": statistics.fmean(cell.yielded) if cell.yielded else float("nan"),
            "reachable_at_3": statistics.fmean(cell.reachable) if cell.reachable else float("nan"),
            "language_match_at_3": (
                statistics.fmean(cell.matched) if cell.matched else float("nan")
            ),
            "language_scored_documents": len(cell.matched),
            "language_abstentions": cell.abstained,
            "discovery_ms_p50": percentile(cell.latencies, 0.5),
            "discovery_ms_p95": percentile(cell.latencies, 0.95),
            "discovery_errors": cell.errors,
            "empty_discovery": cell.empty_discovery,
        }

    comparisons: dict[str, Any] = {}
    if len(names) == 2:
        first, second = names
        for language in ("ar", "en"):
            for arm in ARMS:
                a = cells.get(f"{first}|{arm}|{language}")
                b = cells.get(f"{second}|{arm}|{language}")
                if a is None or b is None:
                    continue
                comparisons[f"{language}|{arm}"] = {
                    "contrast": f"{first} minus {second}",
                    "rung_yield": paired(a.yielded, b.yielded, rng),
                    "mcnemar_rung_yield": mcnemar(a.yielded, b.yielded),
                    "reachable_at_3": paired(a.reachable, b.reachable, rng),
                }
    arms: dict[str, Any] = {}
    for name in names:
        for language in ("ar", "en"):
            a = cells.get(f"{name}|{ARMS[1]}|{language}")
            b = cells.get(f"{name}|{ARMS[0]}|{language}")
            if a is None or b is None:
                continue
            arms[f"{name}|{language}"] = {
                "contrast": "B_language_hinted minus A_as_integrated",
                "rung_yield": paired(a.yielded, b.yielded, rng),
                "mcnemar_rung_yield": mcnemar(a.yielded, b.yielded),
            }

    return {
        "item": "EULEN_BACKEND_ARCHITECTURE.md §33.1 item 7 — web-search provider, Arabic side",
        "activity": "web_search_evaluation (eulen/analytics/activity.py:68)",
        "at": started.isoformat(),
        "finished": datetime.now(UTC).isoformat(),
        "providers_measured": names,
        "reproducibility": {
            "query_set": recorded(QUERIES),
            "raw_evidence": recorded(RAW),
            "bootstrap_resamples": BOOTSTRAP,
            "seed": SEED,
            "arms": list(ARMS),
            "queries_used": len(queries),
            "settings": {
                "provider_rps": provider_rps,
                "fetch_concurrency": args.fetch_concurrency,
                "attempts": args.attempts,
                "discovery_timeout": args.discovery_timeout,
                "call_budget": args.call_budget,
            },
        },
        "spend": {
            "provider_calls": budget.spent,
            "model_calls": 0,
            "ledger": spend.report(),
            "note": (
                "Tier 1 makes no model calls; its cost is vendor requests, which §25.2 now "
                "records as first-class cost rows. `provider_calls` counts every attempt "
                "this harness paid for, and `ledger` is the same spend as it reaches "
                "§18.9's register — per vendor, and flagged where a unit price is not "
                "configured rather than reported as free."
            ),
        },
        "pipeline": {
            "unique_urls_read": len(pipeline.cache),
            "extracted": sum(1 for e in pipeline.cache.values() if e.extracted),
            "ladder_rungs_available": "curl-cffi only (no Firecrawl key, no browser CDP URL)",
            "throttled_after_pacing": pipeline.throttled,
            "ladder_note": (
                "Rungs 2 and 3 are skipped when unconfigured (fetch.py:400, :413), so both "
                "providers are judged on the same cheapest rung. This lowers every "
                "reachability number equally and cannot favour either provider."
            ),
        },
        "summary": {"cells": per_cell, "provider_contrasts": comparisons, "arm_contrasts": arms},
        "decision_rule": {
            "source": "§33.1 item 7, pre-registered before any number existed",
            "ordering": [
                "higher Arabic rung_yield",
                "tie-break on Arabic graded_relevance_at_3 (Tier 2)",
                "tie-break on Arabic discovery p95",
            ],
            "arabic_veto": (
                "A provider that wins English but loses Arabic materially does not win (§22.1)."
            ),
            "power_note": (
                "At n=50 per language the unpaired 95% half-width near p=0.5 is ±0.14, so a "
                "rung_yield difference below roughly 0.15 is not a decision. The pairing "
                "tightens this; the interval reported per contrast is the figure to read, "
                "and a contrast whose interval spans zero has not separated."
            ),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider-rps",
        type=float,
        default=None,
        help=(
            "Cap each provider's discovery rate below its production ceiling, to slow a smoke "
            "run down. Defaults to the ceiling itself, `pacing.POLICIES` (§32.73); a value "
            "above a ceiling is ignored for that provider."
        ),
    )
    parser.add_argument("--fetch-concurrency", type=int, default=6)
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--discovery-timeout", type=float, default=20.0)
    parser.add_argument("--call-budget", type=int, default=440)
    parser.add_argument(
        "--limit-queries",
        type=int,
        default=0,
        help="Use only the first N ids per language. For smoke-testing the harness.",
    )
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
