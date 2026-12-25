"""Mendeley's Web API — plain OAuth2 authorization-code (§16.1, §32.53).

Needs no signing library: an authorization-code exchange is one `POST` with a client
secret in the body, and every subsequent call carries a bearer token in a header. Both
are ordinary `httpx2` calls, unlike Zotero's OAuth1 request signature (`zotero.py`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlencode

import httpx2

from eulen.services.backoff import retry_after_delay
from eulen.workspace.reference_manager.entries import (
    UNTITLED,
    Author,
    ImportedEntry,
    iso_date,
    page_range,
    stated,
    whole_date,
)

logger = logging.getLogger(__name__)

AUTHORIZE_URL: Final = "https://api.mendeley.com/oauth/authorize"
TOKEN_URL: Final = "https://api.mendeley.com/oauth/token"
API_BASE_URL: Final = "https://api.mendeley.com"

DOCUMENTS_PAGE_SIZE: Final = 500
"""Mendeley's own maximum `limit` per page of `/documents`."""


class MendeleyError(RuntimeError):
    """A Mendeley API or OAuth call did not succeed."""


class MendeleyUnauthorizedError(MendeleyError):
    """Mendeley refused the access token (`401`): it has expired or been revoked. Recoverable
    once, by refreshing it; if the refresh is refused too, only the student can renew the grant."""


class MendeleyReauthorizationRequiredError(MendeleyError):
    """Mendeley refused the **refresh** token (`400 invalid_grant` or `401`): the grant is gone.

    Not retryable by anything this backend can do. The connection is marked
    `reauthorization_required` and the student connects again.
    """


class MendeleyRateLimitedError(MendeleyError):
    """Mendeley answered `429`, or `503` with a `Retry-After`."""

    def __init__(self, retry_after_seconds: float) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"Mendeley asked for {retry_after_seconds:.0f}s before the next request")


@dataclass(frozen=True, slots=True)
class MendeleyCredentials:
    """What `reference_manager_connections` stores for a Mendeley connection."""

    access_token: str
    refresh_token: str
    expires_in: int | None = None
    """Seconds the access token lives from now (Mendeley: 3600), or `None` where the response
    said nothing — in which case the caller assumes the shortest it has ever been told."""


def authorization_url(*, client_id: str, redirect_uri: str, state: str) -> str:
    """Where a student is sent to grant access (§16.1)."""
    query = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "all",
            "state": state,
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


async def exchange_code(
    http: httpx2.AsyncClient,
    *,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code: str,
) -> MendeleyCredentials:
    """The callback's authorization code, exchanged for an access and refresh token."""
    response = await http.post(
        TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        },
        auth=(client_id, client_secret),
    )
    if response.status_code != httpx2.codes.OK:
        raise MendeleyError(f"Mendeley token exchange failed: {response.status_code}")
    return _credentials(_json(response), fallback_refresh_token=None)


def _json(response: httpx2.Response) -> object:
    """What a successful answer carries. A page that is not JSON is Mendeley failing, as a `500`
    is."""
    try:
        return response.json()
    except ValueError as error:
        raise MendeleyError("Mendeley answered with something that is not JSON") from error


def _credentials(body: object, *, fallback_refresh_token: str | None) -> MendeleyCredentials:
    """The credentials a token response carries.

    **Mendeley may or may not rotate the refresh token** ("a new refresh token may be issued";
    its own sample returns the same one). A response without one keeps the one we sent, and a
    response with one replaces it — storing only what was sent would lose a rotated token and
    strand the connection at the next refresh.
    """
    if not isinstance(body, dict):
        raise MendeleyError("Mendeley token response was not an object")
    access_token = body.get("access_token")
    refresh_token = body.get("refresh_token") or fallback_refresh_token
    if not access_token or not refresh_token:
        raise MendeleyError("Mendeley token response was incomplete")
    expires_in = body.get("expires_in")
    return MendeleyCredentials(
        access_token=str(access_token),
        refresh_token=str(refresh_token),
        expires_in=expires_in if isinstance(expires_in, int) and expires_in > 0 else None,
    )


async def refresh(
    http: httpx2.AsyncClient,
    *,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    refresh_token: str,
) -> MendeleyCredentials:
    """A new access token (and maybe a new refresh token) for a connection whose access token
    has expired or been refused.

    Mendeley's refresh request is the code exchange's, with `grant_type=refresh_token`,
    authenticated with the application id and secret over HTTP Basic. A refusal of the *grant*
    (`400`, `401`) is `MendeleyReauthorizationRequiredError`; anything else is transient.
    """
    response = await http.post(
        TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "redirect_uri": redirect_uri,
        },
        auth=(client_id, client_secret),
    )
    if response.status_code in (httpx2.codes.BAD_REQUEST, httpx2.codes.UNAUTHORIZED):
        raise MendeleyReauthorizationRequiredError(
            f"Mendeley refused the refresh token: {response.status_code}"
        )
    if response.status_code == httpx2.codes.TOO_MANY_REQUESTS:
        raise MendeleyRateLimitedError(_retry_after(response))
    if response.status_code != httpx2.codes.OK:
        raise MendeleyError(f"Mendeley token refresh failed: {response.status_code}")
    return _credentials(_json(response), fallback_refresh_token=refresh_token)


def _retry_after(response: httpx2.Response) -> float:
    delay = retry_after_delay(response.headers.get("retry-after"))
    return delay.total_seconds() if delay is not None else 60.0


