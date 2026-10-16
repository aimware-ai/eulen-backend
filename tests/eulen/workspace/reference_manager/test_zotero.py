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


# ------------------------------------------------------- Zotero's rate limiting rules ---


CREDENTIALS = zotero.ZoteroCredentials(
    access_token="at", access_token_secret="ats", user_id="123", username="student"
)


def _items(offset: int, count: int) -> list[dict[str, object]]:
    return [
        {
            "key": f"K{offset + index}",
            "data": {"itemType": "journalArticle", "title": f"Item {offset + index}"},
        }
        for index in range(count)
    ]


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits Zotero asked for, recorded rather than spent."""
    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(zotero, "sleep", record)
    return waits


async def _import(
    answers: list[httpx2.Response], *, max_entries: int = 100, seen: list[str] | None = None
) -> tuple[object, ...]:
    queue = list(answers)

    def respond(request: httpx2.Request) -> httpx2.Response:
        if seen is not None:
            seen.append(str(request.url))
        return queue.pop(0)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        return await zotero.fetch_items(
            http,
            client_id="c",
            client_secret="s",
            credentials=CREDENTIALS,
            max_entries=max_entries,
        )


async def test_a_429_is_waited_out_for_the_seconds_retry_after_states(slept: list[float]) -> None:
    """Zotero: a client receiving a 429 "should wait at least the number of seconds indicated"."""
    entries = await _import(
        [
            httpx2.Response(429, headers={"Retry-After": "7"}),
            httpx2.Response(200, json=_items(0, 2)),
        ]
    )

    assert len(entries) == 2
    assert slept == [7.0]


async def test_a_429_that_states_no_wait_backs_off_exponentially(slept: list[float]) -> None:
    """Zotero asks for "an exponential backoff if `Retry-After` isn't provided"."""
    entries = await _import(
        [
            httpx2.Response(429),
            httpx2.Response(429),
            httpx2.Response(429),
            httpx2.Response(200, json=_items(0, 1)),
        ]
    )

    assert len(entries) == 1
    assert slept == [2.0, 4.0, 8.0]


async def test_a_503_with_retry_after_is_waited_out_like_a_429(slept: list[float]) -> None:
    entries = await _import(
        [
            httpx2.Response(503, headers={"Retry-After": "5"}),
            httpx2.Response(200, json=_items(0, 1)),
        ]
    )

    assert len(entries) == 1
    assert slept == [5.0]


async def test_every_attempt_is_signed_afresh(slept: list[float]) -> None:
    """An OAuth 1.0a signature carries a nonce and a timestamp: replaying the first attempt's URL
    would be a replay."""
    urls: list[str] = []

    await _import(
        [
            httpx2.Response(429, headers={"Retry-After": "1"}),
            httpx2.Response(200, json=_items(0, 1)),
        ],
        seen=urls,
    )

    nonces = [_oauth_query(url)["oauth_nonce"] for url in urls]
    assert len(nonces) == 2
    assert nonces[0] != nonces[1]


async def test_a_backoff_header_on_a_successful_page_pauses_before_the_next_one(
    slept: list[float],
) -> None:
    """Zotero may send `Backoff` on any response, "including successful ones": the pages already
    asked for are kept, and the next request waits."""
    entries = await _import(
        [
            httpx2.Response(200, json=_items(0, 100), headers={"Backoff": "12"}),
            httpx2.Response(200, json=_items(100, 20)),
        ],
        max_entries=500,
    )

    assert len(entries) == 120
    assert slept == [12.0]


async def test_no_pause_is_taken_after_the_last_page(slept: list[float]) -> None:
    """A `Backoff` on the response that completes the import has nothing left to delay."""
    await _import([httpx2.Response(200, json=_items(0, 5), headers={"Backoff": "30"})])

    assert slept == []


async def test_a_wait_longer_than_a_sync_may_sleep_is_handed_back_not_slept(
    slept: list[float],
) -> None:
    with pytest.raises(zotero.ZoteroRateLimitedError) as asked:
        await _import([httpx2.Response(429, headers={"Retry-After": "600"})])

    assert asked.value.retry_after_seconds == 600.0
    assert slept == []


async def test_a_backoff_longer_than_a_sync_may_sleep_is_handed_back_after_the_page(
    slept: list[float],
) -> None:
    with pytest.raises(zotero.ZoteroRateLimitedError) as asked:
        await _import(
            [httpx2.Response(200, json=_items(0, 100), headers={"Backoff": "120"})],
            max_entries=500,
        )

    assert asked.value.retry_after_seconds == 120.0


async def test_repeated_refusals_stop_the_run_instead_of_hammering(slept: list[float]) -> None:
    refusals = [httpx2.Response(429) for _ in range(zotero.MAX_RATE_LIMIT_RETRIES + 1)]

    with pytest.raises(zotero.ZoteroRateLimitedError):
        await _import(refusals)

    assert len(slept) == zotero.MAX_RATE_LIMIT_RETRIES


async def test_the_total_a_sync_sleeps_is_bounded(slept: list[float]) -> None:
    """Four waits of 50 s each would be 200 s against a 180 s allowance."""
    pages = [
        httpx2.Response(200, json=_items(offset, 100), headers={"Backoff": "50"})
        for offset in range(0, 500, 100)
    ]

    with pytest.raises(zotero.ZoteroRateLimitedError):
        await _import(pages, max_entries=1000)

    assert sum(slept) <= zotero.MAX_TOTAL_WAIT_SECONDS


async def test_any_other_failure_is_still_a_plain_error_with_no_retry(
    slept: list[float],
) -> None:
    with pytest.raises(zotero.ZoteroError) as failed:
        await _import([httpx2.Response(500)])

    assert not isinstance(failed.value, zotero.ZoteroRateLimitedError)
    assert slept == []


# ----------------------------------------------------- a refused key, and revocation ---


CREDENTIALS = zotero.ZoteroCredentials(
    access_token="the-key", access_token_secret="the-secret", user_id="4242", username=""
)


@pytest.mark.parametrize("refused", [401, 403])
async def test_a_refused_key_is_reported_as_one_only_the_student_can_renew(refused: int) -> None:
    """Revoked in Zotero's settings, or deleted: retrying cannot help."""

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(refused)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        with pytest.raises(zotero.ZoteroUnauthorizedError):
            await zotero.fetch_items(
                http,
                client_id="c",
                client_secret="s",
                credentials=CREDENTIALS,
                max_entries=10,
            )


async def test_revoking_deletes_the_key_with_a_signed_request() -> None:
    seen: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(204)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        revoked = await zotero.revoke_key(
            http, client_id="c", client_secret="s", credentials=CREDENTIALS
        )

    assert revoked is True
    (request,) = seen
    assert request.method == "DELETE"
    assert request.url.host == "api.zotero.org"
    assert request.url.path == "/keys/the-key"
    assert "oauth_signature" in request.url.params
    assert request.url.params["oauth_token"] == "the-key"


@pytest.mark.parametrize("already_gone", [403, 404])
async def test_a_key_already_gone_is_a_revocation_that_has_happened(already_gone: int) -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(already_gone)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        assert await zotero.revoke_key(
            http, client_id="c", client_secret="s", credentials=CREDENTIALS
        )


async def test_a_failing_zotero_is_not_reported_as_a_revocation() -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        assert not await zotero.revoke_key(
            http, client_id="c", client_secret="s", credentials=CREDENTIALS
        )


async def test_an_unreachable_zotero_does_not_stop_a_disconnection() -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route", request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        assert not await zotero.revoke_key(
            http, client_id="c", client_secret="s", credentials=CREDENTIALS
        )
