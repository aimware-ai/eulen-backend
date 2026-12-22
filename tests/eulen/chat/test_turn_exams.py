"""What a turn is told of the person's exam dates (§8.3.1, §32.130): the ones it bears on, with
the days left, and nothing on a turn they do not."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status

from eulen.accounts.models import User
from eulen.chat.turn import about_of
from tests.conftest import bearer, catalogue_course
from tests.eulen.chat.conftest import install
from tests.eulen.chat.test_turn_attachments import _Recorder
from tests.eulen.chat.test_turn_queue import TOKEN, _thread, student

__all__ = ["student"]  # the fixture this module requests

pytestmark = pytest.mark.usefixtures("api_app")

TOLD = "on the dates they saved"


async def _exam(api: httpx2.AsyncClient, title: str, course_id: uuid.UUID | None = None) -> None:
    body: dict[str, Any] = {
        "title": title,
        "on_date": (datetime.now(UTC).date() + timedelta(days=9)).isoformat(),
        "timezone": "UTC",
    }
    if course_id is not None:
        body["course_id"] = str(course_id)
    saved = await api.post("/v1/exams", json=body, headers=bearer(TOKEN))
    assert saved.status_code == status.HTTP_201_CREATED, saved.text


async def _ask(
    api: httpx2.AsyncClient, recorder: _Recorder, content: str, course_id: uuid.UUID | None = None
) -> str:
    """What the answering model was sent for `content`, asked in a new conversation."""
    body: dict[str, Any] = {"content": content}
    if course_id is not None:
        body["scope"] = {"kind": "course", "ids": [str(course_id)]}
    thread_id = await _thread(api)
    response = await api.post(f"/v1/threads/{thread_id}/messages", json=body, headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK, response.text
    sent: str = recorder.streamed()[-1]
    return sent


async def test_a_turn_is_told_the_exams_it_bears_on_and_no_others(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    recorder = _Recorder()
    runtime = install(api_app, recorder)
    waves = await catalogue_course(runtime.database)
    optics = await catalogue_course(
        runtime.database, name_en="Optics", name_ar="البصريات", code="OPT 220"
    )
    await _exam(api, "Waves midterm", waves)
    await _exam(api, "Driving theory")

    about_exams = await _ask(api, recorder, "When is my next exam?")
    planning = await _ask(api, recorder, "ساعدني أرتب وقتي هالأسبوع")
    in_course = await _ask(api, recorder, "What is a standing wave?", waves)
    other_course = await _ask(api, recorder, "What is a lens?", optics)
    unrelated = await _ask(api, recorder, "Explain mitosis")

    for told in (about_exams, planning):
        assert "Waves midterm" in told and "Driving theory" in told and "in 9 days" in told
    assert "Waves midterm" in in_course and "Driving theory" not in in_course
    assert TOLD not in other_course
    assert TOLD not in unrelated


async def test_a_group_thread_is_never_told_when_someone_sits_an_exam(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    runtime = install(api_app, _Recorder())
    await _exam(api, "Driving theory")

    async with runtime.database.session() as session:
        user = await session.get(User, uuid.UUID(student))
        assert user is not None
        private, shared = [
            await about_of(
                session,
                user,
                "Plan my revision for the exam",
                previous=None,
                course=None,
                shared=in_a_group,
                at=datetime.now(UTC),
            )
            for in_a_group in (False, True)
        ]

    assert [entry.exam.title for entry in private.exams] == ["Driving theory"]
    assert shared.exams == ()
