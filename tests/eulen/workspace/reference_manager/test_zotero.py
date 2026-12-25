"""Zotero's three-legged OAuth1 flow, and its item listing (§16.1, §32.53).

Exercised against a `MockTransport` rather than the live API — the same posture
`tests/conftest.py`'s `turnstile_transport` takes toward a third party this suite must
never actually reach. What is under test is the OAuth1 signing, the key a read presents and the
item-to-`ImportedEntry` conversion, not Zotero's own service.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from eulen.workspace.reference_manager import zotero

KEY = "the-key"
CREDENTIALS = zotero.ZoteroCredentials(access_token=KEY, access_token_secret=KEY, user_id="123")
"""Zotero issues one key, and returns it as the token and its secret alike."""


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
        assert request.url.path == "/oauth/access"
        seen.update(_oauth_query(str(request.url)))
        return httpx2.Response(
            200,
            text=f"oauth_token={KEY}&oauth_token_secret={KEY}&userID=123&username=student",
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

    assert credentials == CREDENTIALS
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

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        fetched = await zotero.fetch_items(http, credentials=CREDENTIALS, max_entries=100)

    entries = fetched.entries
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

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        fetched = await zotero.fetch_items(http, credentials=CREDENTIALS, max_entries=5)

    assert len(fetched.entries) == 5
    assert fetched.resume_at == 5


async def test_a_read_presents_the_key_and_leaves_out_attachments_and_notes() -> None:
    """Zotero looks for the key and never for a signature: a signed read is an anonymous one,
    which a private library refuses. One leading `-` negates every type after it."""
    asked: list[httpx2.Request] = []

    await _fetch([httpx2.Response(200, json=_items(0, 1))], seen=asked)

    (request,) = asked
    assert request.headers["Zotero-API-Key"] == KEY
    assert not [name for name in request.url.params if name.startswith("oauth_")]
    assert request.url.params["itemType"] == "-attachment || note"


# ------------------------------------------------------- Zotero's rate limiting rules ---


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


async def _fetch(
    answers: list[httpx2.Response],
    *,
    max_entries: int = 100,
    start: int = 0,
    seen: list[httpx2.Request] | None = None,
) -> zotero.Fetched:
    queue = list(answers)

    def respond(request: httpx2.Request) -> httpx2.Response:
        if seen is not None:
            seen.append(request)
        return queue.pop(0)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        return await zotero.fetch_items(
            http, credentials=CREDENTIALS, max_entries=max_entries, start=start
        )


async def _import(answers: list[httpx2.Response], *, max_entries: int = 100) -> tuple[object, ...]:
    return (await _fetch(answers, max_entries=max_entries)).entries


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


async def test_a_backoff_longer_than_a_sync_may_sleep_ends_the_run_and_keeps_its_page(
    slept: list[float],
) -> None:
    """The page already read is the run's result, with where to resume and how long to wait —
    it used to be thrown away with the exception, and every retry began again at page one."""
    fetched = await _fetch(
        [httpx2.Response(200, json=_items(0, 100), headers={"Backoff": "120"})],
        max_entries=500,
    )

    assert len(fetched.entries) == 100
    assert fetched.resume_at == 100
    assert fetched.wait_seconds == 120.0
    assert slept == []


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

    fetched = await _fetch(pages, max_entries=1000)

    assert sum(slept) <= zotero.MAX_TOTAL_WAIT_SECONDS
    # Three pauses fit the allowance and the fourth does not: four pages read, all of them kept.
    assert len(fetched.entries) == 400
    assert fetched.resume_at == 400
    assert fetched.wait_seconds == 50.0


@pytest.mark.parametrize(
    "answer", [httpx2.Response(500), httpx2.Response(200, text="<html>Down for repairs</html>")]
)
async def test_any_other_failure_is_still_a_plain_error_with_no_retry(
    slept: list[float], answer: httpx2.Response
) -> None:
    with pytest.raises(zotero.ZoteroError) as failed:
        await _import([answer])

    assert not isinstance(failed.value, zotero.ZoteroRateLimitedError)
    assert slept == []


# -------------------------------------------------- a library larger than one run reads ---


async def test_a_run_reads_from_where_the_last_one_stopped_in_a_stable_order() -> None:
    """Oldest-added first, from `start`: a run beginning at the first item again, every time,
    never read anything past the ceiling."""
    asked: list[httpx2.Request] = []

    fetched = await _fetch([httpx2.Response(200, json=_items(200, 3))], start=200, seen=asked)

    query = asked[0].url.params
    assert query["start"] == "200"
    assert query["sort"] == "dateAdded"
    assert query["direction"] == "asc"
    assert [entry.vendor_item_id for entry in fetched.entries] == ["K200", "K201", "K202"]
    assert fetched.resume_at is None


async def test_a_library_of_exactly_one_runs_size_is_read_to_its_end() -> None:
    """Zotero's `Total-Results` says nothing remains, so no further run is promised."""
    fetched = await _fetch(
        [httpx2.Response(200, json=_items(0, 5), headers={"Total-Results": "5"})],
        max_entries=5,
    )

    assert len(fetched.entries) == 5
    assert fetched.resume_at is None


async def test_a_library_larger_than_one_run_says_where_the_next_begins() -> None:
    fetched = await _fetch(
        [httpx2.Response(200, json=_items(0, 5), headers={"Total-Results": "12"})],
        max_entries=5,
    )

    assert fetched.resume_at == 5


