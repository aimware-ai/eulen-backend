"""Crossref: the retraction authority, and the reason §32.40 is enforceable (§10.7,
§24.1, §32.40).

**This module is the one whose failure would be silent and serious.** §32.40 decides that
retracted sources are **excluded from grounding entirely, not down-ranked** — because
down-ranking still permits a retracted paper to ground a claim, which is precisely the
failure the signal exists to prevent. Crossref's Retraction Watch data is what makes that
enforceable, and `update-type:retraction` is the filter that enumerates it.

**A scheduled sweep, not a per-turn lookup, and the difference is the whole mechanism**
(§32.40, §24.1). A source can become retracted *after* Eulen first cited it. A status read
once at first encounter would keep citing a withdrawn paper indefinitely, and a status read
on every turn would put a third-party round trip inside every grounded answer for a fact
that changes daily at most. So the sweep enumerates what has newly been retracted and writes
it to `source_records`, and retrieval reads the row.

**The polite pool is honest identification, not a performance trick** (§21.4). Crossref
routes requests carrying a contact address to a separate, better-behaved pool; a request
without one is anonymous traffic. §21.4's first operational constraint applies to an API
exactly as it applies to a page fetch — an unattributable client is the one that gets
rate-limited into uselessness, which costs Eulen the retraction feed it depends on.

**Crossref is also a search source**, and a weak one on purpose: it indexes metadata rather
than full text and its abstracts are sparse, so it contributes candidates where it has them
and is not relied on for coverage. What it is relied on for is the exclusion above.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Final

import httpx2

from eulen.knowledge.external.credibility import CredibilitySignals, normalise_doi
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.providers import (
    ProviderError,
    clean_abstract,
    get_json,
    int_field,
    text_field,
)
from eulen.knowledge.models import DocumentKind

NAME: Final = "crossref"
WORKS_ENDPOINT: Final = "https://api.crossref.org/works"

RETRACTION_FILTER: Final = "update-type:retraction"
"""§32.40's enumeration, verbatim.

Crossref models a retraction as an *update* relationship from the retracting notice to the
retracted work, so this filter returns the notices. What Eulen wants is the works they point
at, which is why `_retracted_dois` reads the `update-to` array rather than each item's own
DOI — a sweep that recorded the notices instead would exclude the retraction announcements
and keep citing the retracted papers.
"""

MAX_ROWS: Final = 200
"""Crossref's practical page size for a cursor walk.

Larger pages mean fewer round trips and a longer-held connection; two hundred is where
Crossref's own guidance and this backend's timeout budget meet. The sweep is a scheduled job
(§24.1), so its latency is nobody's turn.
"""


class CrossrefProvider:
    """Crossref search and the retraction feed (§10.7, §32.40)."""

    def __init__(self, client: httpx2.AsyncClient, *, contact_email: str | None) -> None:
        self._client = client
        self._contact = contact_email

    @property
    def name(self) -> str:
        return NAME

    def available(self) -> bool:
        """Always. Crossref needs no key.

        A contact address is politeness rather than authentication (§21.4), so its absence
        degrades Eulen to the anonymous pool rather than disabling the source — and disabling
        it would disable §32.40's exclusion, which is not a trade this module is entitled to
        make on a missing configuration value.
        """
        return True

    def _params(self, **extra: Any) -> dict[str, Any]:
        params: dict[str, Any] = dict(extra)
        if self._contact:
            params["mailto"] = self._contact
        return params

    async def search(
        self, query: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate, ...]:
        """Crossref metadata search.

        `select` narrows the response to the fields Eulen reads. Crossref's full work records
        are large — reference lists, funder records, licence arrays — and asking for all of
        it would spend bandwidth and parse time on data nothing here consumes.

        **`language` is deliberately not selected, and must not be added back.** The
        `/works` route publishes 59 selectable fields and language is not among them;
        asking for it makes Crossref answer `400 select-not-available` to *every* search,
        which silently removed this provider from the stack entirely. Crossref still
        returns the field on unselected records, so `_as_candidate` keeps its existing
        fallback to the requested language for the records that omit it.
        """
        if not query.strip():
            return ()
        payload = await get_json(
            self._client,
            NAME,
            WORKS_ENDPOINT,
            params=self._params(
                query=query,
                rows=max(1, min(limit, 100)),
                select="DOI,title,abstract,issued,is-referenced-by-count,URL",
            ),
            timeout=timeout,
        )
        items = _items(payload)
        return tuple(
            candidate
            for item in items
            if (candidate := _as_candidate(item, language=language)) is not None
        )

    async def lookup(self, doi: str, *, timeout: float) -> CredibilitySignals | None:
        """One work's credibility signals by DOI."""
        normalised = normalise_doi(doi)
        if normalised is None:
            return None
        payload = await get_json(
            self._client,
            NAME,
            f"{WORKS_ENDPOINT}/{normalised}",
            params=self._params(),
            timeout=timeout,
        )
        message = payload.get("message") if isinstance(payload, dict) else None
        if not isinstance(message, dict):
            return None
        return _signals(message)

    async def retracted_dois(
        self, *, since: str | None = None, timeout: float, page_limit: int = 20
    ) -> AsyncIterator[str]:
        """Every DOI Crossref reports as retracted, newest first (§32.40).

        A cursor walk rather than offset paging: Crossref's deep paging is cursor-based, and
        an offset walk over a set that grows while it is being read skips and repeats rows.

        `page_limit` bounds the walk. The sweep is incremental — `since` narrows it to what
        has changed — and an unbounded walk on the first run would pull the entire retraction
        corpus in one job. Bounding it means the first sweep takes several runs to converge,
        which is correct for a job that runs daily and wrong only if it never ran again.
        """
        cursor = "*"
        for _ in range(page_limit):
            filters = [RETRACTION_FILTER]
            if since:
                filters.append(f"from-update-date:{since}")
            payload = await get_json(
                self._client,
                NAME,
                WORKS_ENDPOINT,
                params=self._params(
                    filter=",".join(filters),
                    rows=MAX_ROWS,
                    cursor=cursor,
                    select="DOI,update-to",
                ),
                timeout=timeout,
            )
            message = payload.get("message") if isinstance(payload, dict) else None
            if not isinstance(message, dict):
                raise ProviderError(NAME, "the response carried no message")
            items = message.get("items")
            if not isinstance(items, list) or not items:
                return
            for item in items:
                for doi in _retracted_dois(item):
                    yield doi
            next_cursor = text_field(message, "next-cursor")
            if not next_cursor or next_cursor == cursor:
                return
            cursor = next_cursor


