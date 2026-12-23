"""A turn about a catalogue course (§10.6's `course` scope): picked in the composer, or set by
the conversation it belongs to.

A course is context rather than a list of sources: the model is told which course the
conversation is about, and the student's own conversation is filed under the course its first
course turn picked, so later turns are about it too without the student picking it again.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select, update

from eulen.accounts.errors import ErrorCode
from eulen.accounts.models import Role
from eulen.chat.models import Thread, TurnRequest
from eulen.workspace.models import LibraryItem
from tests.conftest import bearer, become, catalogue_course
from tests.eulen.chat.conftest import install
from tests.eulen.chat.test_turn_attachments import _escaped, _Recorder
from tests.eulen.chat.test_turn_library_scope import _upload
from tests.eulen.chat.test_turn_queue import TOKEN, _thread, student

__all__ = ["student"]  # the fixture this module requests

pytestmark = pytest.mark.usefixtures("api_app")

ABOUT = "This conversation is about the course Wave Mechanics (WAV 210), Northfield University."


async def _post(
    api: httpx2.AsyncClient, thread_id: str, scope: dict[str, Any] | None = None
) -> httpx2.Response:
    body: dict[str, Any] = {"content": "What is a standing wave?"}
    if scope is not None:
        body["scope"] = scope
    return await api.post(f"/v1/threads/{thread_id}/messages", json=body, headers=bearer(TOKEN))


def _course(course_id: uuid.UUID) -> dict[str, Any]:
    return {"kind": "course", "ids": [str(course_id)]}


async def test_a_turn_about_a_course_tells_the_model_and_files_the_conversation(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    course_id = await catalogue_course(runtime.database)
    thread_id = await _thread(api)

    response = await _post(api, thread_id, _course(course_id))

    assert response.status_code == status.HTTP_200_OK, response.text
    assert _escaped(ABOUT) in recorder.streamed()[-1]
    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    assert read.json()["thread"]["course_id"] == str(course_id)


async def test_a_later_turn_in_a_course_conversation_is_about_the_course_unasked(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The second turn names nothing, and is still about the course; what it was asked with is
    stored as it was sent, so an edit of it is asked the same way."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    course_id = await catalogue_course(runtime.database)
    opened = await api.post(
        "/v1/threads", json={"course_id": str(course_id)}, headers=bearer(TOKEN)
    )
    assert opened.status_code == status.HTTP_201_CREATED, opened.text
    thread_id = opened.json()["id"]

    response = await _post(api, thread_id)

    assert response.status_code == status.HTTP_200_OK, response.text
    assert _escaped(ABOUT) in recorder.streamed()[-1]
    async with runtime.database.session() as session:
        stored = (await session.execute(select(TurnRequest.scope))).scalar_one()
    assert stored is None


async def test_a_conversation_already_filed_is_not_moved_by_another_courses_turn(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Filing is the student's choice; a single turn about another course is about that course
    and leaves the conversation where it was filed."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    filed = await catalogue_course(runtime.database)
    other = await catalogue_course(
        runtime.database, name_en="Optics", name_ar="البصريات", code="OPT 220"
    )
    opened = await api.post("/v1/threads", json={"course_id": str(filed)}, headers=bearer(TOKEN))
    thread_id = opened.json()["id"]

    response = await _post(api, thread_id, _course(other))

    assert response.status_code == status.HTTP_200_OK, response.text
    assert _escaped("the course Optics (OPT 220)") in recorder.streamed()[-1]
    async with runtime.database.session() as session:
        thread = await session.get(Thread, uuid.UUID(thread_id))
        assert thread is not None
        assert thread.course_id == filed


async def test_a_course_the_catalogue_does_not_hold_is_refused_and_nothing_is_stored(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    runtime = install(api_app, _Recorder())
    thread_id = await _thread(api)
    unknown = uuid.uuid4()

    response = await _post(api, thread_id, _course(unknown))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, response.text
    assert response.json()["error"]["code"] == ErrorCode.SCOPE_UNAVAILABLE.value
    async with runtime.database.session() as session:
        assert (await session.execute(select(TurnRequest.id))).first() is None
        thread = await session.get(Thread, uuid.UUID(thread_id))
        assert thread is not None
        assert thread.course_id is None


async def test_a_course_scope_names_exactly_one_course(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    runtime = install(api_app, _Recorder())
    course_id = await catalogue_course(runtime.database)
    thread_id = await _thread(api)

    for ids in ([], [str(course_id), str(uuid.uuid4())]):
        response = await _post(api, thread_id, {"kind": "course", "ids": ids})
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, ids


async def test_a_researcher_cannot_ask_about_a_course(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Courses are not for a researcher (§5.5), so no client of theirs can have offered one."""
    runtime = install(api_app, _Recorder())
    course_id = await catalogue_course(runtime.database)
    await become(runtime.database, student, Role.RESEARCHER)
    thread_id = await _thread(api)

    response = await _post(api, thread_id, _course(course_id))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, response.text
    assert response.json()["error"]["code"] == ErrorCode.INVALID_SCOPE.value
    async with runtime.database.session() as session:
        assert (await session.execute(select(TurnRequest.id))).first() is None


