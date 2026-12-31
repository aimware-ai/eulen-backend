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

from collections.abc import Sequence
from typing import Any, Final
from urllib.parse import quote

import httpx2

from eulen.knowledge.external.credibility import CredibilitySignals, normalise_doi
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.plans import ProviderPlan, members_for, rungs_for
from eulen.knowledge.external.preprints import registrant_is_preprint
from eulen.knowledge.external.providers import (
    ProviderError,
    clean_abstract,
    descend_rungs,
    get_json,
    int_field,
    paper_candidate,
    text_field,
)
from eulen.knowledge.external.query import QueryPlan, Rung

NAME: Final = "crossref"
WORKS_ENDPOINT: Final = "https://api.crossref.org/works"

ROWS_MAXIMUM: Final = 100
"""The most rows one search asks `/works` for — Eulen's own page size, not Crossref's ceiling.

Crossref's API documentation lets a list request return up to 1,000 items; a search here never
needs more than a rung's shortlist.
"""


def _terms(members: tuple[str, ...]) -> str:
    """The members as a plain space-separated query string.

    Unquoted, because Crossref's free-text parameters are relevance-scored rather than parsed as
    an expression: it documents no phrase syntax for them, and quotation marks sent to a scorer
    that does not implement them become literal characters it scores against. The phrases still
    contribute — `type 1` as a bigram is a stronger signal to a similarity scorer than `type` and
    `1` separately — they simply arrive as two adjacent tokens rather than as an operator.
    """
    return " ".join(members)


RETRACTION_FILTER: Final = "update-type:retraction"
"""§32.40's enumeration, verbatim.

Crossref models a retraction as an *update* relationship from the retracting notice to the
retracted work, so this filter returns the notices. What Eulen wants is the works they point
at, which is why `_retracted_dois` reads the `update-to` array rather than each item's own
DOI — a sweep that recorded the notices instead would exclude the retraction announcements
and keep citing the retracted papers.
"""

MAX_ROWS: Final = 1000
"""The most rows Crossref returns in one page, so a walk of the whole feed fits in one run of
the sweep (§24.1)."""

ABSENT_MARKER: Final = "Resource not found."
"""What Crossref's body says when it holds no record of the work asked for.

Measured against the live endpoint 2026-10-18, with no contact address sent: an unknown DOI is
answered `404` as `text/plain` with exactly this body, while an unknown *route* is answered
`404` as `application/json` with `{"status":"error","message-type":"route-not-found",…}`. The
two are distinguishable, so the distinction is kept rather than discarded — see `_absent`.
"""


