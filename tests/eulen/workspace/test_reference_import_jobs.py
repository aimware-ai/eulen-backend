"""§16.1's reference imports on the worker: Zotero, Mendeley and an EndNote file.

The jobs run with the collaborators `eulen/worker.py` assembles; the vendors answer from
recorded pages in their own shapes (§29.3), and the EndNote file lands in the real private
bucket. What is held: a connected account imports and deduplicates, an unconnected or
unconfigured one imports nothing and says why, and an EndNote upload that has not arrived is
waited for, then given up on and recorded as never received.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any, cast

import httpx2
import pytest
from arq.connections import RedisSettings, create_pool
from arq.constants import job_key_prefix, result_key_prefix
from arq.worker import Worker, func
from fastapi import FastAPI
from sqlalchemy import select

from eulen.accounts.models import User
from eulen.accounts.subscriptions import (
    BillingInterval,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    transition,
)
from eulen.data.objects import ObjectStorage, StoragePrefix, named_key, sha256_digest
from eulen.knowledge.ingestion.upload import upload_wait_delay
from eulen.security.secretbox import SecretBox
from eulen.workspace import jobs as workspace_jobs
from eulen.workspace.indexing import LibraryIndexer
from eulen.workspace.jobs import WorkspaceJobs
from eulen.workspace.models import (
    LibraryItem,
    ReferenceFileImport,
    ReferenceFileImportReason,
    ReferenceFileImportStatus,
    ReferenceImportRecord,
    ReferenceManagerConnection,
    ReferenceManagerVendor,
)
from eulen.workspace.reference_manager import connections, zotero
from eulen.workspace.reference_manager import service as reference_service
from eulen.workspace.reference_manager.entries import ImportedEntry
from eulen.workspace.runtime import WorkspaceRuntime
from tests.eulen.workspace.conftest import RecordingArq, ctx, jobs_for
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
        assert request.headers["Zotero-API-Key"] == "z-key"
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


BOX = SecretBox(keys={"k1": b"\x01" * 32}, primary="k1")


def _jobs(api_app: FastAPI, runtime: WorkspaceRuntime, **overrides: Any) -> WorkspaceJobs:
    """Jobs as the worker assembles them: the key, and Mendeley's application, configured.

    The rows these tests write are **plain** (`_connect`), as every row written before
    encryption is — the jobs must read them, and seal them as they do."""
    configured: dict[str, Any] = {
        "http": httpx2.AsyncClient(transport=httpx2.MockTransport(_vendors)),
        "secrets": BOX,
        "mendeley_client_id": "m-id",
        "mendeley_client_secret": "m-secret",
        "mendeley_redirect_uri": "https://eulen.test/callback",
    }
    configured.update(overrides)
    return replace(jobs_for(api_app, runtime), **configured)


class RecordingIndexer:
    """An indexer that records the items it was asked to embed, once it has been stopped as many
    times as `stopped` says."""

    def __init__(self, *, stopped: int = 0) -> None:
        self.indexed: list[uuid.UUID] = []
        self.stopped = stopped

    async def index(self, _subscription: object, items: Sequence[uuid.UUID]) -> None:
        if self.stopped:
            self.stopped -= 1
            raise ConnectionError
        self.indexed.extend(items)


async def _connect(runtime: WorkspaceRuntime, owner: uuid.UUID, vendor: str) -> None:
    async with runtime.database.session() as session:
        session.add(
            ReferenceManagerConnection(
                id=uuid.uuid4(),
                user_id=owner,
                vendor=ReferenceManagerVendor(vendor),
                access_token="z-key" if vendor == "zotero" else "m-access",
                access_token_secret="z-key" if vendor == "zotero" else None,
                refresh_token=None if vendor == "zotero" else "m-refresh",
                external_account_id="4242" if vendor == "zotero" else None,
                token_expires_at=None
                if vendor == "zotero"
                else datetime.now(UTC) + timedelta(hours=1),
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


async def _shut_out(runtime: WorkspaceRuntime, owner: uuid.UUID) -> None:
    async with runtime.database.session() as session:
        user = await session.get(User, owner)
        assert user is not None
        user.suspended_at = datetime.now(UTC)


@pytest.mark.parametrize("vendor", ["zotero", "mendeley"])
async def test_a_queued_sync_of_an_account_shut_out_fetches_nothing(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID, vendor: str
) -> None:
    """§5.8. The connection stays as it was, with no failure on it, for when the account opens."""
    asked: list[httpx2.Request] = []

    def vendors(request: httpx2.Request) -> httpx2.Response:
        asked.append(request)
        return _vendors(request)

    jobs = _jobs(
        api_app,
        workspace,
        zotero_client_id="z-id",
        zotero_client_secret="z-s",
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(vendors)),
    )
    await _connect(workspace, owner, vendor)
    await _shut_out(workspace, owner)
    sync = getattr(workspace_jobs, f"import_{vendor}")

    assert await sync(ctx(jobs), str(owner)) == "shut_out"

    assert asked == []
    assert (await _connection_for(workspace, owner)).last_sync_at is None


async def _connection_for(
    workspace: WorkspaceRuntime, owner: uuid.UUID
) -> ReferenceManagerConnection:
    async with workspace.database.session() as session:
        found = await session.execute(
            select(ReferenceManagerConnection).where(ReferenceManagerConnection.user_id == owner)
        )
        return found.scalars().one()


async def test_a_sync_records_its_outcome_on_the_connection(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """A sync runs on a worker, so its result must be readable afterwards (§16.1)."""
    jobs = _jobs(api_app, workspace, zotero_client_id="z-id", zotero_client_secret="z-s")
    await _connect(workspace, owner, "zotero")

    await workspace_jobs.import_zotero(ctx(jobs), str(owner))

    connection = await _connection_for(workspace, owner)
    assert connection.last_sync_outcome == connections.SyncOutcome.OK
    assert connection.last_sync_imported == 2
    assert connection.last_sync_skipped == 0
    assert connection.last_sync_at is not None


async def test_a_sync_that_stops_at_the_cap_is_recorded_as_truncated(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """An import that hit `reference_manager_import_max_entries` is told apart from one that
    found nothing new, rather than looking the same in a log line nobody reads."""
    jobs = _jobs(
        api_app,
        workspace,
        zotero_client_id="z-id",
        zotero_client_secret="z-s",
        reference_manager_import_max_entries=1,
    )
    await _connect(workspace, owner, "zotero")

    await workspace_jobs.import_zotero(ctx(jobs), str(owner))

    connection = await _connection_for(workspace, owner)
    assert connection.last_sync_outcome == connections.SyncOutcome.TRUNCATED
    assert connection.last_sync_imported == 1
    assert connection.status == connections.ConnectionStatus.CONNECTED


async def test_a_sync_that_could_not_be_saved_says_so_once_no_attempt_is_left(
    api_app: FastAPI,
    workspace: WorkspaceRuntime,
    owner: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zotero answered and the write failed, every time. Nothing was recorded, so the page went
    on showing the sync before it, or none."""

    async def refused(*_args: object, **_kwargs: object) -> object:
        raise ConnectionError

    monkeypatch.setattr(reference_service, "import_entries", refused)
    await _connect(workspace, owner, "zotero")
    jobs = _jobs(api_app, workspace, zotero_client_id="z-id", zotero_client_secret="z-s")

    recorded = []
    for attempt in (1, jobs.max_tries):
        with pytest.raises(ConnectionError):
            await workspace_jobs.import_zotero(ctx(jobs, attempt=attempt), str(owner))
        connection = await _connection_for(workspace, owner)
        recorded.append((connection.status, connection.last_sync_outcome))

    assert recorded == [("connected", None), ("connected", "save_failed")]


