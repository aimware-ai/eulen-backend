"""§16.1's Library over the wire, and its upload's ingestion on the worker.

An upload is an attachment's shape and discipline (§7.6, §18.5): a presigned write, a
reservation held until the job knows how it ended, and a visible terminal state for every
way it can end — ready, or failed with a reason and the credits returned. Against the real
application on real Postgres and Redis, with the real private bucket where bytes matter
(§29.3); the broker is recorded, or a real pool pointed at nothing.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from itertools import count
from typing import Any, ClassVar, cast

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.ledger import open_exposure
from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.accounts.models import User
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat.models import Message, MessageCitation, MessageRole, Thread
from eulen.data.objects import ObjectStorage, StoragePrefix, sha256_digest
from eulen.knowledge import corpus
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.pipeline import Pipeline
from eulen.knowledge.ingestion.registry import ACCEPTED_TYPES
from eulen.knowledge.ingestion.staging import reading_for, staged_key
from eulen.knowledge.ingestion.upload import UploadIngestor, UploadJob, upload_wait_delay
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusDocument,
    CorpusDocumentReferences,
    DocumentKind,
)
from eulen.workspace import jobs as workspace_jobs
from eulen.workspace.ingestion import LibraryStore
from eulen.workspace.library_router import INGEST_LIBRARY_ITEM_JOB
from eulen.workspace.models import LibraryIngestStatus, LibraryItem, LibraryItemKind
from eulen.workspace.runtime import STATE_ATTRIBUTE, WorkspaceRuntime
from tests.conftest import (
    StubIdentityProvider,
    bearer,
    unreachable_broker,
    until_waiting_on_a_lock,
)
from tests.eulen.agent.conftest import RecordingQueue, signed_in
from tests.eulen.chat.test_ingestion import (
    PAGE_CREDITS,
    FakeStorage,
    _BrokenOcr,
    _image_pipeline,
    _ingestor,
    _ledger_entry,
    _never_requeued,
)
from tests.eulen.knowledge.ingestion.conftest import png
from tests.eulen.workspace.conftest import ctx, jobs_for

TOKEN = "library-student"
OTHER = "library-other"
MARKDOWN = "text/markdown"
NOTES = (
    b"# Cell division\n\nMitosis separates the chromosomes in a nucleus into two identical "
    b"sets. Each daughter cell receives one set, so both carry the parent's genome.\n"
)


def _upload(data: bytes = NOTES, **overrides: Any) -> dict[str, object]:
    body: dict[str, object] = {
        "filename": "mitosis-notes.md",
        "mime": MARKDOWN,
        "bytes": len(data),
        "sha256": sha256_digest(data),
        "tags": ["biology"],
    }
    body.update(overrides)
    return body


async def _ledger(runtime: WorkspaceRuntime) -> list[CreditLedgerEntry]:
    async with runtime.database.session() as session:
        return list((await session.execute(select(CreditLedgerEntry))).scalars())


async def _charged(runtime: WorkspaceRuntime) -> list[str]:
    """How each hold closed: `settled` at exactly what was billed, or `released` with
    nothing charged (§18.5, §18.6, §29.2)."""
    closed = []
    for entry in await _ledger(runtime):
        if entry.status is LedgerStatus.RELEASED:
            assert entry.charged_credits == 0
            closed.append("released")
        else:
            assert entry.status is LedgerStatus.SETTLED, entry.status
            closed.append("settled")
    return closed


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in(api, identity, TOKEN)


class TestAnUpload:
    async def test_is_presigned_ingested_and_charged_once(
        self,
        api_app: FastAPI,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        data = NOTES + f"\n<!-- {uuid.uuid4()} -->\n".encode()
        created = await api.post(
            "/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN)
        )

        assert created.status_code == status.HTTP_201_CREATED, created.text
        body = created.json()
        assert body["ingest_status"] == "pending"
        assert body["upload"]["method"] == "PUT"
        assert body["tags"] == ["biology"]
        [(name, (item_id, reservation_id))] = queue.jobs
        assert (name, item_id) == (INGEST_LIBRARY_ITEM_JOB, body["id"])

        # The job before the bytes land: it waits, scheduling itself again, and keeps the action.
        jobs = jobs_for(api_app, stored)
        early = ctx(jobs)
        assert await workspace_jobs.ingest_library_item(early, item_id, reservation_id) == (
            "waiting"
        )
        [(args, _)] = early["redis"].enqueued  # type: ignore[attr-defined]
        assert args == ("ingest_library_item", item_id, reservation_id, 1)

        await stored.storage.put_named(
            StoragePrefix.TEMPORARY, item_id, data, content_type=MARKDOWN
        )
        assert await workspace_jobs.ingest_library_item(ctx(jobs), item_id, reservation_id) == (
            "ready"
        )

        read = (await api.get(f"/v1/library/items/{item_id}", headers=bearer(TOKEN))).json()
        assert read["ingest_status"] == "ready"
        async with stored.database.session() as session:
            chunks = (
                await session.execute(
                    select(CorpusChunk).where(CorpusChunk.document_id == uuid.UUID(item_id))
                )
            ).scalars()
            assert any("Mitosis" in chunk.text for chunk in chunks)
        assert await _charged(stored) == ["settled"]

        # The same bytes again: the existing item, already stored, nothing to upload.
        again = await api.post(
            "/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN)
        )
        assert again.json()["id"] == item_id
        assert again.json()["upload"] is None
        assert len(queue.jobs) == 1

        # A re-run of a finished job changes nothing.
        assert (
            await workspace_jobs.ingest_library_item(ctx(jobs), item_id, reservation_id) == "ready"
        )

    async def test_of_an_account_shut_out_is_not_read_and_not_charged(
        self,
        api_app: FastAPI,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        """§5.8: a file still in the queue when an operator shuts the account out."""
        data = NOTES + f"\n<!-- {uuid.uuid4()} -->\n".encode()
        await api.post("/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN))
        [(_, (item_id, reservation_id))] = queue.jobs
        await stored.storage.put_named(
            StoragePrefix.TEMPORARY, item_id, data, content_type=MARKDOWN
        )
        async with stored.database.session() as session:
            user = await session.get(User, student)
            assert user is not None
            user.suspended_at = datetime.now(UTC)

        status_ = await workspace_jobs.ingest_library_item(
            ctx(jobs_for(api_app, stored)), item_id, reservation_id
        )

        assert status_ == "failed"
        assert (await _item(stored, item_id)).error_reason == "interrupted"
        assert await _charged(stored) == ["released"]

    async def test_bytes_that_are_not_what_was_declared_fail_uncharged(
        self,
        api_app: FastAPI,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        declared = f"# Declared {uuid.uuid4()}\n\nThe file the student said it was.\n".encode()
        await api.post("/v1/library/items/upload", json=_upload(declared), headers=bearer(TOKEN))
        [(_, (item_id, reservation_id))] = queue.jobs
        await stored.storage.put_named(
            StoragePrefix.TEMPORARY,
            item_id,
            b"different bytes entirely",
            content_type=MARKDOWN,
        )

        status_ = await workspace_jobs.ingest_library_item(
            ctx(jobs_for(api_app, stored)), item_id, reservation_id
        )

        assert status_ == "failed"
        assert (await _item(stored, item_id)).error_reason == "digest_mismatch"
        assert await _charged(stored) == ["released"]

    async def test_an_upload_that_never_arrives_is_failed_on_the_last_attempt(
        self,
        api_app: FastAPI,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        unique = NOTES + uuid.uuid4().hex.encode()
        await api.post("/v1/library/items/upload", json=_upload(unique), headers=bearer(TOKEN))
        [(_, (item_id, reservation_id))] = queue.jobs
        jobs = jobs_for(api_app, stored)

        # An upload that has not arrived is waited for, on a schedule, for half an hour
        # (`upload_wait_delay`) — not failed on the job's last ARQ attempt, which used to give a
        # slow link about thirty seconds. Past the grace period there is nothing left to wait for.
        spent = next(look for look in count() if upload_wait_delay(look) is None)
        early = await workspace_jobs.ingest_library_item(ctx(jobs), item_id, reservation_id)
        assert early == "waiting"

        status_ = await workspace_jobs.ingest_library_item(
            ctx(jobs, attempt=jobs.max_tries), item_id, reservation_id, spent
        )

        assert status_ == "failed"
        assert (await _item(stored, item_id)).error_reason == "upload_not_received"
        assert await _charged(stored) == ["released"]

    async def test_an_upload_no_worker_receives_is_failed_uncharged(
        self,
        api_app: FastAPI,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
    ) -> None:
        setattr(api_app.state, STATE_ATTRIBUTE, replace(workspace, queue=unreachable_broker()))

        response = await api.post("/v1/library/items/upload", json=_upload(), headers=bearer(TOKEN))

        body = response.json()
        assert response.status_code == status.HTTP_201_CREATED
        assert (body["ingest_status"], body["error_reason"]) == ("failed", "not_dispatched")
        assert body["upload"] is None
        assert await _charged(workspace) == ["released"]

    async def test_a_late_dispatch_failure_leaves_an_item_sent_again_to_its_own_job(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        queue: RecordingQueue,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The queue took so long to refuse that the upload had failed and been sent again. The
        item is `pending` for that request now, whose job is on its way."""
        newer = reading_for(uuid.uuid4())

        async def refused(name: str, item_id: str, *_: str, _queue_name: str) -> None:
            async with workspace.database.session() as session:
                item = await session.get(LibraryItem, uuid.UUID(item_id))
                assert item is not None
                item.ingest_engine = newer
            raise OSError("the queue went away")

        monkeypatch.setattr(queue, "enqueue_job", refused)

        sent = await api.post("/v1/library/items/upload", json=_upload(), headers=bearer(TOKEN))

        item = await _item(workspace, sent.json()["id"])
        assert (item.ingest_status, item.error_reason) == (LibraryIngestStatus.PENDING, None)
        assert item.ingest_engine == newer
        assert await _charged(workspace) == ["released"]

    async def test_a_dispatch_failure_leaves_an_item_a_worker_is_taking(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        queue: RecordingQueue,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The queue took the job and its answer was lost. The request waits for the worker that is
        claiming the item, and does not fail what is being read."""
        claiming: list[asyncio.Task[None]] = []

        async def claim(item_id: str, claimed: asyncio.Event) -> None:
            async with workspace.database.session() as session:
                item = await session.get(LibraryItem, uuid.UUID(item_id))
                assert item is not None
                item.ingest_status = LibraryIngestStatus.PROCESSING
                await session.flush()
                claimed.set()
                await until_waiting_on_a_lock(workspace.database)

        async def unanswered(name: str, item_id: str, *_: str, _queue_name: str) -> None:
            claimed = asyncio.Event()
            claiming.append(asyncio.create_task(claim(item_id, claimed)))
            await claimed.wait()
            raise OSError("the queue went away")

        monkeypatch.setattr(queue, "enqueue_job", unanswered)

        sent = await api.post("/v1/library/items/upload", json=_upload(), headers=bearer(TOKEN))
        await claiming[0]

        item = await _item(workspace, sent.json()["id"])
        assert (item.ingest_status, item.error_reason) == (LibraryIngestStatus.PROCESSING, None)

    async def test_with_no_queue_at_all_is_failed_too(
        self,
        api_app: FastAPI,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
    ) -> None:
        setattr(api_app.state, STATE_ATTRIBUTE, replace(workspace, queue=None))

        response = await api.post("/v1/library/items/upload", json=_upload(), headers=bearer(TOKEN))

        assert response.json()["error_reason"] == "not_dispatched"

    @pytest.mark.parametrize(
        ("override", "refusal", "code"),
        [
            # The same two answers the chat attachment gives for the same declarations
            # (`chat/test_attachments.py`): the Library is a second door onto one registry.
            ({"mime": "application/x-msdownload"}, 400, "attachment_rejected"),
            ({"bytes": 10**12}, 413, "attachment_too_large"),
        ],
        ids=["unaccepted-type", "over-the-cap"],
    )
    async def test_a_declaration_that_cannot_be_processed_is_refused(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        queue: RecordingQueue,
        override: dict[str, Any],
        refusal: int,
        code: str,
    ) -> None:
        response = await api.post(
            "/v1/library/items/upload", json=_upload(NOTES, **override), headers=bearer(TOKEN)
        )

        assert response.status_code == refusal
        assert response.json()["error"]["code"] == code
        assert queue.jobs == []
        assert await _ledger(workspace) == []

    async def test_a_file_with_no_visible_name_is_refused(
        self, api: httpx2.AsyncClient, student: uuid.UUID, queue: RecordingQueue
    ) -> None:
        """The name is the item's title, which a student has to be able to see to open it."""
        response = await api.post(
            "/v1/library/items/upload", json=_upload(filename="\u200b "), headers=bearer(TOKEN)
        )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert queue.jobs == []

    async def test_a_failed_upload_is_retried_by_uploading_the_same_bytes_again(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        """Returning the dead row made every failure permanent: a transient one (a broker blip,
        a window that had not refilled, a worker killed mid-run) left the student unable to ever
        ingest those exact bytes. The row — and the document id it aliases — is reused, a fresh
        hold is taken and a fresh job dispatched."""
        data = NOTES + f"\n<!-- {uuid.uuid4()} -->\n".encode()
        first = (
            await api.post("/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN))
        ).json()
        async with stored.database.session() as session:
            row = await session.get(LibraryItem, uuid.UUID(first["id"]))
            assert row is not None
            row.ingest_status = LibraryIngestStatus.FAILED
            row.error_reason = "interrupted"

        again = await api.post(
            "/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN)
        )

        assert again.status_code == status.HTTP_201_CREATED, again.text
        body = again.json()
        assert body["id"] == first["id"]
        assert (body["ingest_status"], body["error_reason"]) == ("pending", None)
        assert len(queue.jobs) == 2

    @pytest.mark.parametrize("closed", [False, True], ids=["still-open", "closed"])
    async def test_the_first_job_of_an_upload_sent_again_leaves_it_to_the_second(
        self,
        api_app: FastAPI,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        queue: RecordingQueue,
        closed: bool,
    ) -> None:
        """The first job failed the item and its worker died, before or after it closed the
        action. Delivered again once the student has sent the file again, it neither reads the
        file, nor fails it, nor is paid for it."""
        data = NOTES + f"\n<!-- {uuid.uuid4()} -->\n".encode()
        body = _upload(data)
        await api.post("/v1/library/items/upload", json=body, headers=bearer(TOKEN))
        [(_, (item_id, first))] = queue.jobs
        storage = FakeStorage({staged_key(uuid.UUID(item_id)): data})
        jobs = jobs_for(api_app, replace(workspace, storage=cast("ObjectStorage", storage)))
        core = jobs.require_ingestor().core
        await core.store.mark_failed(uuid.UUID(item_id), "interrupted", uuid.UUID(first))
        if closed:
            async with workspace.database.session() as session:
                await core.metering.credits.release_by_id(
                    session,
                    await resolve_subscription(session, student),
                    reservation_id=uuid.UUID(first),
                    at=datetime.now(UTC),
                )
        await api.post("/v1/library/items/upload", json=body, headers=bearer(TOKEN))
        [_, (_, (_, second))] = queue.jobs

        assert await workspace_jobs.ingest_library_item(ctx(jobs), item_id, first) == "failed"
        item = await _item(workspace, item_id)
        assert (item.ingest_status, item.error_reason) == (LibraryIngestStatus.PENDING, None)

        assert await workspace_jobs.ingest_library_item(ctx(jobs), item_id, second) == "ready"
        assert await workspace_jobs.ingest_library_item(ctx(jobs), item_id, first) == "ready"
        assert (await _item(workspace, item_id)).ingest_status is LibraryIngestStatus.READY
        assert sorted(await _charged(workspace)) == ["released", "settled"]

    async def test_a_file_sent_again_is_paid_for_once_when_its_first_job_comes_back_last(
        self,
        api_app: FastAPI,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        queue: RecordingQueue,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The first reading was billed, then failed, and its worker died before it closed the
        action. Once the second is done the item no longer says which job it was read for, so only
        having closed the first action keeps the student from paying for both."""
        monkeypatch.setattr(Pipeline, "accepted_types", lambda _: ACCEPTED_TYPES)
        picture, engine = png(1200, 900), _BrokenOcr(reads=9)
        body = _upload(picture, filename="heart.png", mime="image/png")
        sent = await api.post("/v1/library/items/upload", json=body, headers=bearer(TOKEN))
        assert sent.status_code == status.HTTP_201_CREATED, sent.text
        [(_, (item_id, first))] = queue.jobs
        identifier, database = uuid.UUID(item_id), workspace.database
        ingestor = replace(
            _ingestor(
                database,
                FakeStorage({staged_key(identifier): picture}),
                jobs_for(api_app, workspace).require_ingestor().core.metering.credits,
                pipeline=_image_pipeline(engine),
            ).core,
            store=LibraryStore(database),
            shows_images=False,
        )

        async def deliver(action: str) -> str:
            return await UploadJob(ingestor=ingestor, database=database).run(
                identifier,
                uuid.UUID(action),
                language="en",
                waited=0,
                final_attempt=True,
                requeue=_never_requeued,
            )

        async def lost(*_: object, **__: object) -> None:
            raise OSError("the database went away")

        with monkeypatch.context() as patched:
            patched.setattr(UploadIngestor, "_write", lost)
            patched.setattr(UploadMetering, "close", lost)
            with pytest.raises(OSError, match="went away"):
                await deliver(first)
        await api.post("/v1/library/items/upload", json=body, headers=bearer(TOKEN))
        [_, (_, (_, second))] = queue.jobs

        assert await deliver(second) == "ready"
        assert await deliver(first) == "ready"

        charged = [
            (await _ledger_entry(database, uuid.UUID(action))).charged_credits
            for action in (first, second)
        ]
        assert charged == [Decimal(0), PAGE_CREDITS]
        assert engine.calls == 2, "read once for each time it was sent"

    async def test_sending_a_failed_file_again_keeps_what_its_first_reading_may_have_cost(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        """The worker died with a page out for reading: nobody saw what it cost, so the most it can
        have cost stays on the action's record as Eulen's (§32.108)."""
        await api.post("/v1/library/items/upload", json=_upload(), headers=bearer(TOKEN))
        [(_, (item_id, first))] = queue.jobs
        async with workspace.database.session() as session:
            await open_exposure(
                session,
                identifier=uuid.uuid4(),
                user_id=student,
                reservation_id=uuid.UUID(first),
                credits_bound=PAGE_CREDITS,
                absorbed=False,
            )
        store = LibraryStore(workspace.database)
        await store.mark_failed(uuid.UUID(item_id), "interrupted", uuid.UUID(first))

        await api.post("/v1/library/items/upload", json=_upload(), headers=bearer(TOKEN))

        entry = await _ledger_entry(workspace.database, uuid.UUID(first))
        assert (entry.status, entry.charged_credits) == (LedgerStatus.RELEASED, Decimal(0))
        assert entry.unaccounted_credits == PAGE_CREDITS


class TestReferences:
    """An uploaded paper's bibliography, exported (§16.4, §32.13): extracted references were
    counted in a log line and discarded, which made the Grobid call a cost with no product."""

    ENTRIES: ClassVar[list[dict[str, Any]]] = [
        {
            "title": "Attention is all you need",
            "authors": ["Vaswani, A.", "Shazeer, N."],
            "year": "2017",
            "journal": "NeurIPS",
            "doi": "10.5555/3295222.3295349",
            "raw": "Vaswani A, Shazeer N. Attention is all you need. NeurIPS 2017.",
        },
        {
            "title": "",
            "authors": [],
            "year": "",
            "journal": "",
            "doi": "",
            "raw": "An unparsed line",
        },
    ]

    async def _paper(self, runtime: WorkspaceRuntime, owner: uuid.UUID) -> uuid.UUID:
        identifier = uuid.uuid4()
        async with runtime.database.session() as session:
            session.add(
                LibraryItem(
                    id=identifier,
                    user_id=owner,
                    kind=LibraryItemKind.UPLOAD,
                    title="paper.pdf",
                    tags=[],
                    mime="application/pdf",
                    bytes=1,
                    sha256=sha256_digest(identifier.bytes),
                    ingest_status=LibraryIngestStatus.READY,
                )
            )
            await session.flush()
            session.add(
                CorpusDocument(
                    id=identifier,
                    kind=DocumentKind.USER_UPLOAD,
                    title="paper.pdf",
                    language="en",
                    owner_user_id=owner,
                    born_digital=True,
                )
            )
            await session.flush()
            session.add(CorpusDocumentReferences(document_id=identifier, entries=self.ENTRIES))
        return identifier

    async def test_json_bibtex_and_ris(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        paper = await self._paper(workspace, student)

        as_json = await api.get(f"/v1/library/items/{paper}/references", headers=bearer(TOKEN))
        bibtex = await api.get(
            f"/v1/library/items/{paper}/references?format=bibtex", headers=bearer(TOKEN)
        )
        ris = await api.get(
            f"/v1/library/items/{paper}/references?format=ris", headers=bearer(TOKEN)
        )

        assert as_json.status_code == status.HTTP_200_OK, as_json.text
        listed = as_json.json()["references"]
        assert [entry["title"] for entry in listed] == ["Attention is all you need", ""]
        assert listed[0]["doi"] == "10.5555/3295222.3295349"
        assert bibtex.headers["content-type"].startswith("application/x-bibtex")
        assert "Attention is all you need" in bibtex.text
        assert "10.5555/3295222.3295349" in bibtex.text
        assert ris.headers["content-type"].startswith("application/x-research-info-systems")
        assert "TY  - " in ris.text
        # An entry the parser could not read is still exported, titled by what the paper printed.
        assert "An unparsed line" in bibtex.text

    async def test_an_item_with_no_stored_references_is_not_found(
        self, api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
    ) -> None:
        created = (
            await api.post(
                "/v1/library/items/upload",
                json=_upload(NOTES + uuid.uuid4().hex.encode()),
                headers=bearer(TOKEN),
            )
        ).json()

        response = await api.get(
            f"/v1/library/items/{created['id']}/references", headers=bearer(TOKEN)
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    async def test_another_students_references_are_not_found(
        self,
        api: httpx2.AsyncClient,
        identity: StubIdentityProvider,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
    ) -> None:
        paper = await self._paper(workspace, student)
        await signed_in(api, identity, OTHER)

        response = await api.get(f"/v1/library/items/{paper}/references", headers=bearer(OTHER))

        assert response.status_code == status.HTTP_404_NOT_FOUND


async def _item(runtime: WorkspaceRuntime, item_id: str) -> LibraryItem:
    async with runtime.database.session() as session:
        item = await session.get(LibraryItem, uuid.UUID(item_id))
        assert item is not None
        session.expunge(item)
        return item


class TestSimultaneousUploads:
    """§32.22's content address, under the one condition a lookup cannot survive on its own."""

    async def test_two_at_once_become_one_entry_one_job_and_one_open_hold(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        """Two simultaneous `POST`s for one file must not be two uploads.

        Both requests read "no entry yet" before either writes, which is the race the constraint
        cannot avoid on its own. The advisory lock makes the second wait for the first, find its
        entry and take the ordinary "already uploaded" path — having closed the action it opened
        in the meantime — and the unique index makes that outcome the only possible one.
        """
        data = NOTES + f"\n<!-- {uuid.uuid4()} -->\n".encode()

        first, second = await asyncio.gather(
            api.post("/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN)),
            api.post("/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN)),
        )

        assert {first.status_code, second.status_code} == {status.HTTP_201_CREATED}, (
            first.text,
            second.text,
        )
        # One entry: the same id from both, not two rows for one file.
        assert first.json()["id"] == second.json()["id"]
        # One ingestion: a second job would be a second OCR bill and a second embedding run.
        assert len(queue.jobs) == 1
        # And exactly one hold still open — the loser's was returned in full rather than expiring
        # as a charge for an ingestion nobody ran (§18.5).
        entries = await _ledger(stored)
        open_holds = [entry for entry in entries if entry.status is not LedgerStatus.RELEASED]
        assert len(open_holds) == 1

        listed = (await api.get("/v1/library/items", headers=bearer(TOKEN))).json()
        assert len(listed) == 1


class TestRemovalRestorationAndErasure:
    """§16.1's two-step lifecycle over the wire: removal is reversible, erasure is not."""

    async def _ingested(
        self,
        api: httpx2.AsyncClient,
        api_app: FastAPI,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
        data: bytes,
    ) -> str:
        """A Library upload that has been ingested and is `ready`, and its item id."""
        await api.post("/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN))
        [(_, (item_id, reservation_id))] = queue.jobs
        await stored.storage.put_named(
            StoragePrefix.TEMPORARY, item_id, data, content_type=MARKDOWN
        )
        assert (
            await workspace_jobs.ingest_library_item(
                ctx(jobs_for(api_app, stored)), item_id, reservation_id
            )
            == "ready"
        )
        return item_id

    async def test_removing_hides_the_item_and_the_identical_bytes_restore_it_for_free(
        self,
        api_app: FastAPI,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        """The whole point of soft deletion, end to end: the item comes back as *itself* — the
        same id, still `ready` — with no second ingestion and nothing charged (§16.1, §18.5)."""
        data = NOTES + f"\n<!-- {uuid.uuid4()} -->\n".encode()
        item_id = await self._ingested(api, api_app, stored, queue, data)
        charged = await _charged(stored)
        dispatched = list(queue.jobs)

        removed = await api.delete(f"/v1/library/items/{item_id}", headers=bearer(TOKEN))
        assert removed.status_code == status.HTTP_204_NO_CONTENT
        assert (await api.get("/v1/library/items", headers=bearer(TOKEN))).json() == []

        again = await api.post(
            "/v1/library/items/upload", json=_upload(data), headers=bearer(TOKEN)
        )

        assert again.status_code == status.HTTP_201_CREATED, again.text
        body = again.json()
        assert body["id"] == item_id  # the same item, not a second one for the same file
        assert body["ingest_status"] == "ready"  # it never left `ready`: nothing to redo
        assert body["upload"] is None  # it has been read: there is nothing to send
        assert queue.jobs == dispatched  # no job: nothing was re-ingested
        assert await _charged(stored) == charged  # and nothing was charged again
        listed = (await api.get("/v1/library/items", headers=bearer(TOKEN))).json()
        assert [item["id"] for item in listed] == [item_id]

    async def test_removal_destroys_nothing_and_no_route_erases(
        self,
        api_app: FastAPI,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        stored: WorkspaceRuntime,
        queue: RecordingQueue,
    ) -> None:
        """A student's `DELETE` keeps every row, and there is no route that destroys them: user
        content is retained indefinitely (§4.17), and a genuine erasure is an operator's act for a
        legitimate deletion request (`eulen.workspace.erase`), never a student's (§16.1)."""
        data = NOTES + f"\n<!-- {uuid.uuid4()} -->\n".encode()
        item_id = uuid.UUID(await self._ingested(api, api_app, stored, queue, data))

        removed = await api.delete(f"/v1/library/items/{item_id}", headers=bearer(TOKEN))
        assert removed.status_code == status.HTTP_204_NO_CONTENT
        async with stored.database.session() as session:
            kept = await session.get(LibraryItem, item_id)
            document = await session.get(CorpusDocument, item_id)
            assert kept is not None and kept.deleted_at is not None
            # The ingested document is kept — hidden rather than deleted — which is the row an
            # identical re-upload needs to hand back what the student already paid for.
            assert document is not None and document.deleted_at is not None
            chunks = (
                await session.execute(select(CorpusChunk).where(CorpusChunk.document_id == item_id))
            ).scalars()
            assert chunks.all() != []

        erased = await api.delete(f"/v1/library/items/{item_id}/permanent", headers=bearer(TOKEN))

        assert erased.status_code == status.HTTP_404_NOT_FOUND
        async with stored.database.session() as session:
            assert await session.get(LibraryItem, item_id) is not None
            assert await session.get(CorpusDocument, item_id) is not None


class TestTheLibrary:
    async def test_items_are_listed_searched_edited_and_removed(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        identity: StubIdentityProvider,
    ) -> None:
        first = (
            await api.post("/v1/library/items/upload", json=_upload(), headers=bearer(TOKEN))
        ).json()
        other_bytes = b"# Photosynthesis\n\nChloroplasts.\n"
        second = (
            await api.post(
                "/v1/library/items/upload",
                json=_upload(other_bytes, filename="photosynthesis.md", tags=["plants"]),
                headers=bearer(TOKEN),
            )
        ).json()

        everything = await api.get("/v1/library/items", headers=bearer(TOKEN))
        assert {item["id"] for item in everything.json()} == {first["id"], second["id"]}
        tagged = await api.get("/v1/library/items", params={"tag": "plants"}, headers=bearer(TOKEN))
        assert [item["id"] for item in tagged.json()] == [second["id"]]
        searched = await api.get(
            "/v1/library/items", params={"query": "mitosis"}, headers=bearer(TOKEN)
        )
        assert [item["id"] for item in searched.json()] == [first["id"]]

        edited = await api.patch(
            f"/v1/library/items/{first['id']}",
            json={"tags": ["exam"], "note": "Revise this."},
            headers=bearer(TOKEN),
        )
        assert (edited.json()["tags"], edited.json()["note"]) == (["exam"], "Revise this.")

        # Someone else's item is not theirs to read, edit or remove.
        await signed_in(api, identity, OTHER)
        for method, extra in (("get", {}), ("patch", {"json": {"note": "x"}}), ("delete", {})):
            response = await getattr(api, method)(
                f"/v1/library/items/{first['id']}", headers=bearer(OTHER), **extra
            )
            assert response.status_code == status.HTTP_404_NOT_FOUND

        removed = await api.delete(f"/v1/library/items/{first['id']}", headers=bearer(TOKEN))
        assert removed.status_code == status.HTTP_204_NO_CONTENT
        gone = await api.get(f"/v1/library/items/{first['id']}", headers=bearer(TOKEN))
        assert gone.status_code == status.HTTP_404_NOT_FOUND

    async def test_tags_and_notes_beyond_their_bounds_are_refused(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        identity: StubIdentityProvider,
    ) -> None:
        """The ceilings one Library item's tags and note carry (`library_router`): twenty tags
        of a hundred characters each, and a note of a thousand — the note sharing its bound
        with the study-group report note, because it is the same kind of thing. Every refusal
        is a validation error, before anything is stored; the trim is pinned too, because
        `" exam "` and `"exam"` are one tag."""
        created = await api.post("/v1/library/items/upload", json=_upload(), headers=bearer(TOKEN))
        assert created.status_code == status.HTTP_201_CREATED, created.text
        item_id = created.json()["id"]

        for payload in (
            {"tags": [f"tag-{n}" for n in range(21)]},
            {"tags": ["x" * 101]},
            {"tags": [""]},
            {"note": "x" * 1_001},
        ):
            refused = await api.patch(
                f"/v1/library/items/{item_id}", json=payload, headers=bearer(TOKEN)
            )
            assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, payload

        trimmed = await api.patch(
            f"/v1/library/items/{item_id}",
            json={"tags": ["  exam  "], "note": "  Revise this.  "},
            headers=bearer(TOKEN),
        )
        assert (trimmed.json()["tags"], trimmed.json()["note"]) == (["exam"], "Revise this.")

    async def test_a_source_is_bookmarked_and_a_passage_pinned(
        self,
        api: httpx2.AsyncClient,
        student: uuid.UUID,
        workspace: WorkspaceRuntime,
        identity: StubIdentityProvider,
    ) -> None:
        async with workspace.database.session() as session:
            document = await corpus.add_document(
                session,
                kind=DocumentKind.BOOK,
                title="Molecular Biology of the Cell",
                language="en",
                licence_cleared_at=datetime.now(UTC),
            )
            chunk = await corpus.add_chunk(
                session,
                document,
                body="Mitosis separates the chromosomes into two identical sets.",
                order_index=0,
                page=12,
                bbox={"top": 0.05, "left": 0.1, "width": 0.6, "height": 0.015},
                english_configuration="english",
                arabic_configuration="arabic",
            )
            thread = Thread(id=uuid.uuid4(), user_id=student, title=None)
            session.add(thread)
            await session.flush()
            message_id = uuid.uuid4()
            message = Message(
                id=message_id,
                thread_id=thread.id,
                role=MessageRole.ASSISTANT,
                content='"two identical sets" [1, p. 12]',
                parent_message_id=None,
                branch_root_id=message_id,
                sequence=0,
            )
            session.add(message)
            await session.flush()
            citation = MessageCitation(
                id=uuid.uuid4(),
                message_id=message.id,
                chunk_id=chunk.id,
                quote="two identical sets",
                char_start=38,
                char_end=56,
                page=12,
                verified=True,
            )
            session.add(citation)
            await session.flush()
            document_id, citation_id = document.id, citation.id

        bookmarked = await api.post(
            "/v1/library/items/bookmark",
            json={"document_id": str(document_id), "tags": ["reading"]},
            headers=bearer(TOKEN),
        )
        assert bookmarked.status_code == status.HTTP_201_CREATED, bookmarked.text
        assert bookmarked.json()["bookmarked_document_id"] == str(document_id)
        missing = await api.post(
            "/v1/library/items/bookmark",
            json={"document_id": str(uuid.uuid4())},
            headers=bearer(TOKEN),
        )
        assert missing.status_code == status.HTTP_404_NOT_FOUND

        pinned = await api.post(
            "/v1/library/items/pin",
            json={"message_citation_id": str(citation_id), "note": "Key definition"},
            headers=bearer(TOKEN),
        )
        assert pinned.status_code == status.HTTP_201_CREATED, pinned.text
        assert pinned.json()["note"] == "Key definition"

        await signed_in(api, identity, OTHER)
        stolen = await api.post(
            "/v1/library/items/pin",
            json={"message_citation_id": str(citation_id)},
            headers=bearer(OTHER),
        )
        assert stolen.status_code == status.HTTP_404_NOT_FOUND
