"""Elicit — the raw-retrieval path only (§0.5, §10.8, §32.41, §33.2 item 1).

**Two endpoints, and only two: `POST /search/papers` and `POST /search/trials`** (§32.41).
Both return structured metadata and abstracts with **no LLM-generated field anywhere in
either response schema** — verified against Elicit's own OpenAPI JSON rather than its prose
documentation. That is what lets Eulen's own model reason over Elicit-retrieved material
without double-processing it through Elicit's synthesis layer.

**`POST /sessions/reports` and the Research Agent (`/sessions/agents`) are never called.**
They have no raw-only mode, so synthesis on those paths is unavoidable, and using them would
put an un-inspectable, un-attributable narrative layer inside a product whose entire trust
architecture is per-claim verifiable grounding (§10.12). There is no method here that reaches
them and no configuration that would produce one.

**Full paper text is not available in the general case, and the grounding must never imply
otherwise** (§10.8). The `Paper` schema has no `fullText` field; access is abstract-only
unless the item is open access. So what this module stores is **the abstract span actually
retrieved**, and §10.12's enforcer verifies quotations against that span rather than against
an assumed full text. A student following a citation gets the sentence Eulen actually had.

**The framing constraint that binds generated copy** (§10.8): an independent peer-reviewed
replication found Elicit's real-world search sensitivity averaging **~39.5%** against a
marketed ~95–97%. Eulen's copy and prompts therefore present grounded answers as
**well-evidenced, never exhaustive or comprehensive** — which is why this rung's passages
carry `SourceKind.ACADEMIC`'s ordinary disclosure and nothing about completeness, and why
`academic.py` never reports "everything on this topic".

**The commercial agreement is still under negotiation, and this phase completes either way**
(§0.5, §33.2 item 1). An unavailable Elicit is a **skipped rung**, not a degraded process:
`available()` answers `False` with no key, the rung records `source_unavailable`, and
retrieval proceeds down the hierarchy. Nothing about Elicit's contractual status is reachable
from a code path that would need editing to survive it — the contract landing is one
environment variable.
"""

from __future__ import annotations

from typing import Any, Final

import httpx2

from eulen.knowledge.external.credibility import CredibilitySignals, normalise_doi
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.providers import (
    ProviderError,
    clean_abstract,
    int_field,
    post_json,
    text_field,
)
from eulen.knowledge.models import DocumentKind

NAME: Final = "elicit"
BASE_URL: Final = "https://elicit.com/api/v2"
"""The server Elicit's own OpenAPI document declares (`docs.elicit.com/openapi.json`,
`servers[0].url`, API version 2.0.0).

**`https://api.elicit.com` does not exist** — it fails DNS resolution — and it was this
module's value until §33.1 item 6 checked it, so every Elicit call failed before reaching
the network while the rung reported an ordinary provider error. Written from the published
contract rather than inferred from a working call, because no key exists to make one; the
contract is the stronger source for a hostname anyway.
"""

PAPERS_ENDPOINT: Final = f"{BASE_URL}/search/papers"
TRIALS_ENDPOINT: Final = f"{BASE_URL}/search/trials"
"""The **only** two Elicit endpoints Eulen calls (§32.41).

Written as constants rather than assembled from a path parameter, deliberately: a function
taking an endpoint name is a function that can be given `sessions/reports`, and §32.41's
decision is that those endpoints are never called rather than that they are not called
today.
"""


