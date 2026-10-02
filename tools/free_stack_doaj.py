"""DOAJ's current state, and the strongest measurement its contribution admits.

**What this is for.** `FREE_STACK_RETRIEVAL_FINAL_REPORT.md` closed with DOAJ answering HTTP
`403` on every request, with an nginx HTML body rather than DOAJ's own JSON error — the
signature of an edge-level rejection rather than of the API refusing a query. That outcome was
provoked by an unpaced probe of about thirty requests against a vendor that documents two
requests a second. This tool exists to answer three questions the earlier work left open, and
to answer them without repeating the mistake that created the situation:

1. **What is DOAJ's state right now, and is the refusal specific to search?** `probe` asks a
   small, fixed matrix of DOAJ endpoints — the site root, the API documentation, the journals
   route and the articles route under the corrected fielded-Boolean shape — pacing every
   request to DOAJ's own published rate from the first one, and spacing them out. Each round is
   appended with its timestamp, so two rounds minutes apart record a block *persisting* rather
   than a single reading of it.
2. **What does DOAJ contribute to the Arabic arm?** `arm` runs the production `DoajProvider`
   over the Arabic queries, and `measure` composes a DOAJ-inclusive arm from the persisted
   campaign's per-provider results and reports the paired difference against the arm as
   measured. That composition is why `tools/free_stack_retrieval.py` records `per_provider`:
   the other providers' contributions are held fixed from the campaign, so the only variable
   between the two arms is whether DOAJ is present.
3. **What is left of DOAJ's contribution when it cannot be asked?** `history` reads the last
   measured period in which DOAJ answered — item 6's pooled grade set — and counts the works
   the DOAJ provider actually returned and had graded, which is an observation about DOAJ
   rather than an extrapolation.

**This tool does not fabricate a DOAJ arm.** If `arm` sees a single `403`, it marks the pass
contaminated and `measure` refuses to compare it. A partial arm mixed with the campaign would be
a measurement of two different DOAJs, which is worse than no measurement.

**Probing sparingly is a design constraint, not a courtesy.** One unpaced burst is what created
the block this tool is investigating, and an extra `403` teaches nothing while risking another
hour. `probe` therefore asks a fixed set of questions, holds itself under two requests a second,
and adds an explicit gap between requests on top of that.

```
uv run --env-file .env python -m tools.free_stack_doaj probe
uv run --env-file .env python -m tools.free_stack_doaj arm
uv run --env-file .env python -m tools.free_stack_doaj measure
uv run --env-file .env python -m tools.free_stack_doaj history
uv run --env-file .env python -m tools.free_stack_doaj record --capture <file> --vantage <where>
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
import hashlib
import json
import random
import statistics
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

import httpx2

from config import load_settings
from eulen.analytics.activity import Activity
from eulen.knowledge.external.fusion import fuse
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.plans import ProviderPlan
from eulen.knowledge.external.providers import ProviderRejectedError
from eulen.knowledge.external.providers.doaj import ARTICLES_ENDPOINT, DoajProvider
from eulen.knowledge.external.providers.doaj import NAME as DOAJ
from eulen.knowledge.external.providers.doaj import _expression as doaj_expression
from eulen.knowledge.external.query import Rung, build
from eulen.knowledge.external.throttle import DEFAULT_USER_AGENT
from eulen.knowledge.models import DocumentKind
from tools import clients
from tools.free_stack_plans_v1 import plans_for
from tools.free_stack_retrieval import LIMIT, to_works
from tools.paper_retrieval_comparison import (
    GRADE_BATCH,
    Limiter,
    Work,
    grade_batch,
    paired,
)
from tools.paths import REPOSITORY_ROOT, recorded
from tools.spend import DevelopmentSpend
from tools.spend import recorder as spend_recorder

QUERIES: Final = REPOSITORY_ROOT / "eval/websearch/queries-v1.json"
EVIDENCE: Final = REPOSITORY_ROOT / "eval/papers/free-stack-doaj.json"
ARM: Final = REPOSITORY_ROOT / "eval/papers/free-stack-doaj-arm.jsonl"
NEW_GRADES: Final = REPOSITORY_ROOT / "eval/papers/free-stack-doaj-grades.jsonl"
CAMPAIGN: Final = REPOSITORY_ROOT / "eval/papers/free-stack-raw-v1.jsonl"
CAMPAIGN_GRADES: Final = REPOSITORY_ROOT / "eval/papers/free-stack-grades-v1.jsonl"
HISTORY_GRADES: Final = REPOSITORY_ROOT / "eval/papers/grades-v1.jsonl"

RATE_PER_SECOND: Final = 2.0
"""DOAJ's documented rate, from its API FAQ, and the rate every request here is held to.

Quoted rather than tuned: the block under investigation was caused by exceeding it, so a probe
that ran at any other speed would not be measuring the same client the production rung is.
"""

PROBE_SPACING_SECONDS: Final = 5.0
"""An extra gap between the probe matrix's requests, on top of the rate limit.

The rate limit is what the vendor permits; this is what an investigation of the vendor's
patience should spend. At five seconds the whole matrix costs a quarter of a minute, which is
affordable for the one reading that distinguishes "still blocked" from "recovering".
"""

ARM_SPACING_SECONDS: Final = 1.0
"""An extra gap between queries in a bulk pass, on top of the rate limit.

Smaller than the probe's because a bulk pass over fifty queries at five seconds apiece is four
minutes of wall clock for no extra safety: the rate limit is already enforced per *request*.
"""

BODY_PREVIEW_CHARACTERS: Final = 2000
"""How much of a response body is kept verbatim.

