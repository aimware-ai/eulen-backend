"""An export's whole life: dispatched or recovered, rendered once, downloadable until it expires,
asked for again when it has (§16.4, §24.3).

The defects these exist for: a `ready` row outlived the file behind it and handed out a link to
nothing; a row whose job was never dispatched, or whose worker died, stayed `pending` or
`processing` for ever; and an unchanged document re-rendered to the same content-addressed object,
so the bucket's seven-day clock was never restarted. The first group is pure; the rest run against
the real application, Postgres, Redis and (where a file matters) the real private bucket (§29.3).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import QueuePool, select

from config import Environment, load_settings
from eulen.accounts.models import User
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage, StoragePrefix
from eulen.data.scheduling import DueWork
from eulen.workspace import exports
from eulen.workspace import jobs as workspace_jobs
from eulen.workspace.export_router import RENDER_EXPORT_JOB
from eulen.workspace.jobs import recover_exports
from eulen.workspace.models import (
    Export,
    ExportFormat,
    ExportStatus,
    ExportSubjectKind,
)
from eulen.workspace.runtime import STATE_ATTRIBUTE, WorkspaceRuntime
from eulen.workspace.schedules import EXPORT_SWEEP_INTERVAL, SWEEP_EXPORTS
from tests.conftest import StubIdentityProvider, bearer, unreachable_broker
from tests.eulen.agent.conftest import RecordingQueue, signed_in_fresh
from tests.eulen.workspace.conftest import ctx, jobs_for
from tests.eulen.workspace.export.test_pdf import renders
from tests.eulen.workspace.test_exports import DOC, TOKEN, _document, _export, _render, _row

NOW = datetime(2026, 10, 13, 12, 0, tzinfo=UTC)


class FakeStorage:
    """The two questions `settle` asks a bucket, and the one recovery tells it. A fake here is
    right: what is under test is what the code *concludes* from each answer, including a store
    that cannot answer at all."""

    def __init__(
        self,
        *,
        configured: bool = True,
        present: tuple[str, ...] = (),
        unreachable: bool = False,
    ) -> None:
        self._configured = configured
        self._present = set(present)
        self._unreachable = unreachable
        self.deleted: list[str] = []

    def is_configured(self) -> bool:
        return self._configured

    async def exists(self, key: str) -> bool:
        if self._unreachable:
            raise OSError("the store did not answer")
        return key in self._present

    async def delete(self, key: str) -> None:
        self.deleted.append(key)


def _storage(fake: FakeStorage) -> ObjectStorage:
    return cast(ObjectStorage, fake)


def _ready(*, completed: datetime, expires: datetime | None, key: str | None = "exp/x") -> Export:
    return Export(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        subject_kind=ExportSubjectKind.DOCUMENT,
        subject_id=uuid.uuid4(),
        format=ExportFormat.DOCX,
        status=ExportStatus.READY,
        storage_key=key,
        completed_at=completed,
        expires_at=expires,
        created_at=completed,
    )


# --------------------------------------------------------------------- pure: expiry ---


def test_an_export_is_offered_for_a_little_less_than_the_buckets_seven_days() -> None:
    assert exports.expiry_of(NOW) == NOW + timedelta(days=7) - exports.EXPIRY_MARGIN
    assert timedelta(0) < exports.EXPIRY_MARGIN


def test_an_export_is_expired_exactly_when_its_time_has_come() -> None:
    row = _ready(completed=NOW, expires=NOW + timedelta(hours=1))

    assert not exports.is_expired(row, NOW + timedelta(minutes=59))
    assert exports.is_expired(row, NOW + timedelta(hours=1))
    assert exports.is_expired(row, NOW + timedelta(days=1))


def test_a_row_with_no_recorded_expiry_is_judged_from_when_it_completed() -> None:
    """No row is immortal: one written before the column existed expires by its own age."""
    row = _ready(completed=NOW, expires=None)

    assert not exports.is_expired(row, NOW + timedelta(days=6))
    assert exports.is_expired(row, NOW + timedelta(days=7))


@pytest.mark.parametrize(
    "state",
    [ExportStatus.PENDING, ExportStatus.PROCESSING, ExportStatus.FAILED, ExportStatus.EXPIRED],
)
def test_only_a_ready_export_can_expire(state: ExportStatus) -> None:
    row = _ready(completed=NOW, expires=NOW)
    row.status = state

    assert not exports.is_expired(row, NOW + timedelta(days=30))


async def test_an_export_past_its_time_settles_as_expired() -> None:
    row = _ready(completed=NOW, expires=NOW + timedelta(hours=1))

    kept = _storage(FakeStorage(present=("exp/x",)))

    assert await exports.settle(row, kept, NOW + timedelta(hours=2))

    assert row.status is ExportStatus.EXPIRED
    assert row.status_changed_at == NOW + timedelta(hours=2)
    assert not await exports.settle(row, kept, NOW + timedelta(hours=3))


async def test_an_export_whose_file_is_gone_settles_as_expired_before_its_time() -> None:
    """The object is the authority, not the clock: a link to nothing is the defect."""
    row = _ready(completed=NOW, expires=NOW + timedelta(days=6))

    await exports.settle(row, _storage(FakeStorage(present=())), NOW + timedelta(hours=1))

    assert row.status is ExportStatus.EXPIRED


async def test_an_export_whose_file_is_there_stays_ready() -> None:
    row = _ready(completed=NOW, expires=NOW + timedelta(days=6))

    await exports.settle(row, _storage(FakeStorage(present=("exp/x",))), NOW + timedelta(hours=1))

    assert row.status is ExportStatus.READY


async def test_an_unreachable_store_does_not_expire_a_good_export() -> None:
    """An outage says nothing about whether the object exists."""
    row = _ready(completed=NOW, expires=NOW + timedelta(days=6))

    await exports.settle(row, _storage(FakeStorage(unreachable=True)), NOW + timedelta(hours=1))

    assert row.status is ExportStatus.READY


async def test_an_unconfigured_store_is_judged_by_the_clock_alone() -> None:
    fresh = _ready(completed=NOW, expires=NOW + timedelta(days=6))
    stale = _ready(completed=NOW, expires=NOW)
    absent = FakeStorage(configured=False)

    await exports.settle(fresh, _storage(absent), NOW + timedelta(hours=1))
    await exports.settle(stale, _storage(absent), NOW + timedelta(hours=1))

    assert fresh.status is ExportStatus.READY
    assert stale.status is ExportStatus.EXPIRED


async def test_an_object_is_stored_under_its_rows_own_name_and_nothing_a_student_chose() -> None:
    storage = ObjectStorage(load_settings(Environment.TEST))

    for name in ("../escape", "exp/other", "", "not-an-identifier"):
        with pytest.raises(ValueError, match="identifier"):
            await storage.put_named(StoragePrefix.EXPORT, name, b"x", content_type="text/plain")


# -------------------------------------------------------------------- recovery rows ---


async def _student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def _row_in(
    database: Database,
    user_id: uuid.UUID,
    state: ExportStatus,
    *,
    changed: datetime,
    attempts: int = 0,
    expires: datetime | None = None,
    key: str | None = None,
) -> uuid.UUID:
    async with database.session() as session:
        export = Export(
            id=uuid.uuid4(),
            user_id=user_id,
            subject_kind=ExportSubjectKind.DOCUMENT,
            subject_id=uuid.uuid4(),
            format=ExportFormat.DOCX,
            status=state,
            status_changed_at=changed,
            attempts=attempts,
            expires_at=expires,
            storage_key=key,
            completed_at=changed if state is ExportStatus.READY else None,
        )
        session.add(export)
        await session.flush()
        return export.id


async def _state(database: Database, identifier: uuid.UUID) -> Export:
    async with database.session() as session:
        export = await session.get(Export, identifier)
        assert export is not None
        session.expunge(export)
        return export


class Dispatched:
    """What recovery handed to the broker."""

    def __init__(self) -> None:
        self.ids: list[str] = []

    async def __call__(self, export_id: str) -> None:
        self.ids.append(export_id)


LONG_AGO = NOW - timedelta(hours=3)


async def test_an_export_never_dispatched_is_dispatched_by_the_sweep(database: Database) -> None:
    """No queue when it was asked for, or a broker outage: the row exists and nothing will ever
    pick it up unless something notices."""
    student = await _student(database)
    stuck = await _row_in(database, student, ExportStatus.PENDING, changed=LONG_AGO)
    recent = await _row_in(
        database, student, ExportStatus.PENDING, changed=NOW - timedelta(seconds=30)
    )
    sent = Dispatched()

    result = await recover_exports(database, _storage(FakeStorage()), sent, NOW)

    assert (result.redispatched, result.failed, result.expired) == (1, 0, 0)
    assert sent.ids == [str(stuck)]
    assert (await _state(database, stuck)).status_changed_at == NOW  # not found again at once
    assert (await _state(database, recent)).status is ExportStatus.PENDING


async def test_a_dead_workers_export_goes_back_to_the_queue(database: Database) -> None:
    student = await _student(database)
    dead = await _row_in(database, student, ExportStatus.PROCESSING, changed=LONG_AGO, attempts=1)
    alive = await _row_in(
        database, student, ExportStatus.PROCESSING, changed=NOW - timedelta(minutes=2), attempts=1
    )
    sent = Dispatched()

    await recover_exports(database, _storage(FakeStorage()), sent, NOW)

    assert sent.ids == [str(dead)]
    assert (await _state(database, dead)).status is ExportStatus.PENDING
    assert (await _state(database, alive)).status is ExportStatus.PROCESSING


async def test_a_render_that_keeps_killing_its_worker_is_failed_not_redispatched(
    database: Database,
) -> None:
    student = await _student(database)
    doomed = await _row_in(
        database, student, ExportStatus.PROCESSING, changed=LONG_AGO, attempts=exports.MAX_ATTEMPTS
    )
    sent = Dispatched()

    result = await recover_exports(database, _storage(FakeStorage()), sent, NOW)

    assert (result.redispatched, result.failed) == (0, 1)
    assert sent.ids == []
    row = await _state(database, doomed)
    assert row.status is ExportStatus.FAILED
    assert row.error_reason == "render_failed"


async def test_an_export_past_its_time_is_expired_and_its_file_removed(database: Database) -> None:
    student = await _student(database)
    old = await _row_in(
        database,
        student,
        ExportStatus.READY,
        changed=LONG_AGO,
        expires=NOW - timedelta(minutes=1),
        key="exp/old",
    )
    fresh = await _row_in(
        database,
        student,
        ExportStatus.READY,
        changed=LONG_AGO,
        expires=NOW + timedelta(days=3),
        key="exp/fresh",
    )
    storage = FakeStorage()

    result = await recover_exports(database, _storage(storage), Dispatched(), NOW)

    assert result.expired == 1
    assert storage.deleted == ["exp/old"]
    assert (await _state(database, old)).status is ExportStatus.EXPIRED
    assert (await _state(database, fresh)).status is ExportStatus.READY


async def test_a_second_pass_finds_nothing_left_to_do(database: Database) -> None:
    student = await _student(database)
    await _row_in(database, student, ExportStatus.PENDING, changed=LONG_AGO)
    await _row_in(
        database, student, ExportStatus.READY, changed=LONG_AGO, expires=NOW, key="exp/old"
    )

    await recover_exports(database, _storage(FakeStorage()), Dispatched(), NOW)
    again = await recover_exports(database, _storage(FakeStorage()), Dispatched(), NOW)

    assert again.total == 0


async def test_a_broker_outage_leaves_the_row_for_the_next_pass(database: Database) -> None:
    """Changed and committed before it is dispatched, so a failed dispatch is never a lost row:
    against a real pool pointed at nothing, as the broker-failure tests of this suite are."""
    student = await _student(database)
    row = await _row_in(database, student, ExportStatus.PENDING, changed=LONG_AGO)
    down = unreachable_broker()

    async def enqueue(export_id: str) -> None:
        await down.enqueue_job(RENDER_EXPORT_JOB, export_id, _queue_name="unreachable")

    try:
        result = await recover_exports(database, _storage(FakeStorage()), enqueue, NOW)
    finally:
        await down.aclose()

    assert result.redispatched == 0
    assert (await _state(database, row)).status is ExportStatus.PENDING

    sent = Dispatched()
    later = NOW + exports.PENDING_GRACE + timedelta(seconds=1)
    await recover_exports(database, _storage(FakeStorage()), sent, later)

    assert sent.ids == [str(row)]


async def test_one_pass_handles_a_bounded_batch(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three stale rows and a batch of two: the oldest two now, the third on the next pass --
    the two just handled are not stale again until the grace period has run."""
    monkeypatch.setattr(workspace_jobs, "EXPORT_SWEEP_BATCH", 2)
    student = await _student(database)
    for _ in range(3):
        await _row_in(database, student, ExportStatus.PENDING, changed=LONG_AGO)

    first = await recover_exports(database, _storage(FakeStorage()), Dispatched(), NOW)
    second = await recover_exports(
        database, _storage(FakeStorage()), Dispatched(), NOW + timedelta(seconds=1)
    )

    assert (first.redispatched, second.redispatched) == (2, 1)


