"""§16.1's reference-manager routes over the wire: connecting, syncing, and a file import.

The OAuth legs run for real — the state cookie, the Redis-held state, the signed Zotero
request and the Mendeley code exchange — against the vendors' own endpoints answered
in-process with their documented response shapes (§29.3). The connection row, the import
dispatch and every refusal are the application's own.
"""

from __future__ import annotations

import types
import uuid
from dataclasses import dataclass, replace
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.workspace import reference_manager_router as routes
from eulen.workspace.models import ReferenceManagerConnection, ReferenceManagerVendor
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
def configured(
    api_app: FastAPI, workspace: WorkspaceRuntime, monkeypatch: pytest.MonkeyPatch
) -> WorkspaceRuntime:
    runtime = replace(
        workspace,
        zotero_client_id="z-id",
        zotero_client_secret="z-secret",
        zotero_redirect_uri="https://eulen.test/v1/reference-managers/zotero/callback",
        mendeley_client_id="m-id",
        mendeley_client_secret="m-secret",
        mendeley_redirect_uri="https://eulen.test/v1/reference-managers/mendeley/callback",
    )
    setattr(api_app.state, STATE_ATTRIBUTE, runtime)
    vendor = types.SimpleNamespace(
        AsyncClient=lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(_vendors))
    )
    monkeypatch.setattr(routes, "httpx2", vendor)
    return runtime


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in(api, identity, TOKEN)


async def _connections(runtime: WorkspaceRuntime) -> list[ReferenceManagerConnection]:
    async with runtime.database.session() as session:
        return list((await session.execute(select(ReferenceManagerConnection))).scalars())


@dataclass(frozen=True, slots=True)
class StoredCredentials:
    """One stored connection: the row as the database holds it, and as the key reads it back.

    Both halves matter. The stored value is what an attacker with a dump would see and must be
    ciphertext; the plaintext is what the row *means* and must be the grant the vendor issued.
    """

    vendor: ReferenceManagerVendor
    access_token: str
    refresh_token: str | None
    external_account_id: str | None
    plaintext_access_token: str
    plaintext_refresh_token: str | None


async def _stored_credentials(
    runtime: WorkspaceRuntime, vendor: ReferenceManagerVendor
) -> StoredCredentials:
    async with runtime.database.session() as session:
        row = (
            (
                await session.execute(
                    select(ReferenceManagerConnection).where(
                        ReferenceManagerConnection.vendor == vendor
                    )
                )
            )
            .scalars()
            .one()
        )
    assert runtime.secrets is not None
    return StoredCredentials(
        vendor=row.vendor,
        access_token=row.access_token,
        refresh_token=row.refresh_token,
        external_account_id=row.external_account_id,
        plaintext_access_token=runtime.secrets.decrypt(row.access_token),
        plaintext_refresh_token=(
            runtime.secrets.decrypt(row.refresh_token) if row.refresh_token is not None else None
        ),
    )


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
    row = await _stored_credentials(configured, ReferenceManagerVendor.ZOTERO)
    assert row.vendor is ReferenceManagerVendor.ZOTERO
    # §21.6: what is stored is ciphertext, and the only thing that reads a usable token back
    # out of it is the key the callback wrote it with.
    assert row.access_token.startswith("v1:")
    assert "acc-token" not in row.access_token
    assert (row.plaintext_access_token, row.external_account_id) == ("acc-token", "4242")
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

    row = await _stored_credentials(configured, ReferenceManagerVendor.MENDELEY)
    assert row.access_token.startswith("v1:") and row.refresh_token is not None
    assert row.refresh_token.startswith("v1:")
    assert (row.plaintext_access_token, row.plaintext_refresh_token) == ("m-access", "m-refresh")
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


class TestDisconnecting:
    """§21.6: removing a connection destroys the only copy of the credential it holds.

    The imported entries stay — they are the student's Library content now (§16.1), and
    disconnecting ends Eulen's ability to read *more* of the vendor's library rather than the
    student's ownership of what was already imported.
    """

    async def test_removes_the_stored_grant_and_is_idempotent(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        configured: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        started = await api.post("/v1/reference-managers/zotero/connect", headers=bearer(TOKEN))
        state = _state(started, routes._ZOTERO_STATE_COOKIE)
        await api.get(
            "/v1/reference-managers/zotero/callback",
            params={"oauth_verifier": "verifier-1", "state": state},
            headers={"Cookie": f"{routes._ZOTERO_STATE_COOKIE}={state}"},
        )
        assert await _connections(configured) != []

        first = await api.delete("/v1/reference-managers/zotero", headers=bearer(TOKEN))
        second = await api.delete("/v1/reference-managers/zotero", headers=bearer(TOKEN))

        assert first.status_code == status.HTTP_204_NO_CONTENT
        assert second.status_code == status.HTTP_204_NO_CONTENT
        assert await _connections(configured) == []

    async def test_endnote_has_no_connection_to_remove(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        """Its import is a file, so there is nothing to disconnect — the same answer its sync
        gives."""
        response = await api.delete("/v1/reference-managers/endnote", headers=bearer(TOKEN))

        assert response.status_code == status.HTTP_404_NOT_FOUND

    async def test_one_students_disconnect_leaves_another_students_grant_alone(
        self,
        api: httpx2.AsyncClient,
        identity: StubIdentityProvider,
        student: uuid.UUID,
        configured: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        for token in (TOKEN, "someone-else"):
            await signed_in(api, identity, token)
            started = await api.post("/v1/reference-managers/zotero/connect", headers=bearer(token))
            state = _state(started, routes._ZOTERO_STATE_COOKIE)
            await api.get(
                "/v1/reference-managers/zotero/callback",
                params={"oauth_verifier": "verifier-1", "state": state},
                headers={"Cookie": f"{routes._ZOTERO_STATE_COOKIE}={state}"},
            )

        await signed_in(api, identity, TOKEN)
        await api.delete("/v1/reference-managers/zotero", headers=bearer(TOKEN))

        assert len(await _connections(configured)) == 1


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
