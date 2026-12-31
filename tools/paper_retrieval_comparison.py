"""§33.1 item 6's bilingual paper-retrieval comparison — Exa and Firecrawl against Eulen's
free academic stack.

**What this decides.** Whether §10.9's paper rung is a **complement**, a **fallback**, a
**replacement** for another retrieval component, or **unused** — for each of two candidate
vendors. `eval/papers/PREREGISTRATION.md` fixes the arms, the identity rule, the grader, the
metrics, the decision rule and what "material" means, and it was written before any score
existed. This module implements that document and nothing else.

**Elicit is not here, and its absence is a decision rather than a gap.** Item 6 previously
read "Firecrawl recall vs. Elicit". Elicit was removed as a dependency and as a candidate by
founder decision on 2026-09-18 — it never answered the Enterprise enquiry, its remaining
plans do not meet Eulen's production requirements, and there is no usable free plan. The
item's own "what it decides" column never mentioned Elicit; it names §10.9's three outcomes,
and those are answered against **what Eulen has for free today**, which is what the baseline
arms are.

**Why the baseline is two arms rather than one.** `B` is the stack as an unkeyed deployment
actually fans it out — DOAJ, Crossref, PubMed's OA subset, arXiv. `B_oa` adds OpenAlex on
the keyless polite pool. OpenAlex is `[DECIDED]` in MVP and is the broadest Arabic surface
Eulen has (§10.7.1), but it is metered and key-mandatory in production (§10.7.2), which is
why `OpenAlexProvider.available()` returns `False` without one. Measuring only against `B`
would credit a paid vendor with everything OpenAlex already covers; measuring only against
`B_oa` would hide how much of Eulen's Arabic reach is currently unfunded. Both are reported.

**Why relevance is graded rather than assumed.** `eval/gold/v2` is 211 title-as-query pairs
whose labels are exact by construction — a different question, and the one §10.13's Tier 1
already answers. A student's question has no label set anywhere, so each unique (query,
work) pair is graded 0-3 by the production model on the production route, blind to which
system returned it. The Arabic half of that grader is validated against an independent rater
before any Arabic number is treated as evidence, because §32.45's obligation is about
exactly this risk and a graded-relevance judge has never been through it.

**Spend.** Both halves of this item's cost reach §25.2 under
`Activity.PAPER_RETRIEVAL_COMPARISON`, in the two shapes the ledger holds. Grading is token
spend. Vendor calls are not, and they used to be counted here and nowhere else — the register
reported this item's discovery arms as zero, which meant "never recorded" and read as "free".
They are now `vendor_call` rows: Exa's are priced from its own `costDollars`, which is the
invoice rather than a rate multiplied by a call count, and Firecrawl's are counted as requests
and priced from the configured rate, or reported as unpriced where none is set.

**Rate discipline.** Outbound calls are paced below every published ceiling. Exa's team
limit is 10 QPS on `/search` (first-party billing docs, 2026-09-18) and Firecrawl's free
plan publishes "low rate limits" without a number; the harness runs far beneath both,
because a benchmark that trips a vendor's limiter measures the limiter.

```
uv run --env-file .env --env-file <keys> python -m tools.paper_retrieval_comparison discover
uv run --env-file .env --env-file <keys> python -m tools.paper_retrieval_comparison grade
uv run --env-file .env --env-file <keys> python -m tools.paper_retrieval_comparison report
```
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import re
import statistics
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final
from urllib.parse import unquote, urlsplit

import httpx2

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.accounts.pricing.vendors import Vendor
from eulen.knowledge.external.credibility import normalise_doi
from eulen.knowledge.external.fusion import fuse
from eulen.knowledge.external.guard import normalise_url
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.plans import ProviderPlan
from eulen.knowledge.external.providers import AcademicProvider, candidates_in
from eulen.knowledge.external.providers.arxiv import ArxivProvider
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.doaj import DoajProvider
from eulen.knowledge.external.providers.openalex import _as_candidate as openalex_candidate
from eulen.knowledge.external.providers.pubmed import PubMedProvider
from eulen.knowledge.external.query import build as build_plan
from tools import clients
from tools import free_stack_plans_v1 as plans
from tools.paths import REPOSITORY_ROOT, recorded
from tools.spend import DevelopmentSpend
from tools.spend import recorder as spend_recorder

QUERIES: Final = REPOSITORY_ROOT / "eval/websearch/queries-v1.json"
DIRECTORY: Final = REPOSITORY_ROOT / "eval/papers"
RAW: Final = DIRECTORY / "raw-v1.jsonl"
GRADES: Final = DIRECTORY / "grades-v1.jsonl"
RATER: Final = DIRECTORY / "rater-v1.json"
REPORT: Final = REPOSITORY_ROOT / "eval/launch/exa_vs_firecrawl.json"

EXA_SEARCH: Final = "https://api.exa.ai/search"
FIRECRAWL_PAPERS: Final = "https://api.firecrawl.dev/v2/search/research/papers"

LIMIT: Final = 10
"""Results per system per query.

Ten because that is `numResults`' own default on Exa, the `k` the Firecrawl research index
documents, and the `limit` `AcademicSource` passes each provider. A comparison run at
different depths per arm would be measuring depth.
"""

PASSAGE_READS: Final = 4
"""How many of Firecrawl's hits get `read_paper`.

`eulen/knowledge/external/papers.py`'s `MAX_PAPERS_READ`, so the passage arm costs what the
product's own rung costs rather than what a benchmark could afford.
"""

RELEVANT_AT: Final = 2
"""A graded work counts as relevant at 2 or above. Pre-registered, §3."""

BOOTSTRAP: Final = 10_000
SEED: Final = 20260918
"""Fixed and recorded, so two runs over the same raw evidence report the same interval."""

GRADE_BATCH: Final = 8
"""Works per grading call.

Small enough that a malformed reply costs eight gradings rather than a query's whole pool,
and large enough that the query text is amortised instead of resent per work.
"""

EXA_QPS: Final = 2.0
FIRECRAWL_QPS: Final = 1.0
BASELINE_QPS: Final = 2.0
"""Well under every published ceiling. See the module docstring."""

GRADE_PROMPT: Final = """\
You are grading how well each candidate document answers a student's question.

Question ({language}): {query}

Grade each candidate 0-3:
3 = directly answers the question; a student would learn the answer from this
2 = clearly on the question's topic and materially useful, though not a direct answer
1 = same broad field, but does not address what was asked
0 = off topic, or too little text to tell

