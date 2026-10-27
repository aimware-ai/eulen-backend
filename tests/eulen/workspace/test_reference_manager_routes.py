"""§16.1's reference-manager routes over the wire: connecting, syncing, and a file import.

The OAuth legs run for real — the state cookie, the Redis-held state, the signed Zotero
request and the Mendeley code exchange — against the vendors' own endpoints answered
in-process with their documented response shapes (§29.3). The connection row, the import
dispatch and every refusal are the application's own.
"""

from __future__ import annotations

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
from eulen.workspace.models import ReferenceManagerConnection, ReferenceManagerVendor
from eulen.workspace.reference_manager import connections
from eulen.workspace.runtime import STATE_ATTRIBUTE, WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer, unreachable_broker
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
    if request.url.host == "www.zotero.org" and request.url.path == "/oauth/access_token":
        assert "oauth_verifier=verifier-1" in str(request.url)
        return httpx2.Response(
            200,
            text="oauth_token=acc-token&oauth_token_secret=acc-secret&userID=4242&username=s",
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


def _state(response: httpx2.Response, cookie: str) -> str:
    """The state the route set, read from its `Set-Cookie` (the cookie is `Secure`, so the
    test client over plain HTTP does not replay it by itself)."""
    header = next(value for key, value in response.headers.multi_items() if key == "set-cookie")
    assert header.startswith(f"{cookie}=")
    assert "HttpOnly" in header and "Secure" in header
    return header.split(";", 1)[0].split("=", 1)[1]


async def test_zotero_connects_and_its_first_import_is_dispatched(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    configured: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    started = await api.post("/v1/reference-managers/zotero/connect", headers=bearer(TOKEN))

    assert started.status_code == status.HTTP_200_OK, started.text
    state = _state(started, routes._ZOTERO_STATE_COOKIE)
    authorize = urlsplit(started.json()["authorize_url"])
    assert parse_qs(authorize.query) == {"oauth_token": ["req-token"], "state": [state]}
    # The request-token secret waits in Redis sealed, never as the vendor sent it.
    waiting = await configured.oauth_state.get("zotero-request-token", state)
    assert waiting is not None and waiting.startswith(secretbox.PREFIX)
    assert "req-secret" not in waiting

    callback = await api.get(
        "/v1/reference-managers/zotero/callback",
        params={"oauth_verifier": "verifier-1", "state": state},
        headers={"Cookie": f"{routes._ZOTERO_STATE_COOKIE}={state}"},
    )

    assert callback.json() == {"status": "connected"}
    [connection] = await _connections(configured)
    assert connection.vendor is ReferenceManagerVendor.ZOTERO
    assert connection.external_account_id == "4242"
    # Stored encrypted: the column holds an envelope, and only the service can open it.
    assert connection.access_token.startswith(secretbox.PREFIX)
    assert "acc-token" not in connection.access_token
    assert connection.access_token_secret is not None
    assert "acc-secret" not in connection.access_token_secret
    opened = connections.open_tokens(BOX, connection)
    assert (opened.access_token, opened.access_token_secret) == ("acc-token", "acc-secret")
    assert queue.jobs == [("import_zotero", (str(student),))]

    # The state is single-use: replaying the callback finds nothing.
    replayed = await api.get(
        "/v1/reference-managers/zotero/callback",
        params={"oauth_verifier": "verifier-1", "state": state},
        headers={"Cookie": f"{routes._ZOTERO_STATE_COOKIE}={state}"},
    )
    assert replayed.status_code == status.HTTP_404_NOT_FOUND


async def test_a_request_token_sealed_for_another_state_is_refused(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    configured: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    started = await api.post("/v1/reference-managers/zotero/connect", headers=bearer(TOKEN))
    state = _state(started, routes._ZOTERO_STATE_COOKIE)
    # The same envelope, moved under a different state: it opens for nothing but its own.
    moved = BOX.seal("req-token:req-secret", context="zotero-request-token:another-state")
    await configured.oauth_state.set(
        "zotero-request-token", state, value=moved, ttl=timedelta(seconds=60)
    )

    callback = await api.get(
        "/v1/reference-managers/zotero/callback",
        params={"oauth_verifier": "verifier-1", "state": state},
        headers={"Cookie": f"{routes._ZOTERO_STATE_COOKIE}={state}"},
    )

    assert callback.status_code == status.HTTP_404_NOT_FOUND
    assert await _connections(configured) == []
    assert queue.jobs == []


async def test_mendeley_connects_twice_into_one_connection(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    configured: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    for _ in range(2):
        started = await api.post("/v1/reference-managers/mendeley/connect", headers=bearer(TOKEN))
        state = _state(started, routes._MENDELEY_STATE_COOKIE)
        assert f"state={state}" in started.json()["authorize_url"]
        callback = await api.get(
            "/v1/reference-managers/mendeley/callback",
            params={"code": "c-1", "state": state},
            headers={"Cookie": f"{routes._MENDELEY_STATE_COOKIE}={state}"},
        )
        assert callback.json() == {"status": "connected"}

    [connection] = await _connections(configured)
    opened = connections.open_tokens(BOX, connection)
    assert (opened.access_token, opened.refresh_token) == ("m-access", "m-refresh")
    assert connection.access_token.startswith(secretbox.PREFIX)
    assert connection.refresh_token is not None and connection.refresh_token.startswith(
        secretbox.PREFIX
    )
    # Mendeley's token lives an hour; the connection knows when, so the job refreshes in time.
    assert connection.token_expires_at is not None
    assert (
        timedelta(minutes=50)
        < connection.token_expires_at - datetime.now(UTC)
        <= timedelta(hours=1)
    )
    assert [name for name, _ in queue.jobs] == ["import_mendeley", "import_mendeley"]


@pytest.mark.parametrize("vendor", ["zotero", "mendeley"])
async def test_a_callback_without_its_cookie_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID, configured: WorkspaceRuntime, vendor: str
) -> None:
    started = await api.post(f"/v1/reference-managers/{vendor}/connect", headers=bearer(TOKEN))
    cookie = routes._ZOTERO_STATE_COOKIE if vendor == "zotero" else routes._MENDELEY_STATE_COOKIE
    state = _state(started, cookie)
    params = {"state": state, "oauth_verifier": "v", "code": "c"}

    forged = await api.get(
        f"/v1/reference-managers/{vendor}/callback",
        params=params,
        headers={"Cookie": f"{cookie}=someone-elses-state"},
    )
    unknown = await api.get(
        f"/v1/reference-managers/{vendor}/callback",
        params={**params, "state": "never-issued"},
        headers={"Cookie": f"{cookie}=never-issued"},
    )

    assert forged.status_code == status.HTTP_404_NOT_FOUND
    assert unknown.status_code == status.HTTP_404_NOT_FOUND
    assert await _connections(configured) == []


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
                access_token_secret="the-z-secret" if zotero else None,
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
    assert by_vendor["mendeley"] == {"vendor": "mendeley", "available": True, "connection": None}
    # A token, or anything derived from one, is never in the body.
    assert "the-z-key" not in listed.text and "the-z-secret" not in listed.text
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


async def test_a_vendor_failing_during_authorization_is_unavailable_not_a_500(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    configured: WorkspaceRuntime,
) -> None:
    def down(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500)

    # The routes reach the vendor through the process's shared client (`runtime.http`).
    setattr(
        api_app.state,
        STATE_ATTRIBUTE,
        replace(configured, http=httpx2.AsyncClient(transport=httpx2.MockTransport(down))),
    )
    started = await api.post("/v1/reference-managers/mendeley/connect", headers=bearer(TOKEN))
    state = _state(started, routes._MENDELEY_STATE_COOKIE)

    callback = await api.get(
        "/v1/reference-managers/mendeley/callback",
        params={"code": "c", "state": state},
        headers={"Cookie": f"{routes._MENDELEY_STATE_COOKIE}={state}"},
    )

    assert callback.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert await _connections(configured) == []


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
        [(name, (owner, filename, key, digest))] = queue.jobs
        assert (name, owner, filename) == ("import_reference_file", str(student), "library.ris")
        assert digest == DIGEST.casefold()
        assert key.startswith("tmp/")
        uuid.UUID(key.removeprefix("tmp/"))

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