async def test_the_scheduled_sweep_recovers_and_schedules_its_successor_once(
    api_app: FastAPI, workspace: WorkspaceRuntime
) -> None:
    from tests.eulen.workspace.conftest import RecordingArq

    student = await _student(workspace.database)
    stuck = await _row_in(
        workspace.database,
        student,
        ExportStatus.PENDING,
        changed=datetime.now(UTC) - timedelta(hours=1),
    )
    jobs = jobs_for(api_app, workspace)
    context = ctx(jobs)

    assert await workspace_jobs.sweep_exports(context) == 1
    await workspace_jobs.sweep_exports(context)

    arq = context["redis"]
    assert isinstance(arq, RecordingArq)
    (arguments, options) = arq.enqueued[0]
    assert arguments == (RENDER_EXPORT_JOB, str(stuck))
    assert options["_queue_name"] == jobs.queue_name
    async with workspace.database.session() as session:
        scheduled = (
            (await session.execute(select(DueWork).where(DueWork.kind == SWEEP_EXPORTS)))
            .scalars()
            .all()
        )
    assert len(scheduled) == 1
    assert scheduled[0].next_run_at > datetime.now(UTC) + EXPORT_SWEEP_INTERVAL - timedelta(
        minutes=1
    )


# ---------------------------------------------------------------------- the claim ---