def _absent(response: httpx2.Response) -> bool:
    """Whether a `404` here is Crossref holding no such work, rather than a request that failed.

    **The body is read as well as the status**, as `providers.get_json` requires. A predicate
    on the status alone accepted Crossref's `route-not-found` — a broken request — as "the
    registrant said nothing about this work", which is the one outcome a caller cannot
    distinguish from a real silence and which would quietly leave a work unlabelled.

    Matched by containment rather than equality, for the reason `springer._matched_nothing`
    matches that way: if Crossref ever appends a request id or a newline to this body, equality
    would turn every honest "no such work" into a failure, and a failure is counted against the
    vendor's `ProviderPolicy.failure_threshold` — the harm `springer.NO_DATA_MARKER`'s docstring
    records. The phrase is Crossref's whole plain-text body today (measured), so a containing
    match is exact in practice and fails safe.
    """
    return response.status_code == 404 and ABSENT_MARKER in response.text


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
        self,
        plan: QueryPlan,
        *,
        policy: ProviderPlan,
        language: str,
        limit: int,
        timeout: float,
    ) -> tuple[ExternalCandidate | CredibilitySignals, ...]:
        """Crossref metadata search, over `query.bibliographic`.

        **`query=` was the wrong parameter, and the probes say so.** Crossref's bare `query`
        searches every indexed field including the reference list, which makes it a fuzzy
        "anything vaguely like this" match: a full Arabic question returned 8,618 records of
        which three in ten carried an abstract at all, and three other Arabic questions in the
        same shape returned over 300,000 each. `query.bibliographic` is Crossref's documented
        field for a citation-like query — title, authors, container, year — and it returned 4,674
        for the same question, with a materially better keep rate.
        `eval/papers/free-stack-probes.json`. (`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §1 as first
        committed, in `d8c7e0a`, gives 322,816 as a *nonsense* query's total; the probe matrix
        records exactly that total for `ar-31`, a real question, and no committed record of a
        nonsense query exists.)

        **No Boolean operators, because Crossref does not document any here.** The ladder is
        expressed as *different term sets* instead: the `strict` rung asks with every phrase and
        term, and a narrower policy asks with fewer. That is the honest use of a relevance-ranked
        free-text parameter — Crossref scores similarity rather than matching operators, so a
        conjunction would be a word in a syntax it does not implement.
        """
        if plan.empty:
            return ()
        rungs = rungs_for(plan, policy)
        if not rungs:
            return ()

        async def consult(
            rung: Rung, remaining: float
        ) -> tuple[ExternalCandidate | CredibilitySignals, ...]:
            members = members_for(plan, policy, rung, question_language=language)
            if not members:
                return ()
            return await self._rung(
                _terms(members), language=language, limit=limit, timeout=remaining
            )

        return await descend_rungs(rungs, timeout=timeout, consult=consult)

    async def _rung(
        self, terms: str, *, language: str, limit: int, timeout: float
    ) -> tuple[ExternalCandidate | CredibilitySignals, ...]:
        """One rung, as one request.

        `select` narrows the response to the fields Eulen reads. Crossref's full work records
        are large — reference lists, funder records, licence arrays — and asking for all of it
        would spend bandwidth and parse time on data nothing here consumes.

        **`language` is deliberately not selected, and must not be added back.** The
        `/works` route publishes 59 selectable fields and language is not among them;
        asking for it makes Crossref answer `400 select-not-available` to *every* search,
        which silently removed this provider from the stack entirely. Crossref still
        returns the field on unselected records, so `_as_candidate` keeps its existing
        fallback to the requested language for the records that omit it — a placeholder the
        rung's `LanguageResolver` replaces with the language the abstract is written in.

        **`type` *is* selected, and `subtype` is not.** The work's content type is what
        §22.4's preprint decision reads when Crossref is the provider that found the work,
        and discarding it made that decision a guess (`external.preprints`). `subtype` is
        one of the fields outside the 59, so the same request cannot carry it; nothing
        here needs it, because `posted-content` names unreviewed material whatever subtype
        Crossref files it under.

        **`updated-by` is where a retraction is said** (`_is_retracted`). It was not selected until
        2026-12-31, so no search here ever learnt of one.
        """
        payload = await get_json(
            self._client,
            NAME,
            WORKS_ENDPOINT,
            params=self._params(
                **{"query.bibliographic": terms},
                rows=max(1, min(limit, ROWS_MAXIMUM)),
                select="DOI,type,title,abstract,issued,is-referenced-by-count,URL,updated-by",
            ),
            timeout=timeout,
        )
        items = _items(payload)
        return tuple(
            candidate
            for item in items
            if (candidate := _as_candidate(item, language=language)) is not None
        )

    async def retraction_status(self, dois: Sequence[str], *, timeout: float) -> dict[str, bool]:
        """Whether Crossref lists a retraction against each of these works (§32.40).

        **The answer that lets a stored flag be cleared.** The feed `retraction_page` walks only
        ever adds: a work whose notice is later withdrawn, or that a provider flagged without
        Crossref ever listing it, drops out of the feed without a trace. Asking about the work
        itself is the only way to learn that nothing is held against it any more.

        **A work Crossref does not return is absent from the result, and absence is not an
        answer.** Crossref indexes what its members deposit; a DOI registered elsewhere (DataCite
        issues the preprint servers' and the repositories') is simply not here, and "not here"
        says nothing about whether it was retracted. The caller clears a flag only on a `False`
        this method returns.

        DOIs are asked in one request through the list route's `doi` filter, whose separator is
        a comma: a DOI that contains one cannot be written into it, so it is asked for on its own
        at the work's own address.
        """
        wanted = {doi for raw in dois if (doi := normalise_doi(raw)) is not None}
        found: dict[str, bool] = {}
        batch = sorted(doi for doi in wanted if "," not in doi)
        if batch:
            payload = await get_json(
                self._client,
                NAME,
                WORKS_ENDPOINT,
                params=self._params(
                    filter=",".join(f"doi:{doi}" for doi in batch),
                    rows=len(batch),
                    select="DOI,updated-by",
                ),
                timeout=timeout,
            )
            message = payload.get("message") if isinstance(payload, dict) else None
            if not isinstance(message, dict):
                raise ProviderError(NAME, "the response carried no message")
            for item in message.get("items") or ():
                doi = normalise_doi(text_field(item, "DOI", "doi"))
                if doi in wanted:
                    found[doi] = _is_retracted(item)
        for doi in sorted(doi for doi in wanted if "," in doi):
            payload = await get_json(
                self._client,
                NAME,
                # Every character of the DOI is encoded, the slash included: a suffix may hold
                # `../`, and with the slash left bare that climbs out of `/works/` to any route
                # on this host (measured 2026-10-18: `10.1002/../../v1/works/…` was answered
                # `200` with the record at that other address). Encoded, the same suffix is one
                # path segment and Crossref answers it `404`; a real DOI is answered `200`
                # identically either way, so nothing is lost. `providers.datacite` encodes the
                # same way for the same reason.
                f"{WORKS_ENDPOINT}/{quote(doi, safe='')}",
                params=self._params(),
                timeout=timeout,
                empty_when=_absent,
            )
            message = payload.get("message") if isinstance(payload, dict) else None
            if isinstance(message, dict):
                found[doi] = _is_retracted(message)
        return found

    async def content_types(self, dois: Sequence[str], *, timeout: float) -> dict[str, str]:
        """Crossref's `type` for each of these works, as `type` strings (§22.4).

        **What the §22.4 preprint decision reads when the work is not already in hand.** A
        search that OpenAlex answered still leaves the registrant's own account of what the
        work *is* unread; this asks for it in one request per batch, which is what keeps the
        decision a metadata lookup rather than a second retrieval.

        **A work Crossref does not return is absent from the result, and absence is not an
        answer** — the same rule `retraction_status` holds. Crossref indexes what its members
        deposit; a DOI registered at DataCite (Zenodo, the repositories) is simply not here,
        and "not here" says nothing about what the work is. The caller leaves such a work as
        it was and asks DataCite instead.

        `subtype` is not asked for and not available through `select`; see `search`.
        """
        wanted = {doi for raw in dois if (doi := normalise_doi(raw)) is not None}
        found: dict[str, str] = {}
        batch = sorted(doi for doi in wanted if "," not in doi)
        if batch:
            payload = await get_json(
                self._client,
                NAME,
                WORKS_ENDPOINT,
                params=self._params(
                    filter=",".join(f"doi:{doi}" for doi in batch),
                    rows=len(batch),
                    select="DOI,type",
                ),
                timeout=timeout,
            )
            message = payload.get("message") if isinstance(payload, dict) else None
            if not isinstance(message, dict):
                raise ProviderError(NAME, "the response carried no message")
            for item in message.get("items") or ():
                doi = normalise_doi(text_field(item, "DOI", "doi"))
                if doi in wanted:
                    found[doi] = text_field(item, "type").casefold()
        for doi in sorted(doi for doi in wanted if "," in doi):
            payload = await get_json(
                self._client,
                NAME,
                # Every character of the DOI is encoded, the slash included: a suffix may hold
                # `../`, and with the slash left bare that climbs out of `/works/` to any route
                # on this host (measured 2026-10-18: `10.1002/../../v1/works/…` was answered
                # `200` with the record at that other address). Encoded, the same suffix is one
                # path segment and Crossref answers it `404`; a real DOI is answered `200`
                # identically either way, so nothing is lost. `providers.datacite` encodes the
                # same way for the same reason.
                f"{WORKS_ENDPOINT}/{quote(doi, safe='')}",
                params=self._params(),
                timeout=timeout,
                empty_when=_absent,
            )
            message = payload.get("message") if isinstance(payload, dict) else None
            if isinstance(message, dict):
                found[doi] = text_field(message, "type").casefold()
        return found

    async def work(self, doi: str, *, timeout: float) -> dict[str, Any] | None:
        """Crossref's whole record of one work, or `None` where it holds none.

        The DOI is encoded whole, for the reason `content_types` gives."""
        payload = await get_json(
            self._client,
            NAME,
            f"{WORKS_ENDPOINT}/{quote(doi, safe='')}",
            params=self._params(),
            timeout=timeout,
            empty_when=_absent,
        )
        message = payload.get("message") if isinstance(payload, dict) else None
        return message if isinstance(message, dict) else None

    async def retraction_page(
        self, *, cursor: str, since: str | None, timeout: float
    ) -> tuple[tuple[str, ...], str | None]:
        """One page of §32.40's retraction walk, cursor in and cursor out (§32.73).

        **A page at a time rather than a generator that walks the whole set**, because §32.73
        paces the *caller*: a sweep has to be able to spend a pacing slot between pages, and a
        generator that owns its own loop cannot be paced from outside — it would either have
        to sleep internally, which is the provider-local delay this design refuses, or run the
        whole walk unpaced, which is what it did before.

        The caller bounds the walk; `None` for the outgoing cursor means there are no more
        pages. A cursor that does not advance terminates the walk here rather than looping,
        because a vendor repeating a cursor would otherwise be an infinite sweep.
        """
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
            return (), None
        found = tuple(doi for item in items for doi in _retracted_dois(item))
        next_cursor = text_field(message, "next-cursor")
        if not next_cursor or next_cursor == cursor:
            return found, None
        return found, next_cursor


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


