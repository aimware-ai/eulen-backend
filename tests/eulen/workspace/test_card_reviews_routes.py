"""§16.3's schedule through the routes: what every recorded attempt does to each card, the set's
status, one answer checked without recording it, the due queue across sets, and a review saved
across sets in one transaction — against a real Postgres.

Time is moved by moving the stored schedule, never the clock: `_age` shifts a card's
`last_reviewed_at` and `due_at` back together, which is exactly the state the card would be in had
the student reviewed it that much earlier.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi import status
from sqlalchemy import func, select, update

from eulen.accounts.subscriptions import Subscription, Tier
from eulen.chat import service as chat_service
from eulen.chat.models import MessageRole, Thread
from eulen.workspace import cards
from eulen.workspace.models import CardAttempt, CardSchedule, CardSet, CardSetAttempt
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer, catalogue_course
from tests.eulen.agent.conftest import Provider, RecordingQueue, answer, signed_in_fresh

Subscribe = Callable[..., Awaitable[Subscription]]

TOKEN = "reviews-student"
OTHER = "reviews-other"


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in_fresh(api, identity, TOKEN)


async def _set(
    api: httpx2.AsyncClient,
    cards: list[dict[str, Any]],
    *,
    title: str = "Cells",
    token: str = TOKEN,
) -> tuple[str, list[str]]:
    created = await api.post(
        "/v1/card-sets",
        json={"title": title, "kind": "quiz", "cards": cards},
        headers=bearer(token),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    card_set_id = created.json()["id"]
    listed = await api.get(f"/v1/card-sets/{card_set_id}/cards", headers=bearer(token))
    return card_set_id, [card["id"] for card in listed.json()]


def _flashcards(count: int, *, prefix: str = "Card") -> list[dict[str, Any]]:
    return [
        {"kind": "flashcard", "prompt": f"{prefix} {index}?", "answer": f"{prefix} {index}."}
        for index in range(count)
    ]


QUIZ: list[dict[str, Any]] = [
    {
        "kind": "multiple_choice",
        "prompt": "Where is ATP made?",
        "answer": "Mitochondrion",
        "choices": ["Nucleus", "Mitochondrion"],
    },
    {"kind": "short_answer", "prompt": "What divides?", "answer": "The cell"},
    {"kind": "flashcard", "prompt": "Mitosis?", "answer": "Two identical nuclei."},
]


async def _review(
    api: httpx2.AsyncClient,
    card_set_id: str,
    results: list[dict[str, Any]],
    *,
    token: str = TOKEN,
    key: str | None = None,
    **extra: Any,
) -> httpx2.Response:
    headers = bearer(token) if key is None else {**bearer(token), "Idempotency-Key": key}
    return await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={"results": results, **extra},
        headers=headers,
    )


async def _cards(
    api: httpx2.AsyncClient, card_set_id: str, *, due: bool = False
) -> list[dict[str, Any]]:
    response = await api.get(
        f"/v1/card-sets/{card_set_id}/cards",
        params={"due": "true"} if due else None,
        headers=bearer(TOKEN),
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    cards: list[dict[str, Any]] = response.json()
    return cards


async def _age(workspace: WorkspaceRuntime, card_ids: list[str], by: timedelta) -> None:
    async with workspace.database.session() as session:
        await session.execute(
            update(CardSchedule)
            .where(CardSchedule.card_id.in_([uuid.UUID(card_id) for card_id in card_ids]))
            .values(
                due_at=CardSchedule.due_at - by, last_reviewed_at=CardSchedule.last_reviewed_at - by
            )
        )


async def _set_due(workspace: WorkspaceRuntime, due: dict[str, datetime]) -> None:
    async with workspace.database.session() as session:
        for card_id, at in due.items():
            await session.execute(
                update(CardSchedule)
                .where(CardSchedule.card_id == uuid.UUID(card_id))
                .values(due_at=at)
            )


async def _schedules(workspace: WorkspaceRuntime) -> dict[uuid.UUID, tuple[Any, ...]]:
    async with workspace.database.session() as session:
        rows = await session.execute(select(CardSchedule))
        return {
            row.card_id: (row.state, row.due_at, row.reps, row.lapses)
            for row in rows.scalars().all()
        }


async def _attempt_count(workspace: WorkspaceRuntime) -> int:
    async with workspace.database.session() as session:
        return int((await session.execute(select(func.count(CardSetAttempt.id)))).scalar_one())


# --------------------------------------------------------------------- the schedule ---


async def test_every_attempt_schedules_its_cards_and_again_keeps_a_card_close(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """Again comes back in a minute, a guess in five and a half, Good in ten; a second Good
    graduates the card to days, while Again keeps its card on the first step."""
    card_set_id, (missed, guessed, known) = await _set(api, _flashcards(3))
    before = await _cards(api, card_set_id)
    assert [card["schedule"] for card in before] == [
        {"state": "new", "due_at": None, "last_reviewed_at": None, "reps": 0, "lapses": 0}
    ] * 3
    assert [card["due"] for card in before] == [False] * 3

    first = await _review(
        api,
        card_set_id,
        [
            {"card_id": missed, "correct": False},
            {"card_id": guessed, "correct": True, "confident": False},
            {"card_id": known, "correct": True},
        ],
    )
    assert first.status_code == status.HTTP_201_CREATED, first.text
    reviewed_at = datetime.fromisoformat(first.json()["created_at"])
    after = {card["id"]: card["schedule"] for card in await _cards(api, card_set_id)}
    gaps = {
        card_id: datetime.fromisoformat(after[card_id]["due_at"]) - reviewed_at
        for card_id in (missed, guessed, known)
    }
    assert gaps == {
        missed: timedelta(minutes=1),
        guessed: timedelta(minutes=5, seconds=30),
        known: timedelta(minutes=10),
    }
    assert {schedule["state"] for schedule in after.values()} == {"learning"}
    assert {schedule["reps"] for schedule in after.values()} == {1}
    assert datetime.fromisoformat(after[known]["last_reviewed_at"]) == reviewed_at

    # An hour later every card is due; Good graduates `known`, Again keeps `missed` close.
    await _age(workspace, [missed, guessed, known], timedelta(hours=1))
    assert [card["id"] for card in await _cards(api, card_set_id, due=True)] == [
        missed,
        guessed,
        known,
    ]
    second = await _review(
        api,
        card_set_id,
        [
            {"card_id": missed, "correct": False},
            {"card_id": guessed, "correct": True},
            {"card_id": known, "correct": True},
        ],
    )
    assert second.status_code == status.HTTP_201_CREATED, second.text
    second_at = datetime.fromisoformat(second.json()["created_at"])
    after = {card["id"]: card for card in await _cards(api, card_set_id)}
    assert after[known]["schedule"]["state"] == "review"
    assert datetime.fromisoformat(after[known]["schedule"]["due_at"]) - second_at >= timedelta(
        days=1
    )
    assert after[missed]["schedule"]["state"] == "learning"
    assert datetime.fromisoformat(after[missed]["schedule"]["due_at"]) - second_at == timedelta(
        minutes=1
    )
    assert {card["schedule"]["reps"] for card in after.values()} == {2}
    assert not any(card["due"] for card in after.values())


async def test_forgetting_a_card_in_review_counts_a_lapse(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    card_set_id, (card_id,) = await _set(api, _flashcards(1))
    for _ in range(2):
        response = await _review(api, card_set_id, [{"card_id": card_id, "correct": True}])
        assert response.status_code == status.HTTP_201_CREATED, response.text
        await _age(workspace, [card_id], timedelta(days=40))
    [graduated] = await _cards(api, card_set_id)
    assert (graduated["schedule"]["state"], graduated["schedule"]["lapses"]) == ("review", 0)

    forgot = await _review(api, card_set_id, [{"card_id": card_id, "correct": False}])
    assert forgot.status_code == status.HTTP_201_CREATED, forgot.text
    [relearning] = await _cards(api, card_set_id)
    assert relearning["schedule"]["state"] == "relearning"
    assert (relearning["schedule"]["reps"], relearning["schedule"]["lapses"]) == (3, 1)


async def test_a_retake_and_a_chosen_cards_review_both_schedule_and_record_their_scope(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    card_set_id, (first, second, third) = await _set(api, _flashcards(3))
    whole = await _review(
        api,
        card_set_id,
        [
            {"card_id": first, "correct": False},
            {"card_id": second, "correct": True},
            {"card_id": third, "correct": True},
        ],
    )
    assert (whole.json()["scope"], whole.json()["total"]) == ("set", 3)

    retake = await _review(
        api, card_set_id, [{"card_id": first, "correct": True}], retake_of=whole.json()["id"]
    )
    assert retake.status_code == status.HTTP_201_CREATED, retake.text
    assert (retake.json()["scope"], retake.json()["total"]) == ("retake", 1)

    chosen = await _review(
        api,
        card_set_id,
        [{"card_id": third, "correct": True}, {"card_id": second, "correct": False}],
        scope="cards",
    )
    assert chosen.status_code == status.HTTP_201_CREATED, chosen.text
    assert (chosen.json()["scope"], chosen.json()["total"], chosen.json()["score"]) == (
        "cards",
        2,
        1,
    )
    # Results come back in the set's order, whatever order they were sent in.
    assert [row["card_id"] for row in chosen.json()["results"]] == [second, third]

    reps = {card["id"]: card["schedule"]["reps"] for card in await _cards(api, card_set_id)}
    assert reps == {first: 2, second: 2, third: 2}
    history = await api.get(f"/v1/card-sets/{card_set_id}/attempts", headers=bearer(TOKEN))
    assert [line["scope"] for line in history.json()] == ["cards", "retake", "set"]


async def test_a_chosen_cards_review_is_refused_with_a_retake_a_repeat_or_a_stranger(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    card_set_id, (first, second) = await _set(api, _flashcards(2))
    _, (elsewhere,) = await _set(api, _flashcards(1, prefix="Other"), title="Other")
    whole = await _review(
        api,
        card_set_id,
        [{"card_id": first, "correct": False}, {"card_id": second, "correct": True}],
    )

    refusals = [
        await _review(
            api,
            card_set_id,
            [{"card_id": first, "correct": True}],
            scope="cards",
            retake_of=whole.json()["id"],
        ),
        await _review(
            api,
            card_set_id,
            [{"card_id": first, "correct": True}, {"card_id": first, "correct": False}],
            scope="cards",
        ),
        await _review(api, card_set_id, [{"card_id": elsewhere, "correct": True}], scope="cards"),
    ]

    assert [response.status_code for response in refusals] == [
        status.HTTP_422_UNPROCESSABLE_CONTENT
    ] * 3
    assert {response.json()["error"]["code"] for response in refusals} == {"invalid_scope"}
    assert await _attempt_count(workspace) == 1


async def test_confidence_and_a_self_graded_short_answer_are_stored_and_returned(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    card_set_id, (choice, short, flip) = await _set(api, QUIZ)
    reviewed = await _review(
        api,
        card_set_id,
        [
            {"card_id": choice, "answer": "Mitochondrion", "confident": False},
            {"card_id": short, "answer": "cells", "correct": True},
            {"card_id": flip, "correct": True, "confident": True},
        ],
    )
    assert reviewed.status_code == status.HTTP_201_CREATED, reviewed.text
    expected = [
        {
            "card_id": choice,
            "answer": "Mitochondrion",
            "correct": True,
            "confident": False,
            "self_graded": False,
        },
        {
            "card_id": short,
            "answer": "cells",
            "correct": True,
            "confident": None,
            "self_graded": True,
        },
        {"card_id": flip, "answer": None, "correct": True, "confident": True, "self_graded": False},
    ]
    assert reviewed.json()["results"] == expected
    assert reviewed.json()["score"] == 3

    read = await api.get(
        f"/v1/card-sets/{card_set_id}/attempts/{reviewed.json()['id']}", headers=bearer(TOKEN)
    )
    assert read.json()["results"] == expected
    async with workspace.database.session() as session:
        rows = await session.execute(select(CardAttempt.confident, CardAttempt.self_graded))
        assert sorted(rows.tuples().all(), key=str) == sorted(
            [(False, False), (None, True), (True, False)], key=str
        )


async def test_a_verdict_a_card_does_not_take_is_refused_and_nothing_is_saved(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    card_set_id, (choice, short, flip) = await _set(api, QUIZ)
    good: dict[str, dict[str, Any]] = {
        choice: {"card_id": choice, "answer": "Nucleus"},
        short: {"card_id": short, "answer": "The cell"},
        flip: {"card_id": flip, "correct": True},
    }
    wrongs: tuple[tuple[str, dict[str, Any]], ...] = (
        (choice, {"card_id": choice, "answer": "Nucleus", "correct": True}),
        (flip, {"card_id": flip, "answer": "Two nuclei", "correct": True}),
        (short, {"card_id": short, "correct": True}),
    )
    for card_id, wrong in wrongs:
        response = await _review(
            api, card_set_id, [wrong if key == card_id else value for key, value in good.items()]
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, response.text
        assert response.json()["error"]["code"] == "invalid_scope"

    assert await _attempt_count(workspace) == 0
    assert await _schedules(workspace) == {}


# ------------------------------------------------------------------- checking one answer ---


async def test_checking_an_answer_grades_it_by_the_attempts_rule_and_records_nothing(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
) -> None:
    card_set_id, (choice, short, flip) = await _set(api, QUIZ)
    _, (other_card,) = await _set(api, _flashcards(1), title="Other")

    async def check(card_id: str, answer: str, *, token: str = TOKEN) -> httpx2.Response:
        return await api.post(
            f"/v1/card-sets/{card_set_id}/cards/{card_id}/check",
            json={"answer": answer},
            headers=bearer(token),
        )

    assert (await check(choice, "Mitochondrion")).json() == {
        "correct": True,
        "expected": "Mitochondrion",
    }
    assert (await check(choice, "Nucleus")).json() == {
        "correct": False,
        "expected": "Mitochondrion",
    }
    assert (await check(short, "  the   CELL. ")).json() == {
        "correct": True,
        "expected": "The cell",
    }
    assert (await check(short, "The cell divides")).json()["correct"] is False

    flashcard = await check(flip, "Two nuclei")
    assert flashcard.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert flashcard.json()["error"]["code"] == "invalid_scope"
    assert (await check(other_card, "x")).status_code == status.HTTP_404_NOT_FOUND
    assert (await check(str(uuid.uuid4()), "x")).status_code == status.HTTP_404_NOT_FOUND
    empty = await check(short, "")
    assert empty.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    await signed_in_fresh(api, identity, OTHER)
    assert (await check(choice, "Mitochondrion", token=OTHER)).status_code == (
        status.HTTP_404_NOT_FOUND
    )

    assert await _attempt_count(workspace) == 0
    assert await _schedules(workspace) == {}


# ------------------------------------------------------------------- the set's status ---


async def test_a_set_reports_its_counts_on_every_read(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
) -> None:
    created = await api.post(
        "/v1/card-sets",
        json={"title": "Cells", "kind": "flashcards", "cards": _flashcards(3)},
        headers=bearer(TOKEN),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    assert {
        key: created.json()[key]
        for key in (
            "card_count",
            "due_count",
            "new_count",
            "next_due_at",
            "last_reviewed_at",
            "source",
        )
    } == {
        "card_count": 3,
        "due_count": 0,
        "new_count": 3,
        "next_due_at": None,
        "last_reviewed_at": None,
        "source": None,
    }
    card_set_id = created.json()["id"]
    cards = await _cards(api, card_set_id)

    reviewed = await _review(
        api,
        card_set_id,
        [{"card_id": card["id"], "correct": True} for card in cards[:2]],
        scope="cards",
    )
    reviewed_at = datetime.fromisoformat(reviewed.json()["created_at"])
    await _set_due(
        workspace,
        {
            cards[0]["id"]: datetime.now(UTC) - timedelta(hours=2),
            cards[1]["id"]: datetime.now(UTC) + timedelta(days=3),
        },
    )

    one = await api.get(f"/v1/card-sets/{card_set_id}", headers=bearer(TOKEN))
    listed = await api.get("/v1/card-sets", headers=bearer(TOKEN))
    assert one.status_code == status.HTTP_200_OK, one.text
    assert listed.json() == [one.json()]
    body = one.json()
    assert (body["card_count"], body["due_count"], body["new_count"]) == (3, 1, 1)
    assert datetime.fromisoformat(body["next_due_at"]) < datetime.now(UTC)
    assert datetime.fromisoformat(body["last_reviewed_at"]) == reviewed_at

    await signed_in_fresh(api, identity, OTHER)
    foreign = await api.get(f"/v1/card-sets/{card_set_id}", headers=bearer(OTHER))
    assert foreign.status_code == status.HTTP_404_NOT_FOUND
    missing = await api.get(f"/v1/card-sets/{uuid.uuid4()}", headers=bearer(TOKEN))
    assert missing.status_code == status.HTTP_404_NOT_FOUND


async def test_due_cards_come_soonest_first_and_only_when_due(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    card_set_id, ids = await _set(api, _flashcards(4))
    await _review(
        api,
        card_set_id,
        [{"card_id": card_id, "correct": True} for card_id in ids[:3]],
        scope="cards",
    )
    now = datetime.now(UTC)
    await _set_due(
        workspace,
        {
            ids[0]: now - timedelta(minutes=5),
            ids[1]: now - timedelta(days=2),
            ids[2]: now + timedelta(days=1),
        },
    )

    due = await _cards(api, card_set_id, due=True)
    assert [card["id"] for card in due] == [ids[1], ids[0]]
    assert all(card["due"] for card in due)
    every = await _cards(api, card_set_id)
    assert [card["due"] for card in every] == [True, True, False, False]
    assert every[3]["schedule"]["state"] == "new"


# ------------------------------------------------------------------ the cross-set queue ---


async def test_the_due_queue_interleaves_sets_and_counts_everything_due(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """Sets ordered by their soonest card, one card from each in turn, each set soonest first."""
    sets: dict[str, tuple[str, list[str]]] = {}
    for name, count in (("A", 3), ("B", 1), ("C", 2)):
        sets[name] = await _set(api, _flashcards(count, prefix=name), title=name)
        card_set_id, ids = sets[name]
        await _review(api, card_set_id, [{"card_id": card_id, "correct": True} for card_id in ids])
    now = datetime.now(UTC)
    a, b, c = sets["A"][1], sets["B"][1], sets["C"][1]
    await _set_due(
        workspace,
        {
            a[2]: now - timedelta(days=9),
            a[0]: now - timedelta(days=5),
            a[1]: now - timedelta(days=1),
            c[1]: now - timedelta(days=8),
            c[0]: now - timedelta(days=2),
            b[0]: now - timedelta(days=7),
        },
    )
    # A set reviewed but not yet due is not in the queue.
    later_set, (later,) = await _set(api, _flashcards(1, prefix="D"), title="D")
    await _review(api, later_set, [{"card_id": later, "correct": True}])

    queue = await api.get("/v1/card-reviews/due", headers=bearer(TOKEN))
    assert queue.status_code == status.HTTP_200_OK, queue.text
    body = queue.json()
    assert body["total_due"] == 6
    assert [entry["card"]["id"] for entry in body["cards"]] == [a[2], c[1], b[0], a[0], c[0], a[1]]
    assert [entry["card_set_title"] for entry in body["cards"]] == ["A", "C", "B", "A", "C", "A"]
    assert body["cards"][0]["card_set_kind"] == "quiz"
    assert body["cards"][0]["card"]["due"] is True
    assert later not in {entry["card"]["id"] for entry in body["cards"]}

    limited = await api.get("/v1/card-reviews/due", params={"limit": 4}, headers=bearer(TOKEN))
    assert [entry["card"]["id"] for entry in limited.json()["cards"]] == [a[2], c[1], b[0], a[0]]
    assert limited.json()["total_due"] == 6
    over = await api.get("/v1/card-reviews/due", params={"limit": 201}, headers=bearer(TOKEN))
    assert over.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_a_card_deleted_while_the_queue_is_read_is_left_out(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The queue is counted, then read, and another tab can delete a card between the two."""
    card_set_id, ids = await _set(api, _flashcards(3))
    await _review(api, card_set_id, [{"card_id": card_id, "correct": True} for card_id in ids])
    await _age(workspace, ids, timedelta(days=30))

    async with workspace.database.session() as session:
        read = session.execute

        async def deleted_after_the_count(*args: Any, **kwargs: Any) -> Any:
            counted = await read(*args, **kwargs)
            monkeypatch.setattr(session, "execute", read)
            removed = await api.delete(
                f"/v1/card-sets/{card_set_id}/cards/{ids[0]}", headers=bearer(TOKEN)
            )
            assert removed.is_success, removed.text
            return counted

        monkeypatch.setattr(session, "execute", deleted_after_the_count)
        queue, total = await cards.due_queue(session, student, limit=10, now=datetime.now(UTC))

    assert {str(due.card.id) for due in queue} == set(ids[1:])
    assert total == 3


