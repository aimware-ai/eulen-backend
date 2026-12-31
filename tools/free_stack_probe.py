"""§10.7's free academic stack, probed provider by provider.

**What this is for.** The stack's measured precision@10 was 0.158 English and 0.071 Arabic
(`eval/launch/exa_vs_firecrawl.json`), and the cause had never been attributed to individual
providers. This tool asks each provider the same questions under several query shapes and
records the vendor's own answer — the raw count it reports, the records it returns, and how
many of those Eulen would keep.

**Why the count matters more than the rows.** Every provider here publishes a total alongside
its page, so a shape that returns nothing, or a shape that returns everything, is visible in
one number per provider per query without grading anything. Two of the defects recorded in
this file's output were invisible in the retrieval metrics precisely because they are
*degenerate* rather than empty: PMC answers an Arabic question with its entire open-access
subset, and a full subset answer looks like a successful search to every downstream check.

**Read-only and bounded.** Nothing is written to the corpus, nothing is ranked, and the whole
run is a fixed matrix over a fixed query sample — no discovery, no grading, no model calls.
The OpenAlex calls are billed under §10.7.2 and the run reports their credit cost.

```
uv run --env-file .env python -m tools.free_stack_probe
```
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Final
from urllib.parse import quote

import httpx2

from config import load_settings
from eulen.knowledge.external.providers import candidates_in
from eulen.knowledge.external.providers.arxiv import QUERY_ENDPOINT as ARXIV_ENDPOINT
from eulen.knowledge.external.providers.arxiv import _as_candidate as arxiv_candidate
from eulen.knowledge.external.providers.crossref import WORKS_ENDPOINT as CROSSREF_ENDPOINT
from eulen.knowledge.external.providers.crossref import _as_candidate as crossref_candidate
from eulen.knowledge.external.providers.doaj import ARTICLES_ENDPOINT
from eulen.knowledge.external.providers.doaj import _as_candidate as doaj_candidate
from eulen.knowledge.external.providers.openalex import WORKS_ENDPOINT as OPENALEX_ENDPOINT
from eulen.knowledge.external.providers.openalex import _as_candidate as openalex_candidate
from eulen.knowledge.external.providers.pubmed import EFETCH, ESEARCH, OPEN_ACCESS_FILTER
from eulen.knowledge.external.providers.pubmed import _as_candidate as pubmed_candidate
from eulen.knowledge.external.providers.springer import OPEN_ACCESS_ENDPOINT
from eulen.knowledge.external.providers.springer import _as_candidate as springer_candidate
from tools import clients
from tools.paper_retrieval_comparison import Limiter
from tools.paths import REPOSITORY_ROOT, recorded

QUERIES: Final = REPOSITORY_ROOT / "eval/websearch/queries-v1.json"
OUTPUT: Final = REPOSITORY_ROOT / "eval/papers/free-stack-probes.json"

RATES: Final[Mapping[str, float]] = MappingProxyType(
    {
        # OpenAlex documents a hard cap of 100 requests/second and enforces the daily budget
        # instead; five leaves a wide margin without making the probe slow (§10.7.2).
        "openalex": 5.0,
        # DOAJ documents "two requests per second on all API routes" with bursts of up to five
        # queued. Measured the hard way: an earlier, unpaced version of this probe earned a
        # 403 on every subsequent request.
        "doaj": 2.0,
        # Crossref publishes these on the response itself — `x-rate-limit-limit: 3` with
        # `x-rate-limit-interval: 1s` on the polite pool, which is the pool `mailto` selects.
        "crossref": 3.0,
        # NCBI raises the ceiling from 3 to 10 requests/second with a key; the header agrees.
        "pubmed": 10.0,
        # arXiv documents a 3 second delay between successive requests, not a rate.
        "arxiv": 1.0 / 3.0,
        # Springer's Open Access API allows 100 requests/minute on the Basic plan.
        "springer": 100.0 / 60.0,
    }
)
"""The published rate this probe holds itself to, per provider.

