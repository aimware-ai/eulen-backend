"""§7.3's branches as a client meets them, and the files a message carried (§7.6, §7.7).

**Choosing a branch is reading.** `GET /v1/threads/{id}?through_message_id=` returns root → the
chosen message → its newest descendants, every message saying which sibling its arrows switch
to; nothing is stored, so no other reader's view moves. **Continuing a branch is writing**: a
message sent with `through_message_id` attaches at that branch's tip as it stands when its turn
starts (§7.9), and — holding the thread's newest message — makes that branch the present.

Every message also lists the files it carried, read in one query for the whole thread.

Against the real application, real Postgres and the real conductor; only the provider is
answered in-process (`conftest`).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import event, func, select
from sqlalchemy.engine import Connection

from eulen.chat.attachment_context import MAXIMUM_ATTACHMENTS_PER_MESSAGE
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.models import Message, TurnRequest, TurnRequestStatus
from eulen.chat.streaming import EventKind
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import answering, install, paused
from tests.eulen.chat.test_turn_attachments import LECTURE, _file
from tests.eulen.chat.test_turn_queue import (
    STRANGER,
    TOKEN,
    _answering,
    _events,
    _kinds,
    _signed_in,
    _thread,
    _waiting,
    student,
)

__all__ = ["student"]  # the fixture this module requests

pytestmark = pytest.mark.usefixtures("api_app")


async def _send(
    api: httpx2.AsyncClient,
    thread_id: str,
    content: str,
    *,
    through: str | None = None,
    mode: str = "queue",
    key: str | None = None,
    attachments: list[str] | None = None,
) -> httpx2.Response:
    body: dict[str, Any] = {"content": content, "mode": mode}
    if through is not None:
        body["through_message_id"] = through
    if attachments is not None:
        body["attachment_ids"] = attachments
    headers = bearer(TOKEN) | ({"Idempotency-Key": key} if key else {})
    return await api.post(f"/v1/threads/{thread_id}/messages", json=body, headers=headers)


async def _read(
    api: httpx2.AsyncClient, thread_id: str, *, through: str | None = None, token: str = TOKEN
) -> httpx2.Response:
    params = {"through_message_id": through} if through is not None else None
    return await api.get(f"/v1/threads/{thread_id}", params=params, headers=bearer(token))


async def _messages(
    api: httpx2.AsyncClient, thread_id: str, *, through: str | None = None
) -> list[dict[str, Any]]:
    read = await _read(api, thread_id, through=through)
    assert read.status_code == status.HTTP_200_OK, read.text
    messages: list[dict[str, Any]] = read.json()["messages"]
    return messages


def _contents(messages: list[dict[str, Any]]) -> list[str]:
    return [message["content"] for message in messages]


async def _forked(api: httpx2.AsyncClient, thread_id: str) -> tuple[dict[str, Any], ...]:
    """`Q1 → A → Q2 → A`, then `Q2` edited: the present is `Q1 → A → Q2' → A`.

    Returns the original Q2, its answer and the edited Q2'."""
    for question in ("Q1", "Q2"):
        sent = await _send(api, thread_id, question)
        assert sent.status_code == status.HTTP_200_OK, sent.text
    original = await _messages(api, thread_id)
    edited = await api.patch(
        f"/v1/messages/{original[2]['id']}", json={"content": "Q2, edited"}, headers=bearer(TOKEN)
    )
    assert edited.status_code == status.HTTP_200_OK, edited.text
    present = await _messages(api, thread_id)
    assert [present[0]["content"], present[2]["content"]] == ["Q1", "Q2, edited"]
    return original[2], original[3], present[2]


# ------------------------------------------------------------------ reading a branch ---


