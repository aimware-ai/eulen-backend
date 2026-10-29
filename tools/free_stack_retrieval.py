"""Before/after measurement for §10.7's free academic stack.

**What this measures.** The stack's precision@10 was reported as 0.158 English and 0.071 Arabic
(`eval/launch/exa_vs_firecrawl.json`, §33.1 item 6). This tool re-measures the same quantity on
the same 100 queries after the query-construction, routing and fusion work, so the two numbers
are comparable rather than merely both true.

**Two arms, one variable.** `before` reproduces the shipping request shapes — the student's
sentence sent to each provider as it was, keyed where the deployment now holds a key — and
`after` runs the same six providers through `query.build`, `plans.select` and `fusion.fuse`.
Everything else is held fixed: the same queries, the same `LIMIT`, the same providers, the same
credentials, the same grader, the same identity rule. The arms differ only in how the question
is asked and in what order the answers are put.

**Why the `before` shapes are re-implemented here rather than imported.** The providers no
longer contain them. A measurement that imported the fix it is testing would report on a system
nobody shipped, so the legacy shapes live in this file exactly as item 6's `OA` arm kept
OpenAlex's legacy shape next to the production class.

**Relevance is graded, because a student's question has no label set.** Each unique
(query, work) pair is graded 0–3 against the question on the work's own title and abstract by
the production model on the production route, blind to which arm returned it, with
`relevant = grade >= 2` — item 6's rule, kept so the numbers are comparable.

```
uv run --env-file .env python -m tools.free_stack_retrieval
```

**Its model spend is §18.9 Group D, `activity = paper_retrieval_comparison`** (§32.72). The
grader is §33.1 item 6's grader, on item 6's rule, over item 6's query set — the same activity,
so the same member — and every graded batch is recorded to §25.2's stream through
`tools/spend.py`'s development recorder with the provider's own reported `usage`. The member's
name predates this round's scoping and is deliberately unchanged: renaming a closed enum's member
would orphan the rows already filed under it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, TextIO
from urllib.parse import quote

import httpx2

from config import load_settings
from eulen.accounts.events.activity import Activity
from eulen.knowledge.external import query
from eulen.knowledge.external.fusion import fuse
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.providers import AcademicProvider
from eulen.knowledge.external.providers.arxiv import ArxivProvider
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.doaj import DoajProvider
from eulen.knowledge.external.providers.openalex import OpenAlexProvider
from eulen.knowledge.external.providers.pubmed import PubMedProvider
from eulen.knowledge.external.providers.springer import SpringerProvider
from eulen.knowledge.models import DocumentKind
from tools import clients
from tools import free_stack_plans_v1 as plans
from tools.paper_retrieval_comparison import (
    GRADE_BATCH,
    Limiter,
    Work,
    grade_batch,
    key_from_url,
    paired,
)
from tools.paths import REPOSITORY_ROOT
from tools.spend import recorder as spend_recorder

QUERIES: Final = REPOSITORY_ROOT / "eval/websearch/queries-v1.json"
OUTPUT: Final = REPOSITORY_ROOT / "eval/launch/free_stack_retrieval.json"
RAW: Final = REPOSITORY_ROOT / "eval/papers/free-stack-raw-v1.jsonl"
GRADES: Final = REPOSITORY_ROOT / "eval/papers/free-stack-grades-v1.jsonl"

LIMIT: Final = 10
"""Results per arm per query — item 6's depth, so the two measurements are the same question."""

RELEVANT_AT: Final = 2
BOOTSTRAP: Final = 10_000
SEED: Final = 20260919

RATES: Final[dict[str, float]] = {
    "openalex": 5.0,
    "doaj": 2.0,
    "crossref": 3.0,
    "pubmed": 10.0,
    "arxiv": 1.0 / 3.0,
    "springer": 100.0 / 60.0,
}


