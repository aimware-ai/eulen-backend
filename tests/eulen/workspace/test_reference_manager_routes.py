"""§16.1's reference-manager routes over the wire: connecting, syncing, and a file import.

The OAuth legs run for real — the Redis-held state, the signed Zotero request, the Mendeley code
exchange, the redirect back to the app and the claim that binds a grant to its student —
against the vendors' own endpoints answered in-process with their documented response shapes
(§29.3). The connection row, the import
dispatch and every refusal are the application's own.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.models import User
from eulen.security import secretbox
from eulen.security.secretbox import SecretBox
from eulen.workspace import reference_manager_router as routes
from eulen.workspace.models import (
    ReferenceFileImport,
    ReferenceFileImportStatus,
    ReferenceManagerConnection,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager import connections
from eulen.workspace.runtime import STATE_ATTRIBUTE, WorkspaceRuntime
from tests.conftest import (
    StubIdentityProvider,
    bearer,
    unreachable_broker,
    until_waiting_on_a_lock,
)
from tests.eulen.agent.conftest import RecordingQueue, signed_in

TOKEN = "reference-student"
DIGEST = "ab" * 32
BOX = SecretBox(keys={"k1": b"\x01" * 32}, primary="k1")
ASKED: list[httpx2.Request] = []
"""Every request the in-process vendors received, so a test can see what was and was not asked."""


def _vendors(request: httpx2.Request) -> httpx2.Response:
    ASKED.append(request)
    if request.url.host == "www.zotero.org" and request.url.path == "/oauth/request":
        # Signed in the query string (`client.sign` with the default signature placement).
        assert "oauth_signature" in request.url.params
        assert request.url.params["oauth_consumer_key"] == "z-id"
        return httpx2.Response(200, text="oauth_token=req-token&oauth_token_secret=req-secret")
    if request.url.host == "www.zotero.org" and request.url.path == "/oauth/access":
        assert "oauth_verifier=verifier-1" in str(request.url)
        # One key, returned as the token and its secret alike.
        return httpx2.Response(
            200, text="oauth_token=z-key&oauth_token_secret=z-key&userID=4242&username=s"
        )
    if request.url.host == "api.mendeley.com" and request.url.path == "/oauth/token":
        return httpx2.Response(200, json={"access_token": "m-access", "refresh_token": "m-refresh"})
    return httpx2.Response(404)


@pytest.fixture
def configured(api_app: FastAPI, workspace: WorkspaceRuntime) -> WorkspaceRuntime:
    """A configured runtime whose shared HTTP client answers as the vendors do.

    The routes reach the vendors through `runtime.http` — the process's own client, not a
    fresh one per request — so the mock transport goes on that client rather than on a
    module attribute the router no longer has.
    """
    ASKED.clear()
    runtime = replace(
        workspace,
        secrets=BOX,
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(_vendors)),
        zotero_client_id="z-id",
        zotero_client_secret="z-secret",
        zotero_redirect_uri="https://eulen.test/v1/reference-managers/zotero/callback",
        mendeley_client_id="m-id",
        mendeley_client_secret="m-secret",
        mendeley_redirect_uri="https://eulen.test/v1/reference-managers/mendeley/callback",
    )
    setattr(api_app.state, STATE_ATTRIBUTE, runtime)
    return runtime


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in(api, identity, TOKEN)


async def _connections(runtime: WorkspaceRuntime) -> list[ReferenceManagerConnection]:
    async with runtime.database.session() as session:
        return list((await session.execute(select(ReferenceManagerConnection))).scalars())


APP = "https://app.eulen.test"


@pytest.fixture
def from_the_app(api_app: FastAPI, configured: WorkspaceRuntime) -> WorkspaceRuntime:
    """The configured runtime with the app's origin set, as a deployment serving the web app has
    it: the callbacks answer by sending the browser back to the app."""
    runtime = replace(configured, client_origin=APP)
    setattr(api_app.state, STATE_ATTRIBUTE, runtime)
    return runtime


def _zotero_callback_state() -> str:
    """The state Zotero was told to come back with — inside `oauth_callback` itself."""
    [asked] = [request for request in ASKED if request.url.path == "/oauth/request"]
    callback = urlsplit(asked.url.params["oauth_callback"])
    assert callback.path == "/v1/reference-managers/zotero/callback"
    [state] = parse_qs(callback.query)["state"]
    return str(state)


def _mendeley_state(started: httpx2.Response) -> str:
    [state] = parse_qs(urlsplit(started.json()["authorize_url"]).query)["state"]
    return str(state)


def _back_in_the_app(response: httpx2.Response, vendor: str) -> dict[str, str]:
    """Where a callback sent the browser: a `303` into the app's import screen, and its query."""
    assert response.status_code == status.HTTP_303_SEE_OTHER, response.text
    location = urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}" == APP
    assert location.path == "/library/import"
    query = {key: value for key, [value] in parse_qs(location.query).items()}
    assert query.pop("vendor") == vendor
    return query


