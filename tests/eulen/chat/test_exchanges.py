"""§7.4's delete and its undo, by exchange, and §16.4's report marker on a thread's read.

**Deleting a student's message hides it with Eulen's answers to it** (founder decision,
2026-12-07): the exchange leaves together, at one instant, and `POST /v1/messages/{id}/restore`
brings back exactly what that delete hid. An answer deleted on its own is hidden alone, as it
always was. What came after the exchange stays, in its place (§7.3).

**A thread's read marks each message the export would accept** (`MessageResponse.report`), by
the same rule the export checks, so a client offers Export only where it works.

Against the real application, real Postgres and the real conductor; only the provider is
answered in-process (`conftest`).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.agent.models import (
    DeepResearchRun,
    DeepResearchStatus,
    ScheduledTask,
    ScheduleKind,
    TaskKind,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.chat import service
from eulen.chat.models import Message, MessageRole, Thread
from eulen.chat.runtime import ChatRuntime
from eulen.chat.streaming import EventKind
from tests.conftest import bearer
from tests.eulen.chat.conftest import answering, install, paused
from tests.eulen.chat.test_branches import _messages, _read, _send
from tests.eulen.chat.test_turn_queue import (
    TOKEN,
    _answering,
    _kinds,
    _thread,
    _waiting,
    student,
)

__all__ = ["student"]  # the fixture this module requests

pytestmark = pytest.mark.usefixtures("api_app")


def _contents(messages: list[dict[str, Any]]) -> list[str]:
    return [message["content"] for message in messages]


async def _delete(api: httpx2.AsyncClient, message_id: str, token: str = TOKEN) -> httpx2.Response:
    return await api.delete(f"/v1/messages/{message_id}", headers=bearer(token))


async def _restore(api: httpx2.AsyncClient, message_id: str, token: str = TOKEN) -> httpx2.Response:
    return await api.post(f"/v1/messages/{message_id}/restore", headers=bearer(token))


async def _rows(runtime: ChatRuntime, thread_id: str) -> dict[str, Message]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(Message).where(Message.thread_id == uuid.UUID(thread_id))
        )
        rows = list(found.scalars().all())
        session.expunge_all()
    return {str(row.id): row for row in rows}


async def _conversation(api: httpx2.AsyncClient, thread_id: str, *questions: str) -> None:
    for question in questions:
        sent = await _send(api, thread_id, question)
        assert sent.status_code == status.HTTP_200_OK, sent.text


async def _last_activity(api: httpx2.AsyncClient, thread_id: str) -> str:
    activity: str = (await _read(api, thread_id)).json()["thread"]["last_activity_at"]
    return activity


# ------------------------------------------------------------------ delete an exchange ---


async def test_deleting_a_question_hides_it_with_its_answers_and_the_rest_takes_its_place(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The exchange leaves together, at one instant — every answer written beneath the question,
    not only the one on the present path; the conversation after it is still there, joined to
    what came before (§7.3's splice), and it is out of every later turn's context."""
    runtime = install(api_app, answering())
    thread_id = await _thread(api)
    await _conversation(api, thread_id, "Q1", "Q2", "Q3")
    q1, a1, q2, a2, q3, a3 = await _messages(api, thread_id)
    async with runtime.database.session() as session:
        thread = await session.get(Thread, uuid.UUID(thread_id))
        asked = await session.get(Message, uuid.UUID(q2["id"]))
        assert thread is not None and asked is not None
        await service.append(
            session,
            thread,
            role=MessageRole.ASSISTANT,
            content="A second answer beneath Q2",
            parent=asked,
            author=thread.user_id,
        )

    deleted = await _delete(api, q2["id"])

    assert deleted.status_code == status.HTTP_204_NO_CONTENT, deleted.text
    rows = await _rows(runtime, thread_id)
    answers = [row for row in rows.values() if row.parent_message_id == uuid.UUID(q2["id"])]
    assert len(answers) == 2, "the answer on the path and the one beside it"
    instants = {rows[q2["id"]].deleted_at, *(answer.deleted_at for answer in answers)}
    assert len(instants) == 1 and None not in instants, "one exchange, one instant"
    present = await _messages(api, thread_id)
    assert [message["id"] for message in present] == [q1["id"], a1["id"], q3["id"], a3["id"]]
    assert all(message["branch_total"] == 1 for message in present)
    for hidden in (q2["id"], a2["id"]):
        assert (await _read(api, thread_id, through=hidden)).status_code == 404
    async with runtime.database.session() as session:
        assert [
            row.content for row in await service.active_path(session, uuid.UUID(thread_id))
        ] == [
            "Q1",
            a1["content"],
            "Q3",
            a3["content"],
        ]


