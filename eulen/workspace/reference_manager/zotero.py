"""Zotero's Web API — OAuth 1.0a, three-legged (§16.1, §32.53).

**Signing, not transport, comes from `oauthlib`.** Zotero's request-token, authorize and
access-token endpoints are three plain HTTP calls; what is genuinely correctness-critical
is the HMAC-SHA1 signature over each request's method, URL and parameters, and that is
exactly the surface §21's core-component discipline says to adopt rather than hand-roll
(the same reasoning already recorded for `python-dateutil` and `pyjwt`). `oauthlib.oauth1.
Client` signs a request and returns the signed URL/headers/body; the actual HTTP call
still goes through the shared `httpx2` client, so nothing here builds a second connection
pool.

**No credential is stored in this module.** `ReferenceManagerConnection` is where a
student's access token lives once obtained; this module only knows how to obtain one and
how to call the API with it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Final
from urllib.parse import parse_qsl, urlencode

import httpx2
from oauthlib.oauth1 import SIGNATURE_HMAC_SHA1, SIGNATURE_TYPE_QUERY
from oauthlib.oauth1 import Client as OAuth1Client

from eulen.workspace.reference_manager.entries import Author, ImportedEntry

logger = logging.getLogger(__name__)

REQUEST_TOKEN_URL: Final = "https://www.zotero.org/oauth/request"
AUTHORIZE_URL: Final = "https://www.zotero.org/oauth/authorize"
ACCESS_TOKEN_URL: Final = "https://www.zotero.org/oauth/access_token"
API_BASE_URL: Final = "https://api.zotero.org"

ITEMS_PAGE_SIZE: Final = 100
"""Zotero's own maximum `limit` per page of `/users/{id}/items`."""


class ZoteroError(RuntimeError):
    """A Zotero API or OAuth call did not succeed."""


@dataclass(frozen=True, slots=True)
class RequestToken:
    """The first leg's result — handed back to the student as the authorize URL, and
    held server-side (signed, short-lived) until the callback returns."""

    token: str
    secret: str

    def authorize_url(self) -> str:
        return f"{AUTHORIZE_URL}?oauth_token={self.token}"


@dataclass(frozen=True, slots=True)
class ZoteroCredentials:
    """The third leg's result — what `reference_manager_connections` stores."""

    access_token: str
    access_token_secret: str
    user_id: str
    username: str


def _client(
    client_id: str,
    client_secret: str,
    *,
    resource_owner_key: str | None = None,
    resource_owner_secret: str | None = None,
) -> OAuth1Client:
    return OAuth1Client(
        client_id,
        client_secret=client_secret,
        resource_owner_key=resource_owner_key,
        resource_owner_secret=resource_owner_secret,
        signature_method=SIGNATURE_HMAC_SHA1,
        signature_type=SIGNATURE_TYPE_QUERY,
    )


async def request_authorization(
    http: httpx2.AsyncClient,
    *,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
) -> RequestToken:
    """OAuth1's first leg: obtain a request token, ahead of sending the student to
    Zotero's own authorize page."""
    client = _client(client_id, client_secret)
    request_uri = f"{REQUEST_TOKEN_URL}?{urlencode({'oauth_callback': redirect_uri})}"
    url, _headers, _body = client.sign(request_uri, http_method="GET")
    response = await http.get(url)
    if response.status_code != httpx2.codes.OK:
        raise ZoteroError(f"Zotero request-token call failed: {response.status_code}")
    parsed = dict(parse_qsl(response.text))
    token = parsed.get("oauth_token")
    secret = parsed.get("oauth_token_secret")
    if not token or not secret:
        raise ZoteroError("Zotero request-token response carried no token")
    return RequestToken(token=token, secret=secret)