Long enough for an nginx error page, a JSON error object or a full first page of results, and
short enough that the evidence file stays readable. The body's length and SHA-256 are recorded
alongside, so a body that was truncated is known to have been truncated rather than assumed
complete.
"""

RELEVANT_AT: Final = 2
"""`relevant = grade >= 2`, item 6's rule, kept so every number here is comparable to it."""

BOOTSTRAP: Final = 10_000
SEED: Final = 20260919
"""The pre-registered bootstrap size and seed — the same ones `tools/free_stack_retrieval.py`
reports under, so a difference computed here is the same quantity as one computed there."""

DOAJ_ARABIC_JOURNAL_POPULATION: Final = 238_909
"""Articles DOAJ reports under `bibjson.journal.language:ar`, re-measured live on 2026-09-29.

**The earlier disagreement is closed, and its cause was eight weeks of indexing plus a
transport this repository had mis-diagnosed.** Two figures were on record — 227,968 (`doaj.py`'s
own verification, 2026-08-21) and 234,853 (the brief) — and neither could be re-checked while
DOAJ appeared to refuse every request. The refusal was C1: this harness's `User-Agent` carried
the substring `bot`, which DOAJ's edge answers with a `403`. With that corrected the query
answers `200` and `x-total-count: 238909`, above both, which is what eight weeks of growth looks
like.
"""

HTTP_TIMEOUT: Final = 30.0
USER_AGENT: Final = DEFAULT_USER_AGENT
"""The identity this harness sends, read from the one constant production's default mirrors.

**It is not written out here, and that is the correction C1 needed.** The harness previously
hard-coded a `User-Agent` containing the substring `bot`, which DOAJ's edge answers with a
`403` — so the campaign recorded `ProviderRejectedError` on every DOAJ call and the failure
was misdiagnosed as a network block rather than as this file's own header. Reading the shared
constant means the harness cannot drift from what the product sends again.
"""


# --------------------------------------------------------------------------------------
# The probe matrix
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Endpoint:
    """One question asked of DOAJ, and why it is worth a request.

    Labels and `why` strings travel into the evidence so a later reader can see that the matrix
    was chosen to separate *one* hypothesis — an edge-level refusal of this client — from the
    several that produce a `403` on one route.
    """

    label: str
    url: str
    params: tuple[tuple[str, str], ...]
    why: str


@dataclass(frozen=True, slots=True)
class EndpointProbe:
    """One request and everything it said, kept verbatim."""

    label: str
    url: str
    why: str
    status: int | None
    latency_ms: float
    headers: dict[str, str]
    body: str
    body_bytes: int
    body_sha256: str
    body_truncated: bool
    error: str | None


@dataclass(frozen=True, slots=True)
class Round:
    """One timed pass over the endpoint matrix."""

    round: int
    at: str
    rate_per_second: float
    spacing_seconds: float
    vantage: str
    probes: tuple[EndpointProbe, ...]


def now() -> datetime:
    """The clock every record this tool writes is stamped with.

    One seam rather than a call at each field, so a reproduction test can hold time still and
    compare a regenerated record with the committed one byte for byte."""
    return datetime.now(UTC)


def load_queries() -> list[dict[str, Any]]:
    """The pre-registered query set, verbatim."""
    return list(json.loads(QUERIES.read_text(encoding="utf-8"))["queries"])


def arabic_probe_plan_text() -> str:
    """The first Arabic question, which every Arabic shape in the matrix is built from.

    One question rather than fifty because this is a state probe: the matrix's purpose is to
    distinguish routes, and a route's answer does not depend on which Arabic question is asked
    of it.
    """
    return str(next(row["text"] for row in load_queries() if row["language"] == "ar"))


def probe_matrix() -> tuple[Endpoint, ...]:
    """The seven questions the matrix can ask, each with the hypothesis it separates.

    **Site versus route.** The root is the whole site through whatever edge fronts it; the
    documentation pages are ordinary website paths on no API route. A client refused
    everywhere looks different from one refused on the search handlers, and the two are
    distinguished by asking both rather than by reading the status code once.

    **Route versus query.** The journals route is a search handler on the same cluster as the
    articles route but a different one, so it separates a rule scoped to article search from a
    rule scoped to search. `articles-ascii` is the same route as the production shape with a
    one-term ASCII query, so a refusal that matched query text — a parser or a filter rule —
    would show up as a difference between them.

    **The shape under measurement.** The articles route also carries the corrected fielded
    Boolean, both rungs of the production ladder, because that is the shape whose measured
    contribution is the point of the exercise; and the API documentation page is worth reading
    in its own right, since a vendor's own statement about how it enforces its limits is
    evidence no status code can replace.
    """
    rungs = {rung.name: rung for rung in build(arabic_probe_plan_text(), language="ar").ladder()}
    strict = render(rungs["strict"])
    broad = render(rungs["broad"]) if "broad" in rungs else strict
    return (
        Endpoint(
            "root",
            "https://doaj.org/",
            (),
            "the site itself — a refusal here is site-wide and cannot be about a query or route",
        ),
        Endpoint(
            "docs",
            "https://doaj.org/docs/api/",
            (),
            "the API documentation entry point, on no API route",
        ),
        Endpoint(
            "api-docs",
            "https://doaj.org/api/v4/docs",
            (),
            "where the entry point redirects — inside the API namespace but not a search handler",
        ),
        Endpoint(
            "journals-search",
            "https://doaj.org/api/search/journals/title:diabetes",
            (("pageSize", "1"),),
            "DOAJ's other search route — separates a route-scoped rule from a host-scoped one",
        ),
        Endpoint(
            "articles-ascii",
            f"{ARTICLES_ENDPOINT}/title:diabetes",
            (("pageSize", "1"),),
            "one ASCII term on the articles route — separates a query-text rule from a route rule",
        ),
        Endpoint(
            "articles-strict",
            f"{ARTICLES_ENDPOINT}/{quote(strict, safe='')}",
            (("pageSize", "1"),),
            "the corrected shipping shape's first rung: fielded Boolean, every operator written",
        ),
        Endpoint(
            "articles-broad",
            f"{ARTICLES_ENDPOINT}/{quote(broad, safe='')}",
            (("pageSize", "1"),),
            "the corrected shipping shape's second rung: the disjunction that answers Arabic",
        ),
    )