@pytest.mark.parametrize("terminal", [ExportStatus.FAILED, ExportStatus.EXPIRED])
async def test_a_job_queued_before_the_export_settled_leaves_it_alone(
    api_app: FastAPI, workspace: WorkspaceRuntime, terminal: ExportStatus
) -> None:
    student = await _student(workspace.database)
    row = await _row_in(workspace.database, student, terminal, changed=LONG_AGO)

    assert await _render(api_app, workspace, str(row)) == "settled"

    assert (await _state(workspace.database, row)).status is terminal


async def test_a_second_job_for_an_export_being_rendered_leaves_it_to_the_first(
    api_app: FastAPI, workspace: WorkspaceRuntime
) -> None:
    student = await _student(workspace.database)
    row = await _row_in(
        workspace.database,
        student,
        ExportStatus.PROCESSING,
        changed=datetime.now(UTC),
        attempts=1,
    )

    assert await _render(api_app, workspace, str(row)) == "in_progress"

    claimed = await _state(workspace.database, row)
    assert (claimed.status, claimed.attempts) == (ExportStatus.PROCESSING, 1)


async def test_a_dead_workers_claim_is_taken_over_and_counted(
    api_app: FastAPI, workspace: WorkspaceRuntime
) -> None:
    """The `test` profile has no bucket, so this render ends `failed` — after claiming the row,
    which is the part under test."""
    student = await _student(workspace.database)
    row = await _row_in(
        workspace.database,
        student,
        ExportStatus.PROCESSING,
        changed=datetime.now(UTC) - exports.PROCESSING_LEASE - timedelta(minutes=1),
        attempts=1,
    )

    await _render(api_app, workspace, str(row))

    assert (await _state(workspace.database, row)).attempts == 2