@dataclass
class Discovery:
    arm: str
    query_id: str
    language: str
    works: list[Work] = field(default_factory=list)
    calls: int = 0
    errors: int = 0
    latency_ms: float = 0.0
    per_provider: dict[str, list[Work]] = field(default_factory=dict)
    """Each provider's own ranked list, before any merging.

    **Recorded because the merge is what the ablation is about.** With every provider's list kept
    separately, the four ablation arms — legacy or improved construction, crossed with legacy or
    fused ordering — are *derivable offline from one campaign* rather than needing four passes:
    the candidates are identical and only the ordering differs, which is what makes the
    comparison paired within a query rather than merely paired between arms. It also makes
    leave-one-provider-out contribution analysis possible at all: without per-provider lists,
    "what would the stack lose without DOAJ" is unanswerable from the evidence.

    Costs nothing at run time and roughly triples the size of the raw file, which is a fair
    trade for turning one network campaign into four analyses.
    """

    failures: dict[str, str] = field(default_factory=dict)
    """Provider name to the exception class that took it out, this query.

    A bare error count cannot distinguish "DOAJ is blocked" from "arXiv throttled", and the two
    have opposite remedies. Recorded as the class name rather than the message because §21.1
    scrubs provider text and an exception message can carry a response body.
    """


def now() -> datetime:
    """The clock every record this tool writes is stamped with.

    One seam rather than a call at each field, so a reproduction test can hold time still and
    compare a regenerated record with the committed one byte for byte."""
    return datetime.now(UTC)


def key_of(candidate: ExternalCandidate) -> str:
    """The canonical identity, exactly as item 6 derived it.

    `key_from_url` is item 6's own function, imported rather than reimplemented: the identity
    rule is what makes a work returned by two arms one work, and two implementations of it that
    drifted would make the two measurements incomparable in a way no metric would reveal.
    """
    key = candidate.canonical_id
    if key.startswith("url:") or ":" not in key:
        key = key_from_url(candidate.url) or key
    return key


def to_works(candidates: tuple[ExternalCandidate, ...], *, limit: int = LIMIT) -> list[Work]:
    """The first `limit` distinct works, in the order the arm ranked them."""
    seen: set[str] = set()
    works: list[Work] = []
    for candidate in candidates:
        key = key_of(candidate)
        if not key or key in seen:
            continue
        seen.add(key)
        works.append(
            Work(
                key=key,
                rank=len(works),
                title=candidate.title,
                abstract=candidate.text,
                passage="",
                url=candidate.url,
                doi=(
                    candidate.canonical_id.removeprefix("doi:")
                    if candidate.canonical_id.startswith("doi:")
                    else ""
                ),
                authors=(),
                year=None,
                venue="",
                language=candidate.language,
            )
        )
        if len(works) >= limit:
            break
    return works


def as_candidate(work: Work) -> ExternalCandidate:
    """One recorded `Work` back as the `ExternalCandidate` `fusion.fuse` consumes.

    `canonical_id` is set to the recorded `key`, which is `key_of`'s own output. That is the
    only faithful choice: the provider's raw identifier was not recorded, and `key_of` is the
    canonicalising step that made two providers' copies of one work one work. Re-deriving an
    identity here would be a second identity scheme, which is exactly what the measurement
    must not have — so the recorded key *is* the identity and `key_of` re-applied to it is a
    no-op.

    The remaining fields are carried because `fuse` merges duplicates by their longest text
    and `to_works` reads title, text, URL and language from the survivor; leaving them empty
    would change which copy of a shared work survives, and therefore the recorded titles a
    reader checks the reconstruction against. `kind` is the paper kind every provider in this
    stack produces, and never reaches the fused order.
    """
    return ExternalCandidate(
        canonical_id=work.key,
        title=work.title,
        text=work.abstract,
        language=work.language,
        kind=DocumentKind.PAPER,
        url=work.url,
    )


def load_grades(path: Path) -> dict[tuple[str, str], int]:
    """Every graded `(query, work)` pair, as the grader recorded it."""
    grades: dict[tuple[str, str], int] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            stored = json.loads(line)
            grades[(stored["query_id"], stored["key"])] = stored["grade"]
    return grades


def graded_pairs(path: Path) -> set[tuple[str, str]]:
    """The `(query, work)` pairs already graded at `path` — none when nothing has been yet."""
    done: set[tuple[str, str]] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                stored = json.loads(line)
                done.add((stored["query_id"], stored["key"]))
    return done


