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
Group F, and it is the only call this module makes: `searches` counts it exactly, because
§33.1 item 9 settles the metered-API-versus-bulk-snapshot question on measured search volume.
Measured live on 2026-10-06 from the response's own `X-RateLimit-Credits-Used`, for whoever
next looks a work up: `/works/doi:<doi>` and `/works/<W-id>` cost 0 credits, while
`/works/https://doi.org/<doi>` costs 1.

**Its `language` field is auto-detected and demonstrably wrong** (§10.7.1). It is
`langdetect` run over the abstract, or over the title where there is no abstract, and **both
records sampled at random from `filter=language:ar` during verification were English-language
false positives** — one titled "ggplot2", one a 2006 paper on electrical impedance
tomography. A peer-reviewed assessment (arXiv:2409.10633, manual validation of 6,836
articles) concludes the metadata "is not always accurate", overestimating English and
underestimating other languages. This module therefore *asks* with the filter and never
*trusts* the answer: `language.LanguageResolver` runs over a paper's own title and
abstract before it can ground anything.

**Abstracts arrive as an inverted index and are reconstructed here.** OpenAlex publishes
`abstract_inverted_index` — a token-to-positions map — rather than prose, for its own
licensing reasons. Reconstruction is exact and lossless for the tokens present, which matters
because §10.12 verifies quotations against these bytes: a reconstruction that guessed at
spacing or punctuation would produce text no quotation could match.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import quote

import httpx2

from eulen.knowledge.external.credibility import CredibilitySignals, normalise_doi
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.plans import ProviderPlan, members_for, rungs_for
from eulen.knowledge.external.providers import (
    ProviderError,
    clean_abstract,
    descend_rungs,
    get_json,
    int_field,
    paper_candidate,
    text_field,
)
from eulen.knowledge.external.query import QueryPlan, Rung, render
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


def _absent(response: httpx2.Response) -> bool:
    """Whether a `404` here is OpenAlex holding no such work, rather than a request that failed.

    **The body is read as well as the status**, as `providers.get_json` requires: a predicate
    on the status alone accepted OpenAlex's `{"message": "OpenAlex ID format not recognized"}`
    — a request this adapter will never make correctly — as "OpenAlex said nothing about this
    work", which is the one outcome a caller cannot distinguish from a real silence.

    Measured 2026-10-18 against the live endpoint, with no contact address sent: OpenAlex
    answers an unknown work in every identifier form asked (`W9999999999`, `doi:…`, a
    resolver URL) with its **HTML** not-found document, and a badly formed request with a
    **JSON** error object. The two are distinguishable, and the distinction is exactly the
    shape of the body: no such work is never a JSON object here. That is what this checks.

    The residue, stated rather than papered over: an intermediary's own HTML error page would
    also not be a JSON object and would be read as silence. Nothing on this path can tell an
    HTML page OpenAlex wrote from one an intermediary wrote, and this accepts the measured
    document rather than pretend otherwise — see `datacite._absent`, which has the same limit
    in the other direction.
    """
    return response.status_code == 404 and not _reports_an_error(response)


