"""Courses on the Dashboard, exam dates, and the courses a student has worked on (§32.130).

Over the wire, as a client reads them: the cards due in each course's sets, the course on a
deadline, the exam countdown, the exam-date routes and their refusals, and the course-activity
order. Each against the real database the application uses, with the catalogue's courses made up
for the test (`catalogue_course`), as the rest of the suite makes them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx2
from fastapi import FastAPI, status
from sqlalchemy import update

from eulen.accounts.dependencies import STATE_ATTRIBUTE as ACCOUNTS_STATE
from eulen.accounts.dependencies import AccountsRuntime
from eulen.accounts.models import Role
from eulen.accounts.subscriptions import Tier
from eulen.agent.models import ScheduledTask, ScheduleKind, TaskKind, TaskStatus
from eulen.chat.models import Thread
from eulen.data.engine import Database
from eulen.retention import exams
from eulen.retention.models import CourseExam
from eulen.retention.streak import local_day, resolve_zone
from eulen.workspace.models import CardSchedule, CardScheduleState, CardSet
from tests.conftest import StubIdentityProvider, bearer, become, catalogue_course
from tests.eulen.retention.test_router import AMMAN, on_plan, signed_in

TOKEN = "student"


def _database(api_app: FastAPI) -> Database:
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    assert isinstance(runtime, AccountsRuntime)
    return runtime.database


def _today() -> date:
    """The student's own date, as the routes count it (`users.timezone` is Amman here)."""
    return local_day(datetime.now(UTC), resolve_zone(AMMAN))


async def _due_set(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    user_id: uuid.UUID,
    *,
    title: str,
    due: int,
    course_id: uuid.UUID | None = None,
) -> str:
    """A flashcard set of `due` cards, filed under `course_id`, every card due now."""
    body: dict[str, Any] = {
        "title": title,
        "kind": "flashcards",
        "cards": [
            {"kind": "flashcard", "prompt": f"{title} {n}?", "answer": "Yes."} for n in range(due)
        ],
    }
    if course_id is not None:
        body["course_id"] = str(course_id)
    created = await api.post("/v1/card-sets", json=body, headers=bearer(TOKEN))
    assert created.status_code == status.HTTP_201_CREATED, created.text
    set_id: str = created.json()["id"]
    cards = await api.get(f"/v1/card-sets/{set_id}/cards", headers=bearer(TOKEN))
    now = datetime.now(UTC)
    async with _database(api_app).session() as session:
        for card in cards.json():
            session.add(
                CardSchedule(
                    card_id=uuid.UUID(card["id"]),
                    user_id=user_id,
                    state=CardScheduleState.REVIEW,
                    due_at=now - timedelta(hours=1),
                    last_reviewed_at=now - timedelta(days=3),
                    reps=1,
                    lapses=0,
                )
            )
    return set_id


async def _record(api: httpx2.AsyncClient, course_id: uuid.UUID, day: date) -> httpx2.Response:
    return await api.post(
        f"/v1/courses/{course_id}/exams",
        json={"exam_on": day.isoformat()},
        headers=bearer(TOKEN),
    )


# ------------------------------------------------------------- the Dashboard ---