# ------------------------------------------------------------------ the whole route ---


async def _ready_export(
    api: httpx2.AsyncClient, api_app: FastAPI, stored: WorkspaceRuntime
) -> tuple[str, str]:
    document_id = await _document(api, "doc", DOC)
    export_id = (await _export(api, "document", document_id, "docx")).json()["id"]
    assert await _render(api_app, stored, export_id) == "ready"
    return export_id, document_id


@renders
async def test_a_rendered_export_is_named_for_its_row_and_expires_with_a_margin(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
) -> None:
    await signed_in_fresh(api, identity, TOKEN)

    export_id, _ = await _ready_export(api, api_app, stored)

    row = await _row(stored, export_id)
    assert row.storage_key == f"exp/{export_id}"
    assert row.attempts == 1
    assert row.completed_at is not None
    assert row.expires_at == exports.expiry_of(row.completed_at)
    read = (await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))).json()
    assert read["status"] == "ready" and read["url"] and read["expires_at"]


@renders
async def test_two_exports_of_the_same_document_do_not_share_a_file(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
) -> None:
    """Content addressing gave identical bytes one object, so the second export inherited the
    first's age and deleting either broke both."""
    await signed_in_fresh(api, identity, TOKEN)
    document_id = await _document(api, "doc", DOC)
    first = (await _export(api, "document", document_id, "docx")).json()["id"]
    second = (await _export(api, "document", document_id, "docx")).json()["id"]

    await _render(api_app, stored, first)
    await _render(api_app, stored, second)

    one, two = await _row(stored, first), await _row(stored, second)
    assert one.storage_key != two.storage_key
    assert one.storage_key is not None and two.storage_key is not None
    await stored.storage.delete(one.storage_key)
    assert await stored.storage.exists(two.storage_key)