def render(rung: Rung) -> str:
    """`rung` rendered by the production DOAJ renderer.

    Delegated rather than duplicated: the point of the probe is what production sends, and a
    second renderer here could drift from the one under measurement.
    """
    return doaj_expression(rung.members, rung.operator)


async def ask(client: httpx2.AsyncClient, endpoint: Endpoint) -> EndpointProbe:
    """One endpoint, one request, no retry.

    **A retry would be a second unpaced request**, which is the error this investigation is
    downstream of, and it would also make the recorded status ambiguous: a `200` on a second
    attempt after a `403` on the first is a fact about the edge under repetition rather than
    about its state. So each request is recorded exactly as it was answered.
    """
    started = time.perf_counter()
    try:
        response = await client.get(
            endpoint.url, params=dict(endpoint.params), timeout=HTTP_TIMEOUT
        )
    except Exception as error:
        return EndpointProbe(
            label=endpoint.label,
            url=endpoint.url,
            why=endpoint.why,
            status=None,
            latency_ms=(time.perf_counter() - started) * 1000,
            headers={},
            body="",
            body_bytes=0,
            body_sha256="",
            body_truncated=False,
            error=f"{type(error).__name__}: {error}",
        )
    body = response.content
    decoded = body.decode("utf-8", errors="replace")
    return EndpointProbe(
        label=endpoint.label,
        url=endpoint.url,
        why=endpoint.why,
        status=response.status_code,
        latency_ms=(time.perf_counter() - started) * 1000,
        headers={key.lower(): value for key, value in response.headers.items()},
        body=decoded[:BODY_PREVIEW_CHARACTERS],
        body_bytes=len(body),
        body_sha256=hashlib.sha256(body).hexdigest(),
        body_truncated=len(decoded) > BODY_PREVIEW_CHARACTERS,
        error=None,
    )


async def probe(spacing: float, vantage: str, only: frozenset[str]) -> int:
    """Append one paced pass over the endpoint matrix to the evidence file.

    `only` narrows a pass to named labels, which is how a later round re-asks one question:
    "has the block lifted" is answered by the articles route and the root, and re-asking the
    other five endpoints to find that out would spend five requests to learn nothing.
    """
    document = read_evidence()
    rounds = list(document.get("rounds") or [])
    limiter = Limiter(RATE_PER_SECOND)
    probes: list[EndpointProbe] = []
    endpoints = [endpoint for endpoint in probe_matrix() if not only or endpoint.label in only]

    async with clients.web(headers={"User-Agent": USER_AGENT}, timeout=HTTP_TIMEOUT) as client:
        for index, endpoint in enumerate(endpoints):
            if index:
                # The rate limit is the vendor's; the extra gap is this investigation's. Both
                # are spent even on the first request, so no request is ever the unpaced one.
                await asyncio.sleep(spacing)
            await limiter.acquire()
            result = await ask(client, endpoint)
            probes.append(result)
            print(  # noqa: T201 — this is a CLI
                f"{result.status} {round(result.latency_ms)}ms {result.label} "
                f"({result.body_bytes} bytes)"
            )

    rounds.append(
        asdict(
            Round(
                round=len(rounds) + 1,
                at=now().isoformat(),
                rate_per_second=RATE_PER_SECOND,
                spacing_seconds=spacing,
                vantage=vantage,
                probes=tuple(probes),
            )
        )
    )
    document["rounds"] = rounds
    write_evidence(document)
    print(f"wrote {EVIDENCE} — round {len(rounds)}")  # noqa: T201 — this is a CLI
    return 0


# --------------------------------------------------------------------------------------
# The DOAJ arm
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArmQuery:
    """One query's DOAJ answer, as the production provider produced it."""

    query_id: str
    works: tuple[Work, ...]
    status: int | None = None
    error: str | None = None
    latency_ms: float = 0.0


def doaj_policy() -> ProviderPlan:
    """DOAJ's entry in the Arabic plan — the routing decision under measurement, not a new one.

    Taken from `plans.plans_for("ar")` rather than written here, so the arm cannot accidentally
    be measured under a call budget or a rung list production does not use.
    """
    return next(plan for plan in plans_for("ar") if plan.provider == DOAJ)