**Every number here is the vendor's own**, because a probe that measures a provider while
tripping its limiter measures the limiter. The rates are named per provider rather than shared
because the whole point of §10.7's provider set is that the vendors differ.
"""

SAMPLE_PER_LANGUAGE: Final = 5
"""Queries per language.

Five rather than fifty because this is a *mechanism* probe, not a measurement: the shapes it
compares differ by orders of magnitude, so a sample large enough to resolve a percentage point
would spend fifty times the vendor budget to say the same thing. The measurement is
`tools/free_stack_retrieval.py`'s job.
"""

LANGUAGE_FIELD: Final = "language"
"""OpenAlex's auto-detected language flag. Documented as unreliable (§10.7.1) and demonstrably
useful anyway — see the `openalex_filters` probe, which measures it rather than assuming."""


@dataclass
class Shape:
    """One query shape asked of one provider."""

    shape: str
    status: int | None = None
    total: int | None = None
    returned: int = 0
    kept: int = 0
    arabic_rows: int = 0
    error: str | None = None
    latency_ms: float = 0.0


@dataclass
class ProviderProbe:
    provider: str
    query_id: str
    language: str
    shapes: list[Shape] = field(default_factory=list)


def content_terms(text: str, limit: int = 4) -> list[str]:
    """The query's longest words, which is all this probe needs from a term extractor.

    Deliberately *not* the production planner: this file measures what the provider does with
    a shape, and borrowing the fix under test would make the evidence circular.
    """
    words = [word.strip("؟?.,،:;()[]\"'") for word in text.split()]
    words = [word for word in words if len(word) > 2]
    return sorted(words, key=len, reverse=True)[:limit]


async def openalex_shape(
    client: httpx2.AsyncClient,
    *,
    search: str,
    filters: str,
    key: str,
    mailto: str,
    limiter: Limiter,
) -> tuple[Shape, int]:
    started = time.perf_counter()
    params: dict[str, Any] = {"search": search, "per-page": 10, "api_key": key, "mailto": mailto}
    if filters:
        params["filter"] = filters
    await limiter.acquire()
    response = await client.get(OPENALEX_ENDPOINT, params=params, timeout=30.0)
    latency = (time.perf_counter() - started) * 1000
    shape = Shape(shape=f"{search!r}|{filters}", status=response.status_code, latency_ms=latency)
    if response.status_code != 200:
        shape.error = response.text[:200]
        return shape, 0
    payload = response.json()
    results = payload.get("results") or []
    shape.total = (payload.get("meta") or {}).get("count")
    shape.returned = len(results)
    shape.kept = sum(1 for item in results if openalex_candidate(item, language="en") is not None)
    shape.arabic_rows = sum(1 for item in results if (item.get("language") or "") == "ar")
    # OpenAlex bills per call against the daily budget, and reports the price in its own
    # headers, so the probe's cost is measured rather than assumed (§10.7.2).
    cost = int(response.headers.get("x-ratelimit-credits-used") or 0)
    return shape, cost


async def doaj_shape(client: httpx2.AsyncClient, *, query: str, limiter: Limiter) -> Shape:
    started = time.perf_counter()
    await limiter.acquire()
    response = await client.get(
        f"{ARTICLES_ENDPOINT}/{quote(query, safe='')}", params={"pageSize": 10}, timeout=30.0
    )
    latency = (time.perf_counter() - started) * 1000
    shape = Shape(shape=query, status=response.status_code, latency_ms=latency)
    if response.status_code != 200:
        shape.error = response.text[:200]
        return shape
    payload = response.json()
    results = payload.get("results") or []
    total = response.headers.get("x-total-count")
    shape.total = int(total) if total and total.isdigit() else None
    shape.returned = len(results)
    shape.kept = sum(1 for item in results if doaj_candidate(item, language="en") is not None)
    return shape


async def crossref_shape(
    client: httpx2.AsyncClient, *, field: str, query: str, mailto: str, limiter: Limiter
) -> Shape:
    started = time.perf_counter()
    await limiter.acquire()
    response = await client.get(
        CROSSREF_ENDPOINT,
        params={
            field: query,
            "rows": 10,
            "select": "DOI,title,abstract,issued,is-referenced-by-count,URL",
            "mailto": mailto,
        },
        timeout=30.0,
    )
    latency = (time.perf_counter() - started) * 1000
    shape = Shape(shape=f"{field}={query}", status=response.status_code, latency_ms=latency)
    if response.status_code != 200:
        shape.error = response.text[:200]
        return shape
    message = (response.json() or {}).get("message") or {}
    items = message.get("items") or []
    shape.total = message.get("total-results")
    shape.returned = len(items)
    found = (crossref_candidate(item, language="en") for item in items)
    shape.kept = len(candidates_in(each for each in found if each is not None))
    return shape


async def pubmed_shape(
    client: httpx2.AsyncClient, *, term: str, key: str, mailto: str, limiter: Limiter
) -> Shape:
    started = time.perf_counter()
    await limiter.acquire()
    response = await client.get(
        ESEARCH,
        params={
            "db": "pmc",
            "term": term,
            "retmode": "json",
            "retmax": 10,
            "api_key": key,
            "tool": "eulen",
            "email": mailto,
        },
        timeout=30.0,
    )
    latency = (time.perf_counter() - started) * 1000
    shape = Shape(shape=term, status=response.status_code, latency_ms=latency)
    if response.status_code != 200:
        shape.error = response.text[:200]
        return shape
    result = (response.json() or {}).get("esearchresult") or {}
    identifiers = result.get("idlist") or []
    shape.total = int(result.get("count") or 0)
    shape.returned = len(identifiers)
    if identifiers:
        await limiter.acquire()
        records = await client.get(
            EFETCH,
            params={
                "db": "pmc",
                "id": ",".join(str(value) for value in identifiers),
                "retmode": "xml",
                "api_key": key,
                "tool": "eulen",
                "email": mailto,
            },
            timeout=30.0,
        )
        if records.status_code != 200:
            shape.error = f"efetch {records.status_code}: {records.text[:200]}"
            return shape
        from eulen.knowledge.external.providers import parse_xml

        # Counted by the production parser, as every other provider's `kept` is. Counting the
        # `<article ` substring instead reported every fetched record as kept — groundable or
        # not — and missed an element written without attributes.
        root = parse_xml("pubmed", records.text)
        shape.kept = sum(
            1
            for article in root.iter("article")
            if pubmed_candidate(article, language="en") is not None
        )
    return shape


async def arxiv_shape(client: httpx2.AsyncClient, *, search_query: str, limiter: Limiter) -> Shape:
    started = time.perf_counter()
    await limiter.acquire()
    response = await client.get(
        ARXIV_ENDPOINT,
        params={"search_query": search_query, "max_results": 10, "sortBy": "relevance"},
        timeout=30.0,
    )
    latency = (time.perf_counter() - started) * 1000
    shape = Shape(shape=search_query, status=response.status_code, latency_ms=latency)
    if response.status_code != 200:
        shape.error = response.text[:200] or "(empty body)"
        return shape
    from eulen.knowledge.external.providers import parse_xml

    root = parse_xml("arxiv", response.text)
    entries = list(root.iter("{http://www.w3.org/2005/Atom}entry"))
    shape.total = len(entries)
    shape.returned = len(entries)
    shape.kept = sum(1 for entry in entries if arxiv_candidate(entry, language="en") is not None)
    return shape


async def springer_shape(
    client: httpx2.AsyncClient, *, query: str, key: str, limiter: Limiter
) -> Shape:
    started = time.perf_counter()
    await limiter.acquire()
    response = await client.get(
        OPEN_ACCESS_ENDPOINT, params={"q": query, "p": 10, "api_key": key}, timeout=30.0
    )
    latency = (time.perf_counter() - started) * 1000
    shape = Shape(shape=query, status=response.status_code, latency_ms=latency)
    if response.status_code != 200:
        shape.error = response.text[:200]
        return shape
    records = (response.json() or {}).get("records") or []
    shape.total = len(records)
    shape.returned = len(records)
    shape.kept = sum(1 for item in records if springer_candidate(item, language="en") is not None)
    return shape


async def probe_query(
    client: httpx2.AsyncClient,
    *,
    query_id: str,
    language: str,
    text: str,
    settings: Any,
    limiters: Mapping[str, Limiter],
    wanted: frozenset[str],
) -> tuple[list[ProviderProbe], int]:
    terms = content_terms(text)
    quoted = " ".join(f'"{term}"' for term in terms)
    or_terms = "(" + " OR ".join(f'"{term}"' for term in terms) + ")"
    # The language filter is an Arabic-only shape. Emitting it for English would issue a
    # byte-identical request under a label claiming otherwise, which is how a probe starts
    # reporting a difference that does not exist.
    language_filter = ",language:ar" if language == "ar" else ""
    journal_filter = " AND bibjson.journal.language:ar" if language == "ar" else ""
    credit_total = 0
    probes: list[ProviderProbe] = []

    if "openalex" in wanted:
        openalex = ProviderProbe("openalex", query_id, language)
        openalex_shapes = [
            ("shipping (sentence + has_abstract)", text, f"has_abstract:true{language_filter}"),
            ("and-all-terms", quoted, "has_abstract:true"),
            ("and-top-2-terms", " ".join(f'"{term}"' for term in terms[:2]), "has_abstract:true"),
            ("or-terms", or_terms, "has_abstract:true"),
        ]
        if language_filter:
            openalex_shapes.append(
                ("or-terms + language filter", or_terms, f"has_abstract:true{language_filter}")
            )
        for label, search, filters in openalex_shapes:
            shape, used = await openalex_shape(
                client,
                search=search,
                filters=filters,
                key=settings.openalex_api_key,
                mailto=settings.crossref_contact_email or "",
                limiter=limiters["openalex"],
            )
            shape.shape = f"{label} :: {shape.shape}"
            credit_total += used
            openalex.shapes.append(shape)
        probes.append(openalex)

    if "doaj" in wanted:
        doaj = ProviderProbe("doaj", query_id, language)
        for label, body in (
            ("shipping (sentence + journal language)", f"{text}{journal_filter}"),
            ("fielded or", f"(title:({or_terms}) OR abstract:({or_terms}))"),
            ("unfielded or", " OR ".join(terms)),
        ):
            shape = await doaj_shape(client, query=body, limiter=limiters["doaj"])
            shape.shape = f"{label} :: {body}"
            doaj.shapes.append(shape)
        probes.append(doaj)

    if "crossref" in wanted:
        crossref = ProviderProbe("crossref", query_id, language)
        for label, field_name in (
            ("shipping (query=)", "query"),
            ("bibliographic", "query.bibliographic"),
        ):
            shape = await crossref_shape(
                client,
                field=field_name,
                query=text if field_name == "query" else " ".join(terms),
                mailto=settings.crossref_contact_email or "",
                limiter=limiters["crossref"],
            )
            shape.shape = f"{label} :: {shape.shape}"
            crossref.shapes.append(shape)
        probes.append(crossref)

    if "pubmed" in wanted:
        pubmed = ProviderProbe("pubmed", query_id, language)
        for label, term in (
            ("shipping (sentence)", f"({text}) AND {OPEN_ACCESS_FILTER}"),
            ("content terms AND", f"({' AND '.join(terms)}) AND {OPEN_ACCESS_FILTER}"),
            ("the subset itself (degeneracy reference)", OPEN_ACCESS_FILTER),
        ):
            shape = await pubmed_shape(
                client,
                term=term,
                key=settings.pubmed_api_key or "",
                mailto=settings.crossref_contact_email or "",
                limiter=limiters["pubmed"],
            )
            shape.shape = f"{label} :: {term[:120]}"
            pubmed.shapes.append(shape)
        probes.append(pubmed)

    if "arxiv" in wanted:
        arxiv = ProviderProbe("arxiv", query_id, language)
        for label, search_query in (
            ("shipping (all:sentence)", f"all:{text}"),
            ("boolean", " AND ".join(f"all:{term}" for term in terms[:3])),
        ):
            shape = await arxiv_shape(client, search_query=search_query, limiter=limiters["arxiv"])
            shape.shape = f"{label} :: {shape.shape[:120]}"
            arxiv.shapes.append(shape)
        probes.append(arxiv)

    if "springer" in wanted:
        springer = ProviderProbe("springer", query_id, language)
        for label, query in (
            ("shipping (q=sentence)", text),
            ("boolean", " AND ".join(f'"{term}"' for term in terms[:3])),
        ):
            shape = await springer_shape(
                client,
                query=query,
                key=settings.springer_nature_api_key or "",
                limiter=limiters["springer"],
            )
            shape.shape = f"{label} :: {shape.shape[:120]}"
            springer.shapes.append(shape)
        probes.append(springer)

    return probes, credit_total


def sample_queries(limit: int) -> list[dict[str, Any]]:
    """`limit` queries per language, evenly spaced over the sorted ids.

    Even spacing rather than the first N so a single discipline cannot supply the whole
    sample, and deterministic so the sample is reproducible without recording it.
    """
    payload = json.loads(QUERIES.read_text(encoding="utf-8"))
    every = payload["queries"]
    chosen: list[dict[str, Any]] = []
    for language in ("en", "ar"):
        in_language = sorted(
            (row for row in every if row[LANGUAGE_FIELD] == language), key=lambda row: row["id"]
        )
        if not in_language:
            continue
        step = len(in_language) / limit
        chosen.extend(in_language[int(index * step)] for index in range(limit))
    return chosen


async def run(limit: int, wanted: frozenset[str]) -> int:
    settings = load_settings()
    queries = sample_queries(limit)
    limiters = {name: Limiter(rate) for name, rate in RATES.items()}
    probes: list[ProviderProbe] = []
    credit_total = 0

    async with clients.web(headers={"User-Agent": settings.fetch_user_agent}) as client:
        for row in queries:
            produced, used = await probe_query(
                client,
                query_id=row["id"],
                language=row["language"],
                text=row["text"],
                settings=settings,
                limiters=limiters,
                wanted=wanted,
            )
            credit_total += used
            probes.extend(produced)
            print(  # noqa: T201 — this is a CLI
                f"probed {row['id']} ({row['language']}) — {row['text'][:60]}"
            )

    document = {
        "_set": "free-stack-probes-v1",
        "_at": datetime.now(UTC).isoformat(),
        "_what": (
            "Each free academic provider asked the same question under several query shapes, "
            "recording the vendor's own total, the rows returned, and how many Eulen would keep."
        ),
        "_sample": {
            "queries_per_language": limit,
            "rule": "evenly spaced over the sorted query ids, so the sample is reproducible",
            "source": recorded(QUERIES),
        },
        "_openalex_credits_used": credit_total,
        "_openalex_credit_budget": 10000,
        "_reading": (
            "A `total` near a provider's whole subset means the query was discarded rather than "
            "answered — compare the pubmed rows against 'the subset itself'. A `kept` of 0 with a "
            "large `returned` means the provider answered but nothing it returned was groundable."
        ),
        "probes": [asdict(probe) for probe in probes],
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(  # noqa: T201 — this is a CLI
        f"\nwrote {OUTPUT} — {len(probes)} provider probes, {credit_total} OpenAlex credits"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--per-language", type=int, default=SAMPLE_PER_LANGUAGE)
    parser.add_argument(
        "--providers",
        default=",".join(RATES),
        help="comma-separated subset, so one provider can be re-probed after a cooldown",
    )
    arguments = parser.parse_args(argv)
    wanted = frozenset(name.strip() for name in arguments.providers.split(",") if name.strip())
    unknown = wanted - set(RATES)
    if unknown:
        parser.error(f"unknown providers: {', '.join(sorted(unknown))}")
    return asyncio.run(run(arguments.per_language, wanted))


if __name__ == "__main__":
    raise SystemExit(main())
