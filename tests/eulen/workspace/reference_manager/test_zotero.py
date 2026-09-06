"""Zotero's three-legged OAuth1 flow, and its item listing (§16.1, §32.53).

Exercised against a `MockTransport` rather than the live API — the same posture
`tests/conftest.py`'s `turnstile_transport` takes toward a third party this suite must
never actually reach. What is under test is the OAuth1 signing and the item-to-
`ImportedEntry` conversion, not Zotero's own service.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from eulen.workspace.reference_manager import zotero


def _oauth_query(url: str) -> dict[str, str]:
    parsed = parse_qs(urlsplit(url).query)
    return {key: value[0] for key, value in parsed.items()}


async def test_request_authorization_signs_a_get_and_returns_the_request_token() -> None:
    seen: dict[str, str] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.update(_oauth_query(str(request.url)))
        return httpx2.Response(200, text="oauth_token=rt&oauth_token_secret=rts")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        token = await zotero.request_authorization(
            http,
            client_id="client-id",
            client_secret="client-secret",
            redirect_uri="https://eulen.ai/callback/zotero",
        )

    assert token.token == "rt"
    assert token.secret == "rts"
    assert token.authorize_url() == f"{zotero.AUTHORIZE_URL}?oauth_token=rt"
    assert seen["oauth_callback"] == "https://eulen.ai/callback/zotero"
    assert seen["oauth_signature_method"] == "HMAC-SHA1"
    assert "oauth_signature" in seen


async def test_request_authorization_refuses_a_non_200() -> None:
    async def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        with pytest.raises(zotero.ZoteroError):
            await zotero.request_authorization(
                http, client_id="c", client_secret="s", redirect_uri="https://eulen.ai"
            )


async def test_exchange_verifier_signs_with_the_request_token_and_returns_credentials() -> None:
    seen: dict[str, str] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.update(_oauth_query(str(request.url)))
        return httpx2.Response(
            200, text="oauth_token=at&oauth_token_secret=ats&userID=123&username=student"
        )

    request_token = zotero.RequestToken(token="rt", secret="rts")
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        credentials = await zotero.exchange_verifier(
            http,
            client_id="c",
            client_secret="s",
            request_token=request_token,
            verifier="verifier-code",
        )

    assert credentials.access_token == "at"
    assert credentials.access_token_secret == "ats"
    assert credentials.user_id == "123"
    assert credentials.username == "student"
    assert seen["oauth_verifier"] == "verifier-code"
    assert seen["oauth_token"] == "rt"


async def test_fetch_items_converts_zotero_items_into_imported_entries() -> None:
    page_one = [
        {
            "key": "ABC123",
            "data": {
                "itemType": "journalArticle",
                "title": "The Structure of Scientific Revolutions",
                "creators": [{"firstName": "Thomas", "lastName": "Kuhn"}],
                "date": "1962",
                "DOI": "10.7208/chicago/9780226458106.001.0001",
                "publicationTitle": "University of Chicago Press",
            },
        }
    ]

    async def respond(request: httpx2.Request) -> httpx2.Response:
        assert "/users/123/items" in str(request.url)
        return httpx2.Response(200, json=page_one)

    credentials = zotero.ZoteroCredentials(
        access_token="at", access_token_secret="ats", user_id="123", username="student"
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        entries = await zotero.fetch_items(
            http, client_id="c", client_secret="s", credentials=credentials, max_entries=100
        )

    assert len(entries) == 1
    entry = entries[0]
    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962
    assert entry.authors[0].given == "Thomas"
    assert entry.authors[0].family == "Kuhn"
    assert entry.vendor_item_id == "ABC123"


async def test_fetch_items_stops_at_max_entries_across_pages() -> None:
    def make_page(offset: int, count: int) -> list[dict[str, object]]:
        return [
            {
                "key": f"K{offset + index}",
                "data": {"itemType": "journalArticle", "title": f"Item {offset + index}"},
            }
            for index in range(count)
        ]

    calls = {"count": 0}

    async def respond(request: httpx2.Request) -> httpx2.Response:
        calls["count"] += 1
        query = _oauth_query(str(request.url))
        start = int(query.get("start", "0"))
        limit = int(query.get("limit", "0"))
        return httpx2.Response(200, json=make_page(start, limit))

    credentials = zotero.ZoteroCredentials(
        access_token="at", access_token_secret="ats", user_id="123", username="student"
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        entries = await zotero.fetch_items(
            http, client_id="c", client_secret="s", credentials=credentials, max_entries=5
        )

    assert len(entries) == 5
