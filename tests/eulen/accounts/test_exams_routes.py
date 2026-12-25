"""Exam dates over the API (§26.2, §32.130): on the free plan, each person's own, and out to a
calendar file."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx2
import pytest
from fastapi import FastAPI, status
from icalendar import Calendar
from sqlalchemy import delete, update

from eulen.accounts.models import Exam, Role
from eulen.data.engine import Database
from tests.conftest import (
    StubIdentityProvider,
    bearer,
    become,
    catalogue_course,
    until_waiting_on_a_lock,
)
from tests.eulen.agent.conftest import signed_in_fresh

TOKEN = "exams-student"
OTHER = "exams-other"
AMMAN = "Asia/Amman"


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    """A new account, which is on Idle: no exam route may need more."""
    return await signed_in_fresh(api, identity, TOKEN)


@pytest.fixture
def app_database(api_app: FastAPI) -> Database:
    """The application's own database, which starts each test empty."""
    database: Database = api_app.state.database
    return database


def _day(ahead: int) -> str:
    return (datetime.now(UTC).astimezone(ZoneInfo(AMMAN)).date() + timedelta(ahead)).isoformat()


def _body(**changes: object) -> dict[str, Any]:
    return {"title": "Midterm", "on_date": _day(9), "timezone": AMMAN, **changes}


async def _save(api: httpx2.AsyncClient, token: str = TOKEN, **changes: object) -> dict[str, Any]:
    response = await api.post("/v1/exams", json=_body(**changes), headers=bearer(token))
    assert response.status_code == status.HTTP_201_CREATED, response.text
    saved: dict[str, Any] = response.json()
    return saved


