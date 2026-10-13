"""§16.1's reference imports on the worker: Zotero, Mendeley and an EndNote file.

The jobs run with the collaborators `eulen/worker.py` assembles; the vendors answer from
recorded pages in their own shapes (§29.3), and the EndNote file lands in the real private
bucket. What is held: a connected account imports and deduplicates, an unconnected or
unconfigured one imports nothing and says why, and an EndNote upload that has not arrived is
retried until its last attempt, which records the fact instead.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from eulen.accounts.models import User
from eulen.data.objects import StoragePrefix, content_addressed_key, sha256_digest
from eulen.workspace import jobs as workspace_jobs
from eulen.workspace.jobs import WorkspaceJobs
from eulen.workspace.models import (
    ReferenceImportRecord,
    ReferenceManagerConnection,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager import zotero
from eulen.workspace.runtime import WorkspaceRuntime
from tests.eulen.workspace.conftest import ctx, jobs_for
from tests.eulen.workspace.reference_manager.test_file_import import RIS_SAMPLE

ZOTERO_PAGE = [
    {
        "key": "ABCD1234",
        "data": {
            "itemType": "journalArticle",
            "title": "Mitosis in plant cells",
            "creators": [{"firstName": "Ada", "lastName": "Lovelace"}, {"name": "The Lab"}],
            "date": "2021-05-01",
            "DOI": "10.1000/zotero.1",
            "publicationTitle": "Journal of Cells",
            "url": "https://example.org/mitosis",
        },
    },
    {"key": "EFGH5678", "data": {"itemType": "book", "title": "", "date": "n.d."}},
]
MENDELEY_PAGE = [
    {
        "id": "doc-1",
        "title": "The Structure of Scientific Revolutions",
        "authors": [{"first_name": "Thomas", "last_name": "Kuhn"}],
        "year": 1962,
        "identifiers": {"doi": "10.7208/chicago/9780226458106.001.0001"},
        "type": "book",
    }
]


def _vendors(request: httpx2.Request) -> httpx2.Response:
    if request.url.host == "api.zotero.org":
        assert "oauth_signature" in request.url.params
        return httpx2.Response(200, json=ZOTERO_PAGE)
    if request.url.host == "api.mendeley.com":
        assert request.headers["authorization"] == "Bearer m-access"
        return httpx2.Response(200, json=MENDELEY_PAGE)
    return httpx2.Response(404)


@pytest.fixture
async def owner(workspace: WorkspaceRuntime) -> uuid.UUID:
    async with workspace.database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


def _jobs(api_app: FastAPI, runtime: WorkspaceRuntime, **overrides: Any) -> WorkspaceJobs:
    return replace(
        jobs_for(api_app, runtime),
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(_vendors)),
        **overrides,
    )


async def _connect(runtime: WorkspaceRuntime, owner: uuid.UUID, vendor: str) -> None:
    async with runtime.database.session() as session:
        session.add(
            ReferenceManagerConnection(
                id=uuid.uuid4(),
                user_id=owner,
                vendor=ReferenceManagerVendor(vendor),
                access_token="z-access" if vendor == "zotero" else "m-access",
                access_token_secret="z-secret" if vendor == "zotero" else None,
                refresh_token=None if vendor == "zotero" else "m-refresh",
                external_account_id="4242" if vendor == "zotero" else None,
            )
        )


async def test_a_connected_zotero_account_imports_and_deduplicates(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    jobs = _jobs(api_app, workspace, zotero_client_id="z-id", zotero_client_secret="z-s")
    assert await workspace_jobs.import_zotero(ctx(jobs), str(owner)) == "not_connected"
    await _connect(workspace, owner, "zotero")

    first = await workspace_jobs.import_zotero(ctx(jobs), str(owner))
    again = await workspace_jobs.import_zotero(ctx(jobs), str(owner))

    assert first == "imported=2 skipped=0"
    assert again == "imported=0 skipped=2"


async def test_zotero_without_application_credentials_is_not_configured(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    await _connect(workspace, owner, "zotero")
    jobs = _jobs(api_app, workspace)
    assert await workspace_jobs.import_zotero(ctx(jobs), str(owner)) == "not_configured"


async def test_a_connected_mendeley_account_imports(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    # A sync refreshes a lapsed Mendeley token, so it needs the application's own OAuth2
    # credentials as well as the connection's (§32.53).
    jobs = _jobs(api_app, workspace, mendeley_client_id="m-id", mendeley_client_secret="m-s")
    assert await workspace_jobs.import_mendeley(ctx(jobs), str(owner)) == "not_connected"
    await _connect(workspace, owner, "mendeley")

    assert await workspace_jobs.import_mendeley(ctx(jobs), str(owner)) == "imported=1 skipped=0"


class TestAnEndNoteFile:
    async def test_is_imported_and_its_temporary_object_removed(
        self, api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID
    ) -> None:
        data = RIS_SAMPLE.encode() + f"\nN1  - {uuid.uuid4()}\n".encode()
        key = await stored.storage.put(StoragePrefix.TEMPORARY, data, content_type="text/plain")
        jobs = jobs_for(api_app, stored)

        result = await workspace_jobs.import_reference_file(
            ctx(jobs), str(owner), "library.ris", key
        )

        assert result.startswith("imported=")
        assert not await stored.storage.exists(key)

    async def test_an_unrecognised_file_imports_nothing(
        self, api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID
    ) -> None:
        data = f"not a bibliography {uuid.uuid4()}".encode()
        key = await stored.storage.put(StoragePrefix.TEMPORARY, data, content_type="text/plain")

        result = await workspace_jobs.import_reference_file(
            ctx(jobs_for(api_app, stored)), str(owner), "library.doc", key
        )

        assert result == "unrecognised_file"

    async def test_an_upload_that_has_not_arrived_is_retried_then_recorded(
        self, api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID
    ) -> None:
        key = content_addressed_key(StoragePrefix.TEMPORARY, sha256_digest(uuid.uuid4().bytes))
        jobs = jobs_for(api_app, stored)

        with pytest.raises(workspace_jobs.ReferenceFileNotUploadedError):
            await workspace_jobs.import_reference_file(ctx(jobs), str(owner), "l.ris", key)
        last = await workspace_jobs.import_reference_file(
            ctx(jobs, attempt=jobs.max_tries), str(owner), "l.ris", key
        )

        assert last == "upload_not_received"


ROTATED = "m-access-rotated"
ROTATED_REFRESH = "m-refresh-rotated"


def _rotating_vendors(request: httpx2.Request) -> httpx2.Response:
    """Mendeley, with the token endpoint that renews a lapsed access token (§32.53)."""
    if request.url.host == "api.mendeley.com" and request.url.path == "/oauth/token":
        body = dict(parse_qsl(request.content.decode()))
        assert body["grant_type"] == "refresh_token"
        assert body["refresh_token"] == "m-refresh"
        return httpx2.Response(
            200,
            json={"access_token": ROTATED, "refresh_token": ROTATED_REFRESH, "expires_in": 3600},
        )
    if request.url.host == "api.mendeley.com":
        # The documents call must carry the *rotated* token, not the lapsed one.
        assert request.headers["authorization"] == f"Bearer {ROTATED}"
        return httpx2.Response(200, json=MENDELEY_PAGE)
    return httpx2.Response(404)


async def test_a_lapsed_mendeley_token_is_rotated_before_the_sync(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """The regression: a Mendeley access token is short-lived, and without a refresh every
    sync after the first `401`s until the student reconnects. The new grant is written back —
    including a rotated refresh token — so the *next* sync starts from a live credential."""
    async with workspace.database.session() as session:
        session.add(
            ReferenceManagerConnection(
                id=uuid.uuid4(),
                user_id=owner,
                vendor=ReferenceManagerVendor.MENDELEY,
                # A row written before encryption existed: read as it stands (`SecretBox`).
                access_token="m-access-lapsed",
                refresh_token="m-refresh",
                token_expires_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
    # Built here rather than through `_jobs`, which already pins an `http` client: this run
    # needs one whose token endpoint renews.
    jobs = replace(
        jobs_for(api_app, workspace),
        mendeley_client_id="m-id",
        mendeley_client_secret="m-s",
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(_rotating_vendors)),
    )

    assert await workspace_jobs.import_mendeley(ctx(jobs), str(owner)) == "imported=1 skipped=0"

    assert workspace.secrets is not None
    async with workspace.database.session() as session:
        row = (
            (
                await session.execute(
                    select(ReferenceManagerConnection).where(
                        ReferenceManagerConnection.user_id == owner
                    )
                )
            )
            .scalars()
            .one()
        )
    assert row.access_token.startswith("v1:") and row.refresh_token is not None
    assert workspace.secrets.decrypt(row.access_token) == ROTATED
    assert workspace.secrets.decrypt(row.refresh_token) == ROTATED_REFRESH
    assert row.token_expires_at is not None and row.token_expires_at > datetime.now(UTC)


async def test_a_mendeley_grant_the_vendor_refuses_asks_the_student_to_reconnect(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """A refused refresh token is not worth four more attempts: the remedy is a reconnect, and
    the run says so instead of failing like a transient provider blip."""

    def refused(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "api.mendeley.com" and request.url.path == "/oauth/token":
            return httpx2.Response(400, json={"error": "invalid_grant"})
        return httpx2.Response(200, json=MENDELEY_PAGE)

    async with workspace.database.session() as session:
        session.add(
            ReferenceManagerConnection(
                id=uuid.uuid4(),
                user_id=owner,
                vendor=ReferenceManagerVendor.MENDELEY,
                access_token="m-access-lapsed",
                refresh_token="m-refresh",
                token_expires_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
    jobs = replace(
        jobs_for(api_app, workspace),
        mendeley_client_id="m-id",
        mendeley_client_secret="m-s",
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(refused)),
    )

    assert await workspace_jobs.import_mendeley(ctx(jobs), str(owner)) == "reconnect_required"


async def test_imported_entries_belong_to_their_owner(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    await _connect(workspace, owner, "mendeley")
    jobs = _jobs(api_app, workspace, mendeley_client_id="m-id", mendeley_client_secret="m-s")
    await workspace_jobs.import_mendeley(ctx(jobs), str(owner))

    async with workspace.database.session() as session:
        rows = list((await session.execute(select(ReferenceImportRecord))).scalars())
    assert rows
    assert {row.user_id for row in rows} == {owner}


async def test_a_zotero_instruction_to_stay_away_defers_the_import_by_exactly_that(
    api_app: FastAPI,
    workspace: WorkspaceRuntime,
    owner: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wait longer than a sync may sleep is not slept: the job hands itself back, deferred by the
    seconds Zotero stated, so no worker sits asleep for as long as Zotero cares to ask."""
    from datetime import timedelta

    from arq.worker import Retry

    async def asked(*_args: object, **_kwargs: object) -> object:
        raise zotero.ZoteroRateLimitedError(900.0)

    monkeypatch.setattr(zotero, "fetch_items", asked)
    await _connect(workspace, owner, "zotero")
    jobs = _jobs(api_app, workspace, zotero_client_id="z-id", zotero_client_secret="z-s")

    with pytest.raises(Retry) as deferred:
        await workspace_jobs.import_zotero(ctx(jobs), str(owner))

    assert deferred.value.defer_score == int(timedelta(seconds=900).total_seconds() * 1000)


async def test_the_last_attempt_surfaces_the_rate_limit_instead_of_deferring_again(
    api_app: FastAPI,
    workspace: WorkspaceRuntime,
    owner: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def asked(*_args: object, **_kwargs: object) -> object:
        raise zotero.ZoteroRateLimitedError(900.0)

    monkeypatch.setattr(zotero, "fetch_items", asked)
    await _connect(workspace, owner, "zotero")
    jobs = _jobs(api_app, workspace, zotero_client_id="z-id", zotero_client_secret="z-s")

    with pytest.raises(zotero.ZoteroRateLimitedError):
        await workspace_jobs.import_zotero(ctx(jobs, attempt=jobs.max_tries), str(owner))
