"""DataCite: the registrant whose records are the only way a preprint under a general
repository is ever named as one (§22.4, §10.7).

**Why this module exists at all.** `external.preprints` has two rungs. The venue rung is free
and offline and decides from the identifier alone, and it cannot reach a Zenodo or an OSF
deposit because those prefixes are general repositories that hold datasets, software,
registrations and preprints alike. The record rung is what reaches them: Zenodo's preprints
register at DataCite as `Preprint`, and nothing else can say so. Every DOI this provider is
asked about is one the venue rung has already declined to answer.

**Free, open and keyless** (§10.7). No plan, no daily allowance, no per-call price — which is
what makes the record rung affordable on the request path rather than something that has to
be deferred to a sweep. The shared client's `User-Agent` already identifies Eulen with a
contact URL (`config.fetch_user_agent`), and DataCite asks for nothing more; this module
therefore sends no second identity and no contact parameter of its own, because an identity
that differed per provider is what `fetch.py` refuses — it would make Eulen several clients
to one origin.

**What the API can and cannot do, measured 2026-10-18 rather than assumed.** Three of these
decisions would be wrong if taken from the shape of the sibling adapters:

- **`GET /dois/{doi}` is the record read**, and it nests the answer under
  `data.attributes.types`, as `resourceTypeGeneral` and `resourceType`. A DOI DataCite does
  not hold — including every DOI Crossref registered, such as `10.1038/…` — answers `404`.
  That is an *empty answer*, not a failure, and it is exactly what `get_json`'s
  `empty_when` is for: a work a registrant does not hold is a work it has said nothing about.
- **`filter[doi]=` is silently ignored**, whatever it is given. A request that used it
  returned `total: 139539665` — the whole corpus — which would have made every type lookup a
  random sample of DataCite. It is not used here and must not be reintroduced.
- **There is no multi-DOI path.** `GET /dois/{a},{b}` is `404`. The batching that keeps this
  off the request path's critical path goes through the list route's `query` instead: one
  clause per DOI, `OR`-joined, which resolves each DOI exactly (see `content_types`).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final, NamedTuple
from urllib.parse import quote

import httpx2

from eulen.knowledge.external.credibility import normalise_doi
from eulen.knowledge.external.providers import ProviderError, get_json, text_field

NAME: Final = "datacite"
DOIS_ENDPOINT: Final = "https://api.datacite.org/dois"

MAX_QUERY_DOIS: Final = 50
"""How many DOIs one batched request may ask about.

DataCite publishes no ceiling for the list route and this is not a documented batch read at
all — see `content_types` — so the bound is the one `external.jobs.VERIFY_BATCH` already
takes for a Crossref filter: fifty identifiers is a few kilobytes of query string and one page
of answer. `page[size]` is asked for the same number, so a match can never be truncated away
by pagination (measured: `page[size]` below the number of matches returns fewer than `total`).
"""

_SAFE_DOI: Final = re.compile(r"^10\.[0-9]{4,9}/[0-9A-Za-z./_-]+$")
"""A DOI that may go into an `OR` clause without any risk of meaning something else.

Only these are batched. Everything after `10.…/` is free-form and a suffix may hold a comma,
a quote or a space, each of which is meaningful in a query expression — a clause built from
one of those would be a malformed query (`400`, measured) or, worse, a query for something
else. Such a DOI is asked for on its own at its own address, where the only outcomes are its
record and `404`."""


class DataCiteTypes(NamedTuple):
    """What DataCite recorded as one work's content type, as it recorded it."""

    resource_type_general: str | None
    """`types.resourceTypeGeneral` — `Preprint`, `Text`, `Dataset`, `Software`, `Event`, …"""

    resource_type: str | None
    """`types.resourceType`, the depositor's own name for the kind of thing this is. Empty
    for Zenodo, which sets only the general field; either field alone is an assertion, and
    `external.preprints.registrant_is_preprint` consults both."""