async def _list(api: httpx2.AsyncClient, **params: str) -> list[dict[str, Any]]:
    response = await api.get("/v1/exams", params=params, headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK, response.text
    listed: list[dict[str, Any]] = response.json()
    return listed


async def test_an_exam_is_saved_changed_and_removed_on_the_free_plan(
    api: httpx2.AsyncClient, student: uuid.UUID, app_database: Database
) -> None:
    course = await catalogue_course(app_database)

    saved = await _save(
        api,
        title="  Midterm \n one ",
        course_id=str(course),
        at_time="09:00",
        covers="Chapters 1 to 4",
    )

    assert saved["covers"] == "Chapters 1 to 4"
    assert (saved["title"], saved["at_time"], saved["days_left"]) == ("Midterm one", "09:00:00", 9)
    assert saved["course"]["name_en"] == "Wave Mechanics"
    changed = await api.put(
        f"/v1/exams/{saved['id']}",
        json=_body(title="Final", on_date=_day(30)),
        headers=bearer(TOKEN),
    )
    assert changed.status_code == status.HTTP_200_OK, changed.text
    # What the body leaves out is cleared.
    assert [changed.json()[name] for name in ("at_time", "course", "covers")] == [None] * 3
    assert [(each["title"], each["days_left"]) for each in await _list(api)] == [("Final", 30)]
    removed = await api.delete(f"/v1/exams/{saved['id']}", headers=bearer(TOKEN))
    assert removed.status_code == status.HTTP_204_NO_CONTENT
    assert await _list(api) == []


async def test_exams_are_listed_soonest_first_and_by_course(
    api: httpx2.AsyncClient, student: uuid.UUID, app_database: Database
) -> None:
    course = await catalogue_course(app_database)
    await _save(api, title="Later", on_date=_day(20), course_id=str(course))
    await _save(api, title="Sooner", on_date=_day(2))

    assert [each["title"] for each in await _list(api)] == ["Sooner", "Later"]
    assert [each["title"] for each in await _list(api, course_id=str(course))] == ["Later"]


async def test_the_same_exam_sent_twice_is_one_exam(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    first, again = await _save(api), await _save(api)

    assert first["id"] == again["id"]
    assert len(await _list(api)) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"title": "   "},
        {"title": "x" * 121},
        {"on_date": "2020-01-01"},
        {"on_date": "9999-12-31"},
        {"timezone": "Mars/Olympus"},
        {"at_time": "09:00:00+03:00"},
        {"course_id": str(uuid.uuid4())},
        {"plan": "max"},
    ],
)
async def test_an_exam_that_could_not_be_one_is_refused_and_not_stored(
    api: httpx2.AsyncClient, student: uuid.UUID, changes: dict[str, object]
) -> None:
    response = await api.post("/v1/exams", json=_body(**changes), headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, response.text
    assert await _list(api) == []


async def test_an_exam_already_sat_can_be_corrected_but_not_moved_to_another_past_day(
    api: httpx2.AsyncClient, student: uuid.UUID, app_database: Database
) -> None:
    saved = await _save(api)
    sat = date.fromisoformat(_day(-3))
    async with app_database.session() as session:
        await session.execute(
            update(Exam).where(Exam.id == uuid.UUID(saved["id"])).values(on_date=sat)
        )

    corrected = await api.put(
        f"/v1/exams/{saved['id']}",
        json=_body(title="Midterm, second sitting", on_date=_day(-3)),
        headers=bearer(TOKEN),
    )
    moved = await api.put(
        f"/v1/exams/{saved['id']}", json=_body(on_date=_day(-2)), headers=bearer(TOKEN)
    )

    assert corrected.status_code == status.HTTP_200_OK, corrected.text
    assert corrected.json()["days_left"] == -3
    assert moved.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert [each["title"] for each in await _list(api)] == ["Midterm, second sitting"]


async def test_a_change_to_an_exam_another_request_removes_is_not_found(
    api: httpx2.AsyncClient, student: uuid.UUID, app_database: Database
) -> None:
    saved = await _save(api)

    async with app_database.session() as removal:
        await removal.execute(delete(Exam).where(Exam.id == uuid.UUID(saved["id"])))
        changing = asyncio.create_task(
            api.put(f"/v1/exams/{saved['id']}", json=_body(title="Final"), headers=bearer(TOKEN))
        )
        await until_waiting_on_a_lock(app_database)

    assert (await changing).status_code == status.HTTP_404_NOT_FOUND


async def test_a_researcher_may_save_an_exam_but_not_of_a_course(
    api: httpx2.AsyncClient, student: uuid.UUID, app_database: Database
) -> None:
    """Dates are for everyone; Courses are not for a researcher (§5.5)."""
    course = await catalogue_course(app_database)
    await become(app_database, student, Role.RESEARCHER)

    await _save(api, title="Language test")
    refused = await api.post("/v1/exams", json=_body(course_id=str(course)), headers=bearer(TOKEN))

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_another_persons_exam_does_not_exist_here(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, student: uuid.UUID
) -> None:
    await signed_in_fresh(api, identity, OTHER)
    theirs = (await _save(api, OTHER))["id"]

    answers = [
        await api.put(f"/v1/exams/{theirs}", json=_body(), headers=bearer(TOKEN)),
        await api.delete(f"/v1/exams/{theirs}", headers=bearer(TOKEN)),
        await api.get("/v1/exams/calendar.ics", params={"exam_id": theirs}, headers=bearer(TOKEN)),
        await api.get(f"/v1/card-reviews/exam/{theirs}", headers=bearer(TOKEN)),
    ]

    assert {answer.status_code for answer in answers} == {status.HTTP_404_NOT_FOUND}
    assert await _list(api) == []


async def test_exams_download_as_a_calendar_file_one_or_all(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    empty = await api.get("/v1/exams/calendar.ics", headers=bearer(TOKEN))
    assert empty.status_code == status.HTTP_404_NOT_FOUND
    first = await _save(api)
    await _save(api, title="Final", on_date=_day(40))

    every = await api.get("/v1/exams/calendar.ics", headers=bearer(TOKEN))
    one = await api.get(
        "/v1/exams/calendar.ics", params={"exam_id": first["id"]}, headers=bearer(TOKEN)
    )

    assert every.headers["content-type"] == "text/calendar; charset=utf-8"
    assert "eulen-exams.ics" in every.headers["content-disposition"]
    titles = [str(event["summary"]) for event in Calendar.from_ical(every.content).walk("VEVENT")]
    assert titles == ["Midterm", "Final"]
    [event] = Calendar.from_ical(one.content).walk("VEVENT")
    assert event.decoded("dtstart") == date.fromisoformat(first["on_date"])
