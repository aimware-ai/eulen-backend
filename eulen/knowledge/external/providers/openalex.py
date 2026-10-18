"""OpenAlex: the broadest Arabic surface in the stack, and a metered cost line (§10.7,
§10.7.1, §10.7.2, §18.9 Group F, §33.1 item 9).

**In MVP, added 2026-08-21, for two reasons that pull in the same direction** (§10.7): it is
the broadest Arabic-language surface found anywhere in the source research —
`filter=language:ar` returns **822,171 works, of which 401,533 carry an abstract**, verified
by live call — and it is where the citation counts §10.7's credibility re-ranking needs come
from.

**It is not free at production volume, and §10.7.2 is a correction of record about that.**
An earlier draft described OpenAlex as free and key-less on the strength of a live keyless
call. That call succeeded and is not the supported production route: OpenAlex introduced
usage-based pricing in February 2026, **an API key is mandatory for production**, each key
carries **$1/day of free usage**, and **search is billed at $1 per 1,000 calls**. Lookup of a
single work by DOI or ID is free. So `search` here is a metered cost line belonging to §18.9
Group F, and `lookup` is not — a distinction this module keeps visible rather than averaging
away, because §33.1 item 9 settles the metered-API-versus-bulk-snapshot question on measured
search volume and the measurement has to distinguish the two.

**Its `language` field is auto-detected and demonstrably wrong** (§10.7.1). It is
`langdetect` run over the abstract, or over the title where there is no abstract, and **both
records sampled at random from `filter=language:ar` during verification were English-language
false positives** — one titled "ggplot2", one a 2006 paper on electrical impedance
tomography. A peer-reviewed assessment (arXiv:2409.10633, manual validation of 6,836
articles) concludes the metadata "is not always accurate", overestimating English and
underestimating other languages. This module therefore *asks* with the filter and never
*trusts* the answer: `language.LanguageResolver` runs over every candidate's own title and
abstract before it can ground anything.

**Abstracts arrive as an inverted index and are reconstructed here.** OpenAlex publishes
`abstract_inverted_index` — a token-to-positions map — rather than prose, for its own
licensing reasons. Reconstruction is exact and lossless for the tokens present, which matters
because §10.12 verifies quotations against these bytes: a reconstruction that guessed at
spacing or punctuation would produce text no quotation could match.
"""

from __future__ import annotations

import time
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
from eulen.knowledge.external.query import QueryPlan, Rung, render
from eulen.knowledge.models import DocumentKind
from eulen.knowledge.text import ARABIC_SUBTAG

NAME: Final = "openalex"
WORKS_ENDPOINT: Final = "https://api.openalex.org/works"
"""OpenAlex's works endpoint.

A constant rather than configuration: it is the protocol Eulen speaks, not a per-deployment
fact, and §30.3's provider-agnostic naming rule governs *variables a deployment sets* rather
than the addresses of the services those variables authenticate against.
"""

PER_PAGE_MAXIMUM: Final = 100
"""OpenAlex's documented `per_page` ceiling.

The adapter previously capped at 50, which halved the candidates a page could carry for no
documented reason. The practical bound is the rung's own `retrieval_candidate_limit`, not this.
"""

SELECTED_FIELDS: Final[tuple[str, ...]] = (
    "id",
    "doi",
    "display_name",
    "language",
    "publication_year",
    "cited_by_count",
    "is_retracted",
    "ids",
    "abstract_inverted_index",
)
"""The only fields this module reads, requested through `select=`.

OpenAlex's full work records carry reference lists, funder arrays, topic scores and location
histories, none of which anything in this stack consumes. `select` is OpenAlex's own documented
advice for a smaller and faster response, and it also keeps the payload a fixed shape — a field
added upstream cannot change what this adapter receives.
"""


def reconstruct_abstract(index: object) -> str:
    """OpenAlex's `abstract_inverted_index`, as prose.

    The field maps each token to the positions it occupies, so the abstract is recovered by
    placing every token at every position it claims and joining in order. Missing positions
    are skipped rather than padded: a gap means OpenAlex did not publish that token, and
    inventing a placeholder would put a word in an abstract that its authors did not write —
    into a corpus whose whole point is that a quotation can be verified against it.
    """
    if not isinstance(index, dict) or not index:
        return ""
    placed: dict[int, str] = {}
    for token, positions in index.items():
        if not isinstance(token, str) or not isinstance(positions, list):
            continue
        for position in positions:
            if isinstance(position, int) and position >= 0:
                placed[position] = token
    if not placed:
        return ""
    return " ".join(placed[position] for position in sorted(placed))