async def exchange_verifier(
    http: httpx2.AsyncClient,
    *,
    client_id: str,
    client_secret: str,
    request_token: RequestToken,
    verifier: str,
) -> ZoteroCredentials:
    """OAuth1's third leg: the callback's `oauth_verifier`, exchanged for a long-lived
    access token."""
    client = _client(
        client_id,
        client_secret,
        resource_owner_key=request_token.token,
        resource_owner_secret=request_token.secret,
    )
    access_uri = f"{ACCESS_TOKEN_URL}?{urlencode({'oauth_verifier': verifier})}"
    url, _headers, _body = client.sign(access_uri, http_method="GET")
    response = await http.get(url)
    if response.status_code != httpx2.codes.OK:
        raise ZoteroError(f"Zotero access-token call failed: {response.status_code}")
    parsed = dict(parse_qsl(response.text))
    access_token = parsed.get("oauth_token")
    access_token_secret = parsed.get("oauth_token_secret")
    user_id = parsed.get("userID")
    username = parsed.get("username", "")
    if not access_token or not access_token_secret or not user_id:
        raise ZoteroError("Zotero access-token response was incomplete")
    return ZoteroCredentials(
        access_token=access_token,
        access_token_secret=access_token_secret,
        user_id=user_id,
        username=username,
    )


async def fetch_items(
    http: httpx2.AsyncClient,
    *,
    client_id: str,
    client_secret: str,
    credentials: ZoteroCredentials,
    max_entries: int,
) -> tuple[ImportedEntry, ...]:
    """Every top-level bibliographic item in this student's Zotero library (§16.1).

    `itemType=-attachment` excludes standalone attachment items, which carry no
    bibliographic fields of their own — Zotero already models an attached PDF as a
    child of the item it belongs to, so nothing here is a request to also fetch one
    (§16.1's import is metadata, not a file sync).
    """
    client = _client(
        client_id,
        client_secret,
        resource_owner_key=credentials.access_token,
        resource_owner_secret=credentials.access_token_secret,
    )
    entries: list[ImportedEntry] = []
    start = 0
    while len(entries) < max_entries:
        limit = min(ITEMS_PAGE_SIZE, max_entries - len(entries))
        query = urlencode(
            {
                "format": "json",
                "itemType": "-attachment && -note",
                "limit": str(limit),
                "start": str(start),
            }
        )
        items_uri = f"{API_BASE_URL}/users/{credentials.user_id}/items?{query}"
        url, _headers, _body = client.sign(items_uri, http_method="GET")
        response = await http.get(url)
        if response.status_code != httpx2.codes.OK:
            raise ZoteroError(f"Zotero items call failed: {response.status_code}")
        page = response.json()
        if not isinstance(page, list) or not page:
            break
        entries.extend(_from_zotero_item(item) for item in page if isinstance(item, dict))
        if len(page) < limit:
            break
        start += limit
    return tuple(entries[:max_entries])


def _from_zotero_item(item: dict[str, object]) -> ImportedEntry:
    data = item.get("data")
    fields = data if isinstance(data, dict) else {}
    creators = fields.get("creators")
    authors = (
        tuple(
            Author(
                given=str(creator.get("firstName", "")),
                family=str(creator.get("lastName", "")),
                literal=str(creator.get("name", "")),
            )
            for creator in creators
            if isinstance(creator, dict)
        )
        if isinstance(creators, list)
        else ()
    )
    date = str(fields.get("date", ""))
    year = _year_from_date(date)
    return ImportedEntry(
        title=str(fields.get("title") or "Untitled"),
        authors=authors,
        year=year,
        doi=str(fields["DOI"]) if fields.get("DOI") else None,
        venue=str(fields.get("publicationTitle") or fields.get("bookTitle") or "") or None,
        url=str(fields.get("url")) if fields.get("url") else None,
        item_type=str(fields.get("itemType") or "") or None,
        vendor_item_id=str(item.get("key")) if item.get("key") else None,
        raw=dict(fields),
    )


def _year_from_date(date: str) -> int | None:
    digits = "".join(character for character in date if character.isdigit())[:4]
    if len(digits) != 4:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


__all__ = [
    "RequestToken",
    "ZoteroCredentials",
    "ZoteroError",
    "exchange_verifier",
    "fetch_items",
    "request_authorization",
]