@renders
async def test_an_export_past_its_time_reads_as_expired_and_stays_so(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
) -> None:
    await signed_in_fresh(api, identity, TOKEN)
    export_id, _ = await _ready_export(api, api_app, stored)
    async with stored.database.session() as session:
        row = await session.get(Export, uuid.UUID(export_id))
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)

    read = (await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))).json()

    assert read["status"] == "expired"
    assert read["url"] is None and read["expires_at"] is None
    assert (await _row(stored, export_id)).status is ExportStatus.EXPIRED


@renders
async def test_an_export_whose_file_has_gone_reads_as_expired_before_its_time(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
) -> None:
    """The defect: `ready`, a presigned URL, and a 404 from the bucket."""
    await signed_in_fresh(api, identity, TOKEN)
    export_id, _ = await _ready_export(api, api_app, stored)
    key = (await _row(stored, export_id)).storage_key
    assert key is not None
    await stored.storage.delete(key)

    read = (await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))).json()

    assert read["status"] == "expired" and read["url"] is None


class SlowStorage(FakeStorage):
    """A store that has lost every file, and runs `meanwhile` while it is being asked."""

    def __init__(self, meanwhile: Callable[[], Awaitable[None]]) -> None:
        super().__init__()
        self._meanwhile = meanwhile

    async def exists(self, key: str) -> bool:
        await self._meanwhile()
        return await super().exists(key)


@pytest.mark.parametrize("route", ["read", "regenerate"])
async def test_the_store_is_asked_with_no_database_connection_held(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    route: str,
) -> None:
    """A bucket that does not answer is waited for, and a page of exports being checked would
    otherwise hold every connection the API has."""
    user_id = await signed_in_fresh(api, identity, TOKEN)
    row = await _row_in(
        workspace.database, user_id, ExportStatus.READY, changed=datetime.now(UTC), key="exp/x"
    )
    pool = workspace.database.engine.pool
    assert isinstance(pool, QueuePool)
    held: list[int] = []

    async def count() -> None:
        held.append(pool.checkedout())

    swapped = replace(workspace, storage=_storage(SlowStorage(count)))
    setattr(api_app.state, STATE_ATTRIBUTE, swapped)

    if route == "read":
        read = await api.get(f"/v1/exports/{row}", headers=bearer(TOKEN))
        assert read.json()["status"] == "expired"
    else:  # its document was never written, so there is nothing to render again
        asked = await api.post(f"/v1/exports/{row}/regenerate", headers=bearer(TOKEN))
        assert asked.status_code == status.HTTP_404_NOT_FOUND

    assert held == [0]
    assert (await _state(workspace.database, row)).status is ExportStatus.EXPIRED


async def test_an_export_rendered_again_while_the_store_was_asked_is_left_ready(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
) -> None:
    """The answer is about the file the row named when it was read, not the one it names now."""
    user_id = await signed_in_fresh(api, identity, TOKEN)
    row = await _row_in(
        workspace.database, user_id, ExportStatus.READY, changed=datetime.now(UTC), key="exp/x"
    )
    again = datetime.now(UTC) + timedelta(minutes=1)

    async def rendered_again() -> None:
        async with workspace.database.session() as session:
            export = await session.get(Export, row)
            assert export is not None
            export.status_changed_at = again

    swapped = replace(workspace, storage=_storage(SlowStorage(rendered_again)))
    setattr(api_app.state, STATE_ATTRIBUTE, swapped)

    await api.get(f"/v1/exports/{row}", headers=bearer(TOKEN))

    assert (await _state(workspace.database, row)).status is ExportStatus.READY


