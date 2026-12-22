"""What a student files under a catalogue course — card sets, Library items and conversations —
and the course page's lists of each, against the real application.

A course is any catalogue course, so filing names one by id and is refused only for an id the
catalogue does not hold; `null` takes the thing out of any course.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi import status

from eulen.accounts.models import Role
from eulen.data.objects import StoragePrefix, content_addressed_key
from eulen.workspace import library
from eulen.workspace.models import LibraryIngestStatus, LibraryItem, LibraryItemKind
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer, become, catalogue_course
from tests.eulen.agent.conftest import signed_in_fresh
from tests.eulen.workspace.test_card_reviews_routes import _flashcards, _review, _set_due

TOKEN = "course-links-student"
OTHER = "course-links-other"


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in_fresh(api, identity, TOKEN)


async def _card_set(
    api: httpx2.AsyncClient, title: str, course_id: uuid.UUID | None = None, count: int = 1
) -> dict[str, Any]:
    body: dict[str, Any] = {"title": title, "kind": "flashcards", "cards": _flashcards(count)}
    if course_id is not None:
        body["course_id"] = str(course_id)
    created = await api.post("/v1/card-sets", json=body, headers=bearer(TOKEN))
    assert created.status_code == status.HTTP_201_CREATED, created.text
    card_set: dict[str, Any] = created.json()
    return card_set


async def test_a_card_set_is_filed_under_a_course_listed_by_it_and_refiled(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    course = await catalogue_course(workspace.database)
    filed = await _card_set(api, "Waves", course)
    loose = await _card_set(api, "Loose")
    assert (filed["course_id"], loose["course_id"]) == (str(course), None)

    listed = await api.get(
        "/v1/card-sets", params={"course_id": str(course)}, headers=bearer(TOKEN)
    )
    assert [item["id"] for item in listed.json()] == [filed["id"]]
    every = await api.get("/v1/card-sets", headers=bearer(TOKEN))
    assert {item["id"] for item in every.json()} == {filed["id"], loose["id"]}

    moved = await api.patch(
        f"/v1/card-sets/{loose['id']}", json={"course_id": str(course)}, headers=bearer(TOKEN)
    )
    assert moved.status_code == status.HTTP_200_OK, moved.text
    assert moved.json()["course_id"] == str(course)
    cleared = await api.patch(
        f"/v1/card-sets/{filed['id']}", json={"course_id": None}, headers=bearer(TOKEN)
    )
    assert cleared.json()["course_id"] is None
    listed = await api.get(
        "/v1/card-sets", params={"course_id": str(course)}, headers=bearer(TOKEN)
    )
    assert [item["id"] for item in listed.json()] == [loose["id"]]


async def test_a_course_the_catalogue_does_not_hold_files_nothing(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    unknown = str(uuid.uuid4())
    created = await api.post(
        "/v1/card-sets",
        json={
            "title": "Waves",
            "kind": "flashcards",
            "cards": _flashcards(1),
            "course_id": unknown,
        },
        headers=bearer(TOKEN),
    )
    assert created.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, created.text
    assert (await api.get("/v1/card-sets", headers=bearer(TOKEN))).json() == []

    loose = await _card_set(api, "Loose")
    refused = await api.patch(
        f"/v1/card-sets/{loose['id']}", json={"course_id": unknown}, headers=bearer(TOKEN)
    )
    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    thread = await api.post("/v1/threads", json={"course_id": unknown}, headers=bearer(TOKEN))
    assert thread.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_a_researcher_files_nothing_under_a_course(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    course = str(await catalogue_course(workspace.database))
    await become(workspace.database, student, Role.RESEARCHER)
    cards = {"title": "Waves", "kind": "flashcards", "cards": _flashcards(1)}

    for path, body in (
        ("card-sets", {**cards, "course_id": course}),
        ("threads", {"course_id": course}),
    ):
        response = await api.post(f"/v1/{path}", json=body, headers=bearer(TOKEN))
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, path


async def test_another_students_set_cannot_be_filed(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    identity: StubIdentityProvider,
) -> None:
    course = await catalogue_course(workspace.database)
    mine = await _card_set(api, "Mine")
    await signed_in_fresh(api, identity, OTHER)

    response = await api.patch(
        f"/v1/card-sets/{mine['id']}", json={"course_id": str(course)}, headers=bearer(OTHER)
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_a_courses_review_queue_holds_only_its_own_sets_cards(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """The course page's review counts only what is due in the sets filed under it."""
    course = await catalogue_course(workspace.database)
    cards: dict[str, list[str]] = {}
    for title, filed in (("Waves", course), ("Loose", None)):
        card_set = await _card_set(api, title, filed, count=2)
        listed = await api.get(f"/v1/card-sets/{card_set['id']}/cards", headers=bearer(TOKEN))
        cards[title] = [card["id"] for card in listed.json()]
        reviewed = await _review(
            api,
            card_set["id"],
            [{"card_id": c, "correct": True} for c in cards[title]],
            token=TOKEN,
        )
        assert reviewed.status_code == status.HTTP_201_CREATED, reviewed.text
    yesterday = datetime.now(UTC) - timedelta(days=1)
    await _set_due(workspace, {card: yesterday for ids in cards.values() for card in ids})

    queue = await api.get(
        "/v1/card-reviews/due", params={"course_id": str(course)}, headers=bearer(TOKEN)
    )

    assert queue.status_code == status.HTTP_200_OK, queue.text
    assert queue.json()["total_due"] == 2
    assert {entry["card"]["id"] for entry in queue.json()["cards"]} == set(cards["Waves"])
    everything = await api.get("/v1/card-reviews/due", headers=bearer(TOKEN))
    assert everything.json()["total_due"] == 4


