"""Springer Nature's free tier (§10.7).

**In MVP because it is free to query, and restricted to open access because that is what
Eulen may store.** §10.7 names "Springer Nature's free tier" among the sources usable today
with no licensing negotiation. The `/openaccess` endpoint is used rather than `/meta`: the
open-access collection carries licences permitting reuse, and the wider metadata collection
returns abstracts for paywalled articles that Eulen has no right to keep in a commercial
corpus. That is the same reasoning `pubmed.py` applies to the PMC open-access subset, and it
is applied at the endpoint rather than as a filter for the same reason — a record Eulen must
not store is one it should never have received.

**Keyed, so an unkeyed deployment reports unavailable** (§32.44). Not a failure: §10.1.1
makes an unconfigured source a skipped rung, recorded with `source_unavailable`, and the
descent continues to the next one.

**The free tier is rate-limited, and Eulen does not pace this call here.** §21.4's per-host
throttle paces *fetched pages* — it lives inside `FetchLadder` — and a provider API request
does not go through that ladder; it leaves on the shared `httpx2` client. So nothing in this
backend holds this call under Springer's free-tier rate except volume: the rung asks each
provider once per grounded turn. A per-provider limiter is the alternative, and the honest
version of it needs a rate per vendor rather than one number for all seven providers —
`doaj.py` states the same gap in full.
"""

from __future__ import annotations

import re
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
    text_field,
)
from eulen.knowledge.external.query import QueryPlan, render
from eulen.knowledge.models import DocumentKind

_HEADING_KEY = re.compile(r"h[0-9]+", re.IGNORECASE)
"""Springer's section-heading keys: `h1`, `h2`. Matched exactly rather than by a leading `h`, so
a future field whose name merely starts with that letter is not silently dropped as a label."""

NAME: Final = "springer"
OPEN_ACCESS_ENDPOINT: Final = "https://api.springernature.com/openaccess/json"
"""Springer's open-access collection.

Deliberately not `/meta/v2`, which covers the whole catalogue including paywalled work. See
this module's docstring: the endpoint *is* the licence boundary.
"""

PAGE_SIZE_MAXIMUM: Final = 20
"""The Open Access API's documented maximum `p`, on the Basic plan.

Twenty, not fifty: the same documentation lists 50 as the ceiling for a *different* API, and an
over-limit `p` on this endpoint is answered with `403` — verified live. A page size is not a
tuning parameter here, it is a request the endpoint either accepts or refuses.
"""

RATE_PER_MINUTE: Final = 100.0
"""Springer's documented Basic-plan rate for the Open Access API, in requests per minute."""

DAILY_CALLS_MAXIMUM: Final = 500
"""Springer's documented Basic-plan daily quota, per API key."""

NO_DATA_MARKER: Final = "No data was found"
"""What Springer's body says when a query matched nothing.

Measured against the live endpoint: a query with no hits is answered `404` with
`{"status": "Fail", "message": "No data was found for the given query."}`, not `200` with an empty
`records` list. It is an answer — the collection was searched and holds nothing — and treating it as
a failed request recorded a legitimate empty result as an outage and counted it towards
`ProviderPolicy.failure_threshold`, three of which cool the vendor down.
"""


def _matched_nothing(response: httpx2.Response) -> bool:
    """Whether a `404` is Springer saying no record matched, rather than a request that failed."""
    return response.status_code == 404 and NO_DATA_MARKER in response.text