Judge only the text given. Do not reward or penalise a document for its venue, its age, or
the language it is written in: a document in a different language from the question is
graded on whether its content answers the question.

Candidates:
{candidates}

Reply with JSON only, no prose, in exactly this form:
{{"grades": [{{"i": 0, "g": 2}}, {{"i": 1, "g": 0}}]}}
Include every candidate index exactly once."""


# --------------------------------------------------------------------------------------
# Evidence shapes
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Work:
    """One returned work, normalised across four very differently shaped APIs.

    `key` is the canonical identity §2 of the pre-registration fixes; everything else is
    what the returning system said about the work, kept separately per system so `S2`'s
    metadata completeness is a measurement rather than an impression.
    """

    key: str
    rank: int
    title: str
    abstract: str
    passage: str
    url: str
    doi: str
    authors: tuple[str, ...]
    year: int | None
    venue: str
    language: str


@dataclass
class Discovery:
    """One (system, query) call and everything it produced."""

    system: str
    query_id: str
    language: str
    works: list[Work] = field(default_factory=list)
    latency_ms: float = 0.0
    error: str | None = None
    cost_usd: float = 0.0
    calls: int = 0
    passages_asked: int = 0
    passages_yielded: int = 0


class Limiter:
    """A simple leaky bucket, so every vendor call is paced by the same shape."""

    def __init__(self, per_second: float) -> None:
        self._interval = 1.0 / per_second if per_second > 0 else 0.0
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next - now)
            self._next = max(now, self._next) + self._interval
        if wait:
            await asyncio.sleep(wait)


# --------------------------------------------------------------------------------------
# Identity
# --------------------------------------------------------------------------------------

_ARXIV: Final = re.compile(
    r"arxiv(?:\.org)?[.:/]+(?:abs|pdf)?/?(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+/\d{7})", re.I
)
"""arXiv, as an id (`arXiv:2307.06435`) or as a link (`arxiv.org/abs/2307.06435`).

The optional `.org` and `abs|pdf` segments are why this is not the obvious pattern: an
earlier version required the digits to follow `arxiv` immediately, so it matched the
identifier form and silently missed every arXiv *URL* — which is the form a system that
returns locators rather than identifiers produces.
"""

_PMID_URL: Final = re.compile(r"pubmed\.ncbi\.nlm\.nih\.gov/(\d+)", re.I)
"""A PubMed URL carries a PMID, and a PMID is an identifier.

Without this, the same paper reached by URL from one system and by `pmid:` from another
counts as two works, and each system is credited with a unique find neither made.
"""

_PMCID: Final = re.compile(r"(PMC\d+)", re.I)
_DOI: Final = re.compile(r"10\.\d{4,9}/\S+")
"""A DOI as far as a pattern alone can take one.

The prefix is the registrant's — `10.` and four to nine digits — and the tail is deliberately
permissive, because a suffix may contain parentheses, brackets and angle brackets and it is
which of them are the identifier's own that decides where it ends. `_trimmed` makes that
decision; a character class cannot, and the version that tried returned a *different* DOI
rather than none: it stopped at the first `)`, so `10.1016/S0022-1694(97)00119-4` was read as
the well-formed, and wrong, `10.1016/S0022-1694(97`.
"""

_CLOSING: Final[Mapping[str, str]] = MappingProxyType({")": "(", "]": "[", "}": "{", ">": "<"})
"""Characters a DOI's suffix may end with, and the opener that balances each.

All four appear inside real suffixes — `10.1016/S0022-1694(97)00119-4` for the parenthesis and
the legacy Wiley `10.1002/(SICI)…<297::AID-CBF837>…` for the angle brackets — so none of them
can end a match unconditionally. An *unbalanced* one can, and that is the test.
"""

_TRAILING: Final = ".,;\"'"
"""Punctuation that ends a citation rather than a DOI.

`.,;` is what the previous reader already trimmed; the quotation marks are here because the
tail is now matched with `\\S` and they used to be excluded outright, so leaving them in would
newly swallow the closing quote of `doi "10.1234/abcd"`. Nothing else is added: a suffix may
legitimately end in a colon, a question mark or a parenthesis, and widening this set would
start deleting suffixes that are real.
"""


def _trimmed(candidate: str) -> str:
    """`candidate` with whatever is not part of the DOI removed from its end.

    A DOI ends where the next thing that is not the DOI begins, and in a locator or a citation
    that thing is punctuation. Closers are the reason this is not an `rstrip`: the `)` in
    `10.1016/S0022-1694(97)00119-4` is the identifier's own because its opener is inside the
    match, while the `)` in `(see 10.1234/abcd)` is the sentence's because it is not. Only the
    unbalanced ones go.
    """
    while candidate:
        last = candidate[-1]
        if last in _TRAILING:
            candidate = candidate[:-1]
            continue
        opener = _CLOSING.get(last)
        if opener is None or candidate.count(opener) >= candidate.count(last):
            break
        candidate = candidate[:-1]
    return candidate


def _doi_in(text: str) -> str:
    """The first DOI in `text`, or `""` where it holds none.

    `text` is one component of a locator — a path, a query string or a fragment — already
    percent-decoded, which is the only state in which a DOI inside a link can be seen at all.
    """
    for found in _DOI.finditer(text):
        candidate = _trimmed(found.group(0))
        # A bare prefix is not a work's identity, and `normalise_doi` strips the trailing slash
        # that would be all that separated `10.1234/` from one. An empty suffix is therefore no
        # match rather than a DOI, and the next candidate is asked.
        if candidate.rstrip("/").partition("/")[2]:
            return candidate
    return ""


def _doi_from_url(url: str) -> str:
    """The DOI a locator carries, or `""` where it carries none.

    **The locator is separated before it is decoded, and that order is the whole of it.** RFC
    3986 ends the path at the first `?` or `#`, so a DOI in a path is ended by them too; the
    previous reader matched to the end of the *string*, which is how `?utm_source=…` ended up
    inside the identifier it returned. Decoding comes second for the same rule seen from the
    other side: `?` and `#` are legal inside a suffix, so `%3F` is a character *of the DOI*, and
    decoding first would turn it into the delimiter that ends it. `%2F` is why decoding happens
    at all — `10.3390%2Fnu15194279` is a DOI in a link, and read undecoded it was not an
    identifier but a URL, which is how one work reached the pool twice under two keys and let
    each system be credited with a unique find that neither had made.

    The path is asked first because a DOI's place in a locator is the path: the resolver form is
    `https://doi.org/<doi>`, and nothing else in a link is the work's own identity. The query is
    asked second because a landing page may name the DOI in a parameter instead of in its path.
    The fragment is asked last, and it has to be asked: a client-side-routed landing page carries
    the work's identifier in the fragment — `…/thesisDetails#10.15961/…` is eight locators in the
    recorded evidence — and a reader that refuses to look there loses the DOI for those works
    entirely. Being *asked separately* is what keeps the old defect out: the identifier ends at
    the `#` rather than swallowing what follows it.
    """
    stripped = url.strip()
    try:
        parts = urlsplit(stripped)
    except ValueError:
        # `urlsplit` raises on an authority it cannot read, and a locator arrives from a
        # provider rather than from Eulen. The whole string is then the only part left to read.
        return _doi_in(unquote(stripped))
    return (
        _doi_in(unquote(parts.path))
        or _doi_in(unquote(parts.query))
        or _doi_in(unquote(parts.fragment))
    )


def canonical_key(
    *, doi: str = "", pmid: str = "", pmcid: str = "", arxiv: str = "", url: str = ""
) -> str:
    """The pre-registered identity rule, in the pre-registered order.

    DOI first because it is the only identifier every one of the four systems can produce,
    normalised as `CredibilitySignals.key` normalises it. An arXiv id stays an arXiv id, which is
    how the recorded grades name it; the product files such a paper under the DOI arXiv registers
    for it, so a new comparison has to register a rule, and grade, of its own.
    """
    if doi:
        normalised = normalise_doi(doi)
        if normalised:
            return f"doi:{normalised}"
    if pmid:
        return f"pmid:{pmid.strip().lower()}"
    if pmcid:
        found = _PMCID.search(pmcid)
        if found:
            return f"pmcid:{found.group(1).upper()}"
    if arxiv:
        return f"arxiv:{arxiv.strip().lower().removeprefix('arxiv:')}"
    if url:
        return f"url:{normalise_url(url)}"
    return ""


def _first(ids: dict[str, Any], name: str) -> str:
    """The first value under `name` in Firecrawl's `ids` map, which holds arrays."""
    return str(next(iter(ids.get(name) or ()), ""))


