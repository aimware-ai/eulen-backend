"""Semantic Scholar's Academic Graph (S2): a citation-graph index over 200 million papers (§10.7).

**History of the entry, because this module reverses one.** §10.7 flagged Semantic Scholar as an
access risk — "it has stated it is not currently approving new third-party API keys" — and this
package carried a test that no module for it existed. A key has since been issued, so the risk that
entry recorded has been retired; what it protected against is still true and is kept: **no ranking
signal may depend on this provider**, and `credibility.py` reads nothing only S2 supplies. S2 here
is one more list to fuse, and Eulen works without it.

**One HTTP request per search, because the vendor's limit is cumulative.** The key's rate is
"1 RPS on all endpoints" (the product page, 2026-09-30), so a second request inside one consultation
would spend a token the pacer never handed out. The ladder is therefore a single rung, and the
retry of a rejected request is the *rung's* business (`ProviderPlan.attempts`), which re-enters the
pacing gate for each attempt rather than hiding the request behind this one.

**Its search is a conjunction over plain words, with no syntax.** The documented query is plain text
("no special query syntax is supported"; hyphens match nothing, so the members' punctuation is
already gone): `insulin resistance obesity` has 266 thousand hits and seven more words leave 3.6
thousand, so every word narrows. A conjunction over a full student sentence is therefore a
request for nothing — `أسباب ارتفاع ضغط الدم وطرق الوقاية منه` returns zero, `ارتفاع ضغط الدم
الوقاية` returns 119 — and the single rung asked is the ladder's `relaxed` one (the leading
phrases or terms), falling back to `strict` when the question is too short to relax.

**Most results have no abstract, and an abstract is what can be cited.** Only 20–50 % of a page
carries one (the public API withholds Springer Nature abstracts by agreement, and many records have
none), so the page is requested at the API's ceiling of 100 and trimmed to the rung's limit *after*
the abstractless records are dropped; a page of 50 would have left about 20. Latency does not
grow with the page (1.3–1.8 s from 10 to 100 measured).

**Arabic works, but only as words.** The index holds Arabic-language articles with DOIs (Egyptian
and Gulf journals chiefly), found by Arabic content words; it has no language field, so the
requested language is carried and `language.LanguageResolver` labels each result from its text.

**Its `429` does not mean what the status says.** Measured 2026-09-30/10-01 and documented in
`FREE_STACK_CORE_S2_PREREGISTRATION.md` §3: the rejection comes from the vendor's gateway
(`TooManyRequestsException`, about 0.4 s against 1.3 s for an answer), its rate is a quarter to a
half of requests whatever their spacing (25 seconds apart as much as one second), it does not
depend on `User-Agent`, endpoint or client library, and keyless requests are refused nine times in
ten from a mobile-carrier address and from a datacenter alike. It is the vendor shedding load its
documentation says it may shed ("further throttled during periods of heavy use"; "exponential
backoff required"), and it is handled as a transient refusal — `ProviderRateLimitedError` — with a
pacing row that does not turn it into a minute of silence.
"""

from __future__ import annotations

from typing import Any, Final

import httpx2

from eulen.knowledge.external.credibility import CredibilitySignals, normalise_doi
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.plans import ProviderPlan, members_for, rungs_for
from eulen.knowledge.external.providers import (
    ProviderError,
    clean_abstract,
    get_json,
    int_field,
    text_field,
)
from eulen.knowledge.external.query import QueryPlan
from eulen.knowledge.models import DocumentKind

NAME: Final = "semanticscholar"
SEARCH_ENDPOINT: Final = "https://api.semanticscholar.org/graph/v1/paper/search"

PAGE_SIZE_MAXIMUM: Final = 100
"""S2's documented `limit` ceiling for relevance search. Requested whole: most of a page has no
abstract and is dropped, so asking for less would leave too little to fuse."""

MAX_WORDS: Final = 10
"""The most words one query carries. The search is a conjunction, so each word past the first few
only narrows it; the query analysis already bounds terms and phrases, and this bounds what they
expand to."""

SELECTED_FIELDS: Final = "title,abstract,year,citationCount,externalIds"
"""The fields this module reads, in the API's `fields` syntax. `tldr` is deliberately not among
them: a generated summary is not text a quotation can be verified against (§10.12)."""


