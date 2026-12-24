"""Mendeley's OAuth2 authorization-code flow and document listing (§16.1, §32.53)."""

from __future__ import annotations

from urllib.parse import parse_qs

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


@pytest.mark.parametrize(
    "answer", [httpx2.Response(400), httpx2.Response(200, text="<html>Down for repairs</html>")]
)
async def test_exchange_code_refuses_anything_but_tokens(answer: httpx2.Response) -> None:
    async def respond(_request: httpx2.Request) -> httpx2.Response:
        return answer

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
        fetched = await mendeley.fetch_documents(http, credentials=credentials, max_entries=100)

    assert len(fetched.entries) == 1
    assert fetched.resume_marker is None
    entry = fetched.entries[0]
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
        fetched = await mendeley.fetch_documents(http, credentials=credentials, max_entries=100)

    assert [entry.title for entry in fetched.entries] == ["One", "Two"]
    assert calls == [None, "page2"]


def _paged(pages: dict[str | None, httpx2.Response]) -> httpx2.MockTransport:
    return httpx2.MockTransport(lambda request: pages[request.url.params.get("marker")])


def _next(marker: str) -> dict[str, str]:
    return {"link": f'<https://api.mendeley.com/documents?marker={marker}>; rel="next"'}


async def test_a_run_that_stops_at_its_ceiling_says_where_the_next_begins() -> None:
    transport = _paged(
        {None: httpx2.Response(200, json=[{"id": "1", "title": "One"}], headers=_next("p2"))}
    )
    credentials = mendeley.MendeleyCredentials(access_token="at", refresh_token="rt")

    async with httpx2.AsyncClient(transport=transport) as http:
        fetched = await mendeley.fetch_documents(http, credentials=credentials, max_entries=1)

    assert [entry.title for entry in fetched.entries] == ["One"]
    assert fetched.resume_marker == "p2"


async def test_a_run_resumes_from_the_marker_it_is_given() -> None:
    transport = _paged({"p2": httpx2.Response(200, json=[{"id": "2", "title": "Two"}])})
    credentials = mendeley.MendeleyCredentials(access_token="at", refresh_token="rt")

    async with httpx2.AsyncClient(transport=transport) as http:
        fetched = await mendeley.fetch_documents(
            http, credentials=credentials, max_entries=10, marker="p2"
        )

    assert [entry.title for entry in fetched.entries] == ["Two"]
    assert fetched.resume_marker is None


@pytest.mark.parametrize("refusal", [429, 503])
async def test_a_rate_limit_after_a_page_keeps_it_and_says_how_long_to_wait(refusal: int) -> None:
    transport = _paged(
        {
            None: httpx2.Response(200, json=[{"id": "1", "title": "One"}], headers=_next("p2")),
            "p2": httpx2.Response(refusal, headers={"retry-after": "30"}),
        }
    )
    credentials = mendeley.MendeleyCredentials(access_token="at", refresh_token="rt")

    async with httpx2.AsyncClient(transport=transport) as http:
        fetched = await mendeley.fetch_documents(http, credentials=credentials, max_entries=10)

    assert [entry.title for entry in fetched.entries] == ["One"]
    assert fetched.resume_marker == "p2"
    assert fetched.wait_seconds == 30.0


# ----------------------------------------------------------------- token refresh ---