async def test_deleting_an_answer_hides_that_answer_alone(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    install(api_app, answering())
    thread_id = await _thread(api)
    await _conversation(api, thread_id, "Q1", "Q2")
    q1, a1, q2, a2 = await _messages(api, thread_id)

    deleted = await _delete(api, a1["id"])

    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    assert [message["id"] for message in await _messages(api, thread_id)] == [
        q1["id"],
        q2["id"],
        a2["id"],
    ]


async def test_a_question_whose_answer_is_still_being_written_is_not_deleted(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """`answer_in_progress`, and nothing hidden: the answer would land in an exchange already
    gone. Once it has finished, the same delete works."""
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))
    thread_id = await _thread(api)
    running = asyncio.create_task(_send(api, thread_id, "RUNNING"))
    await _answering(runtime, "RUNNING")
    question = next(
        row for row in (await _rows(runtime, thread_id)).values() if row.role is MessageRole.USER
    )

    refused = await _delete(api, str(question.id))

    assert refused.status_code == status.HTTP_409_CONFLICT, refused.text
    assert refused.json()["error"]["code"] == "answer_in_progress"
    assert all(row.deleted_at is None for row in (await _rows(runtime, thread_id)).values())
    gate.set()
    assert _kinds(await running)[-1] == EventKind.DONE.value
    assert (await _delete(api, str(question.id))).status_code == status.HTTP_204_NO_CONTENT
    assert await _messages(api, thread_id) == []


async def test_a_question_with_a_regeneration_waiting_is_not_deleted(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """A regeneration queued behind another turn is an answer on the way too."""
    install(api_app, answering())
    thread_id = await _thread(api)
    await _conversation(api, thread_id, "Q1")
    q1, _ = await _messages(api, thread_id)
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))
    running = asyncio.create_task(_send(api, thread_id, "RUNNING"))
    await _answering(runtime, "RUNNING")
    waiting = asyncio.create_task(
        api.post(f"/v1/messages/{q1['id']}/regenerate", headers=bearer(TOKEN))
    )
    await _waiting(runtime, 1)

    refused = await _delete(api, q1["id"])

    assert refused.status_code == status.HTTP_409_CONFLICT
    assert refused.json()["error"]["code"] == "answer_in_progress"
    gate.set()
    await asyncio.gather(running, waiting)
    assert (await _delete(api, q1["id"])).status_code == status.HTTP_204_NO_CONTENT