class ElicitProvider:
    """Elicit's verified raw-retrieval path (§10.8, §32.41)."""

    def __init__(self, client: httpx2.AsyncClient, *, api_key: str | None) -> None:
        self._client = client
        self._api_key = api_key

    @property
    def name(self) -> str:
        return NAME

    def available(self) -> bool:
        """Whether the agreement has landed and a key is configured (§0.5).

        **This is where an unsigned Elicit contract lives**, and it is a method on a
        registration rather than a branch in the descent for exactly the reason §10.1.1
        gives: a source that becomes available when a key is set is a configuration change,
        and one that lapses is the same change backwards.
        """
        return bool(self._api_key)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]:
        """`POST /search/papers` — the raw-retrieval path, abstracts only (§32.41)."""
        return await self._search(
            PAPERS_ENDPOINT, query, language=language, limit=limit, timeout=timeout
        )

    async def search_trials(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]:
        """`POST /search/trials` — the second permitted endpoint (§32.41).

        Clinical trials rather than papers, and a genuinely different corpus: a trial
        registration is the primary record of a study that may never have been published,
        which is exactly the material a medical or pharmacy student asking about current
        evidence needs and that a literature index does not hold.
        """
        return await self._search(
            TRIALS_ENDPOINT, query, language=language, limit=limit, timeout=timeout
        )

    async def _search(
        self, endpoint: str, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]:
        if not self.available() or not query.strip():
            return ()
        payload = await post_json(
            self._client,
            NAME,
            endpoint,
            # `maxResults`, the name the published request schema gives the count. `limit`
            # is not in it, so the count this module asked for was never the one applied.
            body={"query": query.strip(), "maxResults": max(1, min(limit, 50))},
            headers=self._headers(),
            timeout=timeout,
        )
        results = _results(payload)
        if results is None:
            raise ProviderError(NAME, "the response carried no results array")
        return tuple(
            candidate
            for item in results
            if (candidate := _as_candidate(item, language=language)) is not None
        )


def _results(payload: object) -> list[Any] | None:
    """The result array, under whichever key the response used.

    Both spellings are accepted because the two endpoints do not agree with each other and
    because the schema is a third party's to change. A response shape this module does not
    recognise raises rather than returning empty — an unrecognised shape is a source that
    failed, and reporting it as `empty` would be the substitution §10.11 forbids.
    """
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("results", "papers", "trials", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return None


def _as_candidate(item: object, *, language: str) -> ExternalCandidate | None:
    if not isinstance(item, dict):
        return None
    # **The span actually retrieved** (§10.8). Abstract only: the `Paper` schema has no
    # `fullText`, and a citation enforcer verifying against an assumed full text would
    # verify against something Eulen never had.
    abstract = clean_abstract(
        item.get("abstract") or item.get("abstractText") or item.get("summary")
    )
    if not abstract:
        return None

    doi = normalise_doi(text_field(item, "doi", "DOI"))
    external: dict[str, str] = {}
    # `elicitId` first: it is the `Paper` schema's own identifier and is present on every
    # record, where `doi` is nullable. Without it a paper with no DOI had no identity at
    # all, `signals.key` was `None`, and the record was dropped — silently, for exactly the
    # papers a DOI-keyed source cannot supply. `nctId` is the `Trial` schema's equivalent.
    elicit_id = text_field(item, "elicitId", "id", "paperId", "paper_id", "nctId", "nct_id")
    if elicit_id:
        external["elicit"] = elicit_id
    signals = CredibilitySignals(
        doi=doi,
        external_ids=external,
        citation_count=int_field(item, "citationCount", "citation_count", "citedByCount"),
        year=int_field(item, "year", "publicationYear", "publication_year"),
    )
    canonical = signals.key
    if canonical is None:
        return None

    return ExternalCandidate(
        canonical_id=canonical,
        title=text_field(item, "title", "briefTitle", "brief_title") or canonical,
        text=abstract,
        language=text_field(item, "language") or language,
        kind=DocumentKind.PAPER,
        url=_link(item) or (f"https://doi.org/{doi}" if doi else ""),
        signals=signals,
        external_ids=external,
    )


def _link(item: dict[str, Any]) -> str:
    """Where a reader can open the record: the schema's own best link, then its first URL.

    The `Paper` schema has no `url` field — it has `fullTextUrl` and an array `urls` — so a
    lookup of `url` never matched a paper and every one fell back to its DOI, leaving a
    DOI-less paper with no link at all. `Trial` does carry `url`, and is still read.
    """
    direct = text_field(item, "fullTextUrl", "url", "pdfUrl", "pdf_url")
    if direct:
        return direct
    urls = item.get("urls")
    if isinstance(urls, list):
        for candidate in urls:
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return ""


__all__ = ["BASE_URL", "NAME", "PAPERS_ENDPOINT", "TRIALS_ENDPOINT", "ElicitProvider"]