def append_grades(handle: TextIO, query_id: str, batch: list[Work], marks: list[int]) -> int:
    """One graded batch appended to an open grades file, a row per work; the rows written."""
    for work, mark in zip(batch, marks, strict=True):
        handle.write(
            json.dumps(
                {
                    "query_id": query_id,
                    "key": work.key,
                    "grade": mark,
                    "title": work.title[:200],
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    return len(batch)


def arm_works(path: Path, *, arm: str, language: str) -> dict[str, list[Work]]:
    """One arm's merged list per query, for one language, from a campaign's raw rows."""
    works: dict[str, list[Work]] = {}
    for line in path.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        if payload["arm"] == arm and payload["language"] == language:
            works[payload["query_id"]] = [Work(**work) for work in payload["works"]]
    return works


def per_provider_lists(path: Path) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Each query's recorded per-provider lists, as stored, from a campaign's raw rows."""
    recorded: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for line in path.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        recorded[payload["query_id"]] = dict(payload["per_provider"].items())
    return recorded


# --------------------------------------------------------------------------------------
# The `before` arm: the shipping request shapes, verbatim
# --------------------------------------------------------------------------------------


async def discover_before(
    client: httpx2.AsyncClient,
    settings: Any,
    *,
    text: str,
    language: str,
    limiters: dict[str, Limiter],
    only: frozenset[str] | None = None,
) -> Discovery:
    """Every provider asked the way it was asked before this change.

    `only` restricts the harvest to the named providers, which is how a later pass re-asks the
    ones a first pass was refused by without spending another OpenAlex search on the rest. Absent,
    all six are asked, as the tuning campaign asked them.

    One call per provider, the student's sentence in whichever parameter that provider's module
    used, and no fusion: the works are concatenated in provider order and cut at `LIMIT`, which
    is what `AcademicSource` did.

    **Each provider gets its own limiter.** An earlier version of this function took a single
    limiter that all six calls awaited, which paced Crossref, PubMed, arXiv and Springer at
    OpenAlex's five requests a second and earned a stream of `429`s from arXiv — whose documented
    rate is one request per three seconds. A `before` arm that trips a vendor's limiter is not the
    stack as it shipped; it is a stack with a defect this file introduced, so it is recorded as a
    deviation in the pre-registration rather than quietly repaired.
    """
    arabic = language.casefold().startswith("ar")
    calls = 0

    async def openalex() -> tuple[ExternalCandidate, ...]:
        nonlocal calls
        filters = "has_abstract:true" + (",language:ar" if arabic else "")
        await limiters["openalex"].acquire()
        calls += 1
        response = await client.get(
            "https://api.openalex.org/works",
            params={
                "search": text,
                "filter": filters,
                "per-page": LIMIT,
                "api_key": settings.openalex_api_key,
                "mailto": settings.crossref_contact_email,
            },
            timeout=30.0,
        )
        if response.status_code != 200:
            return ()
        from eulen.knowledge.external.providers.openalex import _as_candidate

        return tuple(
            candidate
            for item in (response.json().get("results") or ())
            if (candidate := _as_candidate(item, language=language)) is not None
        )

    async def doaj() -> tuple[ExternalCandidate, ...]:
        nonlocal calls
        body = f"{text} AND bibjson.journal.language:ar" if arabic else text
        await limiters["doaj"].acquire()
        calls += 1
        response = await client.get(
            f"https://doaj.org/api/search/articles/{quote(body, safe='')}",
            params={"pageSize": LIMIT},
            timeout=30.0,
        )
        if response.status_code != 200:
            return ()
        from eulen.knowledge.external.providers.doaj import _as_candidate

        return tuple(
            candidate
            for item in (response.json().get("results") or ())
            if (candidate := _as_candidate(item, language=language)) is not None
        )

    async def crossref() -> tuple[ExternalCandidate, ...]:
        nonlocal calls
        await limiters["crossref"].acquire()
        calls += 1
        response = await client.get(
            "https://api.crossref.org/works",
            params={
                "query": text,
                "rows": LIMIT,
                "select": "DOI,title,abstract,issued,is-referenced-by-count,URL",
                "mailto": settings.crossref_contact_email,
            },
            timeout=30.0,
        )
        if response.status_code != 200:
            return ()
        from eulen.knowledge.external.providers.crossref import _as_candidate

        return tuple(
            candidate
            for item in ((response.json().get("message") or {}).get("items") or ())
            if (candidate := _as_candidate(item, language=language)) is not None
        )

    async def pubmed() -> tuple[ExternalCandidate, ...]:
        nonlocal calls
        params: dict[str, Any] = {
            "db": "pmc",
            "term": f"({text}) AND pubmed pmc open access[filter]",
            "retmode": "json",
            "retmax": 25,
        }
        if settings.pubmed_api_key:
            params["api_key"] = settings.pubmed_api_key
        await limiters["pubmed"].acquire()
        calls += 1
        found = await client.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
            params=params,
            timeout=30.0,
        )
        if found.status_code != 200:
            return ()
        identifiers = (found.json().get("esearchresult") or {}).get("idlist") or []
        if not identifiers:
            return ()
        await limiters["pubmed"].acquire()
        calls += 1
        records = await client.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
            params={"db": "pmc", "id": ",".join(str(i) for i in identifiers), "retmode": "xml"},
            timeout=30.0,
        )
        if records.status_code != 200:
            return ()
        from eulen.knowledge.external.providers import parse_xml
        from eulen.knowledge.external.providers.pubmed import _as_candidate

        root = parse_xml("pubmed", records.text)
        return tuple(
            candidate
            for article in root.iter("article")
            if (candidate := _as_candidate(article, language=language)) is not None
        )

    async def arxiv() -> tuple[ExternalCandidate, ...]:
        nonlocal calls
        await limiters["arxiv"].acquire()
        calls += 1
        response = await client.get(
            "https://export.arxiv.org/api/query",
            params={"search_query": f"all:{text}", "max_results": LIMIT, "sortBy": "relevance"},
            timeout=30.0,
        )
        if response.status_code != 200:
            return ()
        from eulen.knowledge.external.providers import parse_xml
        from eulen.knowledge.external.providers.arxiv import _as_candidate

        root = parse_xml("arxiv", response.text)
        return tuple(
            candidate
            for entry in root.iter("{http://www.w3.org/2005/Atom}entry")
            if (candidate := _as_candidate(entry, language=language)) is not None
        )

    async def springer() -> tuple[ExternalCandidate, ...]:
        nonlocal calls
        if not settings.springer_nature_api_key:
            return ()
        await limiters["springer"].acquire()
        calls += 1
        response = await client.get(
            "https://api.springernature.com/openaccess/json",
            params={"q": text, "p": min(LIMIT, 50), "api_key": settings.springer_nature_api_key},
            timeout=30.0,
        )
        if response.status_code != 200:
            return ()
        from eulen.knowledge.external.providers.springer import _as_candidate

        return tuple(
            candidate
            for item in (response.json().get("records") or ())
            if (candidate := _as_candidate(item, language=language)) is not None
        )

    started = time.perf_counter()
    asked = {
        "openalex": openalex,
        "doaj": doaj,
        "crossref": crossref,
        "pubmed": pubmed,
        "arxiv": arxiv,
        "springer": springer,
    }
    names = tuple(name for name in asked if only is None or name in only)
    harvest = await asyncio.gather(*(asked[name]() for name in names), return_exceptions=True)
    errors = 0
    ranked: dict[str, tuple[ExternalCandidate, ...]] = {}
    failures: dict[str, str] = {}
    for name, result in zip(names, harvest, strict=True):
        if isinstance(result, BaseException):
            errors += 1
            failures[name] = type(result).__name__
            continue
        ranked[name] = result
    # Recorded per provider and then concatenated in declaration order, which is exactly what the
    # legacy stack did: `_deduplicate` merged the lists in this order and nothing re-sorted them.
    return Discovery(
        arm="before",
        query_id="",
        language=language,
        works=to_works(tuple(candidate for result in ranked.values() for candidate in result)),
        calls=calls,
        errors=errors,
        latency_ms=(time.perf_counter() - started) * 1000,
        per_provider={name: to_works(result) for name, result in ranked.items()},
        failures=failures,
    )


# --------------------------------------------------------------------------------------
# The `after` arm: the production adapters, planner, routing and fusion
# --------------------------------------------------------------------------------------


async def discover_after(
    client: httpx2.AsyncClient,
    settings: Any,
    providers: tuple[AcademicProvider, ...],
    *,
    text: str,
    language: str,
    translated: tuple[str, ...],
    limiters: dict[str, Limiter],
) -> Discovery:
    """Every provider asked the way this change asks it, then fused.

    No database and no reranker: this measures what the *providers* return and how the rung
    orders it, which is the quantity item 6's precision@10 measured. The rerank stage is
    deliberately out of the loop so the comparison isolates retrieval and fusion.
    """
    plan = query.build(text, language=language, translated=translated)
    policies = plans.select(
        language,
        available=frozenset(provider.name for provider in providers),
        translated=bool(plan.translated),
    )
    by_name = {provider.name: provider for provider in providers}

    async def one(policy: plans.ProviderPlan) -> tuple[ExternalCandidate, ...]:
        await limiters[policy.provider].acquire()
        return await by_name[policy.provider].search(
            plan,
            policy=policy,
            language=language,
            limit=LIMIT,
            timeout=30.0,
        )

    started = time.perf_counter()
    harvest = await asyncio.gather(*(one(policy) for policy in policies), return_exceptions=True)
    ranked: dict[str, tuple[ExternalCandidate, ...]] = {}
    errors = 0
    failures: dict[str, str] = {}
    for policy, result in zip(policies, harvest, strict=True):
        if isinstance(result, BaseException):
            errors += 1
            failures[policy.provider] = type(result).__name__
            continue
        ranked[policy.provider] = result
    fused = fuse(ranked, weights={policy.provider: policy.weight for policy in policies})
    return Discovery(
        arm="after",
        query_id="",
        language=language,
        works=to_works(fused),
        calls=len(policies),
        errors=errors,
        latency_ms=(time.perf_counter() - started) * 1000,
        per_provider={name: to_works(result) for name, result in ranked.items()},
        failures=failures,
    )


def load_queries(limit: int) -> list[dict[str, Any]]:
    rows = json.loads(QUERIES.read_text(encoding="utf-8"))["queries"]
    if not limit:
        return list(rows)
    kept: list[dict[str, Any]] = []
    for language in ("en", "ar"):
        in_language = [row for row in rows if row["language"] == language]
        kept.extend(in_language[:limit])
    return kept


async def discover(limit: int) -> int:
    settings = load_settings()
    queries = load_queries(limit)
    limiters = {name: Limiter(rate) for name, rate in RATES.items()}
    rows: list[Discovery] = []

    async with clients.web(
        headers={"User-Agent": settings.fetch_user_agent}, timeout=60.0
    ) as client:
        providers = (
            OpenAlexProvider(
                client, api_key=settings.openalex_api_key, mailto=settings.crossref_contact_email
            ),
            DoajProvider(client),
            CrossrefProvider(client, contact_email=settings.crossref_contact_email),
            PubMedProvider(
                client,
                api_key=settings.pubmed_api_key,
                contact_email=settings.crossref_contact_email,
            ),
            ArxivProvider(client),
            SpringerProvider(client, api_key=settings.springer_nature_api_key),
        )
        for row in queries:
            before = await discover_before(
                client,
                settings,
                text=row["text"],
                language=row["language"],
                limiters=limiters,
            )
            after = await discover_after(
                client,
                settings,
                providers,
                text=row["text"],
                language=row["language"],
                translated=(),
                limiters=limiters,
            )
            for record in (before, after):
                record.query_id = row["id"]
                rows.append(record)
            print(  # noqa: T201 — this is a CLI
                f"{row['id']} before={len(before.works)} after={len(after.works)}",
                flush=True,
            )

    RAW.parent.mkdir(parents=True, exist_ok=True)
    with RAW.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps({"_set": "free-stack-raw-v1", "_limit": LIMIT}) + "\n")
        for record in rows:
            handle.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")
    print(f"wrote {RAW} — {len(rows)} discoveries")  # noqa: T201 — this is a CLI
    return 0


async def grade() -> int:
    settings = load_settings()

    rows: list[Discovery] = []
    for line in RAW.read_text(encoding="utf-8").splitlines()[1:]:
        if line.strip():
            payload = json.loads(line)
            rows.append(
                Discovery(
                    arm=payload["arm"],
                    query_id=payload["query_id"],
                    language=payload["language"],
                    calls=payload["calls"],
                    errors=payload["errors"],
                    latency_ms=payload["latency_ms"],
                    works=[Work(**work) for work in payload["works"]],
                    per_provider={
                        name: [Work(**work) for work in provider_works]
                        for name, provider_works in (payload.get("per_provider") or {}).items()
                    },
                    failures=dict(payload.get("failures") or {}),
                )
            )

    queries = {row["id"]: row for row in load_queries(0)}
    pools: dict[str, dict[str, Work]] = {}
    for record in rows:
        pool = pools.setdefault(record.query_id, {})
        for work in record.works:
            pool.setdefault(work.key, work)
        # Pooled from the per-provider lists as well, not only from the merged output.
        #
        # A work that a provider ranked inside its own top ten but that fusion pushed below the
        # arm's cutoff appears in `per_provider` and nowhere in `works`. Leaving it ungraded would
        # silently count it as irrelevant, which does not matter for the arm that hid it and
        # matters a great deal for the ablation arms: `L2` concatenates the per-provider lists,
        # so it surfaces exactly those works, and every one of them would then score zero for
        # reasons that have nothing to do with the ordering being compared. The pool has to be
        # the widest set of works any derived arm can rank.
        for provider_works in record.per_provider.values():
            for work in provider_works:
                pool.setdefault(work.key, work)

    done = graded_pairs(GRADES)

    client = clients.model(settings)
    rng = random.Random(SEED)
    graded = 0
    async with clients.web(timeout=30) as http:
        spend = spend_recorder(settings, http, Activity.PAPER_RETRIEVAL_COMPARISON)
        with GRADES.open("a", encoding="utf-8") as handle:
            for query_id, pool in pools.items():
                pending = [work for key, work in pool.items() if (query_id, key) not in done]
                if not pending:
                    continue
                rng.shuffle(pending)
                for start in range(0, len(pending), GRADE_BATCH):
                    batch = pending[start : start + GRADE_BATCH]
                    marks, usage = await grade_batch(client, settings, queries[query_id], batch)
                    if usage is not None:
                        await spend.record(usage)
                    graded += append_grades(handle, query_id, batch, marks)
                    handle.flush()
                print(f"graded {query_id}: {len(pending)} works", flush=True)  # noqa: T201 — CLI
    print(f"graded {graded} pairs")  # noqa: T201 — this is a CLI
    print(json.dumps(spend.report(), ensure_ascii=False))  # noqa: T201 — this is a CLI
    return 0


def report() -> int:
    rows: list[Discovery] = []
    for line in RAW.read_text(encoding="utf-8").splitlines()[1:]:
        if line.strip():
            payload = json.loads(line)
            rows.append(
                Discovery(
                    arm=payload["arm"],
                    query_id=payload["query_id"],
                    language=payload["language"],
                    works=[Work(**work) for work in payload["works"]],
                )
            )

    grades = load_grades(GRADES)

    by_arm: dict[tuple[str, str], list[float]] = {}
    detail: dict[str, Any] = {}
    for record in rows:
        relevant = [
            work
            for work in record.works
            if grades.get((record.query_id, work.key), -1) >= RELEVANT_AT
        ]
        # Item 6's denominator: the works the arm actually returned, not the depth it was allowed.
        # The two agree only for an arm that always fills ten slots, and the `before` arm does not
        # — it returns 5.8 works per Arabic query — so dividing by `LIMIT` would report a lower
        # precision for the arm that returned *less* noise rather than the same quality over a
        # shorter list. The registered rule is the returned denominator, so that is what ships.
        precision = len(relevant) / len(record.works) if record.works else 0.0
        by_arm.setdefault((record.arm, record.language), []).append(precision)
        detail.setdefault(record.query_id, {}).setdefault(record.arm, {})["precision"] = precision
        detail[record.query_id][record.arm]["returned"] = len(record.works)

    summary: dict[str, Any] = {}
    for language in ("en", "ar"):
        before = by_arm.get(("before", language), [])
        after = by_arm.get(("after", language), [])
        if not before or not after:
            continue
        interval = paired(after, before, random.Random(SEED))
        summary[language] = {
            "queries": len(before),
            "before_precision_at_10": round(statistics.mean(before), 4),
            "after_precision_at_10": round(statistics.mean(after), 4),
            "paired_difference": round(interval["difference"], 4),
            "low": round(interval["low"], 4),
            "high": round(interval["high"], 4),
        }

    document = {
        "_set": "free-stack-retrieval-v1",
        "_at": now().isoformat(),
        "_what": (
            "Precision@10 for the free academic stack before and after the query-construction, "
            "routing and fusion change, on the 100 queries §33.1 item 6 used."
        ),
        "_grading": (
            "the production model on the production route, 0-3 against the question on the "
            "work's own title and abstract, blind to which arm returned it; item 6's grader"
        ),
        "_relevant_at": RELEVANT_AT,
        "_bootstrap": {"resamples": BOOTSTRAP, "seed": SEED},
        "summary": summary,
        "per_query": detail,
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))  # noqa: T201 — this is a CLI
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("discover", help="run both arms over the query set")
    run.add_argument("--limit-queries", type=int, default=0, help="queries per language")
    sub.add_parser("grade", help="grade every unique (query, work) pair")
    sub.add_parser("report", help="compute precision@10 before and after")
    arguments = parser.parse_args(argv)
    if arguments.command == "discover":
        return asyncio.run(discover(arguments.limit_queries))
    if arguments.command == "grade":
        return asyncio.run(grade())
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
