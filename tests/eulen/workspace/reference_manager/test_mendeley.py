"""Mendeley's OAuth2 authorization-code flow and document listing (§16.1, §32.53)."""

from __future__ import annotations

import httpx2
import pytest

from eulen.workspace.reference_manager import mendeley


def test_authorization_url_carries_the_required_parameters() -> None:
    url = mendeley.authorization_url(
        client_id="client-id", redirect_uri="https://eulen.ai/callback/mendeley", state="xyz"
    )
    assert url.startswith(mendeley.AUTHORIZE_URL)
    assert "client_id=client-id" in url
    assert "response_type=code" in url
    assert "state=xyz" in url


async def test_exchange_code_returns_credentials() -> None:
    async def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        return httpx2.Response(200, json={"access_token": "at", "refresh_token": "rt"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        credentials = await mendeley.exchange_code(
            http,
            client_id="c",
            client_secret="s",
            redirect_uri="https://eulen.ai/callback",
            code="auth-code",
        )
    assert credentials.access_token == "at"
    assert credentials.refresh_token == "rt"


async def test_exchange_code_refuses_a_non_200() -> None:
    async def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(400)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        with pytest.raises(mendeley.MendeleyError):
            await mendeley.exchange_code(
                http, client_id="c", client_secret="s", redirect_uri="https://eulen.ai", code="bad"
            )


async def test_fetch_documents_converts_mendeley_documents_into_imported_entries() -> None:
    page = [
        {
            "id": "doc-1",
            "title": "The Structure of Scientific Revolutions",
            "authors": [{"first_name": "Thomas", "last_name": "Kuhn"}],
            "year": 1962,
            "source": "University of Chicago Press",
            "identifiers": {"doi": "10.7208/chicago/9780226458106.001.0001"},
            "type": "book",
        }
    ]

    async def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["authorization"] == "Bearer at"
        return httpx2.Response(200, json=page)

    credentials = mendeley.MendeleyCredentials(access_token="at", refresh_token="rt")
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        entries = await mendeley.fetch_documents(http, credentials=credentials, max_entries=100)

    assert len(entries) == 1
    entry = entries[0]
    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962
    assert entry.authors[0].given == "Thomas"
    assert entry.doi == "10.7208/chicago/9780226458106.001.0001"


async def test_fetch_documents_follows_the_link_header_marker() -> None:
    calls: list[str | None] = []

    async def respond(request: httpx2.Request) -> httpx2.Response:
        marker = request.url.params.get("marker")
        calls.append(marker)
        if marker is None:
            headers = {"link": '<https://api.mendeley.com/documents?marker=page2>; rel="next"'}
            return httpx2.Response(200, json=[{"id": "1", "title": "One"}], headers=headers)
        return httpx2.Response(200, json=[{"id": "2", "title": "Two"}])

    credentials = mendeley.MendeleyCredentials(access_token="at", refresh_token="rt")
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        entries = await mendeley.fetch_documents(http, credentials=credentials, max_entries=100)

    assert [entry.title for entry in entries] == ["One", "Two"]
    assert calls == [None, "page2"]