def _reports_an_error(response: httpx2.Response) -> bool:
    """Whether a body is a JSON error object rather than a document about an absent work."""
    try:
        body = response.json()
    except Exception:
        return False
    return isinstance(body, dict)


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

        async def consult(rung: Rung, remaining: float) -> tuple[ExternalCandidate, ...]:
            return await self._rung(
                plan,
                policy=policy,
                rung=rung,
                language=language,
                limit=limit,
                timeout=remaining,
            )

        return await descend_rungs(rungs, timeout=timeout, consult=consult)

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

        # So a retracted work without one never comes back: the sweep asks for those
        # (`retracted_without_abstract`).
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

    async def retraction_status(
        self, *, dois: Sequence[str], ids: Sequence[str], timeout: float
    ) -> RetractionAnswer:
        """Whether OpenAlex now flags each of these works as retracted (§32.40).

        **Half of what lets a stored flag be cleared.** OpenAlex's flag is a corroborating signal
        and Crossref is the authority, but neither is complete: Crossref records no retraction
        against some papers OpenAlex rightly flags, and OpenAlex marks the retraction *notices*
        themselves. A flag is therefore cleared only when both now say the work is not retracted
        (`jobs._withdrawn`), and this is the second voice. `ids` serves a flag with no DOI, which
        Crossref cannot be asked about at all.

        One billed list request for the DOIs and one for the ids, each at most fifty works. A
        DOI or id that cannot be written into a filter — a comma or a bar is its separator — is
        looked up on its own, which OpenAlex does not bill. Unkeyed, nothing is asked and nothing
        is answered: the exclusion stays.
        """
        if not self.available():
            return RetractionAnswer({}, 0)
        found: dict[str, bool] = {}
        billed = 0
        for field, values in (("doi", dois), ("openalex", ids)):
            wanted = sorted({value for value in values if value})
            together = [value for value in wanted if "," not in value and "|" not in value]
            if together:
                params: dict[str, Any] = {
                    "filter": f"{field}:{'|'.join(together)}",
                    "per-page": len(together),
                    "select": "id,doi,is_retracted",
                    "api_key": self._api_key,
                }
                if self._mailto:
                    params["mailto"] = self._mailto
                payload = await get_json(
                    self._client, NAME, WORKS_ENDPOINT, params=params, timeout=timeout
                )
                billed += 1
                results = payload.get("results") if isinstance(payload, dict) else None
                if not isinstance(results, list):
                    raise ProviderError(NAME, "the response carried no results array")
                for item in results:
                    _answered(item, found)
            for value in (value for value in wanted if value not in together):
                single: dict[str, Any] = {"select": "id,doi,is_retracted", "api_key": self._api_key}
                if self._mailto:
                    single["mailto"] = self._mailto
                reference = f"doi:{value}" if field == "doi" else value
                alone = await get_json(
                    self._client,
                    NAME,
                    # `:` is structural — this route is `doi:{doi}` — but the slash is encoded:
                    # a DOI suffix may hold `../`, and left bare that climbs out of `/works/` to
                    # any route on this host (measured 2026-10-18: `doi:10.1002/../../autocomplete/
                    # works` was answered `200` at that other address). Encoded it is one segment
                    # and a real DOI is answered `200` identically, so nothing is lost.
                    f"{WORKS_ENDPOINT}/{quote(reference, safe=':')}",
                    params=single,
                    timeout=timeout,
                    empty_when=_absent,
                )
                _answered(alone, found)
        return RetractionAnswer(found, billed)

    async def retracted_without_abstract(
        self, *, cursor: str, timeout: float
    ) -> tuple[tuple[CredibilitySignals, ...], str | None]:
        """One page of the works OpenAlex flags and holds no abstract of, with every identifier it
        has for each, and the next page's cursor or `None` after the last (§32.164).

        A search never returns them, because it asks for works that can be quoted. One billed list
        request, and only of a keyed deployment (`available`)."""
        params: dict[str, Any] = {
            "filter": "is_retracted:true,has_abstract:false",
            "per-page": PER_PAGE_MAXIMUM,
            "cursor": cursor,
            "select": "id,doi,ids,is_retracted",
            "api_key": self._api_key,
        }
        if self._mailto:
            params["mailto"] = self._mailto
        payload = await get_json(self._client, NAME, WORKS_ENDPOINT, params=params, timeout=timeout)
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            raise ProviderError(NAME, "the response carried no results array")
        flagged = tuple(_signals(item) for item in results if isinstance(item, dict))
        meta = payload.get("meta")
        following = text_field(meta, "next_cursor") if isinstance(meta, dict) else ""
        return flagged, following if results and following not in ("", cursor) else None


@dataclass(frozen=True, slots=True)
class RetractionAnswer:
    """What OpenAlex said about a batch of works, and what asking cost."""

    retracted: dict[str, bool]
    """`is_retracted` for each work OpenAlex returned, under both of its keys — `doi:<doi>` where
    it has one and `openalex:<id>` — so a caller finds it by whichever it asked with. A work not
    returned is absent, and absence is not an answer."""

    billed_calls: int
    """The list requests made, each of which OpenAlex bills one credit for. A lookup of a single
    work (`/works/doi:<doi>`) is free and is not counted."""


def _answered(item: Any, found: dict[str, bool]) -> None:
    """File one returned work's `is_retracted` under its DOI and its OpenAlex id."""
    if not isinstance(item, dict) or not isinstance(item.get("is_retracted"), bool):
        return
    retracted: bool = item["is_retracted"]
    doi = normalise_doi(text_field(item, "doi"))
    if doi is not None:
        found[f"doi:{doi}"] = retracted
    identifier = text_field(item, "id").rsplit("/", 1)[-1]
    if identifier:
        found[f"openalex:{identifier}"] = retracted


def _signals(item: dict[str, Any]) -> CredibilitySignals:
    """The credibility fields OpenAlex supplies (§10.7).

    `is_retracted` is read and carried, but OpenAlex is **not** the retraction authority
    here — §32.40 names Crossref/Retraction Watch, and this is a corroborating signal that
    can only ever set the flag (`CredibilityStore.record` is `True`-sticky for exactly that
    reason). Clearing needs both voices: the sweep re-asks Crossref and OpenAlex
    (`retraction_status`) and clears a flag only when neither holds it any more. OpenAlex marks
    retraction *notices* retracted and keeps marking them, so they stay excluded; and it flags
    papers Crossref records no retraction against, so Crossref's silence alone clears nothing.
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
    return paper_candidate(
        signals,
        title=text_field(item, "display_name", "title"),
        abstract=abstract,
        # The *declared* language, carried so the rung can resolve it against the text
        # above (§10.7.1). Never trusted here — this module's job is to ask, and
        # `language.LanguageResolver`'s is to resolve it from the text.
        language=text_field(item, "language") or language,
        url=text_field(item, "doi") or text_field(item, "id"),
    )


__all__ = [
    "NAME",
    "WORKS_ENDPOINT",
    "OpenAlexProvider",
    "RetractionAnswer",
    "reconstruct_abstract",
]