async def test_a_conversation_filed_before_its_owner_became_a_researcher_goes_on_without_it(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The conversation is theirs and stays open; it is no longer about a course, whether the
    course came from where it is filed or from the message being asked again."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    course_id = await catalogue_course(runtime.database)
    thread_id = await _thread(api)
    asked = await _post(api, thread_id, _course(course_id))
    assert asked.status_code == status.HTTP_200_OK, asked.text
    await become(runtime.database, student, Role.RESEARCHER)

    later = await _post(api, thread_id)
    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    first = read.json()["messages"][0]["id"]
    again = await api.patch(
        f"/v1/messages/{first}", json={"content": "And a travelling one?"}, headers=bearer(TOKEN)
    )

    assert later.status_code == again.status_code == status.HTTP_200_OK, again.text
    before, after, edited = recorder.streamed()
    assert _escaped(ABOUT) in before
    assert _escaped(ABOUT) not in after
    assert _escaped(ABOUT) not in edited


async def test_a_conversation_opened_from_a_filed_item_is_about_its_course(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Asking about a course's file starts a conversation about the course. One already under way
    is not moved by a file brought into it."""
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    course_id = await catalogue_course(runtime.database)
    item = await _upload(runtime.database, uuid.UUID(student))
    async with runtime.database.session() as session:
        await session.execute(
            update(LibraryItem).where(LibraryItem.id == item).values(course_ids=[course_id])
        )
    from_item = {"kind": "library_item", "ids": [str(item)]}
    opened, under_way = await _thread(api), await _thread(api)

    first = await _post(api, opened, from_item)
    await _post(api, under_way)
    second = await _post(api, under_way, from_item)

    assert first.status_code == second.status_code == status.HTTP_200_OK
    async with runtime.database.session() as session:
        filed = await session.scalar(select(Thread.course_id).where(Thread.id == uuid.UUID(opened)))
        left = await session.scalar(
            select(Thread.course_id).where(Thread.id == uuid.UUID(under_way))
        )
    assert filed == course_id
    assert left is None
    assert _escaped(ABOUT) in recorder.streamed()[0]


async def test_a_conversation_opened_from_files_is_about_the_one_course_they_share(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """§32.135: a file in two courses says neither; beside a file in one of them, it says that."""
    runtime = install(api_app, _Recorder())
    waves = await catalogue_course(runtime.database)
    optics = await catalogue_course(runtime.database, name_en="Optics", code="OPT 1")
    both = await _upload(runtime.database, uuid.UUID(student))
    one = await _upload(runtime.database, uuid.UUID(student))
    async with runtime.database.session() as session:
        for item, courses in ((both, [waves, optics]), (one, [optics])):
            await session.execute(
                update(LibraryItem).where(LibraryItem.id == item).values(course_ids=courses)
            )
    unclear, shared = await _thread(api), await _thread(api)

    await _post(api, unclear, {"kind": "library_item", "ids": [str(both)]})
    await _post(api, shared, {"kind": "library_item", "ids": [str(both), str(one)]})

    async with runtime.database.session() as session:
        filed = {
            thread.id: thread.course_id
            for thread in await session.scalars(
                select(Thread).where(Thread.id.in_([uuid.UUID(unclear), uuid.UUID(shared)]))
            )
        }
    assert filed == {uuid.UUID(unclear): None, uuid.UUID(shared): optics}