async def _file(workspace: WorkspaceRuntime, owner: uuid.UUID) -> str:
    """A ready file in the student's Library, in no course."""
    digest = uuid.uuid4().hex * 2
    async with workspace.database.session() as session:
        item = LibraryItem(
            user_id=owner,
            kind=LibraryItemKind.UPLOAD,
            title="lecture-03.pdf",
            tags=[],
            mime="application/pdf",
            bytes=10,
            sha256=digest,
            storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
            ingest_status=LibraryIngestStatus.READY,
        )
        session.add(item)
        await session.flush()
        return str(item.id)


async def _files_in(api: httpx2.AsyncClient, course: uuid.UUID) -> list[str]:
    listed = await api.get(
        "/v1/library/items", params={"course_id": str(course)}, headers=bearer(TOKEN)
    )
    assert listed.status_code == status.HTTP_200_OK, listed.text
    return [entry["id"] for entry in listed.json()]


async def test_a_file_is_in_several_courses_and_leaves_one_at_a_time(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """§32.135: adding a course keeps the others, each course lists the file, repeating either
    call changes nothing, and taking it out of one leaves the rest and the Library."""
    waves = await catalogue_course(workspace.database)
    optics = await catalogue_course(workspace.database, name_en="Optics", code="OPT 1")
    item = await _file(workspace, student)
    path = f"/v1/library/items/{item}/courses"

    for course, held in ((waves, [waves]), (optics, [waves, optics]), (waves, [waves, optics])):
        filed = await api.put(f"{path}/{course}", headers=bearer(TOKEN))
        assert filed.status_code == status.HTTP_200_OK, filed.text
        assert filed.json()["course_ids"] == [str(each) for each in held]
    assert await _files_in(api, waves) == await _files_in(api, optics) == [item]

    for _ in range(2):
        left = await api.delete(f"{path}/{waves}", headers=bearer(TOKEN))
        assert left.status_code == status.HTTP_200_OK, left.text
        assert left.json()["course_ids"] == [str(optics)]
    assert await _files_in(api, waves) == []
    assert await _files_in(api, optics) == [item]
    kept = await api.get(f"/v1/library/items/{item}", headers=bearer(TOKEN))
    assert kept.json()["course_ids"] == [str(optics)]


async def test_courses_added_at_once_are_all_kept(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """Two windows filing one file under different courses: neither undoes the other."""
    courses = [
        await catalogue_course(workspace.database, name_en=f"Course {n}", code=f"C {n}")
        for n in range(4)
    ]
    item = await _file(workspace, student)

    answered = await asyncio.gather(
        *(
            api.put(f"/v1/library/items/{item}/courses/{course}", headers=bearer(TOKEN))
            for course in courses
        )
    )

    assert {response.status_code for response in answered} == {status.HTTP_200_OK}
    held = (await api.get(f"/v1/library/items/{item}", headers=bearer(TOKEN))).json()["course_ids"]
    assert sorted(held) == sorted(str(course) for course in courses)


async def test_a_file_is_filed_only_by_its_owner_in_a_known_course_and_up_to_the_limit(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    identity: StubIdentityProvider,
) -> None:
    course = await catalogue_course(workspace.database)
    item = await _file(workspace, student)
    path = f"/v1/library/items/{item}/courses"
    unknown = await api.put(f"{path}/{uuid.uuid4()}", headers=bearer(TOKEN))
    assert unknown.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async with workspace.database.session() as session:
        held = await session.get(LibraryItem, uuid.UUID(item))
        assert held is not None
        held.course_ids = [uuid.uuid4() for _ in range(library.MAX_COURSES)]
    full = await api.put(f"{path}/{course}", headers=bearer(TOKEN))
    assert full.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    await signed_in_fresh(api, identity, OTHER)
    for send in (api.put, api.delete):
        refused = await send(f"{path}/{course}", headers=bearer(OTHER))
        assert refused.status_code == status.HTTP_404_NOT_FOUND


async def test_a_removed_file_is_filed_nowhere_and_comes_back_to_its_courses(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    course = await catalogue_course(workspace.database)
    item = await _file(workspace, student)
    path = f"/v1/library/items/{item}"
    await api.put(f"{path}/courses/{course}", headers=bearer(TOKEN))
    await api.delete(path, headers=bearer(TOKEN))

    assert await _files_in(api, course) == []
    refused = await api.put(f"{path}/courses/{course}", headers=bearer(TOKEN))
    assert refused.status_code == status.HTTP_404_NOT_FOUND

    await api.post(f"{path}/restore", headers=bearer(TOKEN))
    assert await _files_in(api, course) == [item]


async def test_a_file_in_several_courses_counts_as_work_in_each(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    waves = await catalogue_course(workspace.database)
    optics = await catalogue_course(workspace.database, name_en="Optics", code="OPT 1")
    item = await _file(workspace, student)
    for course in (waves, optics):
        await api.put(f"/v1/library/items/{item}/courses/{course}", headers=bearer(TOKEN))

    active = await api.get("/v1/course-activity", headers=bearer(TOKEN))

    assert {row["course"]["id"] for row in active.json()} == {str(waves), str(optics)}


async def test_a_conversation_is_opened_in_a_course_listed_by_it_and_refiled(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    course = await catalogue_course(workspace.database)
    opened = await api.post("/v1/threads", json={"course_id": str(course)}, headers=bearer(TOKEN))
    assert opened.status_code == status.HTTP_201_CREATED, opened.text
    assert opened.json()["course_id"] == str(course)
    plain = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert plain.json()["course_id"] is None

    listed = await api.get("/v1/threads", params={"course_id": str(course)}, headers=bearer(TOKEN))
    assert [thread["id"] for thread in listed.json()["threads"]] == [opened.json()["id"]]

    renamed = await api.patch(
        f"/v1/threads/{plain.json()['id']}",
        json={"title": "Waves revision", "course_id": str(course)},
        headers=bearer(TOKEN),
    )
    assert renamed.status_code == status.HTTP_200_OK, renamed.text
    assert (renamed.json()["title"], renamed.json()["course_id"]) == ("Waves revision", str(course))
    retitled = await api.patch(
        f"/v1/threads/{plain.json()['id']}", json={"title": "Waves"}, headers=bearer(TOKEN)
    )
    assert retitled.json()["course_id"] == str(course)
    taken_out = await api.patch(
        f"/v1/threads/{opened.json()['id']}", json={"course_id": None}, headers=bearer(TOKEN)
    )
    assert taken_out.json()["course_id"] is None
    for empty in ({}, {"title": None}):
        refused = await api.patch(
            f"/v1/threads/{plain.json()['id']}", json=empty, headers=bearer(TOKEN)
        )
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, empty


async def test_an_exams_review_holds_what_comes_due_before_it_then_what_was_never_started(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """§32.130: the cards of the exam's course alone, a card booked past the exam left out, and the
    two counts whatever the page holds."""
    course = await catalogue_course(workspace.database)
    reviewed_set = await _card_set(api, "Waves", course, count=3)
    fresh_set = await _card_set(api, "Interference", course, count=2)
    await _card_set(api, "Loose", None, count=2)
    listed = await api.get(f"/v1/card-sets/{reviewed_set['id']}/cards", headers=bearer(TOKEN))
    late, soon, after = (uuid.UUID(card["id"]) for card in listed.json())
    reviewed = await _review(
        api,
        reviewed_set["id"],
        [{"card_id": str(card), "correct": True} for card in (late, soon, after)],
        token=TOKEN,
    )
    assert reviewed.status_code == status.HTTP_201_CREATED, reviewed.text
    now = datetime.now(UTC)
    due = {late: 5, soon: 1, after: 30}
    await _set_due(workspace, {str(card): now + timedelta(days=days) for card, days in due.items()})
    exam = await api.post(
        "/v1/exams",
        json={
            "title": "Midterm",
            "course_id": str(course),
            "on_date": (now.date() + timedelta(days=9)).isoformat(),
            "timezone": "UTC",
        },
        headers=bearer(TOKEN),
    )
    path = f"/v1/card-reviews/exam/{exam.json()['id']}"

    queue = (await api.get(path, headers=bearer(TOKEN))).json()
    first = (await api.get(path, params={"limit": 1}, headers=bearer(TOKEN))).json()

    assert (queue["coming_due"], queue["not_started"]) == (2, 2)
    ids = [entry["card"]["id"] for entry in queue["cards"]]
    assert ids[:2] == [str(soon), str(late)]
    assert {entry["card_set_id"] for entry in queue["cards"][2:]} == {fresh_set["id"]}
    assert [entry["card"]["id"] for entry in first["cards"]] == ids[:1]
    assert (first["coming_due"], first["not_started"]) == (2, 2)
