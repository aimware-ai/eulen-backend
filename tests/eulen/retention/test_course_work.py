"""Courses on the Dashboard, and the courses a student has worked on (§32.131).

Over the wire, as a client reads them: the cards due in each course's sets, the course on a
deadline, and the course-activity order. Each against the real database the application uses,
with the catalogue's courses made up for the test (`catalogue_course`), as the rest of the suite
makes them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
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
from eulen.workspace.models import (
    CardSchedule,
    CardScheduleState,
    CardSet,
    CardSetCreator,
    CardSetKind,
)
from tests.conftest import StubIdentityProvider, bearer, become, catalogue_course
from tests.eulen.retention.test_router import AMMAN, on_plan, signed_in

TOKEN = "student"


def _database(api_app: FastAPI) -> Database:
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    assert isinstance(runtime, AccountsRuntime)
    return runtime.database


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


async def test_a_task_the_student_set_for_a_course_is_work_on_it(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """§32.132: a course known only from a task is listed, at when the student last set when the
    task runs. A cancelled task, another student's, and what a run made on its own are not work."""
    user_id = await signed_in(api, identity)
    other_id = await signed_in(api, identity, token="someone-else")
    database = _database(api_app)
    names = ("Set", "Rescheduled", "Cancelled", "Theirs", "Generated")
    courses = {
        name: await catalogue_course(database, name_en=name, code=f"TSK {n}")
        for n, name in enumerate(names)
    }
    now = datetime.now(UTC)

    def task(name: str, *, owner: uuid.UUID = user_id, **fields: Any) -> ScheduledTask:
        values: dict[str, Any] = {
            "status": TaskStatus.ACTIVE,
            "created_at": now - timedelta(days=2),
            **fields,
        }
        return ScheduledTask(
            user_id=owner,
            kind=TaskKind.DEADLINE_PREP,
            instruction=f"Prepare me for {name}",
            schedule_kind=ScheduleKind.DEADLINE,
            timezone=AMMAN,
            next_run_at=now + timedelta(days=1),
            deadline_at=now + timedelta(days=4),
            course_id=courses[name],
            **values,
        )

    async with database.session() as session:
        # It ran an hour ago, which is Eulen's work and not the student's.
        session.add(task("Set", last_run_at=now - timedelta(hours=1)))
        session.add(
            task(
                "Rescheduled",
                status=TaskStatus.COMPLETED,
                created_at=now - timedelta(days=9),
                rescheduled_at=now - timedelta(days=1),
            )
        )
        session.add(task("Cancelled", status=TaskStatus.CANCELLED))
        session.add(task("Theirs", owner=other_id))
        session.add(
            CardSet(
                user_id=user_id,
                title="Made by a run",
                kind=CardSetKind.FLASHCARDS,
                created_by=CardSetCreator.AGENT_TASK,
                source_task_id=uuid.uuid4(),
                course_id=courses["Generated"],
            )
        )

    listed = await api.get("/v1/course-activity", headers=bearer(TOKEN))

    assert listed.status_code == status.HTTP_200_OK, listed.text
    assert [
        (row["course"]["id"], datetime.fromisoformat(row["last_activity_at"]))
        for row in listed.json()
    ] == [
        (str(courses["Rescheduled"]), now - timedelta(days=1)),
        (str(courses["Set"]), now - timedelta(days=2)),
    ]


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