class SemanticScholarProvider:
    """S2 paper search, keyed, one request per call (see the module docstring)."""

    def __init__(self, client: httpx2.AsyncClient, *, api_key: str | None) -> None:
        self._client = client
        self._api_key = api_key

    @property
    def name(self) -> str:
        return NAME

    def available(self) -> bool:
        """Whether a key is configured.

        The anonymous pool is shared by every unauthenticated caller in the world and answered
        nine requests in ten with a `429` when measured, from two different networks; a rung that
        used it would be unavailable most of the time and would look like an outage of S2.
        """
        return bool(self._api_key)

    async def search(
        self,
        plan: QueryPlan,
        *,
        policy: ProviderPlan,
        language: str,
        limit: int,
        timeout: float,
    ) -> tuple[ExternalCandidate, ...]:
        """One S2 search: a single request over the leading words of the question."""
        if not self.available() or plan.empty:
            return ()
        rungs = rungs_for(plan, policy)
        if not rungs or timeout <= 0:
            return ()
        rung = rungs[0]
        members = members_for(plan, policy, rung, question_language=language)
        text = _words(members)
        if not text:
            return ()

        payload = await get_json(
            self._client,
            NAME,
            SEARCH_ENDPOINT,
            params={"query": text, "limit": PAGE_SIZE_MAXIMUM, "fields": SELECTED_FIELDS},
            headers={"x-api-key": str(self._api_key)},
            timeout=timeout,
        )
        results = payload.get("data") if isinstance(payload, dict) else None
        if results is None and isinstance(payload, dict) and payload.get("total") == 0:
            # A search with no hits has no `data` key at all -- `{"total": 0, "offset": 0}` -- which
            # is an answer, not a malformed response: the Arabic sentence that returned nothing
            # was recorded as a failure until this was read.
            return ()
        if not isinstance(results, list):
            raise ProviderError(NAME, "the response carried no results array")
        found: list[ExternalCandidate] = []
        seen: set[str] = set()
        for item in results:
            candidate = _as_candidate(item, language=language)
            if candidate is None or candidate.canonical_id in seen:
                continue
            seen.add(candidate.canonical_id)
            found.append(candidate)
            if len(found) >= max(1, limit):
                break
        return tuple(found)


def _words(members: tuple[str, ...]) -> str:
    """The members as the plain words S2 searches: each once, in order, at most `MAX_WORDS`."""
    words: list[str] = []
    for member in members:
        for word in member.split():
            if word not in words:
                words.append(word)
            if len(words) >= MAX_WORDS:
                return " ".join(words)
    return " ".join(words)


def _signals(item: dict[str, Any]) -> CredibilitySignals:
    external: dict[str, str] = {}
    paper_id = text_field(item, "paperId")
    if paper_id:
        external["s2"] = paper_id
    identifiers = item.get("externalIds")
    doi: str | None = None
    if isinstance(identifiers, dict):
        doi = normalise_doi(text_field(identifiers, "DOI"))
        for scheme, key in (("arxiv", "ArXiv"), ("pmid", "PubMed"), ("pmcid", "PubMedCentral")):
            value = text_field(identifiers, key)
            if value:
                external[scheme] = value
    return CredibilitySignals(
        doi=doi,
        external_ids=external,
        citation_count=int_field(item, "citationCount"),
        year=int_field(item, "year"),
    )


def _as_candidate(item: object, *, language: str) -> ExternalCandidate | None:
    if not isinstance(item, dict):
        return None
    abstract = clean_abstract(item.get("abstract"))
    if not abstract:
        return None
    signals = _signals(item)
    canonical = signals.key
    if canonical is None:
        return None
    paper_id = signals.external_ids.get("s2", "")
    return ExternalCandidate(
        canonical_id=canonical,
        title=text_field(item, "title") or canonical,
        text=abstract,
        language=language,
        kind=DocumentKind.PAPER,
        url=(
            f"https://doi.org/{signals.doi}"
            if signals.doi
            else (f"https://www.semanticscholar.org/paper/{paper_id}" if paper_id else "")
        ),
        signals=signals,
        external_ids=dict(signals.external_ids),
    )


__all__ = ["NAME", "SEARCH_ENDPOINT", "SemanticScholarProvider"]
