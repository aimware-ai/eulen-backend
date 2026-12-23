"""What to study in the next few minutes (`workspace/study_session.py`, §32.143), against the real
application: whose cards come first, that none comes twice, and where reading goes on."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi import status

from eulen.accounts.models import Role
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer, become, catalogue_course
from tests.eulen.agent.conftest import signed_in_fresh
from tests.eulen.workspace.test_card_reviews_routes import _flashcards, _review, _set_due
from tests.eulen.workspace.test_reader import TOKEN, _filed


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    """A new account, which is on Idle: a study session needs no plan."""
    return await signed_in_fresh(api, identity, TOKEN)


async def _cards(
    api: httpx2.AsyncClient, title: str, count: int, course: uuid.UUID | None = None
) -> tuple[str, list[str]]:
    created = await api.post(
        "/v1/card-sets",
        json={
            "title": title,
            "kind": "flashcards",
            "cards": _flashcards(count),
            "course_id": None if course is None else str(course),
        },
        headers=bearer(TOKEN),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    card_set = str(created.json()["id"])
    listed = await api.get(f"/v1/card-sets/{card_set}/cards", headers=bearer(TOKEN))
    return card_set, [card["id"] for card in listed.json()]


async def _answered(
    api: httpx2.AsyncClient,
    workspace: WorkspaceRuntime,
    card_set: str,
    cards: dict[str, bool],
    *,
    due_in: timedelta,
) -> None:
    """These cards answered right or wrong, and next due then."""
    saved = await _review(
        api,
        card_set,
        [{"card_id": card, "correct": right} for card, right in cards.items()],
        token=TOKEN,
        scope="cards",
    )
    assert saved.status_code == status.HTTP_201_CREATED, saved.text
    await _set_due(workspace, dict.fromkeys(cards, datetime.now(UTC) + due_in))


async def _exam(api: httpx2.AsyncClient, course: uuid.UUID, days: int) -> None:
    saved = await api.post(
        "/v1/exams",
        json={
            "title": "Midterm",
            "course_id": str(course),
            "on_date": (datetime.now(UTC).date() + timedelta(days=days)).isoformat(),
            "timezone": "UTC",
        },
        headers=bearer(TOKEN),
    )
    assert saved.status_code == status.HTTP_201_CREATED, saved.text


async def _session(api: httpx2.AsyncClient, **params: int) -> dict[str, Any]:
    response = await api.get("/v1/card-reviews/session", params=params, headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK, response.text
    found: dict[str, Any] = response.json()
    return found


def _order(session: dict[str, Any]) -> list[str]:
    return [entry["card"]["id"] for entry in session["cards"]]


async def test_with_nothing_to_study_the_session_is_empty(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    await _cards(api, "Never started", 2)

    assert await _session(api) == {
        "cards": [],
        "for_exams": 0,
        "due": 0,
        "missed": 0,
        "reading": None,
    }


async def test_the_nearest_exams_cards_come_first_then_what_is_due_then_what_was_missed(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
) -> None:
    """A card with two reasons to be there comes once, under the first."""
    soon = await catalogue_course(workspace.database)
    later = await catalogue_course(workspace.database, name_en="Optics", code="OPT 1")
    far = await catalogue_course(workspace.database, name_en="Algebra", code="ALG 1")
    await _exam(api, later, 10)
    await _exam(api, soon, 3)
    await _exam(api, far, 40)
    _, optics = await _cards(api, "Optics", 1, later)
    waves_set, waves = await _cards(api, "Waves", 1, soon)
    await _cards(api, "Algebra", 1, far)
    loose_set, (due, missed, neither) = await _cards(api, "Loose", 3)
    await _answered(api, workspace, waves_set, {waves[0]: False}, due_in=-timedelta(days=1))
    await _answered(api, workspace, loose_set, {due: True}, due_in=-timedelta(hours=1))
    await _answered(api, workspace, loose_set, {missed: False}, due_in=timedelta(days=5))
    await _answered(api, workspace, loose_set, {neither: True}, due_in=timedelta(days=5))

    session = await _session(api)

    assert _order(session) == [*waves, *optics, due, missed]
    assert (session["for_exams"], session["due"], session["missed"]) == (2, 1, 1)
    short = await _session(api, limit=1)
    assert _order(short) == waves
    assert (short["for_exams"], short["due"], short["missed"]) == (1, 0, 0)


async def test_a_lecturers_exam_does_not_put_its_cards_first(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
) -> None:
    course = await catalogue_course(workspace.database)
    await _cards(api, "Waves", 2, course)
    await _exam(api, course, 3)
    assert (await _session(api))["for_exams"] == 2

    await become(workspace.database, student, Role.LECTURER)

    assert _order(await _session(api)) == []


async def test_reading_goes_on_in_the_file_read_last_whatever_its_course(
    api: httpx2.AsyncClient, workspace: WorkspaceRuntime, student: uuid.UUID
) -> None:
    course = await catalogue_course(workspace.database)
    now = datetime.now(UTC)
    await _filed(api, workspace, student, course, page=2, read_at=now - timedelta(days=3))
    latest = await _filed(api, workspace, student, None, page=5, read_at=now - timedelta(days=1))
    await _filed(api, workspace, student, course, page=12, read_at=now)

    reading = (await _session(api))["reading"]

    assert (reading["item_id"], reading["page"]) == (str(latest), 5)


async def test_a_session_needs_a_signed_in_person(api: httpx2.AsyncClient) -> None:
    refused = await api.get("/v1/card-reviews/session")

    assert refused.status_code == status.HTTP_401_UNAUTHORIZED