def _refresh_calls(
    responses: list[httpx2.Response],
) -> tuple[httpx2.MockTransport, list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return responses[len(seen) - 1]

    return httpx2.MockTransport(respond), seen


async def _refresh(transport: httpx2.MockTransport) -> mendeley.MendeleyCredentials:
    async with httpx2.AsyncClient(transport=transport) as http:
        return await mendeley.refresh(
            http,
            client_id="app-id",
            client_secret="app-secret",
            redirect_uri="https://eulen.ai/callback/mendeley",
            refresh_token="old-refresh",
        )


async def test_a_refresh_is_the_documented_request() -> None:
    transport, seen = _refresh_calls(
        [httpx2.Response(200, json={"access_token": "new-at", "expires_in": 3600})]
    )

    await _refresh(transport)

    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == mendeley.TOKEN_URL
    # HTTP Basic with the application id and secret, as Mendeley's authorization docs state.
    assert request.headers["authorization"].startswith("Basic ")
    body = parse_qs(request.content.decode())
    assert body == {
        "grant_type": ["refresh_token"],
        "refresh_token": ["old-refresh"],
        "redirect_uri": ["https://eulen.ai/callback/mendeley"],
    }


async def test_a_refresh_that_rotates_the_refresh_token_returns_the_new_one() -> None:
    """Mendeley "may" issue a new refresh token; storing only the one we sent would strand the
    connection at the next refresh."""
    transport, _ = _refresh_calls(
        [
            httpx2.Response(
                200,
                json={"access_token": "new-at", "refresh_token": "new-rt", "expires_in": 3600},
            )
        ]
    )

    credentials = await _refresh(transport)

    assert (credentials.access_token, credentials.refresh_token) == ("new-at", "new-rt")
    assert credentials.expires_in == 3600


async def test_a_refresh_that_does_not_rotate_keeps_the_refresh_token_we_sent() -> None:
    transport, _ = _refresh_calls([httpx2.Response(200, json={"access_token": "new-at"})])

    credentials = await _refresh(transport)

    assert credentials.refresh_token == "old-refresh"
    assert credentials.expires_in is None  # the caller assumes Mendeley's documented hour


@pytest.mark.parametrize("expires_in", [0, -5, "3600", None, 3600.5])
async def test_an_implausible_lifetime_is_not_believed(expires_in: object) -> None:
    transport, _ = _refresh_calls(
        [httpx2.Response(200, json={"access_token": "at", "expires_in": expires_in})]
    )

    assert (await _refresh(transport)).expires_in is None


@pytest.mark.parametrize("refused", [400, 401])
async def test_a_refused_refresh_token_means_the_grant_is_gone(refused: int) -> None:
    """`400 invalid_grant` (revoked, or already used) and `401` (bad client credentials) are
    both beyond what retrying can fix."""
    transport, _ = _refresh_calls([httpx2.Response(refused, json={"error": "invalid_grant"})])

    with pytest.raises(mendeley.MendeleyReauthorizationRequiredError):
        await _refresh(transport)


async def test_a_refresh_under_a_rate_limit_waits_as_told() -> None:
    transport, _ = _refresh_calls([httpx2.Response(429, headers={"retry-after": "42"})])

    with pytest.raises(mendeley.MendeleyRateLimitedError) as limited:
        await _refresh(transport)

    assert limited.value.retry_after_seconds == 42


@pytest.mark.parametrize(
    "failure", [*map(httpx2.Response, (500, 502, 503)), httpx2.Response(200, text="<html></html>")]
)
async def test_a_failing_provider_is_a_plain_retryable_error(failure: httpx2.Response) -> None:
    transport, _ = _refresh_calls([failure])

    with pytest.raises(mendeley.MendeleyError) as raised:
        await _refresh(transport)

    assert not isinstance(raised.value, mendeley.MendeleyReauthorizationRequiredError)


async def test_a_refresh_with_no_access_token_is_refused() -> None:
    transport, _ = _refresh_calls([httpx2.Response(200, json={"refresh_token": "rt"})])

    with pytest.raises(mendeley.MendeleyError, match="incomplete"):
        await _refresh(transport)


async def test_the_code_exchange_reads_the_access_token_lifetime_too() -> None:
    transport, _ = _refresh_calls(
        [
            httpx2.Response(
                200, json={"access_token": "at", "refresh_token": "rt", "expires_in": 3600}
            )
        ]
    )
    async with httpx2.AsyncClient(transport=transport) as http:
        credentials = await mendeley.exchange_code(
            http, client_id="c", client_secret="s", redirect_uri="https://eulen.ai", code="x"
        )

    assert credentials.expires_in == 3600


@pytest.mark.parametrize(
    ("status_code", "error"),
    [
        (401, mendeley.MendeleyUnauthorizedError),
        (429, mendeley.MendeleyRateLimitedError),
        (503, mendeley.MendeleyRateLimitedError),
    ],
)
async def test_documents_report_a_refused_token_and_a_rate_limit_distinctly(
    status_code: int, error: type[Exception]
) -> None:
    transport, _ = _refresh_calls([httpx2.Response(status_code, headers={"retry-after": "5"})])
    credentials = mendeley.MendeleyCredentials(access_token="at", refresh_token="rt")

    async with httpx2.AsyncClient(transport=transport) as http:
        with pytest.raises(error):
            await mendeley.fetch_documents(http, credentials=credentials, max_entries=10)


@pytest.mark.parametrize(
    "answer", [httpx2.Response(500), httpx2.Response(200, text="<html></html>")]
)
async def test_a_server_error_on_documents_stays_a_plain_error(answer: httpx2.Response) -> None:
    transport, _ = _refresh_calls([answer])
    credentials = mendeley.MendeleyCredentials(access_token="at", refresh_token="rt")

    async with httpx2.AsyncClient(transport=transport) as http:
        with pytest.raises(mendeley.MendeleyError) as raised:
            await mendeley.fetch_documents(http, credentials=credentials, max_entries=10)

    assert type(raised.value) is mendeley.MendeleyError