async def test_a_reader_switches_branches_by_the_ids_the_arrows_carry(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The arrows name the sibling to switch to, and reading through it returns that branch
    with its own counts — while the thread's present is untouched."""
    install(api_app, answering())
    thread_id = await _thread(api)
    original, _, edited = await _forked(api, thread_id)

    assert (edited["branch_position"], edited["branch_total"]) == (2, 2)
    assert edited["branch_previous_id"] == original["id"]
    assert edited["branch_next_id"] is None

    older = await _messages(api, thread_id, through=edited["branch_previous_id"])

    assert _contents(older)[2] == "Q2"
    assert len(older) == 4
    shown = older[2]
    assert (shown["branch_position"], shown["branch_total"]) == (1, 2)
    assert (shown["branch_previous_id"], shown["branch_next_id"]) == (None, edited["id"])
    assert all(message["branch_total"] == 1 for message in older[:2] + older[3:])
    assert _contents(await _messages(api, thread_id))[2] == "Q2, edited", "reading moved nothing"
    # A message deeper on the branch names it as well as its first message does.
    assert _contents(await _messages(api, thread_id, through=older[3]["id"])) == _contents(older)


async def test_a_branch_that_is_not_this_threads_or_is_hidden_is_not_found(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """§21.2 and §7.4: a reader is never shown a path to a message that is someone else's, in
    another thread, absent, or hidden — and every one of them is the same answer."""
    install(api_app, answering())
    thread_id = await _thread(api)
    other_thread = await _thread(api)
    assert (await _send(api, other_thread, "elsewhere")).status_code == status.HTTP_200_OK
    elsewhere = (await _messages(api, other_thread))[0]["id"]
    original, answer, _ = await _forked(api, thread_id)
    hidden = await api.delete(f"/v1/messages/{original['id']}", headers=bearer(TOKEN))
    assert hidden.status_code == status.HTTP_204_NO_CONTENT

    for through in (elsewhere, original["id"], str(uuid.uuid4())):
        read = await _read(api, thread_id, through=through)
        assert read.status_code == status.HTTP_404_NOT_FOUND
        assert read.json()["error"]["code"] == "not_found"
    edited = (await _messages(api, thread_id))[2]
    # The hidden question is never offered; the answer it had stands at the fork in its place.
    assert (edited["branch_position"], edited["branch_total"]) == (2, 2)
    assert edited["branch_previous_id"] == answer["id"]
    kept = await _messages(api, thread_id, through=answer["id"])
    assert [message["id"] for message in kept][2] == answer["id"]


# --------------------------------------------------------------- continuing a branch ---


async def test_a_message_sent_on_an_older_branch_continues_it_and_makes_it_the_present(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The expected behaviour of every forked chat: reply while reading the original branch and
    the reply continues it; it is then the newest message, so it is the present — and the
    edited branch is still one arrow away."""
    install(api_app, answering())
    thread_id = await _thread(api)
    original, answer, edited = await _forked(api, thread_id)

    sent = await _send(api, thread_id, "Q3", through=answer["id"])

    assert sent.status_code == status.HTTP_200_OK, sent.text
    assert _kinds(sent)[-1] == EventKind.DONE.value
    present = await _messages(api, thread_id)
    assert _contents(present)[:5] == ["Q1", present[1]["content"], "Q2", answer["content"], "Q3"]
    assert len(present) == 6
    assert present[4]["parent_message_id"] == answer["id"]
    assert present[2]["branch_next_id"] == edited["id"]
    assert present[2]["id"] == original["id"]


async def test_a_message_naming_no_visible_message_of_the_thread_is_refused_and_stores_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Refused up front (§7.9), while the student still has their words: the same `not_found`
    for another thread's message, a hidden one and one that does not exist."""
    runtime = install(api_app, answering())
    thread_id = await _thread(api)
    other_thread = await _thread(api)
    assert (await _send(api, other_thread, "elsewhere")).status_code == status.HTTP_200_OK
    elsewhere = (await _messages(api, other_thread))[0]["id"]
    original, _, _ = await _forked(api, thread_id)
    await api.delete(f"/v1/messages/{original['id']}", headers=bearer(TOKEN))
    async with runtime.database.session() as session:
        before = await session.scalar(select(func.count()).select_from(TurnRequest))

    for through in (elsewhere, original["id"], str(uuid.uuid4())):
        refused = await _send(api, thread_id, "lost", through=through)
        assert refused.status_code == status.HTTP_404_NOT_FOUND, refused.text
        assert refused.json()["error"]["code"] == "not_found"

    async with runtime.database.session() as session:
        assert await session.scalar(select(func.count()).select_from(TurnRequest)) == before


async def test_messages_queued_on_one_branch_follow_each_other_instead_of_forking_it(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Where a queued message attaches is decided when its turn starts (§7.9): two sent while
    the present was being answered, both naming the end of the older branch the student was
    reading, extend that branch one after the other — the second follows the first's answer."""
    install(api_app, answering())
    thread_id = await _thread(api)
    _, answer, _ = await _forked(api, thread_id)
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))

    running = asyncio.create_task(_send(api, thread_id, "RUNNING"))
    await _answering(runtime, "RUNNING")
    first = asyncio.create_task(_send(api, thread_id, "BRANCH-ONE", through=answer["id"]))
    await _waiting(runtime, 1)
    second = asyncio.create_task(_send(api, thread_id, "BRANCH-TWO", through=answer["id"]))
    await _waiting(runtime, 2)
    gate.set()
    responses = await asyncio.gather(running, first, second)

    assert all(_kinds(response)[-1] == EventKind.DONE.value for response in responses)
    present = await _messages(api, thread_id)
    assert _contents(present)[2:5] == ["Q2", answer["content"], "BRANCH-ONE"]
    assert _contents(present)[6] == "BRANCH-TWO"
    assert present[6]["parent_message_id"] == present[5]["id"]
    assert all(message["branch_total"] == 1 for message in present[3:])
    edited_branch = await _messages(api, thread_id, through=present[2]["branch_next_id"])
    assert _contents(edited_branch)[4] == "RUNNING"


async def test_a_steer_continues_the_branch_it_names(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Steer is "stop and handle this now" wherever the student is: the running answer keeps
    what it wrote, and the steer is answered on the branch it named."""
    install(api_app, answering())
    thread_id = await _thread(api)
    _, answer, _ = await _forked(api, thread_id)
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))

    running = asyncio.create_task(_send(api, thread_id, "RUNNING"))
    await _answering(runtime, "RUNNING")
    steered = await _send(api, thread_id, "STEERED", through=answer["id"], mode="steer")
    interrupted = await running

    assert _kinds(interrupted)[-1] == EventKind.STOPPED.value
    assert _kinds(steered)[-1] == EventKind.DONE.value
    present = await _messages(api, thread_id)
    assert _contents(present)[2:5] == ["Q2", answer["content"], "STEERED"]


async def test_a_waiting_message_whose_branch_was_hidden_is_refused_when_its_turn_comes(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Re-checked when it starts, as an edit is (§7.9): the message it continued was hidden
    while it waited, so it is refused `not_found`, never charged, and the thread moves on."""
    install(api_app, answering())
    thread_id = await _thread(api)
    _, answer, _ = await _forked(api, thread_id)
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))

    running = asyncio.create_task(_send(api, thread_id, "RUNNING"))
    await _answering(runtime, "RUNNING")
    waiting = asyncio.create_task(_send(api, thread_id, "ORPHANED", through=answer["id"]))
    [queued] = await _waiting(runtime, 1)
    hidden = await api.delete(f"/v1/messages/{answer['id']}", headers=bearer(TOKEN))
    assert hidden.status_code == status.HTTP_204_NO_CONTENT
    gate.set()
    _, refused = await asyncio.gather(running, waiting)

    assert _events(refused.text)[-1] == (EventKind.ERROR.value, {"code": "not_found"})
    async with runtime.database.session() as session:
        stored = await session.get(TurnRequest, queued.id)
        assert stored is not None
        assert stored.status is TurnRequestStatus.REFUSED
        assert stored.generation_id is None, "never started, never charged"
        assert (
            await session.scalar(
                select(func.count()).select_from(Message).where(Message.content == "ORPHANED")
            )
            == 0
        )


async def test_a_repeated_submission_on_a_branch_is_the_same_submission(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """§26.3: a retry with the same key is answered as the first was, whatever it names."""
    runtime = install(api_app, answering())
    thread_id = await _thread(api)
    _, answer, _ = await _forked(api, thread_id)
    key = uuid.uuid4().hex

    first = await _send(api, thread_id, "Q3", through=answer["id"], key=key)
    retried = await _send(api, thread_id, "Q3", through=answer["id"], key=key)

    assert (
        _events(first.text)[0][1]["request"]["id"] == _events(retried.text)[0][1]["request"]["id"]
    )
    async with runtime.database.session() as session:
        asked = await session.scalar(
            select(func.count()).select_from(Message).where(Message.content == "Q3")
        )
    assert asked == 1


# ------------------------------------------------------------- the files on a message ---


async def test_a_message_lists_the_files_it_carried_and_an_edit_carries_them_again(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """What a chat bubble needs — name, type, size, reading state, pages, why it failed — and
    nothing of how it is stored or read (§26.3). An edit references its source's files (§4.3),
    so the edited message shows them too."""
    runtime = install(api_app, answering())
    ready = await _file(runtime.database, uuid.UUID(student), IngestStatus.READY)
    failed = await _file(
        runtime.database, uuid.UUID(student), IngestStatus.FAILED, filename="scan.png"
    )
    async with runtime.database.session() as session:
        stored = await session.get(Attachment, failed)
        assert stored is not None
        stored.error_reason = "unreadable"
        stored.page_count = None
        lecture = await session.get(Attachment, ready)
        assert lecture is not None
        lecture.page_count = 12
    thread_id = await _thread(api)

    sent = await _send(api, thread_id, "Summarise these", attachments=[str(ready), str(failed)])
    assert sent.status_code == status.HTTP_200_OK, sent.text
    [question, answer] = await _messages(api, thread_id)
    edited = await api.patch(
        f"/v1/messages/{question['id']}", json={"content": "Summarise them"}, headers=bearer(TOKEN)
    )
    assert edited.status_code == status.HTTP_200_OK, edited.text
    [rewritten, _] = await _messages(api, thread_id)

    expected = [
        {
            "id": str(ready),
            "filename": "lecture.pdf",
            "mime": "application/pdf",
            "bytes": len(LECTURE),
            "ingest_status": "ready",
            "page_count": 12,
            "error_reason": None,
        },
        {
            "id": str(failed),
            "filename": "scan.png",
            "mime": "application/pdf",
            "bytes": len(LECTURE),
            "ingest_status": "failed",
            "page_count": None,
            "error_reason": "unreadable",
        },
    ]
    assert question["attachments"] == expected, "in the order they were attached"
    assert rewritten["attachments"] == question["attachments"]
    assert answer["attachments"] == []


async def test_reading_a_thread_costs_the_same_queries_however_many_messages_it_has(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """No query per message: branches, sources, stops and files are each read once for the
    whole path, so a long thread is not a page of round trips on the most-read route."""
    runtime = install(api_app, answering())
    short, long = await _thread(api), await _thread(api)
    for thread_id, turns in ((short, 1), (long, 4)):
        for index in range(turns):
            carried = await _file(
                runtime.database, uuid.UUID(student), IngestStatus.READY, filename=f"{index}.pdf"
            )
            sent = await _send(api, thread_id, f"turn {index}", attachments=[str(carried)])
            assert sent.status_code == status.HTTP_200_OK, sent.text

    async def statements(thread_id: str) -> int:
        counted = 0

        def count(_connection: Connection, *_: object) -> None:
            nonlocal counted
            counted += 1

        engine = runtime.database.engine.sync_engine
        event.listen(engine, "before_cursor_execute", count)
        try:
            read = await _read(api, thread_id)
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert read.status_code == status.HTTP_200_OK
        assert all(message["attachments"] for message in read.json()["messages"][::2])
        return counted

    await statements(short)  # anything a first read warms is not this test's subject
    assert await statements(long) == await statements(short)


async def test_the_composer_learns_how_many_files_one_message_may_carry(
    api: httpx2.AsyncClient, student: str
) -> None:
    """Published with the caps (§7.6), so the bound is never discovered as a refused send."""
    read = await api.get("/v1/capabilities/attachments", headers=bearer(TOKEN))

    assert read.status_code == status.HTTP_200_OK, read.text
    assert read.json()["max_per_message"] == MAXIMUM_ATTACHMENTS_PER_MESSAGE == 10


# ----------------------------------------------------------------- restoring a thread ---


async def test_an_archived_thread_is_restored_to_its_own_place_by_its_creator_alone(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: str,
    identity: StubIdentityProvider,
) -> None:
    """Archiving has an undo: the mark is cleared, and since the list orders by when a thread
    was opened, it returns exactly where it was. Idempotent; to anyone else, `not_found`."""
    install(api_app, answering())
    oldest, middle, newest = await _thread(api), await _thread(api), await _thread(api)
    archived = await api.delete(f"/v1/threads/{middle}", headers=bearer(TOKEN))
    assert archived.status_code == status.HTTP_204_NO_CONTENT
    await _signed_in(api, identity, STRANGER)

    by_stranger = await api.post(f"/v1/threads/{middle}/restore", headers=bearer(STRANGER))
    restored = await api.post(f"/v1/threads/{middle}/restore", headers=bearer(TOKEN))
    again = await api.post(f"/v1/threads/{middle}/restore", headers=bearer(TOKEN))
    missing = await api.post(f"/v1/threads/{uuid.uuid4()}/restore", headers=bearer(TOKEN))
    listed = await api.get("/v1/threads", headers=bearer(TOKEN))

    assert by_stranger.status_code == status.HTTP_404_NOT_FOUND
    assert missing.status_code == status.HTTP_404_NOT_FOUND
    assert restored.status_code == status.HTTP_200_OK, restored.text
    assert restored.json()["id"] == middle
    assert restored.json()["archived_at"] is None
    assert again.status_code == status.HTTP_200_OK
    assert again.json() == restored.json()
    assert [thread["id"] for thread in listed.json()["threads"]] == [newest, middle, oldest]


# --------------------------------------------- the thread list, by last activity ---


async def _listed(api: httpx2.AsyncClient, **params: Any) -> dict[str, Any]:
    read = await api.get("/v1/threads", params=params, headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_200_OK, read.text
    body: dict[str, Any] = read.json()
    return body


def _ids(page: dict[str, Any]) -> list[str]:
    return [thread["id"] for thread in page["threads"]]


async def test_a_message_moves_a_thread_to_the_head_and_nothing_else_does(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The list is ordered by each thread's last message (founder decision, 2026-12-05). A turn
    — the student's message and its answer — moves a thread to the head; renaming it, archiving
    it and restoring it do not, so a restored thread is back where its last message puts it."""
    install(api_app, answering())
    older, newer = await _thread(api), await _thread(api)
    assert _ids(await _listed(api)) == [newer, older]

    assert (await _send(api, older, "back to this one")).status_code == status.HTTP_200_OK
    moved = await _listed(api)
    assert _ids(moved) == [older, newer]
    [active, _] = moved["threads"]
    assert active["last_activity_at"] > active["created_at"]

    renamed = await api.patch(
        f"/v1/threads/{newer}", json={"title": "Renamed"}, headers=bearer(TOKEN)
    )
    assert renamed.status_code == status.HTTP_200_OK
    archived = await api.delete(f"/v1/threads/{older}", headers=bearer(TOKEN))
    assert archived.status_code == status.HTTP_204_NO_CONTENT
    restored = await api.post(f"/v1/threads/{older}/restore", headers=bearer(TOKEN))
    assert restored.json()["last_activity_at"] == active["last_activity_at"]
    assert _ids(await _listed(api)) == [older, newer]


async def test_paging_while_threads_become_active_never_repeats_one(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """§26.3 when the order itself moves: activity only carries a thread towards the head, so a
    student paging forward meets each thread once. One that becomes active between two page
    loads leaves the pages to come and is at the head of the list when it is next read."""
    install(api_app, answering())
    oldest, middle, newest = await _thread(api), await _thread(api), await _thread(api)

    first = await _listed(api, limit=1)
    assert _ids(first) == [newest]
    assert (await _send(api, oldest, "later")).status_code == status.HTTP_200_OK
    assert (await _send(api, newest, "again")).status_code == status.HTTP_200_OK
    second = await _listed(api, limit=1, cursor=first["next_cursor"])

    assert _ids(second) == [middle], "neither repeated nor reached past: both moved to the head"
    assert second["next_cursor"] is None
    assert _ids(await _listed(api)) == [newest, oldest, middle]


async def test_a_cursor_this_list_did_not_issue_is_refused(
    api: httpx2.AsyncClient, student: str
) -> None:
    """The cursor is opaque. The bare `created_at` the list used to page by is not one, and is
    refused rather than read as "from the start", which would silently restart the list."""
    await _thread(api)

    for cursor in ("2026-12-05T10:00:00+00:00", "not-a-cursor"):
        read = await api.get("/v1/threads", params={"cursor": cursor}, headers=bearer(TOKEN))
        assert read.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, read.text


async def test_a_message_still_waiting_in_the_queue_is_not_yet_activity(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """A queued submission is not a message (§7.9), so it moves nothing; it moves its thread
    when its turn starts and its message is written."""
    install(api_app, answering())
    busy, other = await _thread(api), await _thread(api)
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))
    running = asyncio.create_task(_send(api, busy, "RUNNING"))
    await _answering(runtime, "RUNNING")
    assert (await _send(api, other, "meanwhile")).status_code == status.HTTP_200_OK
    queued = asyncio.create_task(_send(api, busy, "WAITING"))
    await _waiting(runtime, 1)

    assert _ids(await _listed(api)) == [other, busy]

    gate.set()
    await asyncio.gather(running, queued)
    assert _ids(await _listed(api)) == [busy, other]