@dataclass(frozen=True, slots=True)
class Fetched:
    """What one run read of a library, and where the next run starts."""

    entries: tuple[ImportedEntry, ...]
    resume_marker: str | None
    """Mendeley's marker for the page the next run reads, or `None` where this run reached the
    library's end."""

    wait_seconds: float = 0.0
    """How long Mendeley asked to be left alone before that next run, where it is what stopped
    this one; `0` where the run stopped at its ceiling."""

    limited: bool = False
    """Whether Mendeley's refusal, rather than the run's ceiling, is what ended this run."""


async def fetch_documents(
    http: httpx2.AsyncClient,
    *,
    credentials: MendeleyCredentials,
    max_entries: int,
    marker: str | None = None,
) -> Fetched:
    """Up to `max_entries` documents of this student's Mendeley library, from the page `marker`
    names — the first page where it is `None` (§16.1).

    **One run of a sync, not the whole of it**, exactly as `zotero.fetch_items` is: a library
    larger than one run writes is read across several, each from the marker the last one stopped
    at, and a rate limit after the first page ends the run with what it read rather than throwing
    it away. Only a run that read nothing raises `MendeleyRateLimitedError`.

    `view=all` asks for the fuller document representation — authors, year, DOI,
    source (journal/book) — rather than the bare-id default, which is what the
    normalised `ImportedEntry` fields below actually need.
    """
    entries: list[ImportedEntry] = []
    while len(entries) < max_entries:
        limit = min(DOCUMENTS_PAGE_SIZE, max_entries - len(entries))
        params = {"limit": str(limit), "view": "all"}
        if marker is not None:
            params["marker"] = marker
        response = await http.get(
            f"{API_BASE_URL}/documents",
            params=params,
            headers={
                "Authorization": f"Bearer {credentials.access_token}",
                "Accept": "application/vnd.mendeley-document.1+json",
            },
        )
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            raise MendeleyUnauthorizedError("Mendeley refused the access token")
        if response.status_code == httpx2.codes.TOO_MANY_REQUESTS or (
            response.status_code == httpx2.codes.SERVICE_UNAVAILABLE
            and "retry-after" in response.headers
        ):
            if not entries:
                raise MendeleyRateLimitedError(_retry_after(response))
            return Fetched(
                entries=tuple(entries),
                resume_marker=marker,
                wait_seconds=_retry_after(response),
                limited=True,
            )
        if response.status_code != httpx2.codes.OK:
            raise MendeleyError(f"Mendeley documents call failed: {response.status_code}")
        page = _json(response)
        if not isinstance(page, list) or not page:
            return Fetched(entries=tuple(entries), resume_marker=None)
        # Never more than was asked for, so a run stays within its ceiling.
        entries.extend(
            _from_mendeley_document(item) for item in page[:limit] if isinstance(item, dict)
        )
        marker = _next_marker(response.headers.get("link", ""))
        if marker is None:
            # Mendeley's own signal that there is no next page — the definitive one,
            # since a marker-based cursor gives no other way to tell a short final page
            # from a short page in the middle of a longer result (§16.1).
            return Fetched(entries=tuple(entries), resume_marker=None)
    return Fetched(entries=tuple(entries), resume_marker=marker)


def _next_marker(link_header: str) -> str | None:
    """Mendeley paginates via an RFC 5988 `Link: <...>; rel="next"` header rather than
    an offset, so the next page's marker has to be read out of it."""
    from urllib.parse import parse_qs, urlsplit

    for part in link_header.split(","):
        if 'rel="next"' not in part:
            continue
        start = part.find("<")
        end = part.find(">")
        if start < 0 or end < 0:
            continue
        query = parse_qs(urlsplit(part[start + 1 : end]).query)
        markers = query.get("marker")
        if markers:
            return markers[0]
    return None


def _people(value: object) -> tuple[Author, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(
        Author(given=str(person.get("first_name", "")), family=str(person.get("last_name", "")))
        for person in value
        if isinstance(person, dict)
    )


def _from_mendeley_document(document: dict[str, object]) -> ImportedEntry:
    identifiers = document.get("identifiers")
    doi = None
    if isinstance(identifiers, dict):
        doi = identifiers.get("doi")
    year_field = document.get("year")
    year = year_field if isinstance(year_field, int) else None
    websites = document.get("websites")
    url = str(websites[0]) if isinstance(websites, list) and websites else None
    return ImportedEntry(
        title=str(document.get("title") or UNTITLED),
        authors=_people(document.get("authors")),
        year=year,
        doi=str(doi) if doi else None,
        venue=str(document.get("source")) if document.get("source") else None,
        url=url,
        abstract=str(document["abstract"]) if document.get("abstract") else None,
        volume=stated(document.get("volume")),
        issue=stated(document.get("issue")),
        pages=page_range(document.get("pages")),
        publisher=stated(document.get("publisher")),
        place=stated(document.get("city")),
        edition=stated(document.get("edition")),
        editors=_people(document.get("editors")),
        published_on=iso_date(
            "-".join(str(document.get(part) or 0) for part in ("year", "month", "day"))
        ),
        accessed_on=whole_date(document.get("accessed")),
        item_type=str(document.get("type") or "") or None,
        vendor_item_id=str(document.get("id")) if document.get("id") else None,
        raw=document,
    )


__all__ = [
    "Fetched",
    "MendeleyCredentials",
    "MendeleyError",
    "MendeleyRateLimitedError",
    "MendeleyReauthorizationRequiredError",
    "MendeleyUnauthorizedError",
    "authorization_url",
    "exchange_code",
    "fetch_documents",
    "refresh",
]
