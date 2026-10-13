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

from eulen.workspace.reference_manager.entries import Author, ImportedEntry

logger = logging.getLogger(__name__)

AUTHORIZE_URL: Final = "https://api.mendeley.com/oauth/authorize"
TOKEN_URL: Final = "https://api.mendeley.com/oauth/token"
API_BASE_URL: Final = "https://api.mendeley.com"

DOCUMENTS_PAGE_SIZE: Final = 500
"""Mendeley's own maximum `limit` per page of `/documents`."""


class MendeleyError(RuntimeError):
    """A Mendeley API or OAuth call did not succeed."""


@dataclass(frozen=True, slots=True)
class MendeleyCredentials:
    """What `reference_manager_connections` stores for a Mendeley connection."""

    access_token: str
    refresh_token: str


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
    body = response.json()
    access_token = body.get("access_token")
    refresh_token = body.get("refresh_token")
    if not access_token or not refresh_token:
        raise MendeleyError("Mendeley token response was incomplete")
    return MendeleyCredentials(access_token=access_token, refresh_token=refresh_token)


async def fetch_documents(
    http: httpx2.AsyncClient,
    *,
    credentials: MendeleyCredentials,
    max_entries: int,
) -> tuple[ImportedEntry, ...]:
    """Every document in this student's Mendeley library (§16.1).

    `view=all` asks for the fuller document representation — authors, year, DOI,
    source (journal/book) — rather than the bare-id default, which is what the
    normalised `ImportedEntry` fields below actually need.
    """
    entries: list[ImportedEntry] = []
    marker: str | None = None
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
        if response.status_code != httpx2.codes.OK:
            raise MendeleyError(f"Mendeley documents call failed: {response.status_code}")
        page = response.json()
        if not isinstance(page, list) or not page:
            break
        entries.extend(_from_mendeley_document(item) for item in page if isinstance(item, dict))
        marker = _next_marker(response.headers.get("link", ""))
        if marker is None:
            # Mendeley's own signal that there is no next page — the definitive one,
            # since a marker-based cursor gives no other way to tell a short final page
            # from a short page in the middle of a longer result (§16.1).
            break
    return tuple(entries[:max_entries])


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


def _from_mendeley_document(document: dict[str, object]) -> ImportedEntry:
    authors_field = document.get("authors")
    authors = (
        tuple(
            Author(
                given=str(author.get("first_name", "")),
                family=str(author.get("last_name", "")),
            )
            for author in authors_field
            if isinstance(author, dict)
        )
        if isinstance(authors_field, list)
        else ()
    )
    identifiers = document.get("identifiers")
    doi = None
    if isinstance(identifiers, dict):
        doi = identifiers.get("doi")
    year_field = document.get("year")
    year = year_field if isinstance(year_field, int) else None
    websites = document.get("websites")
    url = str(websites[0]) if isinstance(websites, list) and websites else None
    return ImportedEntry(
        title=str(document.get("title") or "Untitled"),
        authors=authors,
        year=year,
        doi=str(doi) if doi else None,
        venue=str(document.get("source")) if document.get("source") else None,
        url=url,
        abstract=str(document["abstract"]) if document.get("abstract") else None,
        item_type=str(document.get("type") or "") or None,
        vendor_item_id=str(document.get("id")) if document.get("id") else None,
        raw=document,
    )


__all__ = [
    "MendeleyCredentials",
    "MendeleyError",
    "authorization_url",
    "exchange_code",
    "fetch_documents",
]