def _retracted_dois(item: object) -> tuple[str, ...]:
    """The DOIs a retraction notice points at.

    See `RETRACTION_FILTER`: the filter returns notices, and `update-to` is where each notice
    names the work it retracts. A sweep that recorded `item["DOI"]` would mark the *notices*
    retracted and leave the retracted papers citable — the exact inversion of what §32.40
    asks for, and one that would look like it was working.
    """
    if not isinstance(item, dict):
        return ()
    found: list[str] = []
    for update in item.get("update-to") or ():
        if not isinstance(update, dict):
            continue
        if text_field(update, "type").casefold() != "retraction":
            continue
        doi = normalise_doi(text_field(update, "DOI", "doi"))
        if doi:
            found.append(doi)
    return tuple(found)


def _items(payload: object) -> list[Any]:
    message = payload.get("message") if isinstance(payload, dict) else None
    items = message.get("items") if isinstance(message, dict) else None
    return items if isinstance(items, list) else []


def _year(item: dict[str, Any]) -> int | None:
    """The publication year, from Crossref's nested date-parts structure."""
    issued = item.get("issued")
    parts = issued.get("date-parts") if isinstance(issued, dict) else None
    if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
        first = parts[0][0]
        if isinstance(first, int):
            return first
    return None


def _signals(item: dict[str, Any]) -> CredibilitySignals:
    return CredibilitySignals(
        doi=normalise_doi(text_field(item, "DOI", "doi")),
        citation_count=int_field(item, "is-referenced-by-count"),
        year=_year(item),
        retracted=bool(_retracted_dois(item)),
    )


def _as_candidate(item: object, *, language: str) -> ExternalCandidate | None:
    if not isinstance(item, dict):
        return None
    abstract = clean_abstract(item.get("abstract"))
    if not abstract:
        # Crossref abstracts are sparse by design — it indexes metadata, not full text. A
        # record with none contributes no quotable span, which is why this source is a
        # supplement to the stack's coverage rather than a pillar of it.
        return None
    signals = _signals(item)
    canonical = signals.key
    if canonical is None:
        return None
    titles = item.get("title")
    title = titles[0] if isinstance(titles, list) and titles else ""
    return ExternalCandidate(
        canonical_id=canonical,
        title=title.strip() if isinstance(title, str) and title.strip() else canonical,
        text=abstract,
        language=text_field(item, "language") or language,
        kind=DocumentKind.PAPER,
        url=text_field(item, "URL", "url"),
        signals=signals,
    )


__all__ = ["MAX_ROWS", "NAME", "RETRACTION_FILTER", "WORKS_ENDPOINT", "CrossrefProvider"]
