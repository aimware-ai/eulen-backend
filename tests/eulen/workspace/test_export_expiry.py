"""§16.4's export lifecycle: a rendered export ages out, says so, and can be asked for again.

**The regression this file exists for.** A `ready` export handed out a presigned URL for ever:
the object's seven days passed, the bucket deleted it, and the row still said `ready` with a
key pointing at nothing — indistinguishable, from a client's side, from a temporary failure.
The row now carries its own expiry, the route reads it, and the sweep moves a row on.

**And the other half: a render nothing finished.** An export whose worker died sat `pending`
for ever, which is exactly the silence §24.3 forbids.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.subscriptions import Subscription, Tier
from eulen.data.objects import ObjectStorage
from eulen.data.scheduling import DueWork
from eulen.worker import JobQueue
from eulen.workspace import jobs as workspace_jobs
from eulen.workspace.export_router import RENDER_EXPORT_JOB
from eulen.workspace.export_sweep import (
    RENDER_FAILED,
    SWEEP_EXPORTS,
    ExportSweep,
    ensure_export_schedule,
    sweep_exports,
)
from eulen.workspace.models import Export, ExportStatus
from eulen.workspace.runtime import STATE_ATTRIBUTE, WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer, unreachable_broker
from tests.eulen.agent.conftest import RecordingQueue, signed_in
from tests.eulen.workspace.conftest import ctx, jobs_for
from tests.eulen.workspace.export.test_pdf import renders

Subscribe = Callable[..., Awaitable[Subscription]]

TOKEN = "writer"
OTHER = "someone-else"

DOC: dict[str, Any] = {"blocks": [{"type": "paragraph", "runs": [{"text": "An essay paragraph."}]}]}


async def _document(api: httpx2.AsyncClient, token: str = TOKEN) -> str:
    created = await api.post(
        "/v1/documents",
        json={"kind": "doc", "title": "My essay", "content": DOC},
        headers=bearer(token),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    return str(created.json()["id"])


async def _export(api: httpx2.AsyncClient, document_id: str, fmt: str = "docx") -> str:
    response = await api.post(
        "/v1/exports",
        json={"subject_kind": "document", "subject_id": document_id, "format": fmt},
        headers=bearer(TOKEN),
    )
    assert response.status_code == status.HTTP_202_ACCEPTED, response.text
    return str(response.json()["id"])


async def _row(runtime: WorkspaceRuntime, export_id: str) -> Export:
    async with runtime.database.session() as session:
        export = await session.get(Export, uuid.UUID(export_id))
        assert export is not None
        session.expunge(export)
        return export


async def _rendered(runtime: WorkspaceRuntime, export_id: str) -> None:
    """Put a row in the state a finished render leaves it in, without the bucket.

    The `queue` fixture records dispatches rather than running them, so an export created
    through the route stays `pending` — and both the sweep and the regenerate route treat a
    `pending` row as work in flight. This is what those tests need the row to be instead, and
    it is the state the row is genuinely in once `render_export` has run.
    """
    async with runtime.database.session() as session:
        export = await session.get(Export, uuid.UUID(export_id))
        assert export is not None
        now = datetime.now(UTC)
        export.status = ExportStatus.READY
        export.storage_key = f"exp/{export_id}"
        export.completed_at = now
        export.status_changed_at = now
        export.expires_at = now + workspace_jobs.EXPORT_RETENTION
        await session.flush()


async def _age(runtime: WorkspaceRuntime, export_id: str, *, days: int = 8) -> None:
    """Move an export's expiry into the past, as the bucket's lifecycle would have."""
    async with runtime.database.session() as session:
        export = await session.get(Export, uuid.UUID(export_id))
        assert export is not None
        export.expires_at = datetime.now(UTC) - timedelta(days=days)
        await session.flush()


def _sweep(runtime: WorkspaceRuntime, storage: ObjectStorage) -> ExportSweep:
    return ExportSweep(database=runtime.database, storage=storage, horizon=timedelta(minutes=5))


def _ctx(app: FastAPI, runtime: WorkspaceRuntime, storage: ObjectStorage) -> dict[str, Any]:
    return {**ctx(jobs_for(app, runtime)), "export_sweep": _sweep(runtime, storage)}


# ------------------------------------------------------------------------- the read ---


@renders
async def test_a_live_export_is_given_a_url_and_an_expiry(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    await signed_in(api, identity, TOKEN)
    export_id = await _export(api, await _document(api))

    assert await workspace_jobs.render_export(ctx(jobs_for(api_app, stored)), export_id) == "ready"

    body = (await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))).json()
    row = await _row(stored, export_id)
    assert body["status"] == ExportStatus.READY.value
    assert body["url"] is not None
    assert body["expires_at"] is not None
    # The row owns its object (§16.4): named by the export, not by its content, so the
    # lifecycle clock is this row's and the expiry above is a fact rather than an estimate.
    assert row.storage_key == f"exp/{export_id}"
    assert row.completed_at is not None and row.expires_at is not None
    assert row.expires_at - row.completed_at == workspace_jobs.EXPORT_RETENTION


@renders
async def test_a_ready_export_past_its_retention_is_expired_and_given_no_url(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    """Reported from the row's own expiry even before the sweep has caught up: a client that
    saw `ready` here would be handed a URL that may no longer resolve."""
    await signed_in(api, identity, TOKEN)
    export_id = await _export(api, await _document(api))
    await workspace_jobs.render_export(ctx(jobs_for(api_app, stored)), export_id)
    await _age(stored, export_id)

    body = (await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))).json()

    assert body["status"] == ExportStatus.EXPIRED.value
    assert body["url"] is None


# -------------------------------------------------------------------- regenerating ---


async def test_regenerating_an_expired_export_queues_a_fresh_render(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    await signed_in(api, identity, TOKEN)
    export_id = await _export(api, await _document(api))
    await _rendered(workspace, export_id)
    await _age(workspace, export_id)
    queue.jobs.clear()
    queue.queues.clear()

    response = await api.post(f"/v1/exports/{export_id}/regenerate", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_202_ACCEPTED, response.text
    assert response.json()["status"] == ExportStatus.PENDING.value
    assert queue.jobs == [(RENDER_EXPORT_JOB, (export_id,))]
    assert queue.queues == [JobQueue.LONG_RUNNING.value]
    row = await _row(workspace, export_id)
    # The storage and the expiry are cleared with the status, so nothing stale is served while
    # the new render is in flight and the next render is the only thing that can restore it.
    assert (row.storage_key, row.completed_at, row.expires_at) == (None, None, None)


async def test_regenerating_an_export_already_rendering_does_not_queue_twice(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    """A client that polled a `pending` export and asked again gets the state it has; a second
    render of the same bytes would only write the object twice."""
    await signed_in(api, identity, TOKEN)
    export_id = await _export(api, await _document(api))

    response = await api.post(f"/v1/exports/{export_id}/regenerate", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_202_ACCEPTED
    assert response.json()["status"] == ExportStatus.PENDING.value
    assert len(queue.jobs) == 1  # the original dispatch only


async def test_regenerating_another_students_export_is_not_found(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    await signed_in(api, identity, TOKEN)
    export_id = await _export(api, await _document(api))
    await signed_in(api, identity, OTHER)

    response = await api.post(f"/v1/exports/{export_id}/regenerate", headers=bearer(OTHER))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_regenerating_an_export_whose_subject_is_gone_is_not_found(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    """The subject is re-checked rather than remembered: an export names a document that may
    have been deleted since."""
    await signed_in(api, identity, TOKEN)
    document_id = await _document(api)
    export_id = await _export(api, document_id)
    await _rendered(workspace, export_id)
    await api.delete(f"/v1/documents/{document_id}", headers=bearer(TOKEN))

    response = await api.post(f"/v1/exports/{export_id}/regenerate", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND


# -------------------------------------------------------------------- reliability ---


async def test_an_export_is_refused_when_no_worker_can_render_it(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
) -> None:
    """Accepted with no worker behind it is a row that never leaves `pending`, which is the
    silence §24.3 forbids — so the request fails instead, before a row is written."""
    await signed_in(api, identity, TOKEN)
    document_id = await _document(api)
    setattr(api_app.state, STATE_ATTRIBUTE, replace(workspace, queue=None))

    response = await api.post(
        "/v1/exports",
        json={"subject_kind": "document", "subject_id": document_id, "format": "docx"},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


async def test_an_export_that_cannot_be_dispatched_records_its_own_failure(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
) -> None:
    """A broker that goes down between the row and the dispatch leaves a row no client would
    otherwise hear about, so the row says what happened rather than staying `pending`."""
    await signed_in(api, identity, TOKEN)
    document_id = await _document(api)

    # A real pool pointed at a port nothing is listening on, not a double that raises an
    # exception of this test's choosing — `unreachable_broker`'s own docstring records why a
    # double is the wrong shape for a guard like this one.
    setattr(api_app.state, STATE_ATTRIBUTE, replace(workspace, queue=unreachable_broker()))

    response = await api.post(
        "/v1/exports",
        json={"subject_kind": "document", "subject_id": document_id, "format": "docx"},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    async with workspace.database.session() as session:
        found = await session.execute(
            select(Export).where(Export.subject_id == uuid.UUID(document_id))
        )
        rows = found.scalars().all()
    assert len(rows) == 1
    assert rows[0].status is ExportStatus.FAILED
    assert rows[0].error_reason == workspace_jobs.EXPORT_NOT_DISPATCHED


# ------------------------------------------------------------------------- the sweep ---


@renders
async def test_the_sweep_expires_a_due_export_and_deletes_its_object(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    await signed_in(api, identity, TOKEN)
    export_id = await _export(api, await _document(api))
    assert await workspace_jobs.render_export(ctx(jobs_for(api_app, stored)), export_id) == "ready"
    row = await _row(stored, export_id)
    assert row.storage_key is not None
    key = row.storage_key
    await _age(stored, export_id)

    changed = await sweep_exports(_ctx(api_app, stored, bucket))

    assert changed == 1
    assert (await _row(stored, export_id)).status is ExportStatus.EXPIRED
    assert not await bucket.exists(key)


async def test_the_sweep_ends_a_render_that_never_finished(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    await signed_in(api, identity, TOKEN)
    export_id = await _export(api, await _document(api))
    async with workspace.database.session() as session:
        row = await session.get(Export, uuid.UUID(export_id))
        assert row is not None
        row.status_changed_at = datetime.now(UTC) - timedelta(hours=2)
        await session.flush()

    changed = await sweep_exports(_ctx(api_app, workspace, bucket))

    assert changed == 1
    ended = await _row(workspace, export_id)
    assert ended.status is ExportStatus.FAILED
    assert ended.error_reason == RENDER_FAILED


async def test_the_sweep_leaves_a_render_that_is_still_in_flight(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    await signed_in(api, identity, TOKEN)
    export_id = await _export(api, await _document(api))

    changed = await sweep_exports(_ctx(api_app, workspace, bucket))

    assert changed == 0
    assert (await _row(workspace, export_id)).status is ExportStatus.PENDING


@renders
async def test_the_sweep_is_idempotent(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    """A leaky bucket, a retried job or an at-least-once queue must not expire a row twice."""
    await signed_in(api, identity, TOKEN)
    export_id = await _export(api, await _document(api))
    await workspace_jobs.render_export(ctx(jobs_for(api_app, stored)), export_id)
    await _age(stored, export_id)

    assert await sweep_exports(_ctx(api_app, stored, bucket)) == 1
    assert await sweep_exports(_ctx(api_app, stored, bucket)) == 0


async def test_the_sweep_schedules_its_next_run(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    bucket: ObjectStorage,
) -> None:
    await sweep_exports(_ctx(api_app, workspace, bucket))

    async with workspace.database.session() as session:
        found = await session.execute(select(DueWork).where(DueWork.kind == SWEEP_EXPORTS))
        assert found.scalars().first() is not None


async def test_seeding_creates_the_sweep_schedule_once(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
) -> None:
    await ensure_export_schedule(workspace.database, datetime.now(UTC))
    await ensure_export_schedule(workspace.database, datetime.now(UTC))

    async with workspace.database.session() as session:
        found = await session.execute(select(DueWork).where(DueWork.kind == SWEEP_EXPORTS))
        assert len(found.scalars().all()) == 1


# ------------------------------------------------------------------------ tier parity ---


async def test_export_is_not_gated_by_tier(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    """§13.3's full parity: Idle may export exactly as Escape may, so the request is accepted
    and dispatched with the account on the lowest tier."""
    user_id = await signed_in(api, identity, TOKEN)
    await subscribe(user_id, Tier.IDLE)

    response = await api.post(
        "/v1/exports",
        json={"subject_kind": "document", "subject_id": await _document(api), "format": "docx"},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_202_ACCEPTED, response.text
    assert queue.jobs != []
