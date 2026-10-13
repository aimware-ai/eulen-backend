"""§16.1's reference-manager routes over the wire: connecting, syncing, and a file import.

The OAuth legs run for real — the state cookie, the Redis-held state, the signed Zotero
request and the Mendeley code exchange — against the vendors' own endpoints answered
in-process with their documented response shapes (§29.3). The connection row, the import
dispatch and every refusal are the application's own.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.models import User
from eulen.workspace import reference_manager_router as routes
from eulen.workspace.models import (
    ReferenceManagerConnection,
    ReferenceManagerVendor,
    ReferenceSyncStatus,
)
from eulen.workspace.runtime import STATE_ATTRIBUTE, WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer, unreachable_broker
from tests.eulen.agent.conftest import RecordingQueue, signed_in

TOKEN = "reference-student"
DIGEST = "ab" * 32


def _vendors(request: httpx2.Request) -> httpx2.Response:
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
    runtime = replace(
        workspace,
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

    callback = await api.get(
        "/v1/reference-managers/zotero/callback",
        params={"oauth_verifier": "verifier-1", "state": state},
        headers={"Cookie": f"{routes._ZOTERO_STATE_COOKIE}={state}"},
    )

    assert callback.json() == {"status": "connected"}
    [connection] = await _connections(configured)
    assert connection.vendor is ReferenceManagerVendor.ZOTERO
    assert (connection.access_token, connection.external_account_id) == ("acc-token", "4242")
    assert queue.jobs == [("import_zotero", (str(student),))]

    # The state is single-use: replaying the callback finds nothing.
    replayed = await api.get(
        "/v1/reference-managers/zotero/callback",
        params={"oauth_verifier": "verifier-1", "state": state},
        headers={"Cookie": f"{routes._ZOTERO_STATE_COOKIE}={state}"},
    )
    assert replayed.status_code == status.HTTP_404_NOT_FOUND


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
    assert (connection.access_token, connection.refresh_token) == ("m-access", "m-refresh")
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


async def test_the_sync_status_surface_reports_the_last_run(
    api: httpx2.AsyncClient, student: uuid.UUID, configured: WorkspaceRuntime
) -> None:
    """§16.1: a sync runs on a worker, so its outcome — including one that stopped at the entry
    cap — is readable afterwards, and only for its own account."""
    other = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    async with configured.database.session() as session:
        session.add(other)
        await session.flush()
        other_id = other.id
        session.add(
            ReferenceManagerConnection(
                id=uuid.uuid4(),
                user_id=student,
                vendor=ReferenceManagerVendor.ZOTERO,
                access_token="z-access",
                access_token_secret="z-secret",
                external_account_id="4242",
                last_status=ReferenceSyncStatus.TRUNCATED,
                last_imported=1,
                last_skipped=0,
                last_synced_at=datetime.now(UTC),
            )
        )
        session.add(
            ReferenceManagerConnection(
                id=uuid.uuid4(),
                user_id=other_id,
                vendor=ReferenceManagerVendor.MENDELEY,
                access_token="m-access",
                last_status=ReferenceSyncStatus.FAILED,
                last_error="the Mendeley API could not be reached, or the token has expired",
            )
        )

    listed = await api.get("/v1/reference-managers", headers=bearer(TOKEN))

    assert listed.status_code == status.HTTP_200_OK, listed.text
    (entry,) = listed.json()
    assert entry["vendor"] == "zotero"
    assert entry["last_status"] == ReferenceSyncStatus.TRUNCATED.value
    assert entry["last_imported"] == 1
    assert entry["last_skipped"] == 0
    assert entry["last_synced_at"] is not None
    assert entry["last_error"] is None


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
        [(name, (owner, filename, key))] = queue.jobs
        assert (name, owner, filename) == ("import_reference_file", str(student), "library.ris")
        assert key.endswith(DIGEST)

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