@renders
async def test_an_expired_export_is_regenerated_under_the_same_id(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    await signed_in_fresh(api, identity, TOKEN)
    export_id, _ = await _ready_export(api, api_app, stored)
    key = (await _row(stored, export_id)).storage_key
    assert key is not None
    await stored.storage.delete(key)
    await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))  # settles it as expired
    queue.jobs.clear()

    again = await api.post(f"/v1/exports/{export_id}/regenerate", headers=bearer(TOKEN))

    assert again.status_code == status.HTTP_202_ACCEPTED, again.text
    body = again.json()
    assert (body["id"], body["status"], body["url"]) == (export_id, "pending", None)
    assert queue.jobs == [(RENDER_EXPORT_JOB, (export_id,))]
    reset = await _row(stored, export_id)
    assert (reset.attempts, reset.storage_key, reset.completed_at) == (0, None, None)

    assert await _render(api_app, stored, export_id) == "ready"
    read = (await api.get(f"/v1/exports/{export_id}", headers=bearer(TOKEN))).json()
    assert read["status"] == "ready" and read["url"]


async def test_a_failed_export_is_regenerated_too(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    await signed_in_fresh(api, identity, TOKEN)
    document_id = await _document(api, "doc", DOC)
    export_id = (await _export(api, "document", document_id, "docx")).json()["id"]
    assert await _render(api_app, workspace, export_id) == "failed"  # no bucket in this profile
    queue.jobs.clear()

    again = await api.post(f"/v1/exports/{export_id}/regenerate", headers=bearer(TOKEN))

    assert again.json()["status"] == "pending"
    assert again.json()["error_reason"] is None
    assert queue.jobs == [(RENDER_EXPORT_JOB, (export_id,))]


@pytest.mark.parametrize("state", [ExportStatus.PENDING, ExportStatus.PROCESSING])
async def test_an_export_still_in_flight_is_not_rendered_twice(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
    state: ExportStatus,
) -> None:
    user_id = await signed_in_fresh(api, identity, TOKEN)
    row = await _row_in(workspace.database, user_id, state, changed=datetime.now(UTC))

    again = await api.post(f"/v1/exports/{row}/regenerate", headers=bearer(TOKEN))

    assert again.status_code == status.HTTP_202_ACCEPTED
    assert again.json()["status"] == state.value
    assert queue.jobs == []


@renders
async def test_a_download_that_is_still_good_is_not_rendered_again(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    stored: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    await signed_in_fresh(api, identity, TOKEN)
    export_id, _ = await _ready_export(api, api_app, stored)
    queue.jobs.clear()

    again = await api.post(f"/v1/exports/{export_id}/regenerate", headers=bearer(TOKEN))

    assert again.json()["status"] == "ready" and again.json()["url"]
    assert queue.jobs == []


async def test_regenerating_an_export_of_a_deleted_subject_is_not_found(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
) -> None:
    await signed_in_fresh(api, identity, TOKEN)
    document_id = await _document(api, "doc", DOC)
    export_id = (await _export(api, "document", document_id, "docx")).json()["id"]
    assert await _render(api_app, workspace, export_id) == "failed"
    await api.delete(f"/v1/documents/{document_id}", headers=bearer(TOKEN))

    again = await api.post(f"/v1/exports/{export_id}/regenerate", headers=bearer(TOKEN))

    assert again.status_code == status.HTTP_404_NOT_FOUND


async def test_another_students_export_cannot_be_regenerated(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
    queue: RecordingQueue,
) -> None:
    await signed_in_fresh(api, identity, TOKEN)
    await signed_in_fresh(api, identity, "intruder")
    owner = await _student(workspace.database)
    row = await _row_in(workspace.database, owner, ExportStatus.EXPIRED, changed=LONG_AGO)

    refused = await api.post(f"/v1/exports/{row}/regenerate", headers=bearer("intruder"))

    assert refused.status_code == status.HTTP_404_NOT_FOUND
    assert queue.jobs == []
    assert (await _state(workspace.database, row)).status is ExportStatus.EXPIRED


async def test_an_export_asked_for_with_no_broker_waits_for_the_sweep(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    workspace: WorkspaceRuntime,
) -> None:
    """Still `202` and still `pending` — the row exists and the sweep dispatches it — but it is
    no longer a row nothing will ever look at."""
    setattr(api_app.state, STATE_ATTRIBUTE, replace(workspace, queue=None))
    await signed_in_fresh(api, identity, TOKEN)
    document_id = await _document(api, "doc", DOC)

    created = await _export(api, "document", document_id, "docx")

    assert created.status_code == status.HTTP_202_ACCEPTED
    assert created.json()["status"] == "pending"
    sent = Dispatched()
    result = await recover_exports(
        workspace.database,
        _storage(FakeStorage()),
        sent,
        datetime.now(UTC) + exports.PENDING_GRACE + timedelta(seconds=1),
    )
    assert result.redispatched == 1 and sent.ids == [created.json()["id"]]