async def test_the_due_queue_is_empty_with_nothing_due(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    await _set(api, _flashcards(2))
    queue = await api.get("/v1/card-reviews/due", headers=bearer(TOKEN))
    assert queue.json() == {"cards": [], "total_due": 0, "total_new": 2}


async def test_the_queue_counts_the_cards_never_studied_of_the_students_own_sets(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
) -> None:
    """Item by item what the sets' own `new_count` says, narrowed to a course as `total_due` is,
    and never another student's."""
    course = await catalogue_course(workspace.database)
    studied, ids = await _set(api, _flashcards(3))
    await _review(api, studied, [{"card_id": ids[0], "correct": True}], scope="cards")
    filed, _ = await _set(api, _flashcards(4, prefix="Filed"), title="Filed")
    async with workspace.database.session() as session:
        await session.execute(
            update(CardSet).where(CardSet.id == uuid.UUID(filed)).values(course_id=course)
        )
    await signed_in_fresh(api, identity, OTHER)
    await _set(api, _flashcards(5), token=OTHER)

    every = await api.get("/v1/card-reviews/due", headers=bearer(TOKEN))
    of_course = await api.get(
        "/v1/card-reviews/due", params={"course_id": str(course)}, headers=bearer(TOKEN)
    )

    assert every.json()["total_new"] == 6
    assert of_course.json()["total_new"] == 4
    listed = await api.get("/v1/card-sets", headers=bearer(TOKEN))
    assert sum(card_set["new_count"] for card_set in listed.json()) == 6


async def test_a_review_across_sets_writes_one_attempt_per_set_in_one_transaction(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
) -> None:
    first_set, first_cards = await _set(api, _flashcards(2, prefix="A"), title="A")
    second_set, (choice, short, _) = await _set(api, QUIZ, title="B")

    saved = await api.post(
        "/v1/card-reviews",
        json={
            "results": [
                {"card_id": choice, "answer": "Mitochondrion"},
                {"card_id": first_cards[1], "correct": False},
                {"card_id": short, "answer": "The cell"},
            ]
        },
        headers=bearer(TOKEN),
    )
    assert saved.status_code == status.HTTP_201_CREATED, saved.text
    attempts = saved.json()["attempts"]
    assert [attempt["card_set_id"] for attempt in attempts] == [second_set, first_set]
    assert [(a["scope"], a["score"], a["total"]) for a in attempts] == [
        ("cards", 2, 2),
        ("cards", 0, 1),
    ]
    assert len(await _schedules(workspace)) == 3
    before = await _schedules(workspace)

    # One wrong field anywhere: nothing at any set, and no schedule moves.
    refused = await api.post(
        "/v1/card-reviews",
        json={
            "results": [
                {"card_id": first_cards[0], "correct": True},
                {"card_id": choice, "answer": "Nucleus", "correct": True},
            ]
        },
        headers=bearer(TOKEN),
    )
    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, refused.text
    assert refused.json()["error"]["code"] == "invalid_scope"
    repeated = await api.post(
        "/v1/card-reviews",
        json={
            "results": [
                {"card_id": first_cards[0], "correct": True},
                {"card_id": first_cards[0], "correct": True},
            ]
        },
        headers=bearer(TOKEN),
    )
    assert repeated.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    await signed_in_fresh(api, identity, OTHER)
    _, (theirs,) = await _set(api, _flashcards(1), token=OTHER, title="Theirs")
    stranger = await api.post(
        "/v1/card-reviews",
        json={
            "results": [
                {"card_id": first_cards[0], "correct": True},
                {"card_id": theirs, "correct": True},
            ]
        },
        headers=bearer(TOKEN),
    )
    assert stranger.status_code == status.HTTP_404_NOT_FOUND

    assert await _attempt_count(workspace) == 2
    assert await _schedules(workspace) == before


# ------------------------------------------------------------------- Idempotency-Key ---


async def test_a_repeated_key_returns_the_first_write_and_moves_no_schedule(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    body = {"title": "Cells", "kind": "flashcards", "cards": _flashcards(2)}
    headers = {**bearer(TOKEN), "Idempotency-Key": "create-1"}
    created = [await api.post("/v1/card-sets", json=body, headers=headers) for _ in range(2)]
    assert [response.status_code for response in created] == [status.HTTP_201_CREATED] * 2
    assert created[0].json()["id"] == created[1].json()["id"]
    assert len((await api.get("/v1/card-sets", headers=bearer(TOKEN))).json()) == 1
    card_set_id = created[0].json()["id"]
    first, second = [card["id"] for card in await _cards(api, card_set_id)]

    results = [{"card_id": first, "correct": True}, {"card_id": second, "correct": False}]
    one = await _review(api, card_set_id, results, key="attempt-1")
    moved = await _schedules(workspace)
    again = await _review(api, card_set_id, results, key="attempt-1")
    assert again.status_code == status.HTTP_201_CREATED, again.text
    assert again.json() == one.json()
    assert await _schedules(workspace) == moved
    assert await _attempt_count(workspace) == 1

    across = [{"card_id": first, "correct": True}]
    saved = await api.post(
        "/v1/card-reviews",
        json={"results": across},
        headers={**bearer(TOKEN), "Idempotency-Key": "reviews-1"},
    )
    moved = await _schedules(workspace)
    replayed = await api.post(
        "/v1/card-reviews",
        json={"results": across},
        headers={**bearer(TOKEN), "Idempotency-Key": "reviews-1"},
    )
    assert replayed.status_code == status.HTTP_201_CREATED, replayed.text
    assert replayed.json() == saved.json()
    assert await _schedules(workspace) == moved
    assert await _attempt_count(workspace) == 2

    # Without a key, asking twice is reviewing twice.
    await _review(api, card_set_id, results)
    await _review(api, card_set_id, results)
    assert await _attempt_count(workspace) == 4
    reps = {card["id"]: card["schedule"]["reps"] for card in await _cards(api, card_set_id)}
    assert reps == {first: 4, second: 3}


# ------------------------------------------------------------- deleting takes schedules ---


async def test_deleting_a_set_takes_its_schedules_with_it(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    card_set_id, ids = await _set(api, _flashcards(2))
    kept_set, kept = await _set(api, _flashcards(1), title="Kept")
    await _review(api, card_set_id, [{"card_id": card_id, "correct": True} for card_id in ids])
    await _review(api, kept_set, [{"card_id": kept[0], "correct": True}])

    deleted = await api.delete(f"/v1/card-sets/{card_set_id}", headers=bearer(TOKEN))

    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    assert set(await _schedules(workspace)) == {uuid.UUID(kept[0])}


async def test_a_delete_racing_a_review_leaves_no_schedule_and_no_server_error(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """Both take the set's lock: whichever runs first, the other either finds the set gone or
    runs after it, so the set and every schedule end up gone and nothing answers `500`."""
    card_set_id, ids = await _set(api, _flashcards(3))

    reviewed, deleted = await asyncio.gather(
        _review(api, card_set_id, [{"card_id": card_id, "correct": True} for card_id in ids]),
        api.delete(f"/v1/card-sets/{card_set_id}", headers=bearer(TOKEN)),
    )

    assert reviewed.status_code in {status.HTTP_201_CREATED, status.HTTP_404_NOT_FOUND}
    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    assert await _schedules(workspace) == {}
    assert await _attempt_count(workspace) == 0


async def test_a_quiz_whose_choices_read_alike_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    response = await api.post(
        "/v1/card-sets",
        json={
            "title": "Alike",
            "kind": "quiz",
            "cards": [
                {
                    "kind": "multiple_choice",
                    "prompt": "Which?",
                    "answer": "The cell",
                    "choices": ["The cell", "The  cell"],
                }
            ],
        },
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json()["error"]["code"] == "invalid_scope"


# --------------------------------------------------------------- generating from sources ---


@pytest.fixture
async def generator(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> uuid.UUID:
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await subscribe(user_id, Tier.PLUS)
    return user_id


SET_BODY = json.dumps(
    {"title": "Cells", "cards": [{"kind": "flashcard", "prompt": "What divides?", "answer": "A"}]}
)


async def _answer(
    workspace: WorkspaceRuntime, user_id: uuid.UUID, *, role: MessageRole = MessageRole.ASSISTANT
) -> tuple[uuid.UUID, uuid.UUID]:
    async with workspace.database.session() as session:
        thread = Thread(user_id=user_id, title="Cell division")
        session.add(thread)
        await session.flush()
        message = await chat_service.append(
            session,
            thread,
            role=role,
            content="Cells divide by mitosis.",
            parent=None,
            author=user_id,
        )
        return thread.id, message.id


async def test_a_set_generated_from_an_answer_records_its_source(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    generator: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    thread_id, message_id = await _answer(workspace, generator)
    answering.say("agent_task", answer(SET_BODY))

    generated = await api.post(
        "/v1/card-sets/generate",
        json={"source": "message", "source_id": str(message_id), "kind": "flashcards", "count": 1},
        headers=bearer(TOKEN),
    )

    assert generated.status_code == status.HTTP_201_CREATED, generated.text
    assert generated.json()["source"] == {
        "kind": "message",
        "id": str(message_id),
        "thread_id": str(thread_id),
        "first_page": None,
        "last_page": None,
        "source_retracted": False,
    }
    assert (generated.json()["card_count"], generated.json()["new_count"]) == (1, 1)
    request = json.dumps(answering.bodies("agent_task")[0])
    assert "Cells divide by mitosis." in request

    filtered = await api.get(
        "/v1/card-sets",
        params={"source_kind": "message", "source_id": str(message_id)},
        headers=bearer(TOKEN),
    )
    assert [item["id"] for item in filtered.json()] == [generated.json()["id"]]


async def test_an_answer_the_student_cannot_read_or_did_not_get_is_not_found(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    generator: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    other = await signed_in_fresh(api, identity, OTHER)
    _, theirs = await _answer(workspace, other)
    _, asked = await _answer(workspace, generator, role=MessageRole.USER)

    for source_id in (theirs, asked, uuid.uuid4()):
        response = await api.post(
            "/v1/card-sets/generate",
            json={"source": "message", "source_id": str(source_id), "kind": "flashcards"},
            headers=bearer(TOKEN),
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.text
    assert answering.bodies("agent_task") == []


async def test_the_list_filters_by_one_source_and_keeps_its_cursor(
    api: httpx2.AsyncClient,
    generator: uuid.UUID,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    document = await api.post(
        "/v1/documents",
        json={
            "kind": "doc",
            "title": "Cells",
            "content": {"blocks": [{"type": "paragraph", "runs": [{"text": "Cells divide."}]}]},
        },
        headers=bearer(TOKEN),
    )
    document_id = document.json()["id"]
    made = []
    for _ in range(3):
        answering.say("agent_task", answer(SET_BODY))
        generated = await api.post(
            "/v1/card-sets/generate",
            json={"source": "document", "source_id": document_id, "kind": "flashcards"},
            headers=bearer(TOKEN),
        )
        assert generated.status_code == status.HTTP_201_CREATED, generated.text
        assert generated.json()["source"] == {
            "kind": "document",
            "id": document_id,
            "thread_id": None,
            "first_page": None,
            "last_page": None,
            "source_retracted": False,
        }
        made.append(generated.json()["id"])
    await _set(api, _flashcards(1), title="By hand")

    params = {"source_kind": "document", "source_id": document_id, "limit": 2}
    page = await api.get("/v1/card-sets", params=params, headers=bearer(TOKEN))
    following = await api.get(
        "/v1/card-sets",
        params={**params, "cursor": page.headers["X-Next-Cursor"]},
        headers=bearer(TOKEN),
    )
    assert [item["id"] for item in page.json() + following.json()] == made[::-1]
    assert "X-Next-Cursor" not in following.headers

    for half in ({"source_kind": "document"}, {"source_id": document_id}):
        refused = await api.get("/v1/card-sets", params=half, headers=bearer(TOKEN))
        assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert refused.json()["error"]["code"] == "invalid_scope"
    nothing = await api.get(
        "/v1/card-sets",
        params={"source_kind": "library_item", "source_id": document_id},
        headers=bearer(TOKEN),
    )
    assert nothing.json() == []


async def test_an_idle_student_is_told_generation_is_not_theirs_as_capabilities_says(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime, answering: Provider
) -> None:
    """What `GET /v1/capabilities` publishes as `card_generation` is what generation enforces."""
    _, message_id = await _answer(workspace, student)
    published = await api.get("/v1/capabilities", headers=bearer(TOKEN))
    assert published.json()["capabilities"]["card_generation"] is False

    refused = await api.post(
        "/v1/card-sets/generate",
        json={"source": "message", "source_id": str(message_id), "kind": "flashcards"},
        headers=bearer(TOKEN),
    )

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.text
    assert refused.json()["error"]["code"] == "not_entitled"
    assert answering.bodies("agent_task") == []


async def test_every_saved_review_is_handed_to_the_streak_once_at_its_own_instant(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime, queue: RecordingQueue
) -> None:
    """§32.135: a review of one set and one across sets each queue one count; a refused one none."""
    made = [await _set(api, _flashcards(1), title=title) for title in ("Waves", "Optics")]
    first, cards = made[0][0], [card for _, [card] in made]

    one = await _review(api, first, [{"card_id": cards[0], "correct": True}], scope="cards")
    across = await api.post(
        "/v1/card-reviews",
        json={"results": [{"card_id": card, "correct": False} for card in cards]},
        headers=bearer(TOKEN),
    )
    refused = await _review(api, first, [{"card_id": cards[1], "correct": True}], scope="cards")

    assert one.status_code == across.status_code == status.HTTP_201_CREATED
    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    counted = [arguments for name, arguments in queue.jobs if name == "record_card_review"]
    assert [user for user, _ in counted] == [str(student)] * 2
    assert [datetime.fromisoformat(at) for _, at in counted] == [
        datetime.fromisoformat(one.json()["created_at"]),
        datetime.fromisoformat(across.json()["attempts"][0]["created_at"]),
    ]