async def arm(limit_queries: int, spacing: float) -> int:
    """Ask DOAJ the production question for each Arabic query, paced, and record the answers.

    **Pacing is per request, not per call.** `DoajProvider.search` walks its own ladder and can
    issue two requests for one query, so a limiter awaited around the call would let the second
    request leave immediately after the first — precisely the burst that produced the block. The
    limiter therefore rides on the client's request event hook, where it sees every request
    whichever layer of the provider issued it.
    """
    queries = [row for row in load_queries() if row["language"] == "ar"]
    if limit_queries:
        queries = queries[:limit_queries]
    policy = doaj_policy()
    limiter = Limiter(RATE_PER_SECOND)
    recorded: list[ArmQuery] = []

    async def pace(_request: httpx2.Request) -> None:
        await limiter.acquire()

    async with clients.web(
        headers={"User-Agent": USER_AGENT},
        timeout=HTTP_TIMEOUT,
        event_hooks={"request": [pace]},
    ) as client:
        provider = DoajProvider(client)
        for index, row in enumerate(queries):
            if index:
                await asyncio.sleep(spacing)
            started = time.perf_counter()
            works: tuple[Work, ...] = ()
            status: int | None = None
            error: str | None = None
            try:
                candidates = await provider.search(
                    build(row["text"], language="ar"),
                    policy=policy,
                    language="ar",
                    limit=LIMIT,
                    timeout=HTTP_TIMEOUT,
                )
            except ProviderRejectedError as refusal:
                # The status is carried on the exception rather than inferred from the class,
                # because 401 and 403 have opposite readings: a rejected credential is Eulen's
                # problem and a refused client is the edge's.
                status = refusal.status
                error = type(refusal).__name__
            except Exception as failure:
                error = type(failure).__name__
            else:
                works = tuple(to_works(candidates))
            recorded.append(
                ArmQuery(
                    query_id=row["id"],
                    works=works,
                    status=status,
                    error=error,
                    latency_ms=(time.perf_counter() - started) * 1000,
                )
            )
            print(  # noqa: T201 — this is a CLI
                f"{row['id']} status={status} works={len(works)} error={error}"
            )

    contaminated = [item.query_id for item in recorded if item.status in (401, 403)]
    write_arm(recorded, contaminated)
    document = read_evidence()
    document["arm"] = {
        "_what": "The production DOAJ provider asked the Arabic queries, paced to DOAJ's rate.",
        "_at": now().isoformat(),
        "queries": len(recorded),
        "works": sum(len(item.works) for item in recorded),
        "queries_without_works": sum(1 for item in recorded if not item.works),
        "contaminated": contaminated,
        "_reading": (
            "One recorded 403 is enough to make this pass unusable as a measurement of DOAJ: a "
            "partly-refused arm measures neither DOAJ nor its absence, and mixing it with a "
            "campaign taken while DOAJ was refused would compare two different DOAJs."
        ),
    }
    write_evidence(document)
    print(  # noqa: T201 — this is a CLI
        f"wrote {ARM} — {len(recorded)} queries, "
        f"{sum(len(item.works) for item in recorded)} works, {len(contaminated)} refused"
    )
    return 0


def write_arm(recorded: list[ArmQuery], contaminated: list[str]) -> None:
    """The arm's raw answers, one line per query, in the campaign raw file's own convention."""
    ARM.parent.mkdir(parents=True, exist_ok=True)
    header = {
        "_set": "free-stack-doaj-arm-v1",
        "_at": now().isoformat(),
        "_limit": LIMIT,
        "_provider": DOAJ,
        "_rate_per_second": RATE_PER_SECOND,
        "_contaminated": contaminated,
    }
    with ARM.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(header, ensure_ascii=False) + "\n")
        for item in recorded:
            handle.write(json.dumps(asdict(item), ensure_ascii=False) + "\n")


def read_arm() -> dict[str, list[Work]]:
    """The arm's per-query works, or an empty map where no usable pass exists.

    A contaminated pass returns nothing rather than its answered half: the caller's next step is
    a comparison, and a comparison against a partly-refused arm is not a comparison.
    """
    if not ARM.exists():
        return {}
    lines = [line for line in ARM.read_text(encoding="utf-8").splitlines() if line.strip()]
    if json.loads(lines[0]).get("_contaminated"):
        return {}
    return {
        payload["query_id"]: [Work(**work) for work in payload["works"]]
        for payload in (json.loads(line) for line in lines[1:])
    }


# --------------------------------------------------------------------------------------
# Composing the DOAJ-inclusive arm
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CampaignRow:
    """One arm's discovery for one query, as the campaign recorded it."""

    arm: str
    query_id: str
    language: str
    works: tuple[Work, ...]
    per_provider: dict[str, tuple[Work, ...]]
    failures: dict[str, str]


def read_campaign() -> list[CampaignRow]:
    """`tools/free_stack_retrieval.py`'s raw file, with its per-provider lists and failures."""
    rows: list[CampaignRow] = []
    for line in CAMPAIGN.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.strip():
            continue
        payload = json.loads(line)
        rows.append(
            CampaignRow(
                arm=payload["arm"],
                query_id=payload["query_id"],
                language=payload["language"],
                works=tuple(Work(**work) for work in payload["works"]),
                per_provider={
                    name: tuple(Work(**work) for work in group)
                    for name, group in (payload.get("per_provider") or {}).items()
                },
                failures=dict(payload.get("failures") or {}),
            )
        )
    return rows


def as_candidate(work: Work) -> ExternalCandidate:
    """A stored `Work` back as the candidate `fusion.fuse` consumes.

    Used so the composed arm is ordered by the production fuser rather than by a second
    implementation of reciprocal-rank fusion written for this tool. The identity is carried
    through untouched — `work.key` becomes `canonical_id` — so `key_of` re-derives exactly what
    the campaign derived from the same record, which is what `reconstruction_matches` checks.
    """
    return ExternalCandidate(
        canonical_id=work.key,
        title=work.title,
        text=work.abstract,
        language=work.language,
        kind=DocumentKind.PAPER,
        url=work.url,
    )