def _is_retracted(item: object) -> bool:
    """Whether a work's own Crossref record lists a retraction notice against it.

    The relation is recorded on both ends and in opposite directions: the notice carries the
    work it retracts in `update-to` (which `_retracted_dois` reads, to enumerate them), and the
    work carries the notices that retract it in `updated-by`. Only the second says anything
    about *this* work — reading `update-to` here would mark a retraction notice retracted and
    leave the retracted paper clean.
    """
    updates = item.get("updated-by") if isinstance(item, dict) else None
    return isinstance(updates, list) and any(
        text_field(update, "type").casefold() == "retraction" for update in updates
    )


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
        retracted=_is_retracted(item),
    )


def _as_candidate(item: object, *, language: str) -> ExternalCandidate | CredibilitySignals | None:
    if not isinstance(item, dict):
        return None
    signals = _signals(item)
    abstract = clean_abstract(item.get("abstract"))
    if not abstract:
        # Crossref abstracts are sparse by design — it indexes metadata, not full text. A
        # record with none contributes no quotable span, which is why this source is a
        # supplement to the stack's coverage rather than a pillar of it. A retraction is still
        # reported: another provider may hold the paper's text and not know.
        return signals if signals.retracted and signals.key is not None else None
    titles = item.get("title")
    title = titles[0] if isinstance(titles, list) and titles else ""
    content_type = text_field(item, "type")
    return paper_candidate(
        signals,
        title=title.strip() if isinstance(title, str) and title.strip() else "",
        abstract=abstract,
        language=text_field(item, "language") or language,
        url=text_field(item, "URL", "url"),
        # Crossref is the registrant for these DOIs and it has just said what the work is.
        # Reading the type here is what makes the §22.4 decision free and in-band for every
        # work this provider returns, rather than a second round trip (§10.7's preprint rule).
        registrant_preprint=registrant_is_preprint(crossref_type=content_type),
    )


__all__ = ["MAX_ROWS", "NAME", "RETRACTION_FILTER", "WORKS_ENDPOINT", "CrossrefProvider"]