async def _zotero_authorized(api: httpx2.AsyncClient, token: str = TOKEN) -> httpx2.Response:
    started = await api.post("/v1/reference-managers/zotero/connect", headers=bearer(token))
    assert started.status_code == status.HTTP_200_OK, started.text
    return await api.get(
        "/v1/reference-managers/zotero/callback",
        params={
            "oauth_token": "req-token",
            "oauth_verifier": "verifier-1",
            "state": _zotero_callback_state(),
        },
    )


async def test_zotero_connects_through_the_app_and_its_first_import_is_dispatched(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    from_the_app: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    started = await api.post("/v1/reference-managers/zotero/connect", headers=bearer(TOKEN))

    assert started.status_code == status.HTTP_200_OK, started.text
    assert "set-cookie" not in started.headers  # nothing a cross-origin fetch could not keep
    assert parse_qs(urlsplit(started.json()["authorize_url"]).query) == {
        "oauth_token": ["req-token"]
    }
    state = _zotero_callback_state()
    # The request-token secret waits sealed, never as the vendor sent it.
    waiting = await from_the_app.oauth_state.get(routes._PENDING, "zotero", state)
    assert waiting is not None and secretbox.PREFIX in waiting
    assert "req-secret" not in waiting

    callback = await api.get(
        "/v1/reference-managers/zotero/callback",
        params={"oauth_token": "req-token", "oauth_verifier": "verifier-1", "state": state},
    )

    query = _back_in_the_app(callback, "zotero")
    assert query["result"] == "authorized"
    completion = query["completion"]
    location = callback.headers["location"]
    assert "z-key" not in location
    # Nothing is connected until the student who asked claims it.
    assert await _connections(from_the_app) == []
    assert queue.jobs == []

    claimed = await api.post(
        "/v1/reference-managers/zotero/complete",
        json={"completion": completion},
        headers=bearer(TOKEN),
    )

    assert claimed.status_code == status.HTTP_200_OK, claimed.text
    assert claimed.json() == {"status": "connected"}
    [connection] = await _connections(from_the_app)
    assert connection.user_id == student
    assert connection.vendor is ReferenceManagerVendor.ZOTERO
    assert connection.external_account_id == "4242"
    # Stored encrypted: the column holds an envelope, and only the service can open it.
    assert connection.access_token.startswith(secretbox.PREFIX)
    assert "z-key" not in connection.access_token
    opened = connections.open_tokens(BOX, connection)
    assert (opened.access_token, opened.access_token_secret) == ("z-key", "z-key")
    assert queue.jobs == [("import_zotero", (str(student),))]

    # Both halves are single-use.
    replayed = await api.get(
        "/v1/reference-managers/zotero/callback",
        params={"oauth_token": "req-token", "oauth_verifier": "verifier-1", "state": state},
    )
    assert _back_in_the_app(replayed, "zotero") == {"result": "failed", "reason": "expired"}
    again = await api.post(
        "/v1/reference-managers/zotero/complete",
        json={"completion": completion},
        headers=bearer(TOKEN),
    )
    assert again.status_code == status.HTTP_404_NOT_FOUND


async def test_a_zotero_callback_that_lost_its_state_is_known_by_its_request_token(
    api: httpx2.AsyncClient, student: uuid.UUID, from_the_app: WorkspaceRuntime
) -> None:
    """OAuth 1.0a always returns the request token, so the flow survives a provider that drops
    the callback URL's own query."""
    await api.post("/v1/reference-managers/zotero/connect", headers=bearer(TOKEN))

    callback = await api.get(
        "/v1/reference-managers/zotero/callback",
        params={"oauth_token": "req-token", "oauth_verifier": "verifier-1"},
    )

    assert _back_in_the_app(callback, "zotero")["result"] == "authorized"


async def test_declining_at_zotero_says_denied_and_connects_nothing(
    api: httpx2.AsyncClient, student: uuid.UUID, from_the_app: WorkspaceRuntime
) -> None:
    await api.post("/v1/reference-managers/zotero/connect", headers=bearer(TOKEN))

    callback = await api.get(
        "/v1/reference-managers/zotero/callback",
        params={"oauth_token": "req-token", "state": _zotero_callback_state()},
    )

    assert _back_in_the_app(callback, "zotero") == {"result": "failed", "reason": "denied"}
    assert await _connections(from_the_app) == []


async def test_a_request_token_sealed_for_another_state_is_expired(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    from_the_app: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    await api.post("/v1/reference-managers/zotero/connect", headers=bearer(TOKEN))
    state = _zotero_callback_state()
    # The same envelope, moved under a different state: it opens for nothing but its own.
    moved = BOX.seal("req-token:req-secret", context="zotero-request-token:another-state")
    await from_the_app.oauth_state.set(
        routes._PENDING,
        "zotero",
        state,
        value=routes._Pending(owner=str(student), request_token=moved).dump(),
        ttl=timedelta(seconds=60),
    )

    callback = await api.get(
        "/v1/reference-managers/zotero/callback",
        params={"oauth_token": "req-token", "oauth_verifier": "verifier-1", "state": state},
    )

    assert _back_in_the_app(callback, "zotero") == {"result": "failed", "reason": "expired"}
    assert await _connections(from_the_app) == []
    assert queue.jobs == []


async def test_a_grant_claimed_by_another_account_is_discarded_and_revoked(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    from_the_app: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    """The account-linking CSRF this flow exists to stop: the attacker starts a connection and
    sends the authorize link to a victim, who approves with their own Zotero. The victim's browser
    lands in the app, which claims the grant with the *victim's* token — not the account that
    started it — so nothing is connected to either, and the key Zotero issued is revoked."""
    victim = await signed_in(api, identity, "the-victim")
    authorized = await _zotero_authorized(api, token=TOKEN)  # the attacker's `/connect`
    completion = _back_in_the_app(authorized, "zotero")["completion"]
    ASKED.clear()

    claimed = await api.post(
        "/v1/reference-managers/zotero/complete",
        json={"completion": completion},
        headers=bearer("the-victim"),
    )

    assert claimed.status_code == status.HTTP_404_NOT_FOUND
    assert await _connections(from_the_app) == []
    assert [(request.method, request.url.path) for request in ASKED] == [("DELETE", "/keys/z-key")]
    assert queue.jobs == []
    # Gone for the account that started it, too: a handle is claimed once, whoever claims it.
    late = await api.post(
        "/v1/reference-managers/zotero/complete",
        json={"completion": completion},
        headers=bearer(TOKEN),
    )
    assert late.status_code == status.HTTP_404_NOT_FOUND
    assert victim != student


async def _claim_zotero(api: httpx2.AsyncClient, completion: str) -> httpx2.Response:
    return await api.post(
        "/v1/reference-managers/zotero/complete",
        json={"completion": completion},
        headers=bearer(TOKEN),
    )


async def test_a_grant_claimed_while_its_account_is_deleted_is_revoked_not_kept(
    api: httpx2.AsyncClient, student: uuid.UUID, from_the_app: WorkspaceRuntime
) -> None:
    """The claim waits for the deletion under way, which has ended every connection it found: one
    saved after it would be a key that nothing ends."""
    completion = _back_in_the_app(await _zotero_authorized(api), "zotero")["completion"]
    ASKED.clear()

    async with from_the_app.database.session() as deletion:
        departing = await deletion.get(User, student, with_for_update={"key_share": True})
        assert departing is not None
        departing.deleted_at = datetime.now(UTC)
        claiming = asyncio.create_task(_claim_zotero(api, completion))
        await until_waiting_on_a_lock(from_the_app.database)

    refused = await claiming
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert refused.json()["error"]["code"] == "account_deleted"
    assert await _connections(from_the_app) == []
    assert [(request.method, request.url.path) for request in ASKED] == [("DELETE", "/keys/z-key")]


async def test_connecting_zotero_again_revokes_the_key_it_replaces(
    api: httpx2.AsyncClient, student: uuid.UUID, from_the_app: WorkspaceRuntime
) -> None:
    await _connect_directly(from_the_app, student, ReferenceManagerVendor.ZOTERO)
    completion = _back_in_the_app(await _zotero_authorized(api), "zotero")["completion"]
    ASKED.clear()

    claimed = await _claim_zotero(api, completion)

    assert claimed.json() == {"status": "connected"}
    [connection] = await _connections(from_the_app)
    assert connections.open_tokens(BOX, connection).access_token == "z-key"
    assert [(request.method, request.url.path) for request in ASKED] == [
        ("DELETE", "/keys/the-z-key")
    ]


async def test_a_handle_is_claimed_only_for_its_own_vendor(
    api: httpx2.AsyncClient, student: uuid.UUID, from_the_app: WorkspaceRuntime
) -> None:
    completion = _back_in_the_app(await _zotero_authorized(api), "zotero")["completion"]

    for vendor in ("mendeley", "endnote"):
        wrong = await api.post(
            f"/v1/reference-managers/{vendor}/complete",
            json={"completion": completion},
            headers=bearer(TOKEN),
        )
        assert wrong.status_code == status.HTTP_404_NOT_FOUND
    malformed = await api.post(
        "/v1/reference-managers/zotero/complete",
        json={"completion": "not a handle"},
        headers=bearer(TOKEN),
    )
    assert malformed.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert await _connections(from_the_app) == []


async def test_mendeley_connects_twice_into_one_connection(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    from_the_app: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    for _ in range(2):
        started = await api.post("/v1/reference-managers/mendeley/connect", headers=bearer(TOKEN))
        callback = await api.get(
            "/v1/reference-managers/mendeley/callback",
            params={"code": "c-1", "state": _mendeley_state(started)},
        )
        query = _back_in_the_app(callback, "mendeley")
        assert query["result"] == "authorized"
        assert "m-access" not in callback.headers["location"]
        claimed = await api.post(
            "/v1/reference-managers/mendeley/complete",
            json={"completion": query["completion"]},
            headers=bearer(TOKEN),
        )
        assert claimed.json() == {"status": "connected"}

    [connection] = await _connections(from_the_app)
    opened = connections.open_tokens(BOX, connection)
    assert (opened.access_token, opened.refresh_token) == ("m-access", "m-refresh")
    assert connection.access_token.startswith(secretbox.PREFIX)
    # Mendeley's token lives an hour; the connection knows when, so the job refreshes in time.
    assert connection.token_expires_at is not None
    assert (
        timedelta(minutes=50)
        < connection.token_expires_at - datetime.now(UTC)
        <= timedelta(hours=1)
    )
    assert [name for name, _ in queue.jobs] == ["import_mendeley", "import_mendeley"]


@pytest.mark.parametrize(
    ("error", "reason"),
    [("access_denied", "denied"), (None, "denied"), ("server_error", "unavailable")],
)
async def test_a_mendeley_callback_without_a_code_says_why(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    from_the_app: WorkspaceRuntime,
    error: str | None,
    reason: str,
) -> None:
    started = await api.post("/v1/reference-managers/mendeley/connect", headers=bearer(TOKEN))
    params = {"state": _mendeley_state(started)}
    if error is not None:
        params["error"] = error

    callback = await api.get("/v1/reference-managers/mendeley/callback", params=params)

    assert _back_in_the_app(callback, "mendeley") == {"result": "failed", "reason": reason}
    assert await _connections(from_the_app) == []


@pytest.mark.parametrize("vendor", ["zotero", "mendeley"])
async def test_a_callback_for_a_flow_never_started_is_expired(
    api: httpx2.AsyncClient, student: uuid.UUID, from_the_app: WorkspaceRuntime, vendor: str
) -> None:
    for params in (
        {"state": "never-issued", "oauth_verifier": "v", "oauth_token": "t", "code": "c"},
        {"code": "c", "oauth_verifier": "v"},
    ):
        callback = await api.get(f"/v1/reference-managers/{vendor}/callback", params=params)
        assert _back_in_the_app(callback, vendor) == {"result": "failed", "reason": "expired"}
    assert await _connections(from_the_app) == []


async def test_a_vendor_failing_the_exchange_is_unavailable(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    from_the_app: WorkspaceRuntime,
) -> None:
    def down(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/oauth/request":
            return _vendors(request)
        return httpx2.Response(500)

    # The routes reach the vendor through the process's shared client (`runtime.http`).
    setattr(
        api_app.state,
        STATE_ATTRIBUTE,
        replace(from_the_app, http=httpx2.AsyncClient(transport=httpx2.MockTransport(down))),
    )
    started = await api.post("/v1/reference-managers/mendeley/connect", headers=bearer(TOKEN))
    mendeley_back = await api.get(
        "/v1/reference-managers/mendeley/callback",
        params={"code": "c", "state": _mendeley_state(started)},
    )
    zotero_back = await _zotero_authorized(api)

    assert _back_in_the_app(mendeley_back, "mendeley") == {
        "result": "failed",
        "reason": "unavailable",
    }
    assert _back_in_the_app(zotero_back, "zotero") == {"result": "failed", "reason": "unavailable"}
    assert await _connections(from_the_app) == []


async def test_without_an_app_origin_the_callbacks_answer_in_json(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    configured: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    """No `client_origin`: the callback answers the request itself, with the same handle, and the
    errors this route has always answered."""
    authorized = await _zotero_authorized(api)
    assert authorized.status_code == status.HTTP_200_OK, authorized.text
    body = authorized.json()
    assert body["status"] == "authorized"
    claimed = await api.post(
        "/v1/reference-managers/zotero/complete",
        json={"completion": body["completion"]},
        headers=bearer(TOKEN),
    )
    assert claimed.json() == {"status": "connected"}

    expired = await api.get(
        "/v1/reference-managers/mendeley/callback", params={"code": "c", "state": "never-issued"}
    )
    assert expired.status_code == status.HTTP_404_NOT_FOUND

    def down(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500)

    setattr(
        api_app.state,
        STATE_ATTRIBUTE,
        replace(configured, http=httpx2.AsyncClient(transport=httpx2.MockTransport(down))),
    )
    started = await api.post("/v1/reference-managers/mendeley/connect", headers=bearer(TOKEN))
    unavailable = await api.get(
        "/v1/reference-managers/mendeley/callback",
        params={"code": "c", "state": _mendeley_state(started)},
    )
    assert unavailable.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/v1/reference-managers/zotero/connect"),
        ("get", "/v1/reference-managers/zotero/callback?oauth_verifier=v&state=s"),
        ("post", "/v1/reference-managers/mendeley/connect"),
        ("get", "/v1/reference-managers/mendeley/callback?code=c&state=s"),
    ],
)
async def test_an_unconfigured_vendor_is_not_offered(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime, method: str, path: str
) -> None:
    response = await getattr(api, method)(path, headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_completing_without_an_encryption_key_is_not_offered(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    response = await api.post(
        "/v1/reference-managers/zotero/complete",
        json={"completion": "a" * 43},
        headers=bearer(TOKEN),
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_sync_dispatches_or_says_the_queue_is_unavailable(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    for vendor in (ReferenceManagerVendor.ZOTERO, ReferenceManagerVendor.MENDELEY):
        async with workspace.database.session() as session:
            await connections.save(
                session,
                BOX,
                user_id=student,
                vendor=vendor,
                tokens=connections.Tokens(access_token="at", access_token_secret="ats"),
            )
    queued = await api.post("/v1/reference-managers/zotero/sync", headers=bearer(TOKEN))
    assert (queued.status_code, queued.json()) == (202, {"status": "queued"})
    assert queue.jobs == [("import_zotero", (str(student),))]

    assert (
        await api.post("/v1/reference-managers/endnote/sync", headers=bearer(TOKEN))
    ).status_code == status.HTTP_404_NOT_FOUND

    for broken in (unreachable_broker(), None):
        setattr(api_app.state, STATE_ATTRIBUTE, replace(workspace, queue=broken))
        down = await api.post("/v1/reference-managers/mendeley/sync", headers=bearer(TOKEN))
        assert down.json() == {"status": "queue_unavailable"}


# ------------------------------------------------- availability, health, disconnection ---


async def _connect_directly(
    runtime: WorkspaceRuntime, user_id: uuid.UUID, vendor: ReferenceManagerVendor
) -> None:
    zotero = vendor is ReferenceManagerVendor.ZOTERO
    async with runtime.database.session() as session:
        await connections.save(
            session,
            BOX,
            user_id=user_id,
            vendor=vendor,
            tokens=connections.Tokens(
                access_token="the-z-key" if zotero else "m-at",
                access_token_secret="the-z-key" if zotero else None,
                refresh_token=None if zotero else "m-rt",
            ),
            external_account_id="4242" if zotero else None,
        )


async def test_the_list_shows_what_is_offered_and_how_each_connection_is_doing(
    api: httpx2.AsyncClient, student: uuid.UUID, configured: WorkspaceRuntime
) -> None:
    await _connect_directly(configured, student, ReferenceManagerVendor.ZOTERO)
    async with configured.database.session() as session:
        await connections.record_sync(
            session,
            student,
            ReferenceManagerVendor.ZOTERO,
            connections.SyncOutcome.OK,
            now=datetime.now(UTC),
            imported=5,
            skipped=2,
        )

    listed = await api.get("/v1/reference-managers", headers=bearer(TOKEN))

    assert listed.status_code == status.HTTP_200_OK, listed.text
    by_vendor = {entry["vendor"]: entry for entry in listed.json()}
    assert set(by_vendor) == {"zotero", "mendeley", "endnote"}
    zotero_entry = by_vendor["zotero"]
    assert zotero_entry["available"] is True
    assert zotero_entry["connection"]["status"] == "connected"
    assert zotero_entry["connection"]["last_sync_outcome"] == "ok"
    assert (
        zotero_entry["connection"]["last_sync_imported"],
        zotero_entry["connection"]["last_sync_skipped"],
    ) == (5, 2)
    assert by_vendor["mendeley"] == {
        "vendor": "mendeley",
        "available": True,
        "connection": None,
        "last_import": None,
    }
    assert by_vendor["zotero"]["last_import"] is None
    # A token, or anything derived from one, is never in the body.
    assert "the-z-key" not in listed.text
    assert secretbox.PREFIX not in listed.text


async def test_a_sync_that_stopped_at_the_entry_cap_says_so_and_only_to_its_own_account(
    api: httpx2.AsyncClient, student: uuid.UUID, configured: WorkspaceRuntime
) -> None:
    """§16.1: a sync runs on a worker, so its outcome — including one that stopped at the entry
    cap — is readable afterwards, and only for its own account."""
    other = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    async with configured.database.session() as session:
        session.add(other)
        await session.flush()
        other_id = other.id
    await _connect_directly(configured, student, ReferenceManagerVendor.ZOTERO)
    await _connect_directly(configured, other_id, ReferenceManagerVendor.MENDELEY)
    async with configured.database.session() as session:
        await connections.record_sync(
            session,
            student,
            ReferenceManagerVendor.ZOTERO,
            connections.SyncOutcome.TRUNCATED,
            now=datetime.now(UTC),
            imported=1,
            skipped=0,
        )
        await connections.record_sync(
            session,
            other_id,
            ReferenceManagerVendor.MENDELEY,
            connections.SyncOutcome.PROVIDER_ERROR,
            now=datetime.now(UTC),
        )

    listed = await api.get("/v1/reference-managers", headers=bearer(TOKEN))

    assert listed.status_code == status.HTTP_200_OK, listed.text
    by_vendor = {entry["vendor"]: entry for entry in listed.json()}
    zotero_connection = by_vendor["zotero"]["connection"]
    assert zotero_connection["last_sync_outcome"] == "truncated"
    assert zotero_connection["status"] == "connected"
    assert zotero_connection["last_sync_at"] is not None
    assert (
        zotero_connection["last_sync_imported"],
        zotero_connection["last_sync_skipped"],
    ) == (1, 0)
    # Another student's connection, and how its sync went, is theirs alone.
    assert by_vendor["mendeley"]["connection"] is None


async def test_a_vendor_the_deployment_cannot_protect_tokens_for_is_not_offered(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    configured: WorkspaceRuntime,
) -> None:
    """Credentials for the vendor but no encryption key: it is unavailable, and nothing is stored
    in the clear instead."""
    setattr(api_app.state, STATE_ATTRIBUTE, replace(configured, secrets=None))

    listed = await api.get("/v1/reference-managers", headers=bearer(TOKEN))
    started = [
        await api.post(f"/v1/reference-managers/{vendor}/connect", headers=bearer(TOKEN))
        for vendor in ("zotero", "mendeley")
    ]

    by_vendor = {entry["vendor"]: entry for entry in listed.json()}
    assert by_vendor["zotero"]["available"] is False
    assert by_vendor["mendeley"]["available"] is False
    assert [response.status_code for response in started] == [404, 404]
    assert await _connections(configured) == []


async def test_disconnecting_zotero_removes_the_grant_and_asks_zotero_to_end_it(
    api: httpx2.AsyncClient, student: uuid.UUID, configured: WorkspaceRuntime
) -> None:
    await _connect_directly(configured, student, ReferenceManagerVendor.ZOTERO)
    ASKED.clear()

    gone = await api.delete("/v1/reference-managers/zotero", headers=bearer(TOKEN))

    assert gone.json() == {"status": "disconnected", "revoked": True}
    assert await _connections(configured) == []
    assert [(request.method, request.url.path) for request in ASKED] == [
        ("DELETE", "/keys/the-z-key")
    ]


async def test_disconnecting_mendeley_says_the_vendor_could_not_be_asked_to_revoke(
    api: httpx2.AsyncClient, student: uuid.UUID, configured: WorkspaceRuntime
) -> None:
    """Mendeley documents no revocation endpoint. The honest answer is `revoked: false` — the
    student ends access at Mendeley themselves — not a revocation that never happened."""
    await _connect_directly(configured, student, ReferenceManagerVendor.MENDELEY)
    ASKED.clear()

    gone = await api.delete("/v1/reference-managers/mendeley", headers=bearer(TOKEN))

    assert gone.json() == {"status": "disconnected", "revoked": False}
    assert await _connections(configured) == []
    assert ASKED == []


async def test_disconnecting_what_is_not_connected_is_not_found(
    api: httpx2.AsyncClient, student: uuid.UUID, configured: WorkspaceRuntime
) -> None:
    for vendor in ("zotero", "mendeley", "endnote"):
        response = await api.delete(f"/v1/reference-managers/{vendor}", headers=bearer(TOKEN))
        assert response.status_code == status.HTTP_404_NOT_FOUND, vendor


async def test_disconnecting_never_touches_another_students_connection(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    configured: WorkspaceRuntime,
) -> None:
    other = await signed_in(api, identity, "someone-else")
    await _connect_directly(configured, other, ReferenceManagerVendor.ZOTERO)

    mine = await api.delete("/v1/reference-managers/zotero", headers=bearer(TOKEN))

    assert mine.status_code == status.HTTP_404_NOT_FOUND
    assert [row.user_id for row in await _connections(configured)] == [other]


async def test_a_connection_that_needs_the_student_says_so_instead_of_queueing_a_failure(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    configured: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    await _connect_directly(configured, student, ReferenceManagerVendor.MENDELEY)
    async with configured.database.session() as session:
        await connections.record_sync(
            session,
            student,
            ReferenceManagerVendor.MENDELEY,
            connections.SyncOutcome.UNAUTHORIZED,
            now=datetime.now(UTC),
        )

    synced = await api.post("/v1/reference-managers/mendeley/sync", headers=bearer(TOKEN))
    listed = await api.get("/v1/reference-managers", headers=bearer(TOKEN))

    assert synced.json() == {"status": "reauthorization_required"}
    assert queue.jobs == []
    mendeley_entry = next(entry for entry in listed.json() if entry["vendor"] == "mendeley")
    assert mendeley_entry["connection"]["status"] == "reauthorization_required"
    assert mendeley_entry["connection"]["last_sync_outcome"] == "unauthorized"


async def test_syncing_a_vendor_that_is_not_connected_is_not_found(
    api: httpx2.AsyncClient, student: uuid.UUID, configured: WorkspaceRuntime, queue: RecordingQueue
) -> None:
    response = await api.post("/v1/reference-managers/zotero/sync", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert queue.jobs == []


async def test_deleting_an_account_removes_its_reference_manager_connections(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    configured: WorkspaceRuntime,
) -> None:
    """A student who leaves has not left their Zotero key with us."""
    other = await signed_in(api, identity, "stays")
    await _connect_directly(configured, student, ReferenceManagerVendor.ZOTERO)
    await _connect_directly(configured, student, ReferenceManagerVendor.MENDELEY)
    await _connect_directly(configured, other, ReferenceManagerVendor.ZOTERO)

    deleted = await api.delete("/v1/me", headers=bearer(TOKEN))

    assert deleted.status_code == status.HTTP_204_NO_CONTENT, deleted.text
    assert [row.user_id for row in await _connections(configured)] == [other]


@pytest.mark.parametrize(
    ("age", "read_as"),
    [(timedelta(hours=1), ("pending", None)), (timedelta(days=2), ("failed", "import_failed"))],
)
def test_an_import_lost_with_its_worker_reads_as_failed_once_its_file_is_gone(
    age: timedelta, read_as: tuple[str, str | None]
) -> None:
    lost = ReferenceFileImport(
        id=uuid.uuid4(),
        filename="library.ris",
        status=ReferenceFileImportStatus.PENDING,
        created_at=datetime.now(UTC) - age,
    )

    view = routes._file_import_view(lost)

    assert (view.status, view.reason) == read_as


class TestAFileImport:
    async def test_is_dispatched_then_handed_an_upload_url(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        response = await api.post(
            "/v1/reference-managers/endnote/import",
            json={"filename": "library.ris", "bytes": 2048, "sha256": DIGEST.upper()},
            headers=bearer(TOKEN),
        )

        assert response.status_code == status.HTTP_201_CREATED, response.text
        assert response.json()["method"] == "PUT"
        [(name, (owner, filename, key, digest, *resume, import_id))] = queue.jobs
        assert (name, owner, filename) == ("import_reference_file", str(student), "library.ris")
        assert digest == DIGEST.casefold()
        assert [int(position) for position in resume] == [0, 0, 0]
        assert key.startswith("tmp/")
        uuid.UUID(key.removeprefix("tmp/"))
        # The import has a record from the moment it is opened, named in the response.
        assert response.json()["import_id"] == import_id
        read = await api.get(
            f"/v1/reference-managers/endnote/imports/{import_id}", headers=bearer(TOKEN)
        )
        assert read.status_code == status.HTTP_200_OK, read.text
        assert read.json() | {"created_at": None} == {
            "id": import_id,
            "filename": "library.ris",
            "status": "pending",
            "reason": None,
            "imported": None,
            "skipped": None,
            "created_at": None,
            "finished_at": None,
        }
        listed = await api.get("/v1/reference-managers", headers=bearer(TOKEN))
        [endnote] = [entry for entry in listed.json() if entry["vendor"] == "endnote"]
        assert endnote["last_import"]["id"] == import_id

    async def test_another_students_import_is_not_found(
        self,
        api: httpx2.AsyncClient,
        identity: StubIdentityProvider,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        opened = await api.post(
            "/v1/reference-managers/endnote/import",
            json={"filename": "library.ris", "bytes": 2048, "sha256": DIGEST},
            headers=bearer(TOKEN),
        )
        import_id = opened.json()["import_id"]
        await signed_in(api, identity, "someone-else")

        theirs = await api.get(
            f"/v1/reference-managers/endnote/imports/{import_id}", headers=bearer("someone-else")
        )
        nothing = await api.get(
            f"/v1/reference-managers/endnote/imports/{uuid.uuid4()}", headers=bearer(TOKEN)
        )
        listed = await api.get("/v1/reference-managers", headers=bearer("someone-else"))

        assert theirs.status_code == status.HTTP_404_NOT_FOUND
        assert nothing.status_code == status.HTTP_404_NOT_FOUND
        [endnote] = [entry for entry in listed.json() if entry["vendor"] == "endnote"]
        assert endnote["last_import"] is None

    async def test_two_uploads_of_one_file_are_never_given_one_object(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        """A key derived from the declared digest was shared by every student who declared it:
        the first import deleted the object under the second, and naming another student's digest
        let one write the bytes the other's job would import."""
        for _ in range(2):
            response = await api.post(
                "/v1/reference-managers/endnote/import",
                json={"filename": "library.ris", "bytes": 2048, "sha256": DIGEST},
                headers=bearer(TOKEN),
            )
            assert response.status_code == status.HTTP_201_CREATED, response.text

        [(_, first), (_, second)] = queue.jobs
        assert first[2] != second[2]
        assert DIGEST.casefold() not in first[2] + second[2]

    @pytest.mark.parametrize(
        "body",
        [
            {"filename": "l.ris", "bytes": 10, "sha256": "not-a-digest"},
            {"filename": "l.ris", "bytes": 0, "sha256": DIGEST},
            {"filename": "", "bytes": 10, "sha256": DIGEST},
        ],
        ids=["malformed-digest", "empty-file", "no-name"],
    )
    async def test_a_malformed_declaration_is_a_validation_error_not_a_500(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        body: dict[str, object],
    ) -> None:
        response = await api.post(
            "/v1/reference-managers/endnote/import", json=body, headers=bearer(TOKEN)
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_an_oversized_file_is_refused(
        self, api: httpx2.AsyncClient, student: uuid.UUID, stored: WorkspaceRuntime
    ) -> None:
        response = await api.post(
            "/v1/reference-managers/endnote/import",
            json={"filename": "l.ris", "bytes": 10**9, "sha256": DIGEST},
            headers=bearer(TOKEN),
        )
        assert response.json()["error"]["code"] == "attachment_too_large"

    async def test_without_storage_it_is_not_offered(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        response = await api.post(
            "/v1/reference-managers/endnote/import",
            json={"filename": "l.ris", "bytes": 10, "sha256": DIGEST},
            headers=bearer(TOKEN),
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    async def test_without_a_worker_no_upload_url_is_handed_out(
        self,
        api_app: FastAPI,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
    ) -> None:
        for broken in (unreachable_broker(), None):
            setattr(api_app.state, STATE_ATTRIBUTE, replace(stored, queue=broken))
            response = await api.post(
                "/v1/reference-managers/endnote/import",
                json={"filename": "l.ris", "bytes": 10, "sha256": DIGEST},
                headers=bearer(TOKEN),
            )
            assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
            assert "url" not in response.json()
        # An import nothing will ever run is not left behind as one that is waiting.
        async with stored.database.session() as session:
            assert (await session.execute(select(ReferenceFileImport))).scalars().all() == []
