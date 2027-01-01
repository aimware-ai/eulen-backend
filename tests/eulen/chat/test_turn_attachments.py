"""A file a student attaches reaches the answer written to them (§4.3, §7.7, §9.3, §21.4).

**The first build ingested attachments and then never read them.** `message_attachments` was
declared and written nowhere, the submit request had no field naming a file, and the turn
assembler's `attachments` argument was handed nothing — so a student could upload a lecture,
see it marked ready, and be answered by a model that had never been shown it. What is proved
here is the whole path, against the real application and real Postgres: the request names the
file, the turn owns it, the model is shown its text inside the delimiters, a file that cannot
be shown is *said* to be missing rather than silently absent, and the file stays with the
thread for every later turn.
"""

from __future__ import annotations

import hashlib
import io
import json
import threading
import uuid
import zipfile
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI, status
from sqlalchemy import select, update
from sqlalchemy.pool import QueuePool

from eulen.accounts.errors import ErrorCode
from eulen.accounts.models import User
from eulen.chat import attachment_context, service
from eulen.chat.attachments import Attachment, IngestStatus, MessageAttachment
from eulen.chat.models import Message, MessageRole, Thread, TurnRequest
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime
from eulen.chat.streaming import EventKind
from eulen.data.engine import Database
from eulen.data.objects import StoragePrefix, content_addressed_key, sha256_digest
from eulen.inference.wire import (
    ATTACHMENT_PENDING,
    ATTACHMENT_RETRACTED,
    ATTACHMENT_UNREADABLE,
    AttachmentState,
)
from eulen.knowledge.external.credibility import CredibilityStore
from eulen.knowledge.ingestion import sniff as sniffing
from eulen.knowledge.ingestion import staging
from eulen.knowledge.ingestion.staging import staged_key
from eulen.knowledge.models import CorpusChunk, CorpusDocument, DocumentKind
from tests.conftest import bearer
from tests.eulen.chat.conftest import answering, install
from tests.eulen.chat.test_turn_queue import TOKEN, _events, _kinds, _thread, student

__all__ = ["student"]  # the fixture this module requests

pytestmark = pytest.mark.usefixtures("api_app")

LECTURE = "The mitochondrion is the site of oxidative phosphorylation, ATTACHED-LECTURE-MARKER."


class _Recorder:
    """Every request body the model was sent, so what it was shown is a string test."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.bodies.append(json.loads(request.content))
        return answering()(request)

    def streamed(self) -> list[str]:
        return [json.dumps(body, ensure_ascii=False) for body in self.bodies if body.get("stream")]


async def _file(
    database: Database,
    owner: uuid.UUID,
    status_: IngestStatus,
    *,
    text: str | None = LECTURE,
    filename: str = "lecture.pdf",
    chunks: tuple[tuple[str, int], ...] | None = None,
    mime: str = "application/pdf",
) -> uuid.UUID:
    """An attachment as ingestion leaves it: the row, and — where it is ready — the document
    and chunks the job wrote under the attachment's own id (§10.6). `chunks` replaces the one
    chunk of `text` with `(text, carried_characters)` rows in order."""
    identifier = uuid.uuid4()
    digest = uuid.uuid4().hex * 2
    async with database.session() as session:
        session.add(
            Attachment(
                id=identifier,
                owner_user_id=owner,
                filename=filename,
                storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
                mime=mime,
                bytes=len(text or ""),
                sha256=digest,
                ingest_status=status_,
            )
        )
        await session.flush()
        if text is not None and status_ is IngestStatus.READY:
            session.add(
                CorpusDocument(
                    id=identifier,
                    kind=DocumentKind.USER_UPLOAD,
                    title=filename,
                    language="en",
                    owner_user_id=owner,
                    born_digital=True,
                )
            )
            await session.flush()
            for index, (body, carried) in enumerate(chunks or ((text, 0),)):
                session.add(
                    CorpusChunk(
                        document_id=identifier,
                        text=body,
                        token_count=20,
                        order_index=index,
                        page=None,
                        carried_characters=carried,
                    )
                )
    return identifier


class _Storage:
    """An object store holding one image, recording what was read from it."""

    def __init__(self, image: bytes) -> None:
        self.image = image
        self.reads: list[str] = []

    async def get(self, key: str) -> bytes:
        self.reads.append(key)
        return self.image


def _png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _escaped(text: str) -> str:
    """`text` as it appears inside the recorder's JSON dump (`ensure_ascii=False`)."""
    return json.dumps(text, ensure_ascii=False)[1:-1]