class OpenAlexProvider:
    """OpenAlex search, keyed and metered (§10.7.2).

    **Usage is recorded so §33.1 item 9 can be settled on measured volume** rather than on an
    estimate. `searches` counts the billed calls this process has made — one per `search`,
    which is one per rung consultation rather than one per result — and the rung reports it.
    The alternative that measurement decides between is a self-hosted bulk snapshot, which
    would convert a recurring per-search fee into a periodic refresh job and move §10.7.1's
    language re-verification from once-per-query to once-at-ingestion.
    """

    def __init__(self, client: httpx2.AsyncClient, *, api_key: str | None, mailto: str | None):
        self._client = client
        self._api_key = api_key
        self._mailto = mailto
        self._searches = 0

    @property
    def name(self) -> str:
        return NAME

    @property
    def searches(self) -> int:
        """Billed search calls made by this process (§10.7.2, §33.1 item 9)."""
        return self._searches

    def available(self) -> bool:
        """Whether a key is configured.

        **A key is mandatory for production use** (§10.7.2), so an unkeyed deployment reports
        unavailable rather than falling back to the keyless call that misled the earlier
        draft. A rung that quietly used an unsupported route would work until it did not,
        and would do so at the moment volume made it matter.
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
        """One OpenAlex search, walking the plan's ladder until a rung answers (§10.7.2).

        **`search=` takes a Boolean expression, and the difference is the defect this fixes.**
        OpenAlex documents that "words not separated by boolean operators are treated as `AND`",
        so the sentence `الفرق بين داء السكري من النوع الأول والنوع الثاني` was a conjunction of
        nine terms — the function words included — and returned zero results at every filter
        setting tried. The same question as `("داء السكري" OR السكري OR النوع)` returned 21,265.
        Measured live, both ways. The zero is also in `eval/papers/free-stack-probes.json`; the
        21,265 is recorded only in `FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §1 as first committed,
        in `d8c7e0a`.

        **Phrases are quoted and terms are not.** OpenAlex treats a bare word as a token and a
        quoted string as a phrase, and `type 1` is a different query from `type` and `1`.

        **The ladder is walked only as far as it must be.** The strict rung is a conjunction over
        every phrase and term, which is the highest-precision question the analysis can ask; a
        `broad` rung is a disjunction, which is what reaches a corpus whose vocabulary does not
        overlap the student's. Every rung costs one billed search, so `policy.max_calls` bounds
        the walk and the remaining budget is divided rather than multiplied.
        """
        if not self.available() or plan.empty:
            return ()
        rungs = rungs_for(plan, policy)
        if not rungs:
            return ()

        deadline = time.monotonic() + timeout
        for rung in rungs:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            candidates = await self._rung(
                plan, policy=policy, rung=rung, language=language, limit=limit, timeout=remaining
            )
            if candidates:
                return candidates
        return ()

    async def _rung(
        self,
        plan: QueryPlan,
        *,
        policy: ProviderPlan,
        rung: Rung,
        language: str,
        limit: int,
        timeout: float,
    ) -> tuple[ExternalCandidate, ...]:
        """One rung, as one billed request."""
        members = members_for(plan, policy, rung, question_language=language)
        if not members:
            return ()
        rendered = render(members, rung.operator)
        if not rendered.strip():
            return ()

        filters = ["has_abstract:true"]
        if policy.language == ARABIC_SUBTAG and rung.name != "broad":
            # The language flag is auto-detected and demonstrably wrong in both directions
            # (§10.7.1), which is why every candidate is re-verified locally afterwards. It is
            # still worth *asking* with on the narrow rungs: the page size is fixed, so a page
            # that is mostly the right language is the difference between ten usable candidates
            # and four. The `broad` rung drops it, because a rung exists to buy reach.
            filters.append(f"language:{ARABIC_SUBTAG}")

        params: dict[str, Any] = {
            "search": rendered,
            "filter": ",".join(filters),
            "per-page": max(1, min(limit, PER_PAGE_MAXIMUM)),
            # Only the fields this module reads. OpenAlex's full work records carry reference
            # lists and funder arrays nothing here consumes, and `select` is its documented
            # advice for both latency and bandwidth.
            "select": ",".join(SELECTED_FIELDS),
            "api_key": self._api_key,
        }
        if self._mailto:
            # The polite-pool convention. It costs nothing and is the difference between a
            # crawler an operator can contact and one they can only rate-limit (§21.4).
            params["mailto"] = self._mailto

        payload = await get_json(self._client, NAME, WORKS_ENDPOINT, params=params, timeout=timeout)
        self._searches += 1
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            raise ProviderError(NAME, "the response carried no results array")
        return tuple(
            candidate
            for item in results
            if (candidate := _as_candidate(item, language=language)) is not None
        )

    async def lookup(self, doi: str, *, timeout: float) -> CredibilitySignals | None:
        """One work by DOI. **Free** — §10.7.2 bills search, not identifier lookup.

        **Free only in the `doi:` form.** Measured live on 2026-10-06 from the response's own
        `X-RateLimit-Credits-Used`: `/works/doi:<doi>` and `/works/<W-id>` cost 0, while
        `/works/https://doi.org/<doi>` — the form this method used — cost 1 credit ($0.0001),
        so a "free" lookup was billed and spent the day's budget the pacer counts only
        searches against. Both forms return the same work.

        Used by the credibility refresh rather than by retrieval, which is why it returns
        signals rather than a candidate: what a refresh needs is a citation count and a year,
        not another copy of an abstract already in the corpus.
        """
        if not self.available():
            return None
        normalised = normalise_doi(doi)
        if normalised is None:
            return None
        params: dict[str, Any] = {"api_key": self._api_key}
        if self._mailto:
            params["mailto"] = self._mailto
        payload = await get_json(
            self._client,
            NAME,
            f"{WORKS_ENDPOINT}/doi:{normalised}",
            params=params,
            timeout=timeout,
        )
        if not isinstance(payload, dict):
            return None
        return _signals(payload)


def _signals(item: dict[str, Any]) -> CredibilitySignals:
    """The credibility fields OpenAlex supplies (§10.7).

    `is_retracted` is read and carried, but OpenAlex is **not** the retraction authority
    here — §32.40 names Crossref/Retraction Watch, and this is a corroborating signal that
    can only ever set the flag (`CredibilityStore.upsert` is `True`-sticky for exactly that
    reason). Clearing is Crossref's to do: the sweep re-asks it about every flag, and a flag
    only OpenAlex holds — it also marks retraction *notices* — lasts until it does.
    """
    identifier = text_field(item, "id")
    external: dict[str, str] = {}
    if identifier:
        external["openalex"] = identifier.rsplit("/", 1)[-1]
    ids = item.get("ids")
    if isinstance(ids, dict):
        for scheme, key in (("pmid", "pmid"), ("pmcid", "pmcid"), ("mag", "mag")):
            value = ids.get(key)
            if isinstance(value, str) and value.strip():
                external[scheme] = value.strip().rsplit("/", 1)[-1]
    return CredibilitySignals(
        doi=normalise_doi(text_field(item, "doi")),
        external_ids=external,
        citation_count=int_field(item, "cited_by_count"),
        year=int_field(item, "publication_year"),
        retracted=bool(item.get("is_retracted")),
    )


def _as_candidate(item: object, *, language: str) -> ExternalCandidate | None:
    if not isinstance(item, dict):
        return None
    abstract = clean_abstract(reconstruct_abstract(item.get("abstract_inverted_index")))
    if not abstract:
        # A work without a published abstract has nothing quotable. §10.8's rule applies
        # here as much as to Elicit: what is stored is the span actually retrieved, and a
        # record with no span grounds nothing.
        return None
    signals = _signals(item)
    canonical = signals.key
    if canonical is None:
        return None
    return ExternalCandidate(
        canonical_id=canonical,
        title=text_field(item, "display_name", "title") or canonical,
        text=abstract,
        # The *declared* language, carried so the rung can resolve it against the text
        # above (§10.7.1). Never trusted here — this module's job is to ask, and
        # `language.LanguageResolver`'s is to resolve it from the text.
        language=text_field(item, "language") or language,
        kind=DocumentKind.PAPER,
        url=text_field(item, "doi") or text_field(item, "id"),
        signals=signals,
        external_ids=dict(signals.external_ids),
    )


__all__ = ["NAME", "WORKS_ENDPOINT", "OpenAlexProvider", "reconstruct_abstract"]