def key_from_url(url: str) -> str:
    """Identity for a system that returns a locator and no identifier.

    A DOI, arXiv id, PMCID or PMID embedded in a URL is a real identifier and is used as
    one: `https://doi.org/10.3390/nu15194279` and a Crossref record for the same DOI are the
    same work, and a comparison that treated them as two would credit both systems with a
    unique find that neither made.

    **The identifiers are asked in the order §2 of the pre-registration fixes** — DOI, then
    PMID, then PMCID, then arXiv — because that is the same rule `canonical_key` applies further
    up this module, and two orders would make a link and a record for one work two works again.
    It was arXiv first here, which only ever showed on a locator carrying two identifiers: that
    work was keyed by the identifier the registered rule ranks lower.
    """
    if not url:
        return ""
    doi = _doi_from_url(url)
    if doi:
        key = canonical_key(doi=doi)
        if key:
            return key
    pmid = _PMID_URL.search(url)
    if pmid:
        return canonical_key(pmid=pmid.group(1))
    pmcid = _PMCID.search(url)
    if pmcid:
        return canonical_key(pmcid=pmcid.group(1))
    arxiv = _ARXIV.search(url)
    if arxiv:
        return canonical_key(arxiv=arxiv.group(1))
    return canonical_key(url=url)


# --------------------------------------------------------------------------------------
# Arms
# --------------------------------------------------------------------------------------


async def discover_baseline(
    providers: Sequence[AcademicProvider],
    query: dict[str, str],
    limiter: Limiter,
    *,
    system: str,
) -> Discovery:
    """`B` / the shared half of `B_oa`: the production provider classes, asked as production asks.

    The rung's own sequence, minus its database and reranker: `query.build` analyses the
    question, `plans.select` decides which of these providers the language routes to and at
    what weight, each selected provider renders the plan into its own syntax, and
    `fusion.fuse` merges the answers. Per-provider failure is absorbed exactly as the rung
    absorbs it (§10.11: a provider returning nothing is how it says it had nothing), and is
    counted rather than raised.

    **It used to pass the student's sentence straight to `search`**, which is what the
    providers accepted when item 6 ran. The query-construction change (`d8c7e0a`) gave
    `search` a plan and a policy instead, and because every call sat inside the failure
    absorption above, a re-run recorded a `TypeError` per provider and an empty baseline — a
    stack that returns nothing, reported as a measurement. `eval/papers/raw-v1.jsonl` was taken
    before that change, with the sentence shapes `tools/free_stack_retrieval.py`'s `before`
    arm re-implements; a run of this arm now measures the stack as it ships.
    """
    out = Discovery(system=system, query_id=query["id"], language=query["language"])
    started = time.perf_counter()
    failures: list[str] = []
    plan = build_plan(query["text"])
    policies = plans.select(
        query["language"],
        available=frozenset(provider.name for provider in providers),
        translated=bool(plan.translated),
    )
    by_name = {provider.name: provider for provider in providers}

    async def one(policy: ProviderPlan) -> tuple[ExternalCandidate, ...]:
        await limiter.acquire()
        try:
            return candidates_in(
                await by_name[policy.provider].search(
                    plan, policy=policy, language=query["language"], limit=LIMIT, timeout=30.0
                )
            )
        except Exception as error:
            failures.append(f"{policy.provider}: {type(error).__name__}")
            return ()

    harvest = await asyncio.gather(*(one(policy) for policy in policies))
    out.latency_ms = (time.perf_counter() - started) * 1000
    out.calls = len(policies)
    fused = fuse(
        {policy.provider: found for policy, found in zip(policies, harvest, strict=True)},
        weights={policy.provider: policy.weight for policy in policies},
    )
    seen: set[str] = set()
    for candidate in fused:
        key = candidate.canonical_id
        if key.startswith("url:") or ":" not in key:
            key = key_from_url(candidate.url) or key
        if not key or key in seen:
            continue
        seen.add(key)
        signals = candidate.signals
        out.works.append(
            Work(
                key=key,
                rank=len(out.works),
                title=candidate.title,
                abstract=candidate.text,
                passage="",
                url=candidate.url,
                doi=(normalise_doi(candidate.external_ids.get("doi", "")) or ""),
                authors=(),
                year=getattr(signals, "year", None) if signals else None,
                venue=getattr(signals, "venue", "") if signals else "",
                language=candidate.language,
            )
        )
    if failures:
        out.error = "; ".join(sorted(set(failures)))
    return out