def _runtime(api_app: FastAPI) -> ChatRuntime:
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, ChatRuntime)
    return runtime


async def _post(
    api: httpx2.AsyncClient, thread_id: str, content: str, *attachments: uuid.UUID
) -> httpx2.Response:
    return await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": content, "attachment_ids": [str(item) for item in attachments]},
        headers=bearer(TOKEN),
    )


async def test_a_ready_file_is_shown_to_the_model_inside_its_delimiters(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    attachment = await _file(runtime.database, uuid.UUID(student), IngestStatus.READY)
    thread_id = await _thread(api)

    response = await _post(api, thread_id, "Summarise the attached lecture", attachment)

    assert response.status_code == status.HTTP_200_OK, response.text
    assert _kinds(response)[-1] == EventKind.DONE.value
    shown = recorder.streamed()
    assert len(shown) == 1
    assert "ATTACHED-LECTURE-MARKER" in shown[0]
    assert "[attachment: lecture.pdf]" in shown[0]
    assert "[end of attachment: lecture.pdf]" in shown[0]


async def test_a_file_that_is_a_retracted_paper_says_so_to_the_model(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """A whole file is in front of the model with no passage and so no passage's note (§32.167)."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    title = "Mitosis and the Separation of Chromosomes in Cultured Human Cells"
    abstract = "Mitosis separates the chromosomes of a cell before it divides in two. " * 10
    attachment = await _file(
        runtime.database,
        uuid.UUID(student),
        IngestStatus.READY,
        text=f"{title}\n\nA. Author 1\n\n{abstract}",
    )
    async with runtime.database.session() as session:
        document = await session.get_one(CorpusDocument, attachment)
        document.stated_dois = ["10.5555/the.paper"]
        await session.execute(
            update(CorpusChunk).values(page=1, bbox={"x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.9})
        )
    thread_id = await _thread(api)
    await _post(api, thread_id, "Summarise the attached paper", attachment)
    async with runtime.database.session() as session:
        store = CredibilityStore()
        await store.set_retracted(session, ["10.5555/the.paper"], now=datetime.now(UTC))
        await store.entitle(session, {"10.5555/the.paper": f"RETRACTED: {title}"})
    await _post(api, thread_id, "And what does it conclude?")

    before, after = recorder.streamed()
    assert _escaped(ATTACHMENT_RETRACTED) not in before
    assert after.count(_escaped(ATTACHMENT_RETRACTED)) == 1


async def test_a_file_read_back_from_overlapping_chunks_shows_each_line_once(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The chunks overlap so a straddling claim is quotable from one of them, and the file the
    model reads is put back from them: each chunk's recorded repeat is removed, so the line
    both chunks hold is shown once and the function keeps its indentation."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    repeated = "    product = width * height"
    attachment = await _file(
        runtime.database,
        uuid.UUID(student),
        IngestStatus.READY,
        filename="area.py",
        chunks=(
            (f"def area(width, height):\n{repeated}", 0),
            (f"{repeated}\n    return product  # CARRIED-MARKER", len(repeated)),
        ),
    )
    thread_id = await _thread(api)

    response = await _post(api, thread_id, "Explain the attached function", attachment)

    assert response.status_code == status.HTTP_200_OK, response.text
    shown = recorder.streamed()
    assert len(shown) == 1
    whole = f"def area(width, height):\n{repeated}\n    return product  # CARRIED-MARKER"
    assert _escaped(whole) in shown[0]
    assert shown[0].count(_escaped(repeated)) == 1


async def test_a_file_is_measured_against_the_budget_without_its_overlap(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The budget (65,536 bytes here) is a bound on what the model reads, and it reads each
    overlap once: two chunks of 40,000 bytes that share 30,000 are a 50,000-byte file, which
    fits — counted twice it was 80,000 and the file was withheld as too large."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    shared = "s" * 30_000
    attachment = await _file(
        runtime.database,
        uuid.UUID(student),
        IngestStatus.READY,
        filename="notes.txt",
        chunks=(
            ("OPENING-MARKER " + "a" * 9_985 + shared, 0),
            (shared + "b" * 9_985 + " CLOSING-MARKER", len(shared)),
        ),
    )
    thread_id = await _thread(api)

    response = await _post(api, thread_id, "Summarise the attached notes", attachment)

    assert response.status_code == status.HTTP_200_OK, response.text
    shown = recorder.streamed()
    assert len(shown) == 1
    assert "OPENING-MARKER" in shown[0]
    assert "CLOSING-MARKER" in shown[0]
    assert shown[0].count(shared) == 1


async def test_the_file_belongs_to_the_message_and_stays_with_the_thread(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Rendered in place inside the message that carried it, so a later question about the file
    is answered with the file still in view."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    attachment = await _file(runtime.database, uuid.UUID(student), IngestStatus.READY)
    thread_id = await _thread(api)

    await _post(api, thread_id, "Summarise the attached lecture", attachment)
    follow_up = await _post(api, thread_id, "And what about the second paragraph?")

    assert follow_up.status_code == status.HTTP_200_OK, follow_up.text
    shown = recorder.streamed()
    assert len(shown) == 2
    assert "ATTACHED-LECTURE-MARKER" in shown[1]
    async with runtime.database.session() as session:
        carried = list((await session.execute(select(MessageAttachment))).scalars())
        carrier = await session.get(Message, carried[0].message_id)
    assert len(carried) == 1
    assert carried[0].attachment_id == attachment
    assert carrier is not None
    assert carrier.role is MessageRole.USER


async def test_another_students_file_is_not_found_and_nothing_is_stored(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    runtime = install(api_app, answering())
    async with runtime.database.session() as session:
        stranger = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(stranger)
        await session.flush()
        stranger_id = stranger.id
    theirs = await _file(runtime.database, stranger_id, IngestStatus.READY)
    thread_id = await _thread(api)

    # Their file, and a file that does not exist: the same answer for both (§21.2).
    for attachment in (theirs, uuid.uuid4()):
        response = await _post(api, thread_id, "Read this", attachment)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["error"]["code"] == ErrorCode.NOT_FOUND.value

    async with runtime.database.session() as session:
        assert (await session.execute(select(TurnRequest))).first() is None
        assert (await session.execute(select(MessageAttachment))).first() is None


async def test_more_than_ten_files_on_one_message_is_refused(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    install(api_app, answering())
    thread_id = await _thread(api)

    response = await _post(api, thread_id, "Read all of these", *(uuid.uuid4() for _ in range(11)))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_a_file_that_failed_is_said_to_be_missing_rather_than_left_out(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """A model not told a file exists answers as though it had read it; one told it is empty
    answers as though the file were."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    attachment = await _file(
        runtime.database, uuid.UUID(student), IngestStatus.FAILED, filename="scan.pdf"
    )
    thread_id = await _thread(api)

    response = await _post(api, thread_id, "Summarise the attached scan", attachment)

    assert response.status_code == status.HTTP_200_OK, response.text
    shown = recorder.streamed()[0]
    assert _escaped(ATTACHMENT_UNREADABLE.format(label="scan.pdf")) in shown
    assert "ATTACHED-LECTURE-MARKER" not in shown


async def test_a_turn_waits_for_a_file_still_being_read_and_then_answers_without_it(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The wait is visible (an `attachments_pending` event) and bounded; past the bound the turn
    answers and the model is told, in a fixed placeholder, that the file was still being read —
    an honest absence, not a hang."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    setattr(
        api_app.state,
        STATE_ATTRIBUTE,
        replace(
            runtime,
            settings=runtime.settings.model_copy(update={"attachment_ready_wait_seconds": 1.0}),
        ),
    )
    attachment = await _file(
        runtime.database, uuid.UUID(student), IngestStatus.PROCESSING, filename="scan.pdf"
    )
    thread_id = await _thread(api)

    response = await _post(api, thread_id, "Summarise the attached scan", attachment)

    assert response.status_code == status.HTTP_200_OK, response.text
    kinds = _kinds(response)
    assert EventKind.ATTACHMENTS_PENDING.value in kinds
    assert kinds[-1] == EventKind.DONE.value
    pending = next(
        payload for kind, payload in _events(response.text) if kind == "attachments_pending"
    )
    assert pending["count"] == 1
    assert _escaped(ATTACHMENT_PENDING.format(label="scan.pdf")) in recorder.streamed()[0]


async def test_a_turn_does_not_wait_for_a_file_that_becomes_ready_in_time(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The wait ends the moment nothing is pending, so a file that finishes during it is
    answered from — not a fixed delay."""
    import asyncio

    recorder = _Recorder()
    runtime = install(api_app, recorder)
    attachment = await _file(
        runtime.database, uuid.UUID(student), IngestStatus.PROCESSING, text=None
    )
    thread_id = await _thread(api)

    async def finish() -> None:
        await asyncio.sleep(0.3)
        async with runtime.database.session() as session:
            row = await session.get(Attachment, attachment)
            assert row is not None
            row.ingest_status = IngestStatus.READY
            session.add(
                CorpusDocument(
                    id=attachment,
                    kind=DocumentKind.USER_UPLOAD,
                    title="lecture.pdf",
                    language="en",
                    owner_user_id=uuid.UUID(student),
                    born_digital=True,
                )
            )
            await session.flush()
            session.add(
                CorpusChunk(
                    document_id=attachment, text=LECTURE, token_count=20, order_index=0, page=None
                )
            )

    finishing = asyncio.create_task(finish())
    response = await _post(api, thread_id, "Summarise the attached lecture", attachment)
    await finishing

    assert response.status_code == status.HTTP_200_OK, response.text
    assert "ATTACHED-LECTURE-MARKER" in recorder.streamed()[0]


async def test_an_image_reaches_the_model_as_its_text_and_its_pixels(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Founder decision 2026-12-15: an image is sent as its pixels beside the text OCR read."""
    recorder = _Recorder()
    storage = _Storage(_png())
    runtime = install(api_app, recorder, storage=storage)  # type: ignore[arg-type]
    attachment = await _file(
        runtime.database,
        uuid.UUID(student),
        IngestStatus.READY,
        filename="board.png",
        mime="image/png",
    )
    thread_id = await _thread(api)

    response = await _post(api, thread_id, "Explain the board", attachment)

    assert response.status_code == status.HTTP_200_OK, response.text
    assert storage.reads
    streamed = [body for body in recorder.bodies if body.get("stream")]
    assert len(streamed) == 1
    question = streamed[0]["messages"][-1]
    parts = question["content"]
    assert isinstance(parts, list)
    assert "ATTACHED-LECTURE-MARKER" in parts[0]["text"]
    assert {"type": "text", "text": "[image: board.png]"} in parts
    assert parts[-1]["type"] == "image_url"
    assert parts[-1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


async def test_a_picture_that_cannot_be_fetched_is_said_to_be_unreadable(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """With no words in it either, nothing of it reaches the model, and "too large" would be
    untrue. The bucket is asked with no transaction open: a slow one holds no connection."""
    database = _runtime(api_app).database
    pool = database.engine.pool
    assert isinstance(pool, QueuePool)
    held: list[int] = []

    async def fetch(key: str) -> bytes:
        held.append(pool.checkedout())
        return b"not an image"

    picture = await _file(
        database,
        uuid.UUID(student),
        IngestStatus.READY,
        text=None,
        filename="graph.png",
        mime="image/png",
    )
    thread_id = await _thread(api)
    async with database.session() as session:
        thread = await session.get(Thread, uuid.UUID(thread_id))
        assert thread is not None
        message = await service.append(
            session,
            thread,
            role=MessageRole.USER,
            content="What does it show?",
            parent=None,
            author=uuid.UUID(student),
        )
        await attachment_context.attach(session, message.id, [picture])

    carried = await attachment_context.wire_attachments(
        database,
        [message.id],
        byte_budget=65_536,
        storage=SimpleNamespace(get=fetch),  # type: ignore[arg-type]
    )

    assert [item.state for item in carried[message.id]] == [AttachmentState.UNREADABLE]
    assert held == [0]


@pytest.mark.parametrize("genuine", [True, False], ids=["verified", "another-file"])
async def test_a_picture_still_being_read_is_shown_from_the_students_own_copy(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str, genuine: bool
) -> None:
    """Its text may be slow to come, and its pixels do not wait for it. Only the student's own
    staged copy is read, and only bytes that are the ones declared are shown: a digest alone never
    reaches the file, or the rendering, that someone else uploaded under it."""
    database = _runtime(api_app).database
    data = _png()
    digest = hashlib.sha256(data).hexdigest()
    picture = await _file(
        database,
        uuid.UUID(student),
        IngestStatus.PROCESSING,
        filename="graph.png",
        mime="image/png",
    )
    thread_id = await _thread(api)
    async with database.session() as session:
        row = await session.get(Attachment, picture)
        assert row is not None
        row.sha256 = digest
        thread = await session.get(Thread, uuid.UUID(thread_id))
        assert thread is not None
        message = await service.append(
            session,
            thread,
            role=MessageRole.USER,
            content="What does it show?",
            parent=None,
            author=uuid.UUID(student),
        )
        await attachment_context.attach(session, message.id, [picture])
    # Someone else's rendering of the same digest is already held by this process.
    attachment_context._rendered[digest] = "data:image/jpeg;base64,SOMEONE-ELSES"
    storage = _Storage(data if genuine else b"not that file")

    carried = await attachment_context.wire_attachments(
        database,
        [message.id],
        byte_budget=65_536,
        storage=storage,  # type: ignore[arg-type]
    )
    attachment_context._rendered.pop(digest, None)

    (shown,) = carried[message.id]
    assert storage.reads == [staged_key(picture)]
    if genuine:
        assert shown.state is AttachmentState.INCLUDED
        assert shown.image is not None
        assert "SOMEONE-ELSES" not in shown.image
    else:
        assert (shown.state, shown.image) == (AttachmentState.PENDING, None)


async def _carrying(
    api: httpx2.AsyncClient, database: Database, student: str, data: bytes, status_: IngestStatus
) -> tuple[uuid.UUID, uuid.UUID]:
    """A message that carries `data`, declared as a PNG; the message's id and the file's."""
    picture = await _file(
        database, uuid.UUID(student), status_, text=None, filename="graph.png", mime="image/png"
    )
    thread_id = await _thread(api)
    async with database.session() as session:
        row = await session.get(Attachment, picture)
        thread = await session.get(Thread, uuid.UUID(thread_id))
        assert row is not None and thread is not None
        row.sha256 = hashlib.sha256(data).hexdigest()
        message = await service.append(
            session,
            thread,
            role=MessageRole.USER,
            content="What does it show?",
            parent=None,
            author=uuid.UUID(student),
        )
        await attachment_context.attach(session, message.id, [picture])
    return message.id, picture


async def test_a_container_declared_as_a_picture_is_refused_unopened_and_holds_up_nobody(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zip of half a million entries takes seconds to list, and hashing a large file takes long
    enough to notice. Neither may be done where every other turn is waiting."""
    database = _runtime(api_app).database
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as made:
        made.writestr("a", "b")

    def opened(*_: Any, **__: Any) -> None:
        raise AssertionError("a container was opened")

    monkeypatch.setattr(sniffing, "_zip_member_type", opened)
    monkeypatch.setattr(sniffing, "_is_recording", opened)
    recording = b"\x00\x00\x00\x18ftypisom" + bytes(64)
    for hostile in (archive.getvalue(), recording):
        message, _ = await _carrying(api, database, student, hostile, IngestStatus.PROCESSING)
        carried = await attachment_context.wire_attachments(
            database,
            [message],
            byte_budget=65_536,
            storage=_Storage(hostile),  # type: ignore[arg-type]
        )
        assert carried[message][0].state is AttachmentState.PENDING

    threads: list[threading.Thread] = []

    def digest(data: bytes) -> str:
        threads.append(threading.current_thread())
        return sha256_digest(data)

    monkeypatch.setattr(staging, "sha256_digest", digest)
    data = _png()
    message, _ = await _carrying(api, database, student, data, IngestStatus.PROCESSING)
    carried = await attachment_context.wire_attachments(
        database,
        [message],
        byte_budget=65_536,
        storage=_Storage(data),  # type: ignore[arg-type]
    )
    assert carried[message][0].image is not None
    assert threads and threading.main_thread() not in threads


async def test_a_picture_that_became_ready_during_the_turn_is_shown_from_where_it_is_kept(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Its staged copy goes once it is read, which may be after this turn looked at the row."""
    database = _runtime(api_app).database
    data = _png()
    message, picture = await _carrying(api, database, student, data, IngestStatus.PROCESSING)

    class Finished(_Storage):
        async def get(self, key: str) -> bytes:
            if key != staged_key(picture):
                return await super().get(key)
            async with database.session() as session:
                row = await session.get(Attachment, picture)
                assert row is not None
                row.ingest_status = IngestStatus.READY
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

    attachment_context._rendered.clear()
    storage = Finished(data)
    carried = await attachment_context.wire_attachments(
        database,
        [message],
        byte_budget=65_536,
        storage=storage,  # type: ignore[arg-type]
    )

    assert carried[message][0].image is not None
    assert len(storage.reads) == 1


async def test_a_pdf_is_never_read_from_storage_for_the_model(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    recorder = _Recorder()
    storage = _Storage(_png())
    runtime = install(api_app, recorder, storage=storage)  # type: ignore[arg-type]
    attachment = await _file(runtime.database, uuid.UUID(student), IngestStatus.READY)
    thread_id = await _thread(api)

    response = await _post(api, thread_id, "Summarise the attached lecture", attachment)

    assert response.status_code == status.HTTP_200_OK, response.text
    assert storage.reads == []
    assert isinstance(recorder.bodies[-1]["messages"][-1]["content"], str)