async def test_deleting_twice_is_one_delete(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    runtime = install(api_app, answering())
    thread_id = await _thread(api)
    await _conversation(api, thread_id, "Q1")
    q1, a1 = await _messages(api, thread_id)

    first = await _delete(api, q1["id"])
    hidden_at = (await _rows(runtime, thread_id))[q1["id"]].deleted_at
    second = await _delete(api, q1["id"])

    assert first.status_code == second.status_code == status.HTTP_204_NO_CONTENT
    rows = await _rows(runtime, thread_id)
    assert rows[q1["id"]].deleted_at == rows[a1["id"]].deleted_at == hidden_at


# ------------------------------------------------------------------------- restoring ---


async def test_restoring_a_question_brings_back_exactly_what_its_delete_hid(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """An answer deleted on its own before stays hidden; the question returns to its place
    above the conversation that followed it, and the thread keeps its place in the list."""
    install(api_app, answering())
    thread_id = await _thread(api)
    await _conversation(api, thread_id, "Q1", "Q2", "Q3")
    q1, a1, q2, a2, q3, a3 = await _messages(api, thread_id)
    assert (await _delete(api, a2["id"])).status_code == 204
    assert (await _delete(api, q2["id"])).status_code == 204
    assert [m["id"] for m in await _messages(api, thread_id)] == [
        q1["id"],
        a1["id"],
        q3["id"],
        a3["id"],
    ]
    activity = await _last_activity(api, thread_id)

    restored = await _restore(api, q2["id"])

    assert restored.status_code == status.HTTP_204_NO_CONTENT, restored.text
    after = await _messages(api, thread_id)
    assert [m["id"] for m in after] == [q1["id"], a1["id"], q2["id"], q3["id"], a3["id"]]
    assert all(message["branch_total"] == 1 for message in after)
    assert await _last_activity(api, thread_id) == activity, "a restore is not activity"
    assert (await _read(api, thread_id, through=a2["id"])).status_code == 404


async def test_restoring_is_idempotent_and_a_visible_message_is_left_as_it_is(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    runtime = install(api_app, answering())
    thread_id = await _thread(api)
    await _conversation(api, thread_id, "Q1")
    q1, a1 = await _messages(api, thread_id)

    untouched = await _restore(api, q1["id"])
    assert (await _delete(api, q1["id"])).status_code == 204
    first = await _restore(api, q1["id"])
    second = await _restore(api, q1["id"])

    assert untouched.status_code == first.status_code == second.status_code == 204
    assert [message["id"] for message in await _messages(api, thread_id)] == [q1["id"], a1["id"]]
    assert all(row.deleted_at is None for row in (await _rows(runtime, thread_id)).values())


async def test_restoring_an_answer_shows_it_but_never_one_that_never_came(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """An answer Eulen hid because nothing arrived (§7.9) has nothing to show, so it stays
    hidden; an answer a student deleted comes back."""
    runtime = install(api_app, answering())
    thread_id = await _thread(api)
    await _conversation(api, thread_id, "Q1")
    q1, a1 = await _messages(api, thread_id)
    async with runtime.database.session() as session:
        thread = await session.get(Thread, uuid.UUID(thread_id))
        assert thread is not None
        asked = await session.get(Message, uuid.UUID(q1["id"]))
        blank = await service.append(
            session,
            thread,
            role=MessageRole.ASSISTANT,
            content="",
            parent=asked,
            author=thread.user_id,
        )
        await service.soft_delete(session, blank, datetime.now(UTC))
        blank_id = str(blank.id)
    assert (await _delete(api, a1["id"])).status_code == 204

    assert (await _restore(api, a1["id"])).status_code == 204
    assert (await _restore(api, blank_id)).status_code == 204

    assert [message["id"] for message in await _messages(api, thread_id)] == [q1["id"], a1["id"]]
    assert (await _rows(runtime, thread_id))[blank_id].deleted_at is not None


async def test_a_message_nobody_can_read_is_not_found_and_another_students_is_not_theirs(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    install(api_app, answering())
    thread_id = await _thread(api)
    await _conversation(api, thread_id, "Q1")
    q1, _ = await _messages(api, thread_id)

    for response in (
        await _restore(api, str(uuid.uuid4())),
        await _delete(api, str(uuid.uuid4())),
    ):
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["error"]["code"] == "not_found"
    assert (await _restore(api, q1["id"])).status_code == 204


# ---------------------------------------------------------------------- report marker ---


async def test_a_thread_read_marks_exactly_the_messages_the_export_accepts(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """A Deep Research write-up, a task's posted result and a snapshot copy of a report are
    reports; a student's message and an ordinary answer are not — and the export agrees with
    each, by the one rule both read. The Deep Research report, and its copy, also name their run
    and its question to its student; nothing else names either."""
    runtime = install(api_app, answering())
    thread_id = await _thread(api)
    await _conversation(api, thread_id, "Q1", "Q2", "Q3")
    q1, research, q2, task_result, q3, ordinary = await _messages(api, thread_id)
    user_id = uuid.UUID(student)
    async with runtime.database.session() as session:
        run = DeepResearchRun(
            user_id=user_id,
            thread_id=uuid.UUID(thread_id),
            status=DeepResearchStatus.COMPLETED,
            query="How does mitosis work?",
            message_id=uuid.UUID(research["id"]),
        )
        session.add(run)
        task = ScheduledTask(
            user_id=user_id,
            thread_id=uuid.UUID(thread_id),
            kind=TaskKind.PARALLEL_RESEARCH,
            instruction="Watch for new papers on mitosis",
            schedule_kind=ScheduleKind.DEADLINE,
            timezone="UTC",
            next_run_at=datetime.now(UTC),
            status=TaskStatus.ACTIVE,
        )
        session.add(task)
        await session.flush()
        session.add(
            TaskRun(
                task_id=task.id,
                scheduled_instant=datetime.now(UTC),
                status=TaskRunStatus.SUCCEEDED,
                result_ref=task_result["id"],
            )
        )
        # A departure snapshot's copy of the report, in the student's own copy of the thread.
        snapshot = Thread(user_id=user_id, snapshot_of_thread_id=uuid.UUID(thread_id))
        session.add(snapshot)
        await session.flush()
        copy = await service.append(
            session,
            snapshot,
            role=MessageRole.ASSISTANT,
            content=research["content"],
            parent=None,
            author=user_id,
        )
        copy.copied_from_message_id = uuid.UUID(research["id"])
        snapshot_id = str(snapshot.id)
        run_id = str(run.id)

    read = await _messages(api, thread_id)
    marked = {message["id"]: message["report"] for message in read}
    [copied] = await _messages(api, snapshot_id)

    # The run and its question are named on its report, and on the copy of it, to its student.
    assert {message["id"]: message["research_run_id"] for message in read} == {
        q1["id"]: None,
        research["id"]: run_id,
        q2["id"]: None,
        task_result["id"]: None,
        q3["id"]: None,
        ordinary["id"]: None,
    }
    assert {message["id"]: message["research_query"] for message in read} == {
        q1["id"]: None,
        research["id"]: "How does mitosis work?",
        q2["id"]: None,
        task_result["id"]: None,
        q3["id"]: None,
        ordinary["id"]: None,
    }
    assert copied["research_run_id"] == run_id
    assert copied["research_query"] == "How does mitosis work?"

    assert marked == {
        q1["id"]: None,
        research["id"]: "deep_research",
        q2["id"]: None,
        task_result["id"]: "task_result",
        q3["id"]: None,
        ordinary["id"]: None,
    }
    assert copied["report"] == "deep_research"
    for message_id, kind in [*marked.items(), (copied["id"], copied["report"])]:
        export = await api.post(
            "/v1/exports",
            json={"subject_kind": "message", "subject_id": message_id, "format": "pdf"},
            headers=bearer(TOKEN),
        )
        expected = status.HTTP_202_ACCEPTED if kind is not None else 422
        assert export.status_code == expected, (message_id, kind, export.text)