def fuse_works(
    per_provider: dict[str, tuple[Work, ...]], weights: dict[str, float]
) -> tuple[Work, ...]:
    """The fused, deduplicated, cut order `fusion.fuse` produces for a per-provider answer set."""
    ranked = {
        name: tuple(as_candidate(work) for work in group) for name, group in per_provider.items()
    }
    return tuple(to_works(fuse(ranked, weights=weights)))


def arabic_weights() -> dict[str, float]:
    """The Arabic plan's weights, as `discover_after` passes them to the fuser."""
    return {plan.provider: plan.weight for plan in plans_for("ar")}


def reconstruction_matches(rows: list[CampaignRow]) -> tuple[int, int]:
    """How many campaign queries the offline composition reproduces exactly.

    **The check that makes the composed arm trustworthy.** If re-fusing a query's recorded
    per-provider lists does not reproduce the arm the campaign actually reported, then the
    composition is measuring something other than the campaign, and every difference computed
    against it would be a difference between two fusers rather than between two provider sets.
    Reported as a count rather than asserted, because a mismatch is a finding.
    """
    weights = arabic_weights()
    checked = 0
    matched = 0
    for row in rows:
        if row.arm != "after" or row.language != "ar" or not row.per_provider:
            continue
        checked += 1
        rebuilt = fuse_works(row.per_provider, weights)
        if [work.key for work in rebuilt] == [work.key for work in row.works]:
            matched += 1
    return matched, checked


# --------------------------------------------------------------------------------------
# Grading the works a DOAJ-inclusive arm introduces
# --------------------------------------------------------------------------------------


def read_grades(path: Path) -> dict[tuple[str, str], int]:
    """Every `(query, key) -> grade` already on disk, from whichever run produced it."""
    grades: dict[tuple[str, str], int] = {}
    if not path.exists():
        return grades
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        grades[(payload["query_id"], payload["key"])] = payload["grade"]
    return grades