async def test_up_next_names_the_course_of_each_due_review_and_counts_as_its_queue_does(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Item 13: each course's number is its own review queue's `total_due`, the most due first; a
    set filed under no course counts in `cards_due` and in no course."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    database = _database(api_app)
    waves = await catalogue_course(database, name_en="Wave Mechanics", code="WAV 210")
    data = await catalogue_course(
        database, name_en="Data Structures", name_ar="هياكل البيانات", code="CS 211"
    )
    await _due_set(api, api_app, user_id, title="Waves", due=2, course_id=waves)
    await _due_set(api, api_app, user_id, title="Trees", due=3, course_id=data)
    await _due_set(api, api_app, user_id, title="Loose", due=1)

    body = (await api.get("/v1/dashboard", headers=bearer(TOKEN))).json()

    assert body["cards_due"] == 6
    assert [(row["course"]["id"], row["due"]) for row in body["courses_due"]] == [
        (str(data), 3),
        (str(waves), 2),
    ]
    first = body["courses_due"][0]["course"]
    assert (first["code"], first["name_en"], first["name_ar"]) == (
        "CS 211",
        "Data Structures",
        "هياكل البيانات",
    )
    for row in body["courses_due"]:
        queue = await api.get(
            "/v1/card-reviews/due",
            params={"course_id": row["course"]["id"]},
            headers=bearer(TOKEN),
        )
        assert queue.json()["total_due"] == row["due"]


async def test_nothing_due_in_any_course_is_an_empty_list(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)

    body = (await api.get("/v1/dashboard", headers=bearer(TOKEN))).json()

    assert body["courses_due"] == []
    assert body["upcoming_exams"] == []


async def test_a_deadline_names_the_course_its_preparation_is_filed_under(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Item 11: Max's "Coming up" names the course beside the student's own instruction, and a
    task filed under no course says so with `null`."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.MAX)
    database = _database(api_app)
    course = await catalogue_course(database, name_en="Data Structures", code="CS 211")
    now = datetime.now(UTC)
    async with database.session() as session:
        for instruction, course_id, days in (
            ("Prepare me for the Data Structures final", course, 3),
            ("Prepare me for my driving test", None, 9),
        ):
            session.add(
                ScheduledTask(
                    user_id=user_id,
                    kind=TaskKind.DEADLINE_PREP,
                    instruction=instruction,
                    schedule_kind=ScheduleKind.DEADLINE,
                    timezone=AMMAN,
                    next_run_at=now + timedelta(days=days - 1),
                    deadline_at=now + timedelta(days=days),
                    status=TaskStatus.ACTIVE,
                    course_id=course_id,
                )
            )

    body = (await api.get("/v1/dashboard", headers=bearer(TOKEN))).json()

    filed, unfiled = body["upcoming_deadlines"]
    assert filed["course"]["id"] == str(course)
    assert filed["course"]["name_en"] == "Data Structures"
    assert unfiled["course"] is None


async def test_the_countdown_lists_upcoming_exams_soonest_first_and_leaves_past_ones_out(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Item 12 on the Dashboard: today's exam is still upcoming; yesterday's is not shown."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    database = _database(api_app)
    first = await catalogue_course(database, name_en="Data Structures", code="CS 211")
    second = await catalogue_course(database, name_en="Wave Mechanics", code="WAV 210")
    today = _today()
    assert (await _record(api, second, today + timedelta(days=10))).status_code == 201
    assert (await _record(api, first, today)).status_code == 201
    assert (await _record(api, first, today + timedelta(days=3))).status_code == 201
    async with database.session() as session:
        # A date recorded before it passed: the route refuses a past day, the table holds one.
        session.add(CourseExam(user_id=user_id, course_id=first, exam_on=today - timedelta(days=1)))

    body = (await api.get("/v1/dashboard", headers=bearer(TOKEN))).json()

    assert [(row["course"]["id"], row["exam_on"]) for row in body["upcoming_exams"]] == [
        (str(first), today.isoformat()),
        (str(first), (today + timedelta(days=3)).isoformat()),
        (str(second), (today + timedelta(days=10)).isoformat()),
    ]
    assert body["activity"]["today"] == today.isoformat()


async def test_courses_are_not_on_a_researchers_dashboard(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Courses are for students and lecturers (§5.5): a researcher's Dashboard asks for none."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    course = await catalogue_course(_database(api_app))
    await _due_set(api, api_app, user_id, title="Waves", due=1, course_id=course)
    await become(_database(api_app), user_id, Role.RESEARCHER)

    body = (await api.get("/v1/dashboard", headers=bearer(TOKEN))).json()

    assert body["cards_due"] == 1
    assert body["courses_due"] == []
    assert body["upcoming_exams"] == []


# ---------------------------------------------------------------- exam dates ---


async def test_idle_cannot_record_an_exam_date(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Item 12: every plan but Idle (§32.130)."""
    await signed_in(api, identity)
    course = await catalogue_course(_database(api_app))

    refused = await _record(api, course, _today() + timedelta(days=5))

    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert refused.json()["error"]["code"] == "not_entitled"
    capabilities = (await api.get("/v1/capabilities", headers=bearer(TOKEN))).json()
    assert capabilities["capabilities"]["exam_dates"] is False


async def test_a_date_is_recorded_listed_repeated_safely_and_removed(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PRO)
    course = await catalogue_course(_database(api_app))
    day = _today() + timedelta(days=14)

    created = await _record(api, course, day)
    again = await _record(api, course, day)
    listed = await api.get(f"/v1/courses/{course}/exams", headers=bearer(TOKEN))

    assert created.status_code == status.HTTP_201_CREATED, created.text
    assert again.status_code == status.HTTP_200_OK
    assert again.json() == created.json()
    assert listed.json() == [created.json()]
    assert created.json()["exam_on"] == day.isoformat()
    assert created.json()["course_id"] == str(course)
    capabilities = (await api.get("/v1/capabilities", headers=bearer(TOKEN))).json()
    assert capabilities["capabilities"]["exam_dates"] is True

    removed = await api.delete(
        f"/v1/courses/{course}/exams/{created.json()['id']}", headers=bearer(TOKEN)
    )
    gone = await api.delete(
        f"/v1/courses/{course}/exams/{created.json()['id']}", headers=bearer(TOKEN)
    )

    assert removed.status_code == status.HTTP_204_NO_CONTENT
    assert gone.status_code == status.HTTP_404_NOT_FOUND
    assert (await api.get(f"/v1/courses/{course}/exams", headers=bearer(TOKEN))).json() == []


async def test_a_day_before_today_or_too_far_ahead_is_refused_with_a_code(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    course = await catalogue_course(_database(api_app))
    today = _today()

    past = await _record(api, course, today - timedelta(days=1))
    far = await _record(api, course, today + exams.HORIZON + timedelta(days=1))
    furthest = await _record(api, course, today + exams.HORIZON)

    assert past.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert past.json()["error"]["details"]["code"] == "exam_in_the_past"
    assert far.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert far.json()["error"]["details"]["code"] == "exam_too_far_ahead"
    assert furthest.status_code == status.HTTP_201_CREATED


async def test_a_course_holds_at_most_ten_dates(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    course = await catalogue_course(_database(api_app))
    today = _today()
    for offset in range(exams.MAX_PER_COURSE):
        assert (await _record(api, course, today + timedelta(days=offset))).status_code == 201

    eleventh = await _record(api, course, today + timedelta(days=60))
    repeat = await _record(api, course, today)

    assert eleventh.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert eleventh.json()["error"]["details"]["code"] == "too_many_exams"
    # A day already held is the same exam, even at the ceiling.
    assert repeat.status_code == status.HTTP_200_OK


async def test_another_students_date_and_an_unknown_course_are_not_found(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    owner = await signed_in(api, identity)
    await on_plan(api_app, owner, Tier.PLUS)
    course = await catalogue_course(_database(api_app))
    exam = (await _record(api, course, _today() + timedelta(days=7))).json()
    other = await signed_in(api, identity, "other")
    await on_plan(api_app, other, Tier.PLUS)

    theirs = await api.delete(f"/v1/courses/{course}/exams/{exam['id']}", headers=bearer("other"))
    listed = await api.get(f"/v1/courses/{course}/exams", headers=bearer("other"))
    unknown = await api.get(f"/v1/courses/{uuid.uuid4()}/exams", headers=bearer(TOKEN))

    assert theirs.status_code == status.HTTP_404_NOT_FOUND
    assert listed.json() == []
    assert unknown.status_code == status.HTTP_404_NOT_FOUND


async def test_a_researcher_has_no_exam_dates(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    await become(_database(api_app), user_id, Role.RESEARCHER)
    course = await catalogue_course(_database(api_app))

    assert (await _record(api, course, _today() + timedelta(days=7))).status_code == 404
    assert (await api.get(f"/v1/courses/{course}/exams", headers=bearer(TOKEN))).status_code == 404


async def test_dates_stay_readable_and_removable_after_the_plan_lapses(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """A date is the student's own record: reading and clearing it are not gated by plan."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    course = await catalogue_course(_database(api_app))
    async with _database(api_app).session() as session:
        exam = CourseExam(user_id=user_id, course_id=course, exam_on=_today() + timedelta(days=4))
        session.add(exam)
        await session.flush()
        exam_id = exam.id
    lapsed = await signed_in(api, identity, "lapsed")
    async with _database(api_app).session() as session:
        moved = await session.get(CourseExam, exam_id)
        assert moved is not None
        moved.user_id = lapsed

    listed = await api.get(f"/v1/courses/{course}/exams", headers=bearer("lapsed"))
    removed = await api.delete(f"/v1/courses/{course}/exams/{exam_id}", headers=bearer("lapsed"))

    assert [row["id"] for row in listed.json()] == [str(exam_id)]
    assert removed.status_code == status.HTTP_204_NO_CONTENT


# ----------------------------------------------------------- course activity ---


async def test_courses_worked_on_come_latest_first_and_untouched_ones_are_absent(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Item 5: a conversation filed under a course and a card set made in one both count; an
    archived conversation does not, and a course nobody worked on is not listed."""
    user_id = await signed_in(api, identity)
    database = _database(api_app)
    talked = await catalogue_course(database, name_en="Data Structures", code="CS 211")
    studied = await catalogue_course(database, name_en="Wave Mechanics", code="WAV 210")
    archived = await catalogue_course(database, name_en="Thermodynamics", code="THM 300")
    untouched = await catalogue_course(database, name_en="Linear Algebra", code="MTH 201")
    now = datetime.now(UTC)
    async with database.session() as session:
        session.add(Thread(user_id=user_id, title="Heaps", course_id=talked, last_activity_at=now))
        session.add(
            Thread(
                user_id=user_id,
                title="Entropy",
                course_id=archived,
                last_activity_at=now,
                archived_at=now,
            )
        )
    # A set made a day ago: it counts from when it was made.
    await _due_set(api, api_app, user_id, title="Waves", due=1, course_id=studied)
    async with database.session() as session:
        await session.execute(
            update(CardSet)
            .where(CardSet.course_id == studied)
            .values(created_at=now - timedelta(days=1))
        )

    listed = await api.get("/v1/course-activity", headers=bearer(TOKEN))

    assert listed.status_code == status.HTTP_200_OK, listed.text
    assert [row["course"]["id"] for row in listed.json()] == [str(talked), str(studied)]
    assert listed.json()[0]["course"]["code"] == "CS 211"
    assert str(untouched) not in listed.text
    assert str(archived) not in listed.text


async def test_course_activity_is_empty_before_any_work_and_closed_to_a_researcher(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    user_id = await signed_in(api, identity)

    empty = await api.get("/v1/course-activity", headers=bearer(TOKEN))
    await become(_database(api_app), user_id, Role.RESEARCHER)
    closed = await api.get("/v1/course-activity", headers=bearer(TOKEN))

    assert empty.status_code == status.HTTP_200_OK
    assert empty.json() == []
    assert closed.status_code == status.HTTP_404_NOT_FOUND