class SpringerProvider:
    """Springer Nature open-access search (§10.7)."""

    def __init__(self, client: httpx2.AsyncClient, *, api_key: str | None) -> None:
        self._client = client
        self._api_key = api_key

    @property
    def name(self) -> str:
        return NAME

    def available(self) -> bool:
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
        """One Springer open-access search, over a quoted Boolean `q`.

        **`p` was over the documented ceiling.** The Open Access API allows a maximum page size of
        **20** on the Basic plan, and this adapter asked for up to 50 — an over-limit request that
        the endpoint answers with `403`, verified live. Nothing about the request looked wrong, so
        50 would have silently removed this provider from every turn.

        **The query is a Boolean expression, and Springer documents the operators.** `AND`, `OR`,
        `NOT` and `NEAR` are supported and a multi-word argument must be quoted, which is exactly
        the shape `query.render` produces. An unquoted sentence is scored as free text, which is
        what this provider was sending.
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
            members = members_for(plan, policy, rung, question_language=language)
            if not members:
                continue
            candidates = await self._rung(
                render(members, rung.operator),
                language=language,
                limit=limit,
                timeout=remaining,
            )
            if candidates:
                return candidates
        return ()

    async def _rung(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]:
        """One rung, as one request."""
        payload = await get_json(
            self._client,
            NAME,
            OPEN_ACCESS_ENDPOINT,
            params={
                "q": query,
                "p": max(1, min(limit, PAGE_SIZE_MAXIMUM)),
                "api_key": self._api_key,
            },
            timeout=timeout,
            empty_when=_matched_nothing,
        )
        if payload is None:
            return ()
        records = payload.get("records") if isinstance(payload, dict) else None
        if not isinstance(records, list):
            raise ProviderError(NAME, "the response carried no records array")
        return tuple(
            candidate
            for item in records
            if (candidate := _as_candidate(item, language=language)) is not None
        )


def _abstract_text(value: object) -> str:
    """Springer's `abstract` field, as the prose it actually is.

    **Springer does not send an abstract as a string.** It sends a structured object — a section
    heading plus one or more paragraphs, e.g. `{"h1": "Abstract", "p": "..."}` — and `p` itself is
    sometimes a string and sometimes a list of them.

    That object used to be passed straight to `clean_abstract`, which accepts only text *by
    design* (it refuses to tidy anything, because §10.12 verifies a quotation against exactly the
    stored bytes). Every Springer record was therefore discarded, and the provider looked
    identical to a provider with nothing to offer: `keep=0` for every query, in both languages.
    It took a probe of the raw response to see that the records were there all along.

    The heading is dropped rather than kept. It is a section label — "Abstract", "Highlights" —
    and prepending it to the passage would put a word in the evidence that no author wrote.
    """
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    parts: list[str] = []
    for key, entry in value.items():
        if _HEADING_KEY.match(key):
            continue
        parts.extend(_paragraphs(entry))
    return " ".join(parts)


def _paragraphs(entry: object) -> list[str]:
    """Springer's paragraph field, which is a string or a list of strings or neither."""
    if isinstance(entry, str):
        return [entry] if entry.strip() else []
    if isinstance(entry, list):
        return [text for part in entry for text in _paragraphs(part)]
    return []


def _as_candidate(item: object, *, language: str) -> ExternalCandidate | None:
    if not isinstance(item, dict):
        return None
    abstract = clean_abstract(_abstract_text(item.get("abstract")))
    if not abstract:
        return None
    doi = normalise_doi(text_field(item, "doi", "identifier"))
    signals = CredibilitySignals(doi=doi, year=_year(item))
    canonical = signals.key
    if canonical is None:
        return None
    return ExternalCandidate(
        canonical_id=canonical,
        title=text_field(item, "title") or canonical,
        text=abstract,
        # Springer's `language` is a declared field on the record rather than a detection, so
        # it is more trustworthy than OpenAlex's — but it is still carried rather than
        # trusted, because the rung applies one verification policy to every provider and an
        # exception for one of them is an exception somebody has to remember.
        language=text_field(item, "language") or language,
        kind=DocumentKind.PAPER,
        url=_url(item) or (f"https://doi.org/{doi}" if doi else ""),
        signals=signals,
    )


def _year(item: dict[str, Any]) -> int | None:
    """The publication year, from Springer's ISO date string."""
    for name in ("publicationDate", "onlineDate", "coverDate"):
        value = item.get(name)
        if isinstance(value, str) and len(value) >= 4 and value[:4].isdigit():
            return int(value[:4])
    return None


def _url(item: dict[str, Any]) -> str:
    for entry in item.get("url") or ():
        if isinstance(entry, dict):
            value = text_field(entry, "value")
            if value:
                return value
        elif isinstance(entry, str) and entry.strip():
            return entry.strip()
    return ""


__all__ = ["NAME", "OPEN_ACCESS_ENDPOINT", "SpringerProvider"]
