"""A sync that survives an hour, and one that says so when it cannot (§16.1, §24.3).

**The defect.** Mendeley's access tokens last an hour. The connection stored one and never
refreshed it, so a sync a day later sent a dead token, failed five times in a worker log, and left
the student looking at "connected" and no new references. Here the vendor is a small in-process
Mendeley that behaves as its documentation says — a rotating refresh token honoured once, an access
token that lapses — so the properties asserted are the ones that matter: the token is refreshed
before it is used, once more if it is refused anyway, never twice at the same time, a grant that is
gone is reported rather than retried, and every outcome is left where the student can read it.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx2
import pytest
from arq.worker import Retry
from fastapi import FastAPI
from sqlalchemy import select

from eulen.accounts.models import User
from eulen.data.scheduling import DueWork
from eulen.security.secretbox import SecretBox
from eulen.workspace import jobs as workspace_jobs
from eulen.workspace.jobs import WorkspaceJobs
from eulen.workspace.models import (
    ReferenceImportRecord,
    ReferenceManagerConnection,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager import connections, mendeley, zotero
from eulen.workspace.reference_manager.connections import Tokens
from eulen.workspace.runtime import WorkspaceRuntime
from eulen.workspace.schedules import SWEEP_REFERENCE_CONNECTIONS
from tests.eulen.workspace.conftest import ctx, jobs_for
from tests.eulen.workspace.test_reference_import_jobs import MENDELEY_PAGE, ZOTERO_PAGE

BOX = SecretBox(keys={"k1": b"\x01" * 32}, primary="k1")
MENDELEY_VENDOR = ReferenceManagerVendor.MENDELEY
ZOTERO_VENDOR = ReferenceManagerVendor.ZOTERO


class FakeMendeley:
    """Mendeley as documented: one-hour access tokens, a rotating refresh token honoured once."""

    def __init__(
        self,
        *,
        valid_access: str | None = "at-1",
        refresh: str = "rt-1",
        rotate: bool = True,
        documents: int = 200,
    ) -> None:
        self.valid_access = valid_access
        self.refresh = refresh
        self.rotate = rotate
        self.documents = documents
        self.refreshes = 0
        self.document_calls = 0
        self.calls = 0

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.calls += 1
        if request.url.path == "/oauth/token":
            body = parse_qs(request.content.decode())
            assert body["grant_type"] == ["refresh_token"]
            if body["refresh_token"] != [self.refresh]:
                return httpx2.Response(400, json={"error": "invalid_grant"})
            self.refreshes += 1
            self.valid_access = f"at-{self.refreshes + 1}"
            answer: dict[str, Any] = {"access_token": self.valid_access, "expires_in": 3600}
            if self.rotate:
                self.refresh = f"rt-{self.refreshes + 1}"
                answer["refresh_token"] = self.refresh
            return httpx2.Response(200, json=answer)
        if request.url.path == "/documents":
            self.document_calls += 1
            if self.documents != 200:
                return httpx2.Response(self.documents, headers={"retry-after": "120"})
            if request.headers["authorization"] != f"Bearer {self.valid_access}":
                return httpx2.Response(401)
            return httpx2.Response(200, json=MENDELEY_PAGE)
        return httpx2.Response(404)


@pytest.fixture
async def owner(workspace: WorkspaceRuntime) -> uuid.UUID:
    async with workspace.database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


def _jobs(
    api_app: FastAPI, runtime: WorkspaceRuntime, vendor: Any, **overrides: Any
) -> WorkspaceJobs:
    configured: dict[str, Any] = {
        "http": httpx2.AsyncClient(transport=httpx2.MockTransport(vendor)),
        "secrets": BOX,
        "mendeley_client_id": "m-id",
        "mendeley_client_secret": "m-secret",
        "mendeley_redirect_uri": "https://eulen.test/v1/reference-managers/mendeley/callback",
        "zotero_client_id": "z-id",
        "zotero_client_secret": "z-secret",
    }
    configured.update(overrides)
    return replace(jobs_for(api_app, runtime), **configured)


async def _connect_mendeley(
    runtime: WorkspaceRuntime,
    owner: uuid.UUID,
    *,
    access: str = "at-1",
    refresh: str = "rt-1",
    expires_in: timedelta = timedelta(minutes=30),
) -> None:
    async with runtime.database.session() as session:
        await connections.save(
            session,
            BOX,
            user_id=owner,
            vendor=MENDELEY_VENDOR,
            tokens=Tokens(access_token=access, refresh_token=refresh),
            expires_at=datetime.now(UTC) + expires_in,
        )


async def _connect_zotero(runtime: WorkspaceRuntime, owner: uuid.UUID) -> None:
    async with runtime.database.session() as session:
        await connections.save(
            session,
            BOX,
            user_id=owner,
            vendor=ZOTERO_VENDOR,
            tokens=Tokens(access_token="z-key", access_token_secret="z-key"),
            external_account_id="4242",
        )


async def _connection(
    runtime: WorkspaceRuntime, owner: uuid.UUID, vendor: ReferenceManagerVendor
) -> tuple[ReferenceManagerConnection, Tokens]:
    async with runtime.database.session() as session:
        loaded = await connections.load(session, BOX, owner, vendor)
        assert loaded is not None
        session.expunge_all()
        return loaded


# ---------------------------------------------------------------------- Mendeley ---


async def test_a_token_that_has_lapsed_is_refreshed_before_the_sync_and_the_new_one_kept(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """The defect, directly: an hour on, the stored token is dead."""
    mendeley_api = FakeMendeley(valid_access=None)
    await _connect_mendeley(workspace, owner, expires_in=timedelta(minutes=-5))

    result = await workspace_jobs.import_mendeley(
        ctx(_jobs(api_app, workspace, mendeley_api)), str(owner)
    )

    assert result == "imported=1 skipped=0"
    assert mendeley_api.refreshes == 1
    connection, tokens = await _connection(workspace, owner, MENDELEY_VENDOR)
    assert (tokens.access_token, tokens.refresh_token) == ("at-2", "rt-2")  # the rotated one kept
    assert connection.token_expires_at is not None
    assert connection.token_expires_at > datetime.now(UTC) + timedelta(minutes=50)
    assert (connection.status, connection.last_sync_outcome) == ("connected", "ok")
    assert (connection.last_sync_imported, connection.last_sync_skipped) == (1, 0)


async def test_a_token_that_is_still_good_is_not_refreshed(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    mendeley_api = FakeMendeley()
    await _connect_mendeley(workspace, owner)

    await workspace_jobs.import_mendeley(ctx(_jobs(api_app, workspace, mendeley_api)), str(owner))

    assert mendeley_api.refreshes == 0


async def test_a_token_mendeley_refuses_despite_its_expiry_is_refreshed_once_and_retried(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """Revoked, or clock skew: the expiry says good and Mendeley says no."""
    mendeley_api = FakeMendeley(valid_access="something-else")
    await _connect_mendeley(workspace, owner)

    result = await workspace_jobs.import_mendeley(
        ctx(_jobs(api_app, workspace, mendeley_api)), str(owner)
    )

    assert result == "imported=1 skipped=0"
    assert mendeley_api.refreshes == 1
    assert mendeley_api.document_calls == 2


async def test_a_refresh_token_mendeley_refuses_is_reported_to_the_student_not_retried(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    mendeley_api = FakeMendeley(refresh="a-different-one")
    await _connect_mendeley(workspace, owner, expires_in=timedelta(minutes=-5))
    jobs = _jobs(api_app, workspace, mendeley_api)

    result = await workspace_jobs.import_mendeley(ctx(jobs), str(owner))

    assert result == "reauthorization_required"  # returned, not raised: arq must not retry it
    connection, _ = await _connection(workspace, owner, MENDELEY_VENDOR)
    assert (connection.status, connection.last_sync_outcome) == (
        "reauthorization_required",
        "unauthorized",
    )
    # And it stays that way without asking Mendeley again.
    calls = mendeley_api.calls
    assert await workspace_jobs.import_mendeley(ctx(jobs), str(owner)) == "reauthorization_required"
    assert mendeley_api.calls == calls


async def test_a_freshly_refreshed_token_that_is_refused_too_means_the_grant_is_gone(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """Refused, refreshed once, refused again: nothing more this backend can do."""

    class Stubborn(FakeMendeley):
        def __call__(self, request: httpx2.Request) -> httpx2.Response:
            response = super().__call__(request)
            if request.url.path == "/oauth/token" and response.status_code == 200:
                self.valid_access = "never-issued"  # whatever it issues is refused at /documents
            return response

    stubborn = Stubborn(valid_access="never-issued")
    await _connect_mendeley(workspace, owner)

    result = await workspace_jobs.import_mendeley(
        ctx(_jobs(api_app, workspace, stubborn)), str(owner)
    )

    assert result == "reauthorization_required"
    assert stubborn.refreshes == 1
    assert stubborn.document_calls == 2


async def test_a_failing_mendeley_is_retried_and_leaves_its_outcome(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    mendeley_api = FakeMendeley(documents=500)
    await _connect_mendeley(workspace, owner)

    with pytest.raises(mendeley.MendeleyError):
        await workspace_jobs.import_mendeley(
            ctx(_jobs(api_app, workspace, mendeley_api)), str(owner)
        )

    connection, _ = await _connection(workspace, owner, MENDELEY_VENDOR)
    assert connection.last_sync_outcome == "provider_error"
    assert connection.status == "connected"  # transient: nothing the student must do


async def test_a_rate_limited_mendeley_defers_the_sync_by_what_it_asked(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    mendeley_api = FakeMendeley(documents=429)
    await _connect_mendeley(workspace, owner)
    jobs = _jobs(api_app, workspace, mendeley_api)

    with pytest.raises(Retry) as deferred:
        await workspace_jobs.import_mendeley(ctx(jobs), str(owner))
    with pytest.raises(mendeley.MendeleyRateLimitedError):
        await workspace_jobs.import_mendeley(ctx(jobs, attempt=jobs.max_tries), str(owner))

    assert deferred.value.defer_score == 120_000
    connection, _ = await _connection(workspace, owner, MENDELEY_VENDOR)
    assert connection.last_sync_outcome == "rate_limited"


async def test_two_syncs_at_once_refresh_one_token_once(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """Mendeley honours a rotating refresh token once. Two jobs that each refreshed would present
    the same one twice and the second would be refused as if the grant were gone; the row lock
    makes the second find the first's fresh token instead."""
    mendeley_api = FakeMendeley(valid_access=None)
    await _connect_mendeley(workspace, owner, expires_in=timedelta(minutes=-5))
    jobs = _jobs(api_app, workspace, mendeley_api)

    results = await asyncio.gather(
        workspace_jobs.import_mendeley(ctx(jobs), str(owner)),
        workspace_jobs.import_mendeley(ctx(jobs), str(owner)),
    )

    assert "reauthorization_required" not in results
    assert mendeley_api.refreshes == 1
    connection, _ = await _connection(workspace, owner, MENDELEY_VENDOR)
    assert connection.status == "connected"
    # And the two imports took turns: the second found the first's rows instead of writing its own.
    assert sorted(results) == ["imported=0 skipped=1", "imported=1 skipped=0"]
    async with workspace.database.session() as session:
        records = (await session.execute(select(ReferenceImportRecord.id))).scalars().all()
    assert len(records) == 1