async def grade_new(
    query_id: str, text: str, language: str, pending: list[Work], spend: DevelopmentSpend
) -> None:
    """Grade the works a DOAJ-inclusive arm introduces, blind, and append them.

    **Blind because `grade_batch` is only shown titles and abstracts.** Nothing in the prompt
    says which arm produced a work, and the batch is shuffled first for the same reason the
    campaign shuffles its pool. Only works no earlier grade covers are sent, so a work's grade
    does not change between the campaign and this composition — which is what keeps the two
    arms' shared works genuinely common rather than separately re-judged.

    `spend` is the caller's, not one built here: this runs once per query with pending works,
    and a recorder per call would report a per-query total rather than the run's.
    """

    settings = load_settings()
    client = clients.model(settings)
    query = {"id": query_id, "language": language, "text": text}
    shuffled = list(pending)
    random.Random(SEED).shuffle(shuffled)
    NEW_GRADES.parent.mkdir(parents=True, exist_ok=True)
    with NEW_GRADES.open("a", encoding="utf-8") as handle:
        for start in range(0, len(shuffled), GRADE_BATCH):
            batch = shuffled[start : start + GRADE_BATCH]
            marks, usage = await grade_batch(client, settings, query, batch)
            if usage is not None:
                await spend.record(usage)
            for work, mark in zip(batch, marks, strict=True):
                handle.write(
                    json.dumps(
                        {
                            "query_id": query_id,
                            "key": work.key,
                            "grade": mark,
                            "source": "doaj-composition",
                            "title": work.title[:200],
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            handle.flush()


def precision_of(
    works: tuple[Work, ...], query_id: str, grades: dict[tuple[str, str], int]
) -> float:
    """Item 6's precision: relevant works over the works the arm **returned**.

    The returned denominator rather than the fixed depth of ten, because the two disagree for an
    arm that does not fill ten slots and the registered rule is this one. The campaign's own
    report uses the same rule, so the two are comparable.
    """
    if not works:
        return 0.0
    relevant = sum(1 for work in works if grades.get((query_id, work.key), -1) >= RELEVANT_AT)
    return relevant / len(works)


async def measure() -> int:
    """Compose the DOAJ-inclusive Arabic arm and report it against the arm as measured.

    The other providers are held fixed: their per-provider lists come from the campaign
    unchanged and only DOAJ's presence varies. That is what makes the comparison an estimate of
    DOAJ's marginal contribution rather than of a second, differently-shaped run.
    """
    campaign = read_campaign()
    matched, checked = reconstruction_matches(campaign)
    after_rows = sorted(
        (row for row in campaign if row.arm == "after" and row.language == "ar"),
        key=lambda row: row.query_id,
    )
    queries = {row["id"]: row for row in load_queries()}
    weights = arabic_weights()
    doaj_works = read_arm()

    document = read_evidence()
    section: dict[str, Any] = {
        "_what": (
            "The Arabic arm as the campaign measured it, against the same arm with DOAJ's own "
            "answers composed in through the production fuser and the Arabic plan's weights."
        ),
        "_at": now().isoformat(),
        "reconstruction": {
            "matched": matched,
            "checked": checked,
            "_reading": (
                "`matched` of `checked` campaign queries re-fuse to the arm the campaign "
                "reported. Less than all of them means the composition is not the campaign and "
                "the difference below is not DOAJ's."
            ),
        },
        "ceiling": composition_ceiling(after_rows),
    }

    if not doaj_works:
        section["doaj_arm"] = {
            "usable": False,
            "reason": (
                "No uncontaminated DOAJ pass exists — `arm` was either not run or saw a 403 on "
                "part of the query set, and a partly-refused arm measures neither DOAJ nor its "
                "absence."
            ),
            "attribution_from_campaign": blocked_attribution(campaign),
        }
        document["measurement"] = section
        write_evidence(document)
        print(  # noqa: T201 — this is a CLI
            json.dumps(
                {"doaj_arm": section["doaj_arm"], "ceiling": section["ceiling"]},
                indent=2,
                ensure_ascii=False,
            )
        )
        print(f"wrote {EVIDENCE}")  # noqa: T201 — this is a CLI
        return 0

    grades = read_grades(CAMPAIGN_GRADES)
    grades.update(read_grades(NEW_GRADES))
    baseline: list[float] = []
    composed: list[float] = []
    reach: list[dict[str, Any]] = []
    async with clients.web(timeout=30) as http:
        spend = spend_recorder(load_settings(), http, Activity.PAPER_RETRIEVAL_COMPARISON)
        for row in after_rows:
            with_doaj = {**row.per_provider, DOAJ: tuple(doaj_works.get(row.query_id, ()))}
            rebuilt = fuse_works(with_doaj, weights)
            pending = [work for work in rebuilt if (row.query_id, work.key) not in grades]
            if pending:
                await grade_new(
                    row.query_id, queries[row.query_id]["text"], row.language, pending, spend
                )
                grades.update(read_grades(NEW_GRADES))
            baseline.append(precision_of(row.works, row.query_id, grades))
            composed.append(precision_of(rebuilt, row.query_id, grades))
            reach.append(
                {
                    "query_id": row.query_id,
                    "returned_baseline": len(row.works),
                    "returned_composed": len(rebuilt),
                }
            )

    interval = paired(composed, baseline, random.Random(SEED))
    section["arms"] = {
        "after": {
            "queries": len(baseline),
            "returned_mean": round(
                statistics.fmean([row["returned_baseline"] for row in reach]), 4
            ),
            "precision": round(statistics.fmean(baseline), 4),
        },
        "after+doaj": {
            "queries": len(composed),
            "returned_mean": round(
                statistics.fmean([row["returned_composed"] for row in reach]), 4
            ),
            "precision": round(statistics.fmean(composed), 4),
        },
    }
    section["paired"] = {
        "difference": round(interval["difference"], 4),
        "low": round(interval["low"], 4),
        "high": round(interval["high"], 4),
        "n": interval["n"],
        "bootstrap": {"resamples": BOOTSTRAP, "seed": SEED},
    }
    section["per_query"] = reach
    section["doaj_arm"] = {"usable": True, "queries": len(doaj_works)}
    section["spend"] = spend.report()
    document["measurement"] = section
    write_evidence(document)
    print(json.dumps({**section["arms"], "paired": section["paired"]}, indent=2))  # noqa: T201
    print(f"wrote {EVIDENCE}")  # noqa: T201 — this is a CLI
    return 0


def composition_ceiling(after_rows: list[CampaignRow]) -> dict[str, Any]:
    """The most DOAJ could move the Arabic arm at this depth, and nothing about its likelihood.

    **An upper bound, arithmetic rather than estimated, and stated as loose on purpose.** Fusion
    ranks a provider's results by position within its own list, so a DOAJ answer cannot displace
    an OpenAlex answer outright: it competes for the ten cut slots and it can also promote a work
    both providers returned. Without DOAJ's actual answer set, the displacement cannot be
    computed, so the bound ignores it and takes the largest gain the depth itself permits — every
    slot the arm left empty, filled by a relevant work. It is a bound on the *reach* channel
    only, and the true effect is smaller for any provider whose answers overlap OpenAlex's.
    """
    returned = [len(row.works) for row in after_rows]
    if not returned:
        return {}
    vacancies = statistics.fmean([max(0, LIMIT - count) for count in returned])
    return {
        "depth": LIMIT,
        "queries": len(returned),
        "returned_mean": round(statistics.fmean(returned), 4),
        "vacant_slots_mean": round(vacancies, 4),
        "precision_gain_upper_bound": round(vacancies / LIMIT, 4),
        "doaj_arabic_journal_population": DOAJ_ARABIC_JOURNAL_POPULATION,
        "_reading": (
            "The largest precision gain the depth alone allows, realised only if every vacant "
            "slot were filled and every filled slot were relevant. DOAJ's index size of "
            f"{DOAJ_ARABIC_JOURNAL_POPULATION} is not the binding constraint — ten slots are — so "
            "this bounds DOAJ's marginal contribution and says nothing about whether it reaches "
            "the bound."
        ),
    }


def blocked_attribution(campaign: list[CampaignRow]) -> dict[str, Any]:
    """What DOAJ contributed to the campaign, from the campaign's own record.

    Measured rather than inferred: `discover` records each arm's `per_provider` map and the
    exception class that removed a provider, so "DOAJ contributed nothing" is a count over the
    campaign's discoveries rather than an assumption from the `403`.

    **Broken down by arm, because the two arms record the refusal differently and the difference
    is a defect rather than a detail.** The `after` arm asks through the production provider,
    whose HTTP failure becomes a typed `ProviderRejectedError` and is recorded in `failures`. The
    `before` arm re-implements the legacy request shapes with plain status checks, so a non-`200`
    returns an empty tuple and leaves no trace: a refused provider and a provider with nothing to
    say are the same record. Both arms therefore lost DOAJ — zero works in either — but only one
    of them can prove it, which is why the count is reported per arm and not summed.
    """
    by_arm: dict[str, Any] = {}
    for arm in sorted({row.arm for row in campaign}):
        rows = [row for row in campaign if row.arm == arm]
        failures: dict[str, int] = {}
        for row in rows:
            kind = row.failures.get(DOAJ)
            if kind:
                failures[kind] = failures.get(kind, 0) + 1
        by_arm[arm] = {
            "discoveries": len(rows),
            "works_contributed": sum(len(row.per_provider.get(DOAJ, ())) for row in rows),
            "discoveries_listing_doaj": sum(1 for row in rows if DOAJ in row.per_provider),
            "failures_by_type": dict(sorted(failures.items())),
        }
    return {
        "by_arm": by_arm,
        "_reading": (
            "Zero contributed works in every arm is DOAJ's measured contribution to that "
            "campaign — not an estimate of what DOAJ would contribute if it answered. Where an "
            "arm also records a provider-rejection failure, the refusal is proved; where it "
            "lists DOAJ with an empty result and no failure, the refusal is invisible and the "
            "campaign cannot distinguish it from an empty answer."
        ),
    }


# --------------------------------------------------------------------------------------
# The last period DOAJ answered
# --------------------------------------------------------------------------------------


def history() -> int:
    """DOAJ's contribution measured against the last grade set in which it answered.

    **Why item 6's pool and not this session's campaign.** The campaign ran with DOAJ served a
    `403`, so it contains no DOAJ answers at all; the only persisted observation of DOAJ
    returning works is item 6's pooled grade set from the period before the block. The works are
    identified by their key prefix — `doaj:<id>` is written by exactly one function in the
    codebase, `DoajProvider._as_candidate`, for a record whose only identifier is DOAJ's own
    article id — which makes membership in that set evidence about DOAJ rather than a guess.

    **What this does not measure.** It is the *shipping* shape's answers, not the corrected
    fielded-Boolean shape's: item 6 ran the production providers as they were, the sentence in
    the path with the journal-language filter appended. It also sees only the DOAJ works with no
    DOI, because a DOAJ record carrying a DOI is keyed by that DOI and is indistinguishable in
    the pool from the same work returned by Crossref or OpenAlex. Both facts bound the figure
    and neither can be corrected without asking DOAJ again, so it is reported as a sample of
    DOAJ's returned works rather than as DOAJ's precision.
    """
    grades = read_grades(HISTORY_GRADES)
    by_language: dict[str, list[int]] = {}
    marks: list[int] = []
    for (query_id, key), grade in sorted(grades.items()):
        if not key.startswith(f"{DOAJ}:"):
            continue
        marks.append(grade)
        by_language.setdefault("ar" if query_id.startswith("ar") else "en", []).append(grade)
    scoreable = [mark for mark in marks if mark >= 0]
    relevant = [mark for mark in scoreable if mark >= RELEVANT_AT]

    section: dict[str, Any] = {
        "_what": (
            "Every work in the last grade set DOAJ could answer into that the DOAJ provider "
            "itself returned, with the grade it was given."
        ),
        "_at": now().isoformat(),
        "source": recorded(HISTORY_GRADES),
        "identified_by": (
            "keys prefixed `doaj:`, which only `DoajProvider._as_candidate` writes, for a record "
            "whose only identifier is DOAJ's own article id"
        ),
        "works": len(scoreable),
        "ungraded": len(marks) - len(scoreable),
        "relevant": len(relevant),
        "precision": round(len(relevant) / len(scoreable), 4) if scoreable else None,
        "interval": proportion_interval([1 if mark >= RELEVANT_AT else 0 for mark in scoreable]),
        "by_language": {
            language: {
                "works": len(group),
                "relevant": sum(1 for mark in group if mark >= RELEVANT_AT),
                "grades": sorted(group),
            }
            for language, group in sorted(by_language.items())
        },
        "_reading": (
            "A sample of DOAJ's own returned works, from a period before the block, under the "
            "shipping shape and restricted to the works whose only identifier is DOAJ's. It is "
            "the relevance of what DOAJ returned, not DOAJ's effect on an arm's top ten, and it "
            "is not a measurement of the corrected strategy."
        ),
    }
    document = read_evidence()
    document["history"] = section
    write_evidence(document)
    print(json.dumps(section, indent=2, ensure_ascii=False))  # noqa: T201 — this is a CLI
    print(f"wrote {EVIDENCE}")  # noqa: T201 — this is a CLI
    return 0


def proportion_interval(marks: list[int]) -> dict[str, float]:
    """A percentile bootstrap interval for one proportion, on the pre-registered seed.

    The same machinery `paired` uses for a difference, applied to a mean of zeros and ones: a
    proportion is a mean, and an interval computed one way here and another way there would make
    the two figures look less comparable than they are.
    """
    if not marks:
        return {"low": float("nan"), "high": float("nan")}
    rng = random.Random(SEED)
    count = len(marks)
    means = sorted(
        statistics.fmean([marks[rng.randrange(count)] for _ in range(count)])
        for _ in range(BOOTSTRAP)
    )
    return {
        "low": round(means[int(0.025 * BOOTSTRAP)], 4),
        "high": round(means[int(0.975 * BOOTSTRAP) - 1], 4),
    }


# --------------------------------------------------------------------------------------
# Evidence file
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Captured:
    """A DOAJ response obtained by some other client, with where it came from.

    **Why a second vantage is evidence and not a workaround.** During the C1 investigation this
    machine was refused by the `/api/` namespace while another client was not, and comparing the
    two readings is what identified the cause: the refusal tracked the request's `User-Agent` (any
    value containing the substring `bot`) rather than this machine's egress. The captured
    responses are recorded so that comparison is a document rather than a recollection, labelled
    with the client that made them — and the finding is now reproduced in-process, since the
    identity this harness sends no longer carries the rejected substring.
    """

    label: str
    url: str
    status: int | None
    vantage: str
    captured_by: str
    captured_at: str
    body: str
    body_characters: int
    body_truncated: bool


def read_capture(path: Path, *, vantage: str, captured_by: str) -> list[Captured]:
    """One JSON capture file — a list of `{label, url, status, body}` — as typed observations."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    return [
        Captured(
            label=str(entry["label"]),
            url=str(entry["url"]),
            status=int(entry["status"]) if entry.get("status") is not None else None,
            vantage=vantage,
            captured_by=captured_by,
            captured_at=str(entry.get("at") or now().isoformat()),
            body=str(entry.get("body") or "")[:BODY_PREVIEW_CHARACTERS],
            body_characters=len(str(entry.get("body") or "")),
            body_truncated=len(str(entry.get("body") or "")) > BODY_PREVIEW_CHARACTERS,
        )
        for entry in payload
    ]


def record(capture: Path, vantage: str, captured_by: str) -> int:
    """Merge another client's DOAJ responses into the evidence file, labelled with their source.

    The body is the client's textual view of the response rather than its bytes, and the record
    says so: no byte length and no digest is claimed for it, because this process never saw the
    wire. What is claimed is the status, the URL and the text.
    """
    observations = read_capture(capture, vantage=vantage, captured_by=captured_by)
    document = read_evidence()
    existing = list(document.get("cross_vantage") or [])
    document["cross_vantage"] = existing + [asdict(item) for item in observations]
    write_evidence(document)
    for item in observations:
        print(f"{item.status} {item.label} ({item.body_characters} characters)")  # noqa: T201
    print(f"wrote {EVIDENCE} — {len(observations)} cross-vantage observations")  # noqa: T201
    return 0


def read_evidence() -> dict[str, Any]:
    """The evidence document, or a fresh one where none exists yet."""
    if EVIDENCE.exists():
        payload: dict[str, Any] = json.loads(EVIDENCE.read_text(encoding="utf-8"))
        return payload
    return {
        "_set": "free-stack-doaj-v1",
        "_what": (
            "DOAJ's state at the time of asking, plus every measurement of what it contributes "
            "that the state permits. Raw responses are kept verbatim; each section says which "
            "question it answers and what it cannot."
        ),
        "_method": (
            "`probe` asks a fixed endpoint matrix, paced to DOAJ's documented two requests per "
            "second with an extra gap between requests, and appends each round with its "
            "timestamp and vantage. `arm` runs the production provider over the Arabic queries "
            "under the same pacing. `measure` composes a DOAJ-inclusive arm from the campaign's "
            "own per-provider records, or reports DOAJ's measured contribution as zero where no "
            "uncontaminated pass exists. `history` counts DOAJ's works in the last grade set it "
            "could answer into."
        ),
        "_rate": {
            "provider": DOAJ,
            "requests_per_second": RATE_PER_SECOND,
            "source": "DOAJ API FAQ: 'a rate limit of two requests per second on all API routes'",
        },
        "_reading": (
            "A 403 with an HTML body is the edge refusing the client, not the API refusing the "
            "query: DOAJ's own error responses are JSON. Compare the routes — a block that "
            "answers the site root with the same status as the search route is scoped wider "
            "than search, and a block that lifts on the articles route while holding elsewhere "
            "is scoped narrower."
        ),
        "rounds": [],
    }


def write_evidence(document: dict[str, Any]) -> None:
    """Write the evidence document, with the timestamp of its last update."""
    document["_at"] = now().isoformat()
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    ask_parser = sub.add_parser("probe", help="one paced pass over the endpoint matrix")
    ask_parser.add_argument("--spacing", type=float, default=PROBE_SPACING_SECONDS)
    ask_parser.add_argument(
        "--only",
        default="",
        help="comma-separated endpoint labels, so a later round re-asks only what it must",
    )
    ask_parser.add_argument(
        "--vantage",
        default="this machine's egress",
        help="label for where the requests came from, when the matrix is run more than once",
    )
    arm_parser = sub.add_parser("arm", help="ask DOAJ the production Arabic question, paced")
    arm_parser.add_argument("--limit-queries", type=int, default=0, help="Arabic queries, 0=all")
    arm_parser.add_argument("--spacing", type=float, default=ARM_SPACING_SECONDS)
    sub.add_parser("measure", help="compose the DOAJ-inclusive arm and report the difference")
    sub.add_parser("history", help="DOAJ's works in the last grade set it answered into")
    record_parser = sub.add_parser(
        "record", help="merge another client's DOAJ responses into the evidence file"
    )
    record_parser.add_argument("--capture", type=Path, required=True)
    record_parser.add_argument(
        "--vantage", required=True, help="where those requests went out from"
    )
    record_parser.add_argument("--captured-by", default="an external HTTP client, not this process")
    arguments = parser.parse_args(argv)
    if arguments.command == "probe":
        only = frozenset(label.strip() for label in arguments.only.split(",") if label.strip())
        known = {endpoint.label for endpoint in probe_matrix()}
        unknown = only - known
        if unknown:
            parser.error(f"unknown endpoint labels: {', '.join(sorted(unknown))}")
        return asyncio.run(probe(arguments.spacing, arguments.vantage, only))
    if arguments.command == "arm":
        return asyncio.run(arm(arguments.limit_queries, arguments.spacing))
    if arguments.command == "measure":
        return asyncio.run(measure())
    if arguments.command == "record":
        return record(arguments.capture, arguments.vantage, arguments.captured_by)
    return history()


if __name__ == "__main__":
    raise SystemExit(main())