class DataCiteProvider:
    """DataCite's content-type records (§22.4's record rung)."""

    def __init__(self, client: httpx2.AsyncClient) -> None:
        self._client = client

    @property
    def name(self) -> str:
        return NAME

    def available(self) -> bool:
        """Always. DataCite needs no key, so there is no configuration that could lapse."""
        return True

    async def content_types(
        self, dois: Sequence[str], *, timeout: float
    ) -> dict[str, DataCiteTypes]:
        """DataCite's content type for each of these works, or absent where it said nothing.

        **Absence is not an answer**, and this is the rule `crossref.content_types` holds
        for the same question: a DOI DataCite does not hold, a request that failed and a work
        whose record carries no type at all are all absent from the result, and the caller
        leaves such a work's label as it was rather than reading the silence as "not a
        preprint". A registrant is entitled to answer "this is a journal article"; it is not
        entitled to be inferred from.

        **Batched through the list route, because there is no other way** (see the module
        docstring). Each DOI becomes one `doi:` clause in a single `OR` expression, which
        measures as exact in both directions: a real DOI matches itself and nothing else, and
        a proper prefix of a real DOI — `doi:10.5281/zenodo.2345166`, `doi:10.5194/acp-2019`
        — matches nothing, so the expression cannot shadow one work with another. DOIs
        outside `_SAFE_DOI` are asked for individually at `GET /dois/{doi}`, exactly as
        `crossref.retraction_status` sends DOIs that would break its own filter string.
        """
        wanted = {doi for raw in dois if (doi := normalise_doi(raw)) is not None}
        found: dict[str, DataCiteTypes] = {}
        clean = sorted(doi for doi in wanted if _SAFE_DOI.match(doi))
        for start in range(0, len(clean), MAX_QUERY_DOIS):
            found.update(await self._query(clean[start : start + MAX_QUERY_DOIS], timeout=timeout))
        for doi in sorted(doi for doi in wanted if not _SAFE_DOI.match(doi)):
            payload = await get_json(
                self._client,
                NAME,
                f"{DOIS_ENDPOINT}/{quote(doi, safe='')}",
                timeout=timeout,
                empty_when=_absent,
            )
            record = _record(payload)
            if record is not None:
                found[doi] = _types(record)
        return found

    async def work(self, doi: str, *, timeout: float) -> dict[str, object] | None:
        """DataCite's whole record of one work, or `None` where it holds none."""
        payload = await get_json(
            self._client,
            NAME,
            f"{DOIS_ENDPOINT}/{quote(doi, safe='')}",
            timeout=timeout,
            empty_when=_absent,
        )
        return _record(payload)

    async def _query(self, dois: Sequence[str], *, timeout: float) -> dict[str, DataCiteTypes]:
        """One batched ask: a page of the list route, read down to the type fields only."""
        if not dois:
            return {}
        expression = " OR ".join(f"doi:{doi}" for doi in dois)
        payload = await get_json(
            self._client,
            NAME,
            DOIS_ENDPOINT,
            params={
                "query": expression,
                "page[size]": len(dois),
                # A sparse fieldset is the point of the list route here: the full record is
                # forty attributes and several kilobytes, and this reads two (measured).
                "fields[dois]": "doi,types",
            },
            timeout=timeout,
        )
        entries = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            raise ProviderError(NAME, "the response carried no data")
        found: dict[str, DataCiteTypes] = {}
        wanted = set(dois)
        for entry in entries:
            attributes = entry.get("attributes") if isinstance(entry, dict) else None
            if not isinstance(attributes, dict):
                continue
            doi = normalise_doi(text_field(attributes, "doi"))
            if doi in wanted:
                found[doi] = _types(attributes)
        return found


def _absent(response: httpx2.Response) -> bool:
    """Whether a `404` here means DataCite holds no such DOI, rather than that a path is wrong.

    **The body is read as well as the status**, as `providers.get_json` requires: a predicate
    on the status alone would swallow a wrong path, a proxy's error page or any other `404`
    into "the registrant said nothing", which is the one outcome a caller cannot distinguish
    from a real silence.

    Measured 2026-10-18: DataCite answers an unknown DOI and an unknown *route* with the same
    JSON:API error envelope — `{"errors":[{"status":"404","title":"…"}]}` — so its body
    cannot tell those two apart, and nothing here pretends to. What the check does buy is real
    and is exactly the rule's intent: only that envelope is an empty answer, so an HTML error
    page or a non-JSON body is left to raise as the failure it is.
    """
    if response.status_code != 404:
        return False
    try:
        body = response.json()
    except Exception:
        return False
    if not isinstance(body, dict):
        return False
    errors = body.get("errors")
    return (
        isinstance(errors, list)
        and bool(errors)
        and all(isinstance(error, dict) for error in errors)
    )


def _record(payload: object) -> dict[str, object] | None:
    """`data.attributes` from a single-record response, or `None` where there is no record.

    `get_json` has already turned a non-`404` failure into a typed error and a `404` into
    `None`, so anything here is a record-shaped body or nothing.
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    attributes = data.get("attributes") if isinstance(data, dict) else None
    return attributes if isinstance(attributes, dict) else None


def _types(record: dict[str, object]) -> DataCiteTypes:
    """The two content-type fields out of a DataCite record, kept as DataCite spelled them.

    Not case-folded and not normalised here: `external.preprints.registrant_is_preprint` is
    the one place that decides what they mean, and a provider that pre-interpreted its own
    vocabulary would put that decision in two places that could drift apart.
    """
    types = record.get("types")
    if not isinstance(types, dict):
        return DataCiteTypes(None, None)
    general = text_field(types, "resourceTypeGeneral")
    specific = text_field(types, "resourceType")
    return DataCiteTypes(general or None, specific or None)


__all__ = ["DOIS_ENDPOINT", "MAX_QUERY_DOIS", "NAME", "DataCiteProvider", "DataCiteTypes"]