async def test_a_mendeley_that_does_not_rotate_keeps_the_refresh_token(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    mendeley_api = FakeMendeley(valid_access=None, rotate=False)
    await _connect_mendeley(workspace, owner, expires_in=timedelta(minutes=-5))

    await workspace_jobs.import_mendeley(ctx(_jobs(api_app, workspace, mendeley_api)), str(owner))

    _, tokens = await _connection(workspace, owner, MENDELEY_VENDOR)
    assert tokens.refresh_token == "rt-1"


async def test_a_process_with_no_key_does_not_pretend_the_grant_has_lapsed(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """A deployment fact is not the student's to fix, and must not tell them to reconnect."""
    mendeley_api = FakeMendeley()
    await _connect_mendeley(workspace, owner)
    jobs = _jobs(api_app, workspace, mendeley_api, secrets=None)

    assert await workspace_jobs.import_mendeley(ctx(jobs), str(owner)) == "not_configured"

    connection, _ = await _connection(workspace, owner, MENDELEY_VENDOR)
    assert connection.status == "connected"
    assert mendeley_api.calls == 0


async def test_a_token_sealed_under_a_key_this_process_lacks_is_unreadable_not_lapsed(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    await _connect_mendeley(workspace, owner)
    other = SecretBox(keys={"other": b"\x02" * 32}, primary="other")
    jobs = _jobs(api_app, workspace, FakeMendeley(), secrets=other)

    assert await workspace_jobs.import_mendeley(ctx(jobs), str(owner)) == "tokens_unreadable"

    # Left connected — a deployment fact, not a lapsed grant — and no longer silent: the outcome
    # is recorded, where it used to keep the last good one for ever.
    connection, _ = await _connection(workspace, owner, MENDELEY_VENDOR)
    assert connection.status == "connected"
    assert connection.last_sync_outcome == "tokens_unreadable"


# ------------------------------------------------------------------------ Zotero ---


def _zotero(status: int = 200) -> Any:
    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "api.zotero.org"
        return httpx2.Response(status, json=ZOTERO_PAGE if status == 200 else {})

    return respond


async def test_a_zotero_sync_records_what_it_wrote(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    await _connect_zotero(workspace, owner)
    jobs = _jobs(api_app, workspace, _zotero())

    await workspace_jobs.import_zotero(ctx(jobs), str(owner))
    await workspace_jobs.import_zotero(ctx(jobs), str(owner))

    connection, _ = await _connection(workspace, owner, ZOTERO_VENDOR)
    assert connection.last_sync_outcome == "ok"
    assert (connection.last_sync_imported, connection.last_sync_skipped) == (0, 2)


@pytest.mark.parametrize("refused", [401, 403])
async def test_a_key_zotero_refuses_is_reported_not_retried(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID, refused: int
) -> None:
    await _connect_zotero(workspace, owner)

    result = await workspace_jobs.import_zotero(
        ctx(_jobs(api_app, workspace, _zotero(refused))), str(owner)
    )

    assert result == "reauthorization_required"
    connection, _ = await _connection(workspace, owner, ZOTERO_VENDOR)
    assert (connection.status, connection.last_sync_outcome) == (
        "reauthorization_required",
        "unauthorized",
    )


async def test_a_refusal_of_a_key_replaced_meanwhile_is_not_held_against_the_new_one(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """Connecting again revokes the old key, and a sync still reading with it is then refused."""
    await _connect_zotero(workspace, owner)

    async def replaced(_request: httpx2.Request) -> httpx2.Response:
        await _connect_zotero(workspace, owner)
        return httpx2.Response(403)

    await workspace_jobs.import_zotero(ctx(_jobs(api_app, workspace, replaced)), str(owner))

    connection, _ = await _connection(workspace, owner, ZOTERO_VENDOR)
    assert (connection.status, connection.last_sync_outcome) == ("connected", None)


async def test_a_failing_zotero_is_retried_and_leaves_its_outcome(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    await _connect_zotero(workspace, owner)

    with pytest.raises(zotero.ZoteroError, match="failed: 500"):
        await workspace_jobs.import_zotero(ctx(_jobs(api_app, workspace, _zotero(500))), str(owner))

    connection, _ = await _connection(workspace, owner, ZOTERO_VENDOR)
    assert connection.last_sync_outcome == "provider_error"


# ------------------------------------------------- connections of deleted accounts ---


async def test_the_sweep_ends_connections_of_deleted_accounts_and_only_those(
    api_app: FastAPI, workspace: WorkspaceRuntime
) -> None:
    async with workspace.database.session() as session:
        gone = User(email=f"{uuid.uuid4().hex}@example.edu.jo", deleted_at=datetime.now(UTC))
        stays = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add_all([gone, stays])
        await session.flush()
        gone_id, stays_id = gone.id, stays.id
    await _connect_zotero(workspace, gone_id)
    await _connect_mendeley(workspace, gone_id)
    await _connect_zotero(workspace, stays_id)
    revoked: list[httpx2.Request] = []

    def vendor(request: httpx2.Request) -> httpx2.Response:
        revoked.append(request)
        return httpx2.Response(204)

    context = ctx(_jobs(api_app, workspace, vendor))

    assert await workspace_jobs.sweep_reference_connections(context) == 2
    assert await workspace_jobs.sweep_reference_connections(context) == 0

    async with workspace.database.session() as session:
        left = (await session.execute(select(ReferenceManagerConnection.user_id))).scalars().all()
        scheduled = (
            (
                await session.execute(
                    select(DueWork).where(DueWork.kind == SWEEP_REFERENCE_CONNECTIONS)
                )
            )
            .scalars()
            .all()
        )
    assert list(left) == [stays_id]
    assert [(request.method, request.url.path) for request in revoked] == [
        ("DELETE", "/keys/z-key")
    ]
    assert len(scheduled) == 1