_ARABIC_FUNCTION_WORDS: Final = (
    "ما ماذا من في على عن إلى الى هل كيف لماذا متى أين اين هي هو هم و أو او "
    "التي الذي مع بين عند بعد قبل كل بعض هذه هذا ذلك تلك ثم قد لقد إن ان أن "
    "كان كانت يكون تكون لدى حول ضد نحو حتى إذا اذا لكن غير سوى أي اي"
)
_ENGLISH_FUNCTION_WORDS: Final = (
    "what which who how why when where is are was the a an of in on to for and or "
    "with between explain difference does do can simply"
)
FUNCTION_WORDS: Final[frozenset[str]] = frozenset(
    (_ARABIC_FUNCTION_WORDS + " " + _ENGLISH_FUNCTION_WORDS).split()
)
"""An explicit function-word list, used **only** by the `OA_or` diagnostic below.

Written out here rather than pulled from a package because its only job is to be
inspectable: it is not a query rewriter, it is not proposed as one, and nothing in the
request path reads it.
"""

OR_TERMS: Final = 8
"""How many content terms the diagnostic ORs together. A cap, so the filter stays a URL."""


def content_terms(text: str) -> list[str]:
    """The query's content words, punctuation stripped, function words dropped."""
    words = (word.strip("؟?.,،:;()[]\"'") for word in text.split())
    return [word for word in words if word and word.casefold() not in FUNCTION_WORDS][:OR_TERMS]


async def discover_openalex_keyless(
    client: httpx2.AsyncClient,
    query: dict[str, str],
    limiter: Limiter,
    *,
    mailto: str,
    reduced: bool = False,
) -> Discovery:
    """OpenAlex on the polite pool — **not** the supported production route.

    The filter set, the `search` parameter and the parsing are the production provider's
    own (`_as_candidate` is imported rather than reimplemented), so what differs from
    production is exactly one thing: no `api_key`, and therefore no bill. §10.7.2 is
    explicit that this route is unsupported for production use, which is why this is its
    own labelled arm and not folded into the baseline.

    **`reduced=True` is a diagnostic ceiling, not a second candidate, and it exists because
    of a defect this run found in Eulen's own code.** `OpenAlexProvider.search` passes the
    student's words straight into `search=`, which OpenAlex treats as *every term must
    match*. English survives that — "how does the loop of henle concentrate urine" returns
    817 works — but a full Arabic question returns **zero**, every time, at every filter
    setting, while the same topic as a two-word phrase returns hundreds. So OpenAlex, the
    broadest Arabic surface §10.7.1 found, contributes nothing at all to an Arabic turn
    today, and the reason is Eulen's query shape rather than OpenAlex's corpus.

    That matters here even though it is not this item's question: without it, every Arabic
    work a vendor returned would be scored as *unique beyond the baseline* when the baseline
    was never actually asked, and the item's central number would be an artefact of an
    Eulen bug rather than a property of the vendor.

    The diagnostic therefore asks OpenAlex the same question with **its own documented OR
    semantics** — `title_and_abstract.search:a|b|c` — rather than with a rewriter of this
    harness's invention. That is a recall ceiling: it is what OpenAlex could return for this
    topic under a query construction that does not require every word. **It is not proposed
    as the fix.** The fix is a design question about query construction for a `[DECIDED]`
    source and is reported rather than made here.
    """
    system = "OA_or" if reduced else "OA"
    out = Discovery(system=system, query_id=query["id"], language=query["language"])
    filters = ["has_abstract:true"]
    if query["language"] == "ar":
        filters.append("language:ar")
    params = {"per-page": str(LIMIT), "mailto": mailto}
    if reduced:
        terms = content_terms(query["text"])
        if not terms:
            return out
        filters.append("title_and_abstract.search:" + "|".join(terms))
    else:
        params["search"] = query["text"]
    params["filter"] = ",".join(filters)
    await limiter.acquire()
    started = time.perf_counter()
    try:
        response = await client.get("https://api.openalex.org/works", params=params, timeout=30.0)
        response.raise_for_status()
        payload = response.json()
    except Exception as error:
        out.error = f"{type(error).__name__}"
        out.latency_ms = (time.perf_counter() - started) * 1000
        return out
    out.latency_ms = (time.perf_counter() - started) * 1000
    out.calls = 1
    for rank, item in enumerate(payload.get("results") or ()):
        candidate = openalex_candidate(item, language=query["language"])
        if candidate is None:
            continue
        key = candidate.canonical_id
        if key.startswith("url:") or ":" not in key:
            key = key_from_url(candidate.url) or key
        signals = candidate.signals
        out.works.append(
            Work(
                key=key,
                rank=rank,
                title=candidate.title,
                abstract=candidate.text,
                passage="",
                url=candidate.url,
                doi=(normalise_doi(candidate.external_ids.get("doi", "")) or ""),
                authors=(),
                year=getattr(signals, "year", None) if signals else None,
                venue=getattr(signals, "venue", "") if signals else "",
                language=candidate.language,
            )
        )
    return out


def _exa_entity(result: dict[str, Any]) -> dict[str, Any]:
    """The publication entity Exa attaches to a result, or an empty mapping.

    **Entities are returned only when a `contents` block was requested, and only for the
    results Exa has resolved to a library entity.** Neither is documented; both were
    measured (`eval/papers/exa-probes.json`). The reader therefore treats an absent entity
    as absent metadata rather than as a malformed response, which is what makes the
    resolution rate in `S2` a measurement.
    """
    for entity in result.get("entities") or ():
        if isinstance(entity, dict) and entity.get("type") == "publication":
            properties = entity.get("properties")
            return properties if isinstance(properties, dict) else {}
    return {}