async def test_a_total_that_is_no_number_is_not_believed() -> None:
    """A superscript two is a digit to `str.isdigit` and nothing `int` reads."""
    fetched = await _fetch(
        [httpx2.Response(200, json=_items(0, 5), headers=[(b"Total-Results", b"\xb2")])],
        max_entries=5,
    )

    assert fetched.resume_at == 5


async def test_a_refusal_after_pages_were_read_keeps_them(slept: list[float]) -> None:
    fetched = await _fetch(
        [
            httpx2.Response(200, json=_items(0, 100)),
            httpx2.Response(429, headers={"Retry-After": "600"}),
        ],
        max_entries=500,
    )

    assert len(fetched.entries) == 100
    assert fetched.resume_at == 100
    assert fetched.wait_seconds == 600.0


# ------------------------------------------------------------- what an item maps to ---


def test_only_the_primary_creators_are_authors() -> None:
    """An edited book's editors and a translation's translator are not its authors."""
    entry = zotero._from_zotero_item(
        {
            "key": "K1",
            "data": {
                "itemType": "book",
                "title": "Collected Essays",
                "creators": [
                    {"creatorType": "author", "firstName": "Ada", "lastName": "Lovelace"},
                    {"creatorType": "editor", "firstName": "Grace", "lastName": "Hopper"},
                    {"creatorType": "translator", "firstName": "Alan", "lastName": "Turing"},
                ],
            },
        }
    )

    assert [author.family for author in entry.authors] == ["Lovelace"]
    assert len(entry.raw["creators"]) == 3


def test_an_edited_volume_has_no_authors_rather_than_its_editors() -> None:
    entry = zotero._from_zotero_item(
        {
            "key": "K1",
            "data": {
                "itemType": "book",
                "title": "A Handbook",
                "creators": [{"creatorType": "editor", "firstName": "G", "lastName": "Hopper"}],
            },
        }
    )

    assert entry.authors == ()


def test_a_type_whose_maker_is_not_an_author_keeps_its_own_primary_creator() -> None:
    entry = zotero._from_zotero_item(
        {
            "key": "K1",
            "data": {
                "itemType": "film",
                "title": "A Film",
                "creators": [
                    {"creatorType": "director", "firstName": "Ann", "lastName": "Director"},
                    {"creatorType": "producer", "firstName": "Pat", "lastName": "Producer"},
                ],
            },
        }
    )

    assert [author.family for author in entry.authors] == ["Director"]


@pytest.mark.parametrize(
    ("item_type", "field", "value"),
    [
        ("journalArticle", "publicationTitle", "Journal of Cells"),
        ("bookSection", "bookTitle", "A Companion"),
        ("conferencePaper", "proceedingsTitle", "Proceedings of X"),
        ("book", "publisher", "Academic Press"),
        ("thesis", "university", "University of Jordan"),
        ("report", "institution", "NASA"),
        ("webpage", "websiteTitle", "A Site"),
    ],
)
def test_the_venue_is_read_from_the_field_the_item_type_keeps_it_in(
    item_type: str, field: str, value: str
) -> None:
    entry = zotero._from_zotero_item(
        {"key": "K1", "data": {"itemType": item_type, "title": "T", field: value}}
    )

    assert entry.venue == value


@pytest.mark.parametrize(
    ("item_type", "title", "date"),
    [
        ("case", "caseName", "dateDecided"),
        ("statute", "nameOfAct", "dateEnacted"),
        ("email", "subject", "date"),
        ("patent", "title", "issueDate"),
    ],
)
def test_a_title_and_a_date_are_read_from_the_fields_the_item_type_keeps_them_in(
    item_type: str, title: str, date: str
) -> None:
    entry = zotero._from_zotero_item(
        {"key": "K1", "data": {"itemType": item_type, title: "The Title", date: "1962-05-07"}}
    )

    assert (entry.title, entry.year, entry.published_on) == ("The Title", 1962, "1962-05-07")


@pytest.mark.parametrize(
    ("date", "year"),
    [
        ("2019", 2019),
        ("2021-05-01", 2021),
        ("5/1/2019", 2019),
        ("01/05/2019", 2019),
        ("May 1, 2019", 2019),
        ("12 March 2020", 2020),
        ("May 2019", 2019),
        ("n.d.", None),
        ("", None),
    ],
)
def test_the_year_is_read_from_a_free_text_date(date: str, year: int | None) -> None:
    entry = zotero._from_zotero_item(
        {"key": "K1", "data": {"itemType": "book", "title": "T", "date": date}}
    )

    assert entry.year == year


def test_zoteros_own_parsed_date_is_preferred() -> None:
    entry = zotero._from_zotero_item(
        {
            "key": "K1",
            "data": {"itemType": "book", "title": "T", "date": "Spring term, 98"},
            "meta": {"parsedDate": "1998-03"},
        }
    )

    assert entry.year == 1998


# ----------------------------------------------------- a refused key, and revocation ---


@pytest.mark.parametrize("refused", [401, 403])
async def test_a_refused_key_is_reported_as_one_only_the_student_can_renew(refused: int) -> None:
    """Revoked in Zotero's settings, or deleted: retrying cannot help."""

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(refused)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        with pytest.raises(zotero.ZoteroUnauthorizedError):
            await zotero.fetch_items(http, credentials=CREDENTIALS, max_entries=10)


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
    assert request.url.path == f"/keys/{KEY}"
    assert "oauth_signature" in request.url.params
    assert request.url.params["oauth_token"] == KEY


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