async def test_zotero_without_application_credentials_is_not_configured(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    await _connect(workspace, owner, "zotero")
    jobs = _jobs(api_app, workspace)
    assert await workspace_jobs.import_zotero(ctx(jobs), str(owner)) == "not_configured"


async def test_a_connected_mendeley_account_imports(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    jobs = _jobs(api_app, workspace)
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

    async def test_of_an_account_shut_out_is_not_read_and_its_temporary_object_removed(
        self, api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID
    ) -> None:
        data = RIS_SAMPLE.encode() + f"\nN1  - {uuid.uuid4()}\n".encode()
        key = await stored.storage.put(StoragePrefix.TEMPORARY, data, content_type="text/plain")
        await _shut_out(stored, owner)

        result = await workspace_jobs.import_reference_file(
            ctx(jobs_for(api_app, stored)), str(owner), "library.ris", key
        )

        assert result == "import_failed"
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

    async def test_a_file_that_has_not_arrived_is_waited_for_then_given_up_on(
        self, api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID
    ) -> None:
        """For half an hour, as an attachment is: retried instead, the job's attempts were spent
        in under a minute, and a student on a slow link was told their file never came. How it
        ended is on the import's record, once it has ended."""
        key = named_key(StoragePrefix.TEMPORARY, str(uuid.uuid4()))
        jobs = jobs_for(api_app, stored)
        import_id = await _opened(stored, owner)
        first = ctx(jobs)

        waiting = await workspace_jobs.import_reference_file(
            first, str(owner), "l.ris", key, None, 0, 0, 0, import_id
        )

        assert waiting == "waiting"
        [(args, options)] = _queued(first)
        assert args == (
            "import_reference_file",
            *(str(owner), "l.ris", key, None, 0, 0, 0, import_id),
            1,
        )
        assert options["_defer_by"] == timedelta(seconds=upload_wait_delay(0) or 0)
        assert (await _record(stored, import_id)).status is ReferenceFileImportStatus.PENDING

        spent = next(look for look in count() if upload_wait_delay(look) is None)
        last = ctx(jobs)
        ended = await workspace_jobs.import_reference_file(
            last, str(owner), "l.ris", key, None, 0, 0, 0, import_id, spent
        )

        assert ended == ReferenceFileImportReason.UPLOAD_NOT_RECEIVED.value
        assert _queued(last) == []
        row = await _record(stored, import_id)
        assert (row.status, row.reason) == (
            ReferenceFileImportStatus.FAILED,
            ReferenceFileImportReason.UPLOAD_NOT_RECEIVED.value,
        )


async def test_imported_entries_belong_to_their_owner(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    await _connect(workspace, owner, "mendeley")
    await workspace_jobs.import_mendeley(ctx(_jobs(api_app, workspace)), str(owner))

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


# ------------------------------------------------- a library larger than one run writes ---


def _queued(context: dict[str, object]) -> list[tuple[tuple[object, ...], dict[str, object]]]:
    """What a job queued through the worker's pool."""
    arq = context["redis"]
    assert isinstance(arq, RecordingArq)
    return arq.enqueued


def _zotero_library(size: int, *, refuse_from: int | None = None) -> httpx2.MockTransport:
    """A Zotero library of `size` items that honours `start` and `limit` and states its size,
    refusing every page from `refuse_from` on with a pause no run may sleep."""

    def respond(request: httpx2.Request) -> httpx2.Response:
        start = int(request.url.params["start"])
        limit = int(request.url.params["limit"])
        if refuse_from is not None and start >= refuse_from:
            return httpx2.Response(429, headers={"Retry-After": "600"})
        items = [
            {
                "key": f"K{index}",
                "data": {
                    "itemType": "journalArticle",
                    "title": f"Paper number {index}",
                    "DOI": f"10.1000/run.{index}",
                },
            }
            for index in range(start, min(start + limit, size))
        ]
        return httpx2.Response(200, json=items, headers={"Total-Results": str(size)})

    return httpx2.MockTransport(respond)


def _zotero_jobs(
    api_app: FastAPI, workspace: WorkspaceRuntime, transport: httpx2.MockTransport, cap: int
) -> WorkspaceJobs:
    return _jobs(
        api_app,
        workspace,
        http=httpx2.AsyncClient(transport=transport),
        zotero_client_id="z-id",
        zotero_client_secret="z-s",
        reference_manager_import_max_entries=cap,
    )


async def test_a_sync_past_the_ceiling_continues_where_it_stopped_and_ends_ok(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """Every run used to start again at the first item, so nothing past the ceiling was ever
    imported, however many times the student synced."""
    await _connect(workspace, owner, "zotero")
    jobs = _zotero_jobs(api_app, workspace, _zotero_library(3), cap=2)
    first = {**ctx(jobs), "job_id": "first-run"}

    assert await workspace_jobs.import_zotero(first, str(owner)) == "imported=2 skipped=0"

    [(args, kwargs)] = _queued(first)
    # The sync is named by its first run's job id, which every later run carries.
    assert args == ("import_zotero", str(owner), 2, 2, 0, "first-run")
    assert kwargs == {
        "_job_id": "import_zotero:first-run:2",
        "_queue_name": jobs.queue_name,
        "_defer_by": None,
    }
    assert (await _connection_for(workspace, owner)).last_sync_outcome == "truncated"

    second = ctx(jobs)
    assert await workspace_jobs.import_zotero(second, *args[1:]) == "imported=3 skipped=0"

    assert _queued(second) == []
    connection = await _connection_for(workspace, owner)
    assert (connection.last_sync_outcome, connection.last_sync_imported) == ("ok", 3)
    async with workspace.database.session() as session:
        titles = (
            await session.execute(
                select(ReferenceImportRecord.title).where(ReferenceImportRecord.user_id == owner)
            )
        ).scalars()
        assert sorted(titles) == ["Paper number 0", "Paper number 1", "Paper number 2"]


async def test_a_library_of_exactly_the_ceiling_is_not_reported_as_having_more(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    await _connect(workspace, owner, "zotero")
    context = ctx(_zotero_jobs(api_app, workspace, _zotero_library(2), cap=2))

    await workspace_jobs.import_zotero(context, str(owner))

    assert _queued(context) == []
    assert (await _connection_for(workspace, owner)).last_sync_outcome == "ok"


async def test_a_rate_limit_after_pages_were_read_writes_them_and_defers_the_rest(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """The pages already read used to be discarded with the exception, and the retry began at
    page one again — so a library throttled on every page never finished."""
    await _connect(workspace, owner, "zotero")
    context = ctx(_zotero_jobs(api_app, workspace, _zotero_library(250, refuse_from=100), cap=500))

    assert await workspace_jobs.import_zotero(context, str(owner)) == "imported=100 skipped=0"

    [(args, kwargs)] = _queued(context)
    assert args[:5] == ("import_zotero", str(owner), 100, 100, 0)
    assert kwargs["_defer_by"] == timedelta(seconds=600)
    connection = await _connection_for(workspace, owner)
    # What was written is shown, not the previous sync's numbers.
    assert (connection.last_sync_outcome, connection.last_sync_imported) == ("rate_limited", 100)


async def test_a_backoff_on_the_page_that_fills_a_run_defers_the_next(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """The next request is the next run's first, and Zotero asked for silence before it."""
    library = _zotero_library(5)

    def backing_off(request: httpx2.Request) -> httpx2.Response:
        answer = library.handle_request(request)
        answer.headers["Backoff"] = "45"
        return answer

    await _connect(workspace, owner, "zotero")
    context = ctx(_zotero_jobs(api_app, workspace, httpx2.MockTransport(backing_off), cap=2))

    await workspace_jobs.import_zotero(context, str(owner))

    [(_, kwargs)] = _queued(context)
    assert kwargs["_defer_by"] == timedelta(seconds=45)
    # A pause asked for politely is not a refusal: the sync is still part-way, not limited.
    assert (await _connection_for(workspace, owner)).last_sync_outcome == "truncated"


async def test_a_retried_run_queues_its_successor_once(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """A run retried after it had queued the next one — its outcome failed to record — used to
    queue a second continuation and start a second chain over the rest of the library."""
    await _connect(workspace, owner, "zotero")
    jobs = _zotero_jobs(api_app, workspace, _zotero_library(3), cap=2)
    attempts = [{**ctx(jobs, attempt=attempt), "job_id": "the-sync"} for attempt in (1, 2)]

    for attempt in attempts:
        await workspace_jobs.import_zotero(attempt, str(owner))

    [first], [second] = (_queued(attempt) for attempt in attempts)
    assert first[1]["_job_id"] == second[1]["_job_id"] == "import_zotero:the-sync:2"


async def test_a_real_queue_takes_one_continuation_per_sync_and_position(
    api_app: FastAPI, workspace: WorkspaceRuntime, redis_url: str
) -> None:
    """What the shared job id buys, proved against ARQ itself rather than a recording double:
    a second continuation for the same sync and position is refused while the first is queued,
    and still refused once a real worker has run it — for as long as its result is kept, which
    outlasts every retry of the run that queued it. Another sync, or another position, is not."""
    queue_name = f"{jobs_for(api_app, workspace).queue_name}:test:{uuid.uuid4().hex}"
    jobs = replace(jobs_for(api_app, workspace), queue_name=queue_name)
    chain, other = f"sync-{uuid.uuid4().hex}", f"sync-{uuid.uuid4().hex}"
    ran: list[tuple[object, ...]] = []

    async def import_zotero(ctx: dict[Any, Any], *args: Any, **kwargs: Any) -> str:
        ran.append(args)
        return "ran"

    async def queue(sync: str, position: int) -> None:
        await workspace_jobs._continue(
            context,
            jobs,
            "import_zotero",
            "owner",
            position,
            0,
            0,
            sync,
            chain=sync,
            position=position,
            defer_seconds=0.0,
        )

    settings = RedisSettings.from_dsn(redis_url)
    pool = await create_pool(settings, default_queue_name=queue_name)
    context = {**ctx(jobs), "redis": pool}
    ids = [f"import_zotero:{chain}:2", f"import_zotero:{chain}:4", f"import_zotero:{other}:2"]
    try:
        await queue(chain, 2)
        await queue(chain, 2)  # the same run, retried while its successor waits
        await queue(chain, 4)
        await queue(other, 2)
        queued = sorted(job.job_id or "" for job in await pool.queued_jobs(queue_name=queue_name))
        assert queued == sorted(ids)

        worker = Worker(
            functions=[func(import_zotero, name="import_zotero")],
            queue_name=queue_name,
            redis_settings=settings,
            burst=True,
            poll_delay=0.05,
        )
        try:
            await worker.async_run()
        finally:
            await worker.close()
        assert sorted(ran) == sorted(
            [("owner", 2, 0, 0, chain), ("owner", 4, 0, 0, chain), ("owner", 2, 0, 0, other)]
        )

        await queue(chain, 2)  # the run retried after its successor finished
        assert await pool.queued_jobs(queue_name=queue_name) == []
    finally:
        await pool.delete(
            queue_name,
            *(job_key_prefix + job_id for job_id in ids),
            *(result_key_prefix + job_id for job_id in ids),
        )
        await pool.aclose()


async def test_a_mendeley_sync_past_the_ceiling_continues_from_its_marker(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    next_page = '<https://api.mendeley.com/documents?marker=m2>; rel="next"'

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.params.get("marker") == "m2":
            return httpx2.Response(200, json=[{"id": "d3", "title": "Third"}])
        documents = [{"id": "d1", "title": "First"}, {"id": "d2", "title": "Second"}]
        return httpx2.Response(200, json=documents, headers={"link": next_page})

    await _connect(workspace, owner, "mendeley")
    jobs = _jobs(
        api_app,
        workspace,
        http=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        reference_manager_import_max_entries=2,
    )
    first = ctx(jobs)

    assert await workspace_jobs.import_mendeley(first, str(owner)) == "imported=2 skipped=0"
    [(args, kwargs)] = _queued(first)
    assert args[:5] == ("import_mendeley", str(owner), "m2", 2, 0)
    assert kwargs["_job_id"] == f"import_mendeley:{args[5]}:m2"

    second = ctx(jobs)
    resumed = await workspace_jobs.import_mendeley(second, str(owner), "m2", 2, 0, str(args[5]))
    assert resumed == "imported=3 skipped=0"
    assert _queued(second) == []
    assert (await _connection_for(workspace, owner)).last_sync_outcome == "ok"


async def test_a_zotero_token_no_key_opens_is_recorded_and_the_connection_kept(
    api_app: FastAPI, workspace: WorkspaceRuntime, owner: uuid.UUID
) -> None:
    """It used to return having recorded nothing: the connection read as healthy for ever."""
    other = SecretBox(keys={"other": b"\x02" * 32}, primary="other")
    async with workspace.database.session() as session:
        session.add(
            ReferenceManagerConnection(
                id=uuid.uuid4(),
                user_id=owner,
                vendor=ReferenceManagerVendor.ZOTERO,
                access_token=other.seal(
                    "z-key",
                    context=connections.context_for(
                        owner, ReferenceManagerVendor.ZOTERO, "access_token"
                    ),
                ),
                external_account_id="4242",
            )
        )
    jobs = _jobs(api_app, workspace, zotero_client_id="z-id", zotero_client_secret="z-s")

    assert await workspace_jobs.import_zotero(ctx(jobs), str(owner)) == "tokens_unreadable"

    connection = await _connection_for(workspace, owner)
    assert (connection.status, connection.last_sync_outcome) == ("connected", "tokens_unreadable")
    assert connection.last_sync_at is not None


class TestAFileBeyondOneRun:
    async def test_is_written_across_runs_and_its_object_kept_until_the_last(
        self, api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID
    ) -> None:
        """The entries past the ceiling used to be dropped without a word."""
        data = "".join(
            f"TY  - JOUR\nTI  - Entry {index} {uuid.uuid4()}\nER  - \n" for index in range(3)
        ).encode()
        key = await stored.storage.put_named(
            StoragePrefix.TEMPORARY, str(uuid.uuid4()), data, content_type="text/plain"
        )
        jobs = replace(jobs_for(api_app, stored), reference_manager_import_max_entries=2)
        digest = sha256_digest(data)
        first = ctx(jobs)

        result = await workspace_jobs.import_reference_file(
            first, str(owner), "library.ris", key, digest
        )

        assert result == "imported=2 skipped=0 continues_at=2"
        assert await stored.storage.exists(key)
        [(args, kwargs)] = _queued(first)
        assert args == (
            "import_reference_file",
            str(owner),
            "library.ris",
            key,
            digest,
            2,
            2,
            0,
            None,
        )
        assert kwargs["_queue_name"] == jobs.queue_name
        assert kwargs["_job_id"] == f"import_reference_file:{key}:2"

        last = await workspace_jobs.import_reference_file(ctx(jobs), *args[1:])

        assert last == "imported=3 skipped=0"
        assert not await stored.storage.exists(key)


async def _opened(runtime: WorkspaceRuntime, owner: uuid.UUID) -> str:
    """A file import's record as the route writes it, before its job has run."""
    async with runtime.database.session() as session:
        row = ReferenceFileImport(
            user_id=owner, filename="library.ris", status=ReferenceFileImportStatus.PENDING
        )
        session.add(row)
        await session.flush()
        return str(row.id)


async def _record(runtime: WorkspaceRuntime, import_id: str) -> ReferenceFileImport:
    async with runtime.database.session() as session:
        row = await session.get(ReferenceFileImport, uuid.UUID(import_id))
        assert row is not None
        session.expunge(row)
        return row


class TestAFileImportsRecord:
    """§16.1: how a file import ended is written where the client can read it, from each of the
    job's terminal paths and from none of the others."""

    async def test_an_import_across_runs_is_recorded_once_with_its_totals(
        self, api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID
    ) -> None:
        data = "".join(
            f"TY  - JOUR\nTI  - Entry {index} {uuid.uuid4()}\nER  - \n" for index in range(3)
        ).encode()
        key = await stored.storage.put_named(
            StoragePrefix.TEMPORARY, str(uuid.uuid4()), data, content_type="text/plain"
        )
        jobs = replace(jobs_for(api_app, stored), reference_manager_import_max_entries=2)
        import_id = await _opened(stored, owner)
        first = ctx(jobs)

        await workspace_jobs.import_reference_file(
            first, str(owner), "library.ris", key, sha256_digest(data), 0, 0, 0, import_id
        )
        assert (await _record(stored, import_id)).status is ReferenceFileImportStatus.PENDING
        [(args, _)] = _queued(first)
        assert args[-1] == import_id
        await workspace_jobs.import_reference_file(ctx(jobs), *cast("tuple[Any, ...]", args[1:]))

        row = await _record(stored, import_id)
        assert (row.status, row.reason, row.imported, row.skipped) == (
            ReferenceFileImportStatus.IMPORTED,
            None,
            3,
            0,
        )
        assert row.finished_at is not None

    @pytest.mark.parametrize(
        ("filename", "declared", "reason"),
        [
            ("library.doc", None, ReferenceFileImportReason.UNRECOGNISED_FILE),
            (
                "library.ris",
                sha256_digest(b"another file"),
                ReferenceFileImportReason.DIGEST_MISMATCH,
            ),
        ],
    )
    async def test_a_file_that_cannot_be_imported_is_recorded_with_its_reason(
        self,
        api_app: FastAPI,
        stored: WorkspaceRuntime,
        owner: uuid.UUID,
        filename: str,
        declared: str | None,
        reason: ReferenceFileImportReason,
    ) -> None:
        data = f"not a bibliography {uuid.uuid4()}".encode()
        key = await stored.storage.put_named(
            StoragePrefix.TEMPORARY, str(uuid.uuid4()), data, content_type="text/plain"
        )
        import_id = await _opened(stored, owner)

        result = await workspace_jobs.import_reference_file(
            ctx(jobs_for(api_app, stored)), str(owner), filename, key, declared, 0, 0, 0, import_id
        )

        assert result == reason.value
        row = await _record(stored, import_id)
        assert (row.status, row.reason) == (ReferenceFileImportStatus.FAILED, reason.value)

    async def test_an_unforeseen_failure_is_recorded_once_no_attempt_is_left(
        self,
        api_app: FastAPI,
        stored: WorkspaceRuntime,
        owner: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        data = RIS_SAMPLE.encode() + f"\nN1  - {uuid.uuid4()}\n".encode()
        key = await stored.storage.put_named(
            StoragePrefix.TEMPORARY, str(uuid.uuid4()), data, content_type="text/plain"
        )
        jobs = jobs_for(api_app, stored)
        import_id = await _opened(stored, owner)

        def broken(filename: str, data: bytes) -> tuple[ImportedEntry, ...]:
            raise RuntimeError("a parser defect")

        monkeypatch.setattr("eulen.workspace.reference_manager.file_import.parse", broken)
        arguments = (str(owner), "library.ris", key, None, 0, 0, 0, import_id)
        with pytest.raises(RuntimeError):
            await workspace_jobs.import_reference_file(ctx(jobs), *arguments)
        assert (await _record(stored, import_id)).status is ReferenceFileImportStatus.PENDING
        with pytest.raises(RuntimeError):
            await workspace_jobs.import_reference_file(
                ctx(jobs, attempt=jobs.max_tries), *arguments
            )

        row = await _record(stored, import_id)
        assert (row.status, row.reason) == (
            ReferenceFileImportStatus.FAILED,
            ReferenceFileImportReason.IMPORT_FAILED.value,
        )

    async def test_a_removal_that_fails_changes_nothing_that_was_recorded(
        self,
        api_app: FastAPI,
        stored: WorkspaceRuntime,
        owner: uuid.UUID,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The retry finds every entry already in the Library, and its counts are not the
        import's."""
        data = f"TY  - JOUR\nTI  - One entry {uuid.uuid4()}\nER  - \n".encode()
        key = await stored.storage.put_named(
            StoragePrefix.TEMPORARY, str(uuid.uuid4()), data, content_type="text/plain"
        )
        jobs = jobs_for(api_app, stored)
        import_id = await _opened(stored, owner)
        arguments = (str(owner), "library.ris", key, None, 0, 0, 0, import_id)

        async def unreachable(_self: ObjectStorage, _key: str) -> None:
            raise ConnectionError

        with monkeypatch.context() as down:
            down.setattr(ObjectStorage, "delete", unreachable)
            with pytest.raises(ConnectionError):
                await workspace_jobs.import_reference_file(ctx(jobs), *arguments)
        retried = await workspace_jobs.import_reference_file(ctx(jobs), *arguments)

        assert retried == "imported=0 skipped=1"
        row = await _record(stored, import_id)
        assert (row.status, row.imported, row.skipped) == (ReferenceFileImportStatus.IMPORTED, 1, 0)
        assert not await stored.storage.exists(key)

    async def test_a_finished_import_is_not_rewritten_by_a_late_run(
        self, api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID
    ) -> None:
        data = f"not a bibliography {uuid.uuid4()}".encode()
        import_id = await _opened(stored, owner)
        for name in ("library.doc", "library.ris"):
            key = await stored.storage.put_named(
                StoragePrefix.TEMPORARY, str(uuid.uuid4()), data, content_type="text/plain"
            )
            await workspace_jobs.import_reference_file(
                ctx(jobs_for(api_app, stored)), str(owner), name, key, None, 0, 0, 0, import_id
            )

        row = await _record(stored, import_id)
        assert row.reason == ReferenceFileImportReason.UNRECOGNISED_FILE.value


class TestAnUploadThatIsNotWhatWasDeclared:
    async def test_is_refused_and_removed(
        self, api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID
    ) -> None:
        data = RIS_SAMPLE.encode() + f"\nN1  - {uuid.uuid4()}\n".encode()
        key = await stored.storage.put_named(
            StoragePrefix.TEMPORARY, str(uuid.uuid4()), data, content_type="text/plain"
        )

        result = await workspace_jobs.import_reference_file(
            ctx(jobs_for(api_app, stored)),
            str(owner),
            "library.ris",
            key,
            sha256_digest(b"the file that was declared"),
        )

        assert result == "digest_mismatch"
        assert not await stored.storage.exists(key)
        async with stored.database.session() as session:
            written = await session.execute(
                select(ReferenceImportRecord).where(ReferenceImportRecord.user_id == owner)
            )
            assert written.scalars().first() is None

    async def test_an_unrecognised_file_is_removed_too(
        self, api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID
    ) -> None:
        """Every other outcome removed the temporary object; this one left it for a day."""
        data = f"not a bibliography {uuid.uuid4()}".encode()
        key = await stored.storage.put_named(
            StoragePrefix.TEMPORARY, str(uuid.uuid4()), data, content_type="text/plain"
        )

        result = await workspace_jobs.import_reference_file(
            ctx(jobs_for(api_app, stored)), str(owner), "library.ris", key, sha256_digest(data)
        )

        assert result == "unrecognised_file"
        assert not await stored.storage.exists(key)


@pytest.mark.parametrize("tier", [None, Tier.PLUS], ids=["idle", "plus"])
async def test_an_unverified_account_imports_without_indexing_or_charging(
    api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID, tier: Tier | None
) -> None:
    """§6.2: the import is a free write and stays available; the charged indexing action is
    not opened, so no hold is taken, no vector is bought and nothing is settled. Both an Idle
    account and a paying one that has not confirmed its address are held to it."""
    if tier is not None:
        async with stored.database.session() as session:
            await transition(
                session,
                owner,
                tier=tier,
                status=SubscriptionStatus.ACTIVE,
                reason=TransitionReason.CHECKOUT,
                at=datetime.now(UTC),
                billing_interval=BillingInterval.YEAR,
                stripe_customer_id=None,
            )
    indexer = RecordingIndexer()
    jobs = replace(jobs_for(api_app, stored), indexer=cast(LibraryIndexer, indexer))
    data = RIS_SAMPLE.encode() + f"\nN1  - {uuid.uuid4()}\n".encode()
    key = await stored.storage.put(StoragePrefix.TEMPORARY, data, content_type="text/plain")

    result = await workspace_jobs.import_reference_file(ctx(jobs), str(owner), "library.ris", key)

    assert result.startswith("imported=")
    assert indexer.indexed == []
    assert not await stored.storage.exists(key)


@pytest.mark.parametrize("stopped", [0, 1], ids=["at-once", "after-a-stopped-run"])
async def test_a_verified_account_still_indexes_its_import(
    api_app: FastAPI, stored: WorkspaceRuntime, owner: uuid.UUID, stopped: int
) -> None:
    """The control: verification, not the absence of an indexer, is what decides. A run stopped
    between its write and its vectors is run again, and finds every entry already there: they are
    embedded all the same."""
    async with stored.database.session() as session:
        user = await session.get(User, owner)
        assert user is not None
        user.email_verified_at = datetime.now(UTC)
    indexer = RecordingIndexer(stopped=stopped)
    jobs = replace(jobs_for(api_app, stored), indexer=cast(LibraryIndexer, indexer))
    data = RIS_SAMPLE.encode() + f"\nN1  - {uuid.uuid4()}\n".encode()
    key = await stored.storage.put(StoragePrefix.TEMPORARY, data, content_type="text/plain")

    for _ in range(stopped):
        with pytest.raises(ConnectionError):
            await workspace_jobs.import_reference_file(ctx(jobs), str(owner), "library.ris", key)
    result = await workspace_jobs.import_reference_file(ctx(jobs), str(owner), "library.ris", key)

    assert result.startswith("imported=")
    async with stored.database.session() as session:
        written = await session.scalars(select(LibraryItem.id).where(LibraryItem.user_id == owner))
        assert sorted(indexer.indexed) == sorted(written)
    assert indexer.indexed != []
    assert not await stored.storage.exists(key)