async def discover_exa(
    client: httpx2.AsyncClient, query: dict[str, str], limiter: Limiter, *, api_key: str
) -> Discovery:
    """`E`: Exa `/search` with `category="publication"`.

    `contents` is requested for three reasons at once and they are not separable: highlights
    are the passage-shaped text `S1` compares against Firecrawl's, `text` is what a grader
    can fall back to where no abstract was resolved, and — measured, not documented —
    asking for either is what makes Exa attach the publication entity carrying the DOI,
    citation count and abstract. All three are free inside the base request at ten results.
    """
    out = Discovery(system="E", query_id=query["id"], language=query["language"])
    body = {
        "query": query["text"],
        "category": "publication",
        "numResults": LIMIT,
        "type": "auto",
        "contents": {
            "text": {"maxCharacters": 2000},
            "highlights": {"query": query["text"]},
        },
    }
    await limiter.acquire()
    started = time.perf_counter()
    try:
        response = await client.post(
            EXA_SEARCH,
            json=body,
            headers={"x-api-key": api_key, "Content-Type": "application/json"},
            timeout=90.0,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as error:
        out.error = f"{type(error).__name__}: {error}"[:200]
        out.latency_ms = (time.perf_counter() - started) * 1000
        return out
    out.latency_ms = (time.perf_counter() - started) * 1000
    out.calls = 1
    out.cost_usd = float((payload.get("costDollars") or {}).get("total") or 0.0)
    for rank, result in enumerate(payload.get("results") or ()):
        entity = _exa_entity(result)
        url = str(result.get("url") or "")
        doi = normalise_doi(str(entity.get("doi") or "")) or ""
        key = canonical_key(doi=doi) or key_from_url(url)
        if not key:
            continue
        highlights = [h for h in (result.get("highlights") or ()) if isinstance(h, str)]
        if highlights:
            out.passages_yielded += 1
        out.passages_asked += 1
        authors = tuple(
            str(a.get("name"))
            for a in (entity.get("authors") or ())
            if isinstance(a, dict) and a.get("name")
        ) or ((str(result.get("author")),) if result.get("author") else ())
        out.works.append(
            Work(
                key=key,
                rank=rank,
                title=str(entity.get("title") or result.get("title") or ""),
                abstract=str(entity.get("abstract") or ""),
                passage="\n".join(highlights),
                url=url,
                doi=doi,
                authors=authors,
                year=entity.get("year") if isinstance(entity.get("year"), int) else None,
                venue="",
                language=str(entity.get("language") or ""),
            )
        )
    return out


async def discover_firecrawl(
    client: httpx2.AsyncClient, query: dict[str, str], limiter: Limiter, *, api_key: str
) -> Discovery:
    """`F`: the Firecrawl research index, then `read_paper` on the production top four.

    **`search_papers` is read for more than `paperId` here, and the difference from
    production is deliberate and recorded.** `FirecrawlClient.search_papers` keeps only the
    identifier, so a paper whose `read_paper` yields no passage contributes nothing to the
    rung even though its title and abstract were already in hand. Measuring only what the
    rung keeps would conflate "the index did not have it" with "Eulen discarded it", and
    those are different findings with different fixes. Both figures are reported.
    """
    out = Discovery(system="F", query_id=query["id"], language=query["language"])
    headers = {"Authorization": f"Bearer {api_key}"}
    await limiter.acquire()
    started = time.perf_counter()
    try:
        response = await client.get(
            FIRECRAWL_PAPERS,
            params={"query": query["text"], "k": str(LIMIT)},
            headers=headers,
            timeout=90.0,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as error:
        out.error = f"{type(error).__name__}: {error}"[:200]
        out.latency_ms = (time.perf_counter() - started) * 1000
        return out
    out.latency_ms = (time.perf_counter() - started) * 1000
    out.calls = 1
    results = [r for r in (payload.get("results") or ()) if isinstance(r, dict)]

    async def read(paper_id: str) -> list[str]:
        await limiter.acquire()
        try:
            got = await client.get(
                f"{FIRECRAWL_PAPERS}/{paper_id}",
                params={"query": query["text"], "k": str(PASSAGE_READS)},
                headers=headers,
                timeout=90.0,
            )
            got.raise_for_status()
            body = got.json()
        except Exception:
            return []
        return [
            str(p.get("text"))
            for p in (body.get("passages") or ())
            if isinstance(p, dict) and p.get("text")
        ]

    heads = [str(r.get("paperId")) for r in results[:PASSAGE_READS] if r.get("paperId")]
    out.passages_asked = len(heads)
    out.calls += len(heads)
    passages = await asyncio.gather(*(read(identifier) for identifier in heads))
    by_id = dict(zip(heads, passages, strict=True))
    out.passages_yielded = sum(1 for texts in passages if texts)

    for rank, result in enumerate(results):
        raw_ids = result.get("ids")
        ids: dict[str, Any] = raw_ids if isinstance(raw_ids, dict) else {}
        key = canonical_key(
            doi=_first(ids, "doi"),
            pmid=_first(ids, "pmid"),
            pmcid=_first(ids, "pmcid"),
            arxiv=_first(ids, "arxiv"),
        )
        if not key:
            # `primaryId` is the only identifier for a record whose `ids` map is absent, and
            # it arrives scheme-prefixed ("pmid:31072562"), which is the same vocabulary the
            # canonical key uses — so it is split rather than parsed.
            scheme, _, value = str(result.get("primaryId") or "").partition(":")
            if scheme in {"doi", "pmid", "pmcid", "arxiv"}:
                key = canonical_key(**{scheme: value})
        if not key:
            continue
        out.works.append(
            Work(
                key=key,
                rank=rank,
                title=str(result.get("title") or ""),
                abstract=str(result.get("abstract") or ""),
                passage="\n".join(by_id.get(str(result.get("paperId")), ())),
                url="",
                doi=normalise_doi(_first(ids, "doi")) or "",
                authors=(),
                year=None,
                venue="",
                language="",
            )
        )
    return out


# --------------------------------------------------------------------------------------
# Discovery pass
# --------------------------------------------------------------------------------------


def load_queries(limit: int | None) -> list[dict[str, str]]:
    queries = json.loads(QUERIES.read_text(encoding="utf-8"))["queries"]
    if limit:
        per: dict[str, int] = {}
        kept = []
        for query in queries:
            if per.get(query["language"], 0) >= limit:
                continue
            per[query["language"]] = per.get(query["language"], 0) + 1
            kept.append(query)
        return kept
    return list(queries)


async def discover(args: argparse.Namespace) -> int:
    settings = load_settings(Environment.LOCAL)
    exa_key = settings.eval_exa_api_key or ""
    firecrawl_key = settings.firecrawl_api_key or ""
    missing = [
        name
        for name, value in (("EVAL_EXA_API_KEY", exa_key), ("FIRECRAWL_API_KEY", firecrawl_key))
        if not value
    ]
    if missing:
        print(f"unrunnable: {', '.join(missing)} is not set in the process environment")  # noqa: T201 — this is a CLI
        return 2

    queries = load_queries(args.limit_queries)
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    exa = Limiter(EXA_QPS)
    fire = Limiter(FIRECRAWL_QPS)
    base = Limiter(BASELINE_QPS)

    async with clients.web(timeout=90) as client:
        providers = (
            DoajProvider(client),
            CrossrefProvider(client, contact_email=settings.crossref_contact_email),
            PubMedProvider(
                client,
                api_key=settings.pubmed_api_key,
                contact_email=settings.crossref_contact_email,
            ),
            ArxivProvider(client),
        )
        mailto = settings.crossref_contact_email or "hello@aimwarelabs.com"
        spend = spend_recorder(settings, client, Activity.PAPER_RETRIEVAL_COMPARISON)
        rows: list[Discovery] = []
        for index, query in enumerate(queries, start=1):
            found = await asyncio.gather(
                discover_baseline(providers, query, base, system="B"),
                discover_openalex_keyless(client, query, base, mailto=mailto),
                discover_openalex_keyless(client, query, base, mailto=mailto, reduced=True),
                discover_exa(client, query, exa, api_key=exa_key),
                discover_firecrawl(client, query, fire, api_key=firecrawl_key),
            )
            rows.extend(found)
            await _record_discovery_spend(spend, found)
            counts = " ".join(f"{d.system}={len(d.works)}" for d in found)
            print(f"[{index:>3}/{len(queries)}] {query['id']} {counts}", flush=True)  # noqa: T201 — this is a CLI

    with RAW.open("w", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "_set": "papers-raw-v1",
                    "_item": "EULEN_BACKEND_ARCHITECTURE.md §33.1 item 6",
                    "_preregistration": recorded(DIRECTORY / "PREREGISTRATION.md"),
                    "_at": datetime.now(UTC).isoformat(),
                    "_queries": len(queries),
                    "_limit": LIMIT,
                    "_passage_reads": PASSAGE_READS,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        for row in rows:
            handle.write(json.dumps(asdict(row), ensure_ascii=False) + "\n")
    spent = sum(row.cost_usd for row in rows)
    print(f"wrote {RAW} — {len(rows)} discoveries, Exa reported ${spent:.4f}")  # noqa: T201 — this is a CLI
    print(json.dumps(spend.report(), ensure_ascii=False))  # noqa: T201 — this is a CLI
    return 0


VENDOR_BY_SYSTEM: Final[Mapping[str, Vendor]] = MappingProxyType({"E": Vendor.EXA})
"""Which arms of this comparison cost money, and to whom.

`B` is the free academic stack and the two `OA` arms are keyless OpenAlex, which is free by
construction — §10.7.2 bills `search` only against a key, and the keyless baseline is
deliberately the unbilled route. `F` is Firecrawl's research index, which bills in credits
and billed none: its account showed all 1,000 free credits unspent across the arm's 500
calls (`eval/launch/exa_vs_firecrawl.json`). Only Exa's arm has an invoice, and filing the
free ones would put spend in the register that nobody was charged for.
"""


async def _record_discovery_spend(spend: DevelopmentSpend, found: Sequence[Discovery]) -> None:
    """File one query's vendor calls (§18.9 Group D).

    **Priced from the vendor where the vendor says so.** Exa returns `costDollars.total` on
    every response and that figure is the invoice, so it is passed through rather than
    re-derived from a configured rate. A call that failed before reaching the vendor leaves
    `calls` at zero and writes nothing.
    """
    for row in found:
        vendor = VENDOR_BY_SYSTEM.get(row.system)
        if vendor is None or row.calls <= 0:
            continue
        await spend.record_vendor(
            vendor,
            row.calls,
            reported_cost_usd=Decimal(str(row.cost_usd)) if row.cost_usd else None,
        )


# --------------------------------------------------------------------------------------
# Grading
# --------------------------------------------------------------------------------------


def read_raw() -> tuple[dict[str, Any], list[Discovery]]:
    """The raw evidence, with every URL-shaped key re-derived on the way in.

    **Re-derived rather than trusted, because the identity rule is the one thing a later fix
    must be able to reach backwards into.** `key_from_url` gained arXiv-URL and PubMed-URL
    handling after the discovery pass had already run; re-running four vendors to correct a
    regular expression would have spent money to recompute something the stored `url` and
    `doi` fully determine. Only `url:`-prefixed keys are recomputed — a key that already
    resolved to a DOI, PMID, PMCID or arXiv id came from the provider's own identifier and
    is not this function's to second-guess.

    The number of keys this actually moves is reported in the run report, because a silent
    correction to the identity rule is a silent correction to every recall figure built on
    it.
    """
    lines = [line for line in RAW.read_text(encoding="utf-8").splitlines() if line.strip()]
    header = json.loads(lines[0])
    rows = []
    rekeyed = 0
    for line in lines[1:]:
        payload = json.loads(line)
        works = []
        for raw in payload["works"]:
            work = Work(**{**raw, "authors": tuple(raw["authors"])})
            if work.key.startswith("url:"):
                derived = key_from_url(work.url) if work.url else work.key
                if derived and derived != work.key:
                    rekeyed += 1
                    work = replace(work, key=derived)
            works.append(work)
        payload["works"] = works
        rows.append(Discovery(**payload))
    header["_rekeyed_on_read"] = rekeyed
    return header, rows


def grading_text(work: Work) -> tuple[str, str]:
    """What the grader sees for one work, and which field it came from.

    Abstract first because it is the field every system is *supposed* to carry and the one
    §10.12 would verify a quotation against; passage second; the page text Exa returns last,
    because it is the least like what the other arms produce. The choice is recorded per
    pair so `S2`'s metadata finding and the grade cannot be confused for each other.
    """
    if work.abstract.strip():
        return work.abstract.strip()[:1800], "abstract"
    if work.passage.strip():
        return work.passage.strip()[:1800], "passage"
    return "", "none"


def pool_per_query(rows: Sequence[Discovery]) -> dict[str, dict[str, Work]]:
    """The union of works per query, best-populated copy of each kept.

    "Best-populated" rather than "first seen" because the same work reaches the pool from up
    to four systems with different metadata, and grading the sparsest copy would measure the
    unluckiest system's metadata rather than the work's relevance. Which system supplied the
    graded text is not shown to the grader — see the blindness rule, §3.
    """
    pools: dict[str, dict[str, Work]] = {}
    for row in rows:
        pool = pools.setdefault(row.query_id, {})
        for work in row.works:
            existing = pool.get(work.key)
            if existing is None or len(grading_text(work)[0]) > len(grading_text(existing)[0]):
                pool[work.key] = work
    return pools


async def grade(args: argparse.Namespace) -> int:

    settings = load_settings(Environment.LOCAL)
    if not settings.inference_api_key:
        print("unrunnable: INFERENCE_API_KEY is not set, so there is no grader")  # noqa: T201 — this is a CLI
        return 2

    _, rows = read_raw()
    queries = {q["id"]: q for q in load_queries(None)}
    pools = pool_per_query(rows)
    rng = random.Random(SEED)

    done: set[tuple[str, str]] = set()
    if GRADES.exists() and not args.restart:
        for line in GRADES.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                done.add((row["query_id"], row["key"]))

    client = clients.model(settings)
    async with clients.web(timeout=30) as http:
        recorder = spend_recorder(settings, http, Activity.PAPER_RETRIEVAL_COMPARISON)
        handle = GRADES.open("a" if done else "w", encoding="utf-8")
        try:
            for query_id in sorted(pools):
                query = queries[query_id]
                works = [w for k, w in sorted(pools[query_id].items()) if (query_id, k) not in done]
                rng.shuffle(works)
                for start in range(0, len(works), GRADE_BATCH):
                    batch = works[start : start + GRADE_BATCH]
                    grades, usage = await grade_batch(client, settings, query, batch)
                    if usage is not None:
                        await recorder.record(usage)
                    for work, value in zip(batch, grades, strict=True):
                        text, field_used = grading_text(work)
                        handle.write(
                            json.dumps(
                                {
                                    "query_id": query_id,
                                    "language": query["language"],
                                    "key": work.key,
                                    "grade": value,
                                    "field": field_used,
                                    "chars": len(text),
                                    "title": work.title[:300],
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                    handle.flush()
                print(f"graded {query_id}: {len(works)} works", flush=True)  # noqa: T201 — this is a CLI
        finally:
            handle.close()
        print(json.dumps(recorder.report(), ensure_ascii=False))  # noqa: T201 — this is a CLI
    return 0


async def grade_batch(
    client: Any, settings: Any, query: dict[str, str], works: Sequence[Work]
) -> tuple[list[int], Any]:
    """One grading call, with the reply parsed defensively.

    A grade the model did not return is recorded as `-1` rather than as `0`: an ungraded
    pair is missing evidence, and scoring it as irrelevant would silently move every metric
    in the same direction. `-1` is excluded from the metrics and counted in the report.

    **The returned usage covers every attempt the provider answered, not only the one that
    parsed** (§32.72). A reply that arrives and then fails the JSON search is a reply that was
    generated and billed; retrying it spends again. Returning only the last attempt's block
    would understate the activity by exactly the calls that went wrong, which is the direction
    §18.9's register cannot afford to be wrong in — a grader that needed three attempts would
    be filed as having cost one. A batch that never parsed returns what its attempts spent
    rather than `None`, and `None` now means the narrower fact it always should have: nothing
    reached the provider at all.
    """
    from tools.spend import Usage, usage_from

    rendered = "\n\n".join(
        f"[{index}] {work.title}\n{grading_text(work)[0] or '(no text available)'}"
        for index, work in enumerate(works)
    )
    prompt = GRADE_PROMPT.format(
        language="Arabic" if query["language"] == "ar" else "English",
        query=query["text"],
        candidates=rendered,
    )
    spent = Usage()
    for attempt in range(3):
        try:
            response = await client.chat.completions.create(
                model=settings.inference_model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=1024,
                temperature=0.0,
            )
        except Exception:
            # No response, so no usage block and nothing billed that anyone can measure.
            await asyncio.sleep(2.0 * (attempt + 1))
            continue
        spent = spent + usage_from(response.usage)
        content = response.choices[0].message.content or ""
        found = re.search(r"\{.*\}", content, re.S)
        if not found:
            continue
        try:
            payload = json.loads(found.group(0))
        except json.JSONDecodeError:
            continue
        grades = [-1] * len(works)
        for entry in payload.get("grades") or ():
            if not isinstance(entry, dict):
                continue
            index, value = entry.get("i"), entry.get("g")
            if isinstance(index, int) and 0 <= index < len(works) and isinstance(value, int):
                grades[index] = max(0, min(3, value))
        return grades, spent
    return [-1] * len(works), (None if spent.empty else spent)


# --------------------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------------------


def paired(a: Sequence[float], b: Sequence[float], rng: random.Random) -> dict[str, float]:
    """Mean paired difference `a - b` with a percentile bootstrap interval.

    Paired because every arm answered the identical queries; an unpaired interval would be
    wider for no reason but discarding that, and §5's power note is the unpaired figure.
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
    return {
        "only_a": only_a,
        "only_b": only_b,
        "discordant": discordant,
        "p_value": min(1.0, 2.0 * cumulative / (2.0**discordant)),
    }


def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))]


def mean(values: Iterable[float]) -> float:
    collected = list(values)
    return statistics.fmean(collected) if collected else float("nan")


ACCESS_SAMPLE: Final = 120
"""DOIs sampled per system for `S3`. Bounded because Unpaywall is a courtesy service."""

UNPAYWALL: Final = "https://api.unpaywall.org/v2/{doi}"


async def accessibility(args: argparse.Namespace) -> int:
    """`S3` — can Eulen actually *use* what each system returned?

    **Open access is a licensing question here, not a convenience one.** §10.7 puts "PubMed /
    PMC (**Open Access subset**)" in MVP and `providers/pubmed.py` enforces the restriction in
    the query rather than after it, because the wider index "contains abstracts Eulen has no
    right to store and redistribute inside a commercial product". A vendor that returns more
    works is not ahead if the extra works are ones Eulen may not keep.

    Unpaywall is the check because it is free, needs no key, is the reference source for
    DOI-level OA status, and — unlike asking each publisher — gives one answer in one
    vocabulary across every publisher a hundred queries reach. Works whose canonical key is
    an arXiv id or a PMCID are counted as open without a lookup: arXiv is open by
    construction and a PMCID means the record is in PMC. Everything else without a DOI is
    counted as *unknown*, never as open — an unknown scored as open would flatter whichever
    system returns the least metadata, which is the opposite of what `S2` found.
    """
    settings = load_settings(Environment.LOCAL)
    _, rows = read_raw()
    email = settings.crossref_contact_email or "hello@aimwarelabs.com"
    rng = random.Random(SEED + 2)

    by_system: dict[str, list[Work]] = {}
    for row in rows:
        by_system.setdefault(row.system, []).extend(row.works)

    out: dict[str, Any] = {
        "_definition": (
            "Open-access eligibility of returned works, per system. arXiv and PMC keys count "
            "open without a lookup; DOIs are resolved through Unpaywall; anything else "
            "counts as unknown, never as open."
        ),
        "at": datetime.now(UTC).date().isoformat(),
        "sample_per_system": ACCESS_SAMPLE,
        "by_system": {},
    }
    async with clients.web(timeout=30) as client:
        cache: dict[str, str] = {}
        for system in sorted(by_system):
            works = by_system[system]
            unique = {work.key: work for work in works}
            keys = sorted(unique)
            rng.shuffle(keys)
            sample = keys[:ACCESS_SAMPLE]
            tally = {"open": 0, "closed": 0, "unknown": 0, "no_identifier": 0}
            statuses: dict[str, int] = {}
            for key in sample:
                scheme, _, value = key.partition(":")
                if scheme in {"arxiv", "pmcid"}:
                    tally["open"] += 1
                    statuses[scheme] = statuses.get(scheme, 0) + 1
                    continue
                if scheme != "doi":
                    tally["no_identifier"] += 1
                    continue
                status = cache.get(value)
                if status is None:
                    await asyncio.sleep(0.12)  # Unpaywall asks for ≤100k/day and politeness
                    try:
                        response = await client.get(
                            UNPAYWALL.format(doi=value), params={"email": email}
                        )
                        payload = response.json() if response.status_code == 200 else {}
                        status = (
                            ("open" if payload.get("is_oa") else "closed")
                            if response.status_code == 200
                            else "unknown"
                        )
                        if response.status_code == 200 and payload.get("oa_status"):
                            statuses[str(payload["oa_status"])] = (
                                statuses.get(str(payload["oa_status"]), 0) + 1
                            )
                    except Exception:
                        # An unresolved DOI is unknown, never fatal and never "open".
                        status = "unknown"
                    cache[value] = status
                tally[status] += 1
            total = sum(tally.values())
            out["by_system"][system] = {
                "sampled": total,
                "unique_works_total": len(unique),
                **tally,
                "open_share_of_sample": round(tally["open"] / total, 4) if total else None,
                "oa_status_breakdown": dict(sorted(statuses.items(), key=lambda kv: -kv[1])),
            }
            print(f"  {system}: {out['by_system'][system]}", flush=True)  # noqa: T201 — CLI

    args.out.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {args.out}")  # noqa: T201 — this is a CLI
    return 0


RATER_SAMPLE: Final = 40
"""Arabic pairs the independent rater scores. §3.1 of the pre-registration."""


def sample_for_rating(args: argparse.Namespace) -> int:
    """Emit the Arabic validation sample, **before** the grader has produced anything.

    Order matters and is the point: the rater is blind because the scores it would be
    blind to do not exist yet. Running this after grading would leave "did not look" as a
    claim rather than a fact, which is exactly the weakness §32.45 wrote the obligation
    against.

    The sample is drawn by **even spacing over the sorted pair ids**, the same rule
    `tools/judge_validation.py` uses, so it is reproducible from the raw evidence and does
    not favour whichever disciplines sort first.
    """
    _, rows = read_raw()
    queries = {q["id"]: q for q in load_queries(None)}
    pools = pool_per_query(rows)
    pairs = sorted(
        (query_id, key)
        for query_id, pool in pools.items()
        if queries[query_id]["language"] == "ar"
        for key in pool
    )
    if not pairs:
        print("no Arabic pairs in the raw evidence")  # noqa: T201 — this is a CLI
        return 2
    step = max(1, len(pairs) // RATER_SAMPLE)
    chosen = pairs[::step][:RATER_SAMPLE]
    drawn_before_grading = not GRADES.exists()
    payload: dict[str, Any] = {
        "sample": {
            "rule": "even spacing over sorted (query_id, key) pairs, Arabic queries only",
            "population": len(pairs),
            "step": step,
            "n": len(chosen),
            "drawn_before_grading": drawn_before_grading,
        },
        "ratings": [
            {
                "query_id": query_id,
                "key": key,
                "query": queries[query_id]["text"],
                "title": pools[query_id][key].title,
                "text": grading_text(pools[query_id][key])[0],
                "field": grading_text(pools[query_id][key])[1],
                "grade": None,
            }
            for query_id, key in chosen
        ],
    }
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(  # noqa: T201 — this is a CLI
        f"wrote {args.out} — {len(chosen)} pairs of {len(pairs)}, "
        f"drawn before grading: {drawn_before_grading}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("discover", help="call every arm over the query set")
    run.add_argument("--limit-queries", type=int, default=0, help="queries per language")
    sample = sub.add_parser("sample-for-rating", help="emit the Arabic validation sample")
    sample.add_argument("--out", type=Path, default=RATER)
    access = sub.add_parser("accessibility", help="S3 — open-access eligibility per system")
    access.add_argument("--out", type=Path, default=DIRECTORY / "accessibility-v1.json")
    judge = sub.add_parser("grade", help="grade the pooled works")
    judge.add_argument("--restart", action="store_true")
    sub.add_parser("report", help="build eval/launch/exa_vs_firecrawl.json")
    args = parser.parse_args(argv)
    if args.command == "discover":
        return asyncio.run(discover(args))
    if args.command == "sample-for-rating":
        return sample_for_rating(args)
    if args.command == "accessibility":
        return asyncio.run(accessibility(args))
    if args.command == "grade":
        return asyncio.run(grade(args))
    from tools.paper_retrieval_report import build

    return build()


if __name__ == "__main__":
    raise SystemExit(main())
