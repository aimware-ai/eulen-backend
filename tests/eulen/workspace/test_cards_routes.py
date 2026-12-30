"""§16.3's flashcard and quiz sets over the wire, against the real application."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.metering import (
    AbsorbedCause,
    Attribution,
    CreditLedgerEntry,
    LedgerLine,
    LedgerStatus,
)
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.data.redis import Claims, KeyRole, namespaced_key
from eulen.inference.client import InferenceError
from eulen.knowledge import corpus
from eulen.knowledge.models import DocumentKind
from eulen.services import skills as skill_library
from eulen.workspace import card_generation
from eulen.workspace.card_material import whole
from eulen.workspace.models import (
    CardAttempt,
    CardSetAttempt,
    CardSetKind,
    Document,
    LibraryItem,
    LibraryItemKind,
)
from eulen.workspace.runtime import WorkspaceRuntime
from tests.conftest import StubIdentityProvider, bearer, catalogue_course
from tests.eulen.agent.conftest import (
    Provider,
    answer,
    signed_in,
    signed_in_fresh,
    unavailable,
)
from tests.eulen.workspace.conftest import workspace_of

Subscribe = Callable[..., Awaitable[Subscription]]

TOKEN = "cards-student"
OTHER = "cards-other"
GENERATOR = "cards-generator"


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in(api, identity, TOKEN)


@pytest.fixture
async def generator(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> str:
    """A student on a plan: generation is a model call, and its admission is a real one."""
    user_id = await signed_in_fresh(api, identity, GENERATOR)
    await subscribe(user_id, Tier.PLUS)
    return GENERATOR


async def test_a_set_is_created_listed_reviewed_and_deleted(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    identity: StubIdentityProvider,
) -> None:
    created = await api.post(
        "/v1/card-sets",
        json={
            "title": "Cell biology",
            "kind": "quiz",
            "cards": [
                {"kind": "flashcard", "prompt": "Mitosis?", "answer": "Two identical nuclei."},
                {
                    "kind": "multiple_choice",
                    "prompt": "Where is ATP made?",
                    "answer": "Mitochondrion",
                    "choices": ["Nucleus", "Mitochondrion"],
                },
            ],
        },
        headers=bearer(TOKEN),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    card_set = created.json()
    assert (card_set["kind"], card_set["created_by"]) == ("quiz", "user")

    listed = await api.get("/v1/card-sets", headers=bearer(TOKEN))
    assert [item["id"] for item in listed.json()] == [card_set["id"]]
    reviewed = await api.get(f"/v1/card-sets/{card_set['id']}/cards", headers=bearer(TOKEN))
    assert [card["kind"] for card in reviewed.json()] == ["flashcard", "multiple_choice"]
    assert reviewed.json()[1]["choices"] == ["Nucleus", "Mitochondrion"]

    await signed_in(api, identity, OTHER)
    foreign = await api.get(f"/v1/card-sets/{card_set['id']}/cards", headers=bearer(OTHER))
    assert foreign.status_code == status.HTTP_404_NOT_FOUND
    assert (await api.get("/v1/card-sets", headers=bearer(OTHER))).json() == []

    deleted = await api.delete(f"/v1/card-sets/{card_set['id']}", headers=bearer(TOKEN))
    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    assert (await api.get("/v1/card-sets", headers=bearer(TOKEN))).json() == []


async def test_a_multiple_choice_card_whose_answer_is_not_a_choice_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    response = await api.post(
        "/v1/card-sets",
        json={
            "title": "Broken",
            "kind": "quiz",
            "cards": [
                {
                    "kind": "multiple_choice",
                    "prompt": "Pick one",
                    "answer": "C",
                    "choices": ["A", "B"],
                }
            ],
        },
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json()["error"]["code"] == "invalid_scope"
    assert (await api.get("/v1/card-sets", headers=bearer(TOKEN))).json() == []


async def test_a_card_beyond_its_bounds_is_a_validation_error(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """The ceilings a card's text carries — ten options, 2,000 characters each — are the same
    numbers the generated schema holds the model to (`card_generation`), so a card the model
    produced and a card pasted back into a set are judged by one set of bounds. The floor
    (fewer than two options, an answer that is not among them) stays the shape rule's, refused
    as `invalid_scope` by the test above."""
    base = {"kind": "multiple_choice", "prompt": "Pick one", "answer": "Option 0"}

    too_many = await api.post(
        "/v1/card-sets",
        json={
            "title": "Too many options",
            "kind": "quiz",
            "cards": [{**base, "choices": [f"Option {n}" for n in range(11)]}],
        },
        headers=bearer(TOKEN),
    )
    too_long = await api.post(
        "/v1/card-sets",
        json={
            "title": "An option that is really a paragraph",
            "kind": "quiz",
            "cards": [{**base, "choices": ["Option 0", "B" * 2_001]}],
        },
        headers=bearer(TOKEN),
    )

    assert too_many.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert too_long.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert (await api.get("/v1/card-sets", headers=bearer(TOKEN))).json() == []


# --------------------------------------------------------- §16.3's review surface over the wire ---


async def _quiz(api: httpx2.AsyncClient) -> tuple[str, list[dict[str, object]]]:
    """A two-card quiz: one checkable question and one flip/reveal card, and its cards."""
    created = await api.post(
        "/v1/card-sets",
        json={
            "title": "Cell biology",
            "kind": "quiz",
            "cards": [
                {
                    "kind": "multiple_choice",
                    "prompt": "Where is ATP made?",
                    "answer": "Mitochondrion",
                    "choices": ["Nucleus", "Mitochondrion"],
                },
                {"kind": "flashcard", "prompt": "Mitosis?", "answer": "Two identical nuclei."},
            ],
        },
        headers=bearer(TOKEN),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    card_set_id = created.json()["id"]
    cards = (await api.get(f"/v1/card-sets/{card_set_id}/cards", headers=bearer(TOKEN))).json()
    return card_set_id, cards


async def test_a_review_is_graded_per_card_and_kept(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    card_set_id, cards = await _quiz(api)

    reviewed = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "results": [
                {"card_id": cards[0]["id"], "answer": "  Mitochondrion "},
                {"card_id": cards[1]["id"], "correct": False},
            ]
        },
        headers=bearer(TOKEN),
    )

    assert reviewed.status_code == status.HTTP_201_CREATED, reviewed.text
    attempt = reviewed.json()
    assert (attempt["score"], attempt["total"]) == (1, 2)
    assert [row["correct"] for row in attempt["results"]] == [True, False]
    # A quiz card's recorded answer is what the student wrote, not the set's own answer.
    assert attempt["results"][0]["answer"] == "  Mitochondrion "
    assert attempt["results"][1]["answer"] is None

    history = (await api.get(f"/v1/card-sets/{card_set_id}/attempts", headers=bearer(TOKEN))).json()
    assert [(row["score"], row["total"]) for row in history] == [(1, 2)]

    detail = await api.get(
        f"/v1/card-sets/{card_set_id}/attempts/{attempt['id']}", headers=bearer(TOKEN)
    )
    assert [row["card_id"] for row in detail.json()["results"]] == [c["id"] for c in cards]


async def test_a_review_that_answers_only_part_of_the_set_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """`score` out of `total` is only a fact about the set when the whole set was answered, so a
    partial pass is refused rather than stored as a score that means something else."""
    card_set_id, cards = await _quiz(api)

    refused = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={"results": [{"card_id": cards[0]["id"], "answer": "Mitochondrion"}]},
        headers=bearer(TOKEN),
    )

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    history = await api.get(f"/v1/card-sets/{card_set_id}/attempts", headers=bearer(TOKEN))
    assert history.json() == []


async def test_a_review_of_another_students_set_does_not_exist(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    identity: StubIdentityProvider,
) -> None:
    card_set_id, cards = await _quiz(api)
    await signed_in(api, identity, OTHER)

    refused = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={"results": [{"card_id": cards[0]["id"], "answer": "Mitochondrion"}]},
        headers=bearer(OTHER),
    )

    assert refused.status_code == status.HTTP_404_NOT_FOUND


async def test_deleting_a_set_takes_its_reviews_with_it(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """A score out of a total held by a set that no longer exists is a row nobody can read."""
    card_set_id, cards = await _quiz(api)
    reviewed = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "results": [
                {"card_id": cards[0]["id"], "answer": "Mitochondrion"},
                {"card_id": cards[1]["id"], "correct": True},
            ]
        },
        headers=bearer(TOKEN),
    )
    attempt_id = reviewed.json()["id"]

    assert (
        await api.delete(f"/v1/card-sets/{card_set_id}", headers=bearer(TOKEN))
    ).status_code == status.HTTP_204_NO_CONTENT

    async with workspace.database.session() as session:
        remaining = await session.execute(
            select(CardSetAttempt).where(CardSetAttempt.id == uuid.UUID(attempt_id))
        )
        assert remaining.scalars().all() == []
        rows = await session.execute(
            select(CardAttempt).where(CardAttempt.attempt_id == uuid.UUID(attempt_id))
        )
        assert rows.scalars().all() == []


# ------------------------------------------------------- §16.3's missed-question retake ---


async def test_a_retake_answers_only_the_missed_cards_and_leaves_the_first_attempt_alone(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """The retake's whole interaction benefit: a pass that covers the cards that were wrong
    rather than the set again. `total` is the scope's size, so the history line is a fact
    about the retake and not a mangled score out of the set's total."""
    card_set_id, cards = await _quiz(api)
    first = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "results": [
                {"card_id": cards[0]["id"], "answer": "Nucleus"},
                {"card_id": cards[1]["id"], "correct": False},
            ]
        },
        headers=bearer(TOKEN),
    )
    assert first.status_code == status.HTTP_201_CREATED, first.text
    first_attempt = first.json()
    assert (first_attempt["score"], first_attempt["total"]) == (0, 2)
    assert first_attempt["retake_of"] is None

    retaken = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "retake_of": first_attempt["id"],
            "results": [
                {"card_id": cards[0]["id"], "answer": "Mitochondrion"},
                {"card_id": cards[1]["id"], "correct": True},
            ],
        },
        headers=bearer(TOKEN),
    )
    assert retaken.status_code == status.HTTP_201_CREATED, retaken.text
    second = retaken.json()
    # Both cards were missed, so the retake covers both — out of the scope's own total.
    assert (second["score"], second["total"]) == (2, 2)
    assert second["retake_of"] == first_attempt["id"]
    assert [row["correct"] for row in second["results"]] == [True, True]

    history = (await api.get(f"/v1/card-sets/{card_set_id}/attempts", headers=bearer(TOKEN))).json()
    assert [(row["score"], row["total"], row["retake_of"]) for row in history] == [
        (2, 2, first_attempt["id"]),
        (0, 2, None),
    ]

    # The earlier attempt is a fact about what the student answered then, and is untouched.
    detail = (
        await api.get(
            f"/v1/card-sets/{card_set_id}/attempts/{first_attempt['id']}", headers=bearer(TOKEN)
        )
    ).json()
    assert (detail["score"], detail["total"], detail["retake_of"]) == (0, 2, None)
    assert [row["correct"] for row in detail["results"]] == [False, False]


async def test_a_retake_covers_the_missed_cards_however_they_are_scattered(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """The scope is selected by what the attempt got wrong, not by a prefix of the set.

    Answering the card the first attempt already had right is outside the scope and refused,
    which is what makes the retake's `total` a count of what was actually being retaken.
    """
    created = await api.post(
        "/v1/card-sets",
        json={
            "title": "Four",
            "kind": "quiz",
            "cards": [
                {"kind": "flashcard", "prompt": "one", "answer": "a"},
                {"kind": "flashcard", "prompt": "two", "answer": "b"},
                {"kind": "flashcard", "prompt": "three", "answer": "c"},
                {"kind": "flashcard", "prompt": "four", "answer": "d"},
            ],
        },
        headers=bearer(TOKEN),
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    card_set_id = created.json()["id"]
    cards = (await api.get(f"/v1/card-sets/{card_set_id}/cards", headers=bearer(TOKEN))).json()
    verdicts = [True, False, True, False]
    first = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "results": [
                {"card_id": card["id"], "correct": knew}
                for card, knew in zip(cards, verdicts, strict=True)
            ]
        },
        headers=bearer(TOKEN),
    )
    assert first.status_code == status.HTTP_201_CREATED, first.text
    first_attempt = first.json()
    assert (first_attempt["score"], first_attempt["total"]) == (2, 4)

    # Only the second and fourth are wrong, so those two are the whole scope.
    outside = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "retake_of": first_attempt["id"],
            "results": [
                {"card_id": cards[1]["id"], "correct": True},
                {"card_id": cards[3]["id"], "correct": True},
                {"card_id": cards[0]["id"], "correct": True},
            ],
        },
        headers=bearer(TOKEN),
    )
    assert outside.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert outside.json()["error"]["code"] == "invalid_scope"
    assert "did not get wrong" in outside.json()["error"]["details"]["reason"]

    partial = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "retake_of": first_attempt["id"],
            "results": [{"card_id": cards[1]["id"], "correct": True}],
        },
        headers=bearer(TOKEN),
    )
    assert partial.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert (
        "every card the attempt it retakes got wrong"
        in partial.json()["error"]["details"]["reason"]
    )

    retaken = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "retake_of": first_attempt["id"],
            "results": [
                {"card_id": cards[1]["id"], "correct": True},
                {"card_id": cards[3]["id"], "correct": False},
            ],
        },
        headers=bearer(TOKEN),
    )
    assert retaken.status_code == status.HTTP_201_CREATED, retaken.text
    second = retaken.json()
    assert (second["score"], second["total"]) == (1, 2)
    assert second["retake_of"] == first_attempt["id"]
    assert [row["card_id"] for row in second["results"]] == [cards[1]["id"], cards[3]["id"]]


async def test_a_retake_can_follow_the_misses_of_a_previous_retake(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """A retake is itself an attempt with verdicts, so its own misses are a scope like any
    other. Nothing is scheduled: the student names the attempt, the scope follows from it."""
    card_set_id, cards = await _quiz(api)
    first = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "results": [
                {"card_id": cards[0]["id"], "answer": "Nucleus"},
                {"card_id": cards[1]["id"], "correct": False},
            ]
        },
        headers=bearer(TOKEN),
    )
    assert first.status_code == status.HTTP_201_CREATED, first.text
    first_attempt = first.json()

    second = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "retake_of": first_attempt["id"],
            "results": [
                {"card_id": cards[0]["id"], "answer": "Mitochondrion"},
                {"card_id": cards[1]["id"], "correct": False},
            ],
        },
        headers=bearer(TOKEN),
    )
    assert second.status_code == status.HTTP_201_CREATED, second.text
    second_attempt = second.json()
    assert (second_attempt["score"], second_attempt["total"]) == (1, 2)

    third = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "retake_of": second_attempt["id"],
            "results": [{"card_id": cards[1]["id"], "correct": True}],
        },
        headers=bearer(TOKEN),
    )
    assert third.status_code == status.HTTP_201_CREATED, third.text
    third_attempt = third.json()
    assert (third_attempt["score"], third_attempt["total"]) == (1, 1)
    assert third_attempt["retake_of"] == second_attempt["id"]


async def test_a_retake_of_an_attempt_with_nothing_wrong_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """A retake with an empty scope is not a score out of zero; it is a request with nothing
    to answer, and it is refused rather than stored as a perfect mark."""
    card_set_id, cards = await _quiz(api)
    first = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "results": [
                {"card_id": cards[0]["id"], "answer": "Mitochondrion"},
                {"card_id": cards[1]["id"], "correct": True},
            ]
        },
        headers=bearer(TOKEN),
    )
    assert first.status_code == status.HTTP_201_CREATED, first.text
    first_attempt = first.json()
    assert (first_attempt["score"], first_attempt["total"]) == (2, 2)

    refused = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "retake_of": first_attempt["id"],
            "results": [{"card_id": cards[0]["id"], "answer": "Mitochondrion"}],
        },
        headers=bearer(TOKEN),
    )
    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert refused.json()["error"]["code"] == "invalid_scope"
    assert "no incorrect cards to retake" in refused.json()["error"]["details"]["reason"]

    history = (await api.get(f"/v1/card-sets/{card_set_id}/attempts", headers=bearer(TOKEN))).json()
    assert len(history) == 1


async def test_a_retake_of_an_attempt_that_is_not_this_students_own_does_not_exist(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    workspace: WorkspaceRuntime,
    identity: StubIdentityProvider,
) -> None:
    """The prior attempt is read through its owner and its set — the same refusal `get_set`
    gives, because a scope error would tell the student the attempt is real but not theirs.

    Named against a set the caller *does* own, which is where those filters are load-bearing:
    against a set they do not own the set's own refusal comes first, and would be the same
    whatever the retake lookup did.
    """
    card_set_id, cards = await _quiz(api)
    mine = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "results": [
                {"card_id": cards[0]["id"], "answer": "Nucleus"},
                {"card_id": cards[1]["id"], "correct": False},
            ]
        },
        headers=bearer(TOKEN),
    )
    assert mine.status_code == status.HTTP_201_CREATED, mine.text
    mine_attempt = mine.json()

    await signed_in(api, identity, OTHER)
    theirs = await api.post(
        "/v1/card-sets",
        json={
            "title": "Ours",
            "kind": "quiz",
            "cards": [{"kind": "flashcard", "prompt": "p", "answer": "a"}],
        },
        headers=bearer(OTHER),
    )
    assert theirs.status_code == status.HTTP_201_CREATED, theirs.text
    theirs_set = theirs.json()
    theirs_cards = (
        await api.get(f"/v1/card-sets/{theirs_set['id']}/cards", headers=bearer(OTHER))
    ).json()

    # Another student's attempt, and an id that names nothing, are both nothing here.
    for named in (mine_attempt["id"], str(uuid.uuid4())):
        refused = await api.post(
            f"/v1/card-sets/{theirs_set['id']}/attempts",
            json={
                "retake_of": named,
                "results": [{"card_id": theirs_cards[0]["id"], "correct": True}],
            },
            headers=bearer(OTHER),
        )
        assert refused.status_code == status.HTTP_404_NOT_FOUND

    # And an attempt of a *different* set is not this set's attempt, so it does not exist here.
    await signed_in(api, identity, TOKEN)
    other_set = await api.post(
        "/v1/card-sets",
        json={
            "title": "Elsewhere",
            "kind": "quiz",
            "cards": [
                {"kind": "flashcard", "prompt": "p", "answer": "a"},
                {"kind": "flashcard", "prompt": "q", "answer": "b"},
            ],
        },
        headers=bearer(TOKEN),
    )
    assert other_set.status_code == status.HTTP_201_CREATED, other_set.text
    other = other_set.json()
    other_cards = (
        await api.get(f"/v1/card-sets/{other['id']}/cards", headers=bearer(TOKEN))
    ).json()
    elsewhere = await api.post(
        f"/v1/card-sets/{other['id']}/attempts",
        json={
            "results": [
                {"card_id": other_cards[0]["id"], "correct": False},
                {"card_id": other_cards[1]["id"], "correct": False},
            ]
        },
        headers=bearer(TOKEN),
    )
    assert elsewhere.status_code == status.HTTP_201_CREATED, elsewhere.text
    elsewhere_attempt = elsewhere.json()

    refused = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "retake_of": elsewhere_attempt["id"],
            "results": [{"card_id": cards[0]["id"], "correct": True}],
        },
        headers=bearer(TOKEN),
    )
    assert refused.status_code == status.HTTP_404_NOT_FOUND


async def test_deleting_a_set_takes_its_retakes_with_it(
    api: httpx2.AsyncClient, student: uuid.UUID, workspace: WorkspaceRuntime
) -> None:
    """`retake_of_attempt_id` carries no foreign key, so a set's attempts still go together
    in `delete_set`'s single statement whatever the retake chain looks like."""
    card_set_id, cards = await _quiz(api)
    # A three-deep chain, each pass answering exactly the one before it got wrong: both
    # cards wrong, then one of the two, then the last one. Each POST is asserted, because a
    # refused retake is an error envelope and reading `id` off it would say nothing about why.
    first = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "results": [
                {"card_id": cards[0]["id"], "answer": "Nucleus"},
                {"card_id": cards[1]["id"], "correct": False},
            ]
        },
        headers=bearer(TOKEN),
    )
    assert first.status_code == status.HTTP_201_CREATED, first.text
    first_attempt = first.json()

    second = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "retake_of": first_attempt["id"],
            "results": [
                {"card_id": cards[0]["id"], "answer": "Mitochondrion"},
                {"card_id": cards[1]["id"], "correct": False},
            ],
        },
        headers=bearer(TOKEN),
    )
    assert second.status_code == status.HTTP_201_CREATED, second.text
    second_attempt = second.json()

    third = await api.post(
        f"/v1/card-sets/{card_set_id}/attempts",
        json={
            "retake_of": second_attempt["id"],
            "results": [{"card_id": cards[1]["id"], "correct": True}],
        },
        headers=bearer(TOKEN),
    )
    assert third.status_code == status.HTTP_201_CREATED, third.text
    third_attempt = third.json()

    assert (
        await api.delete(f"/v1/card-sets/{card_set_id}", headers=bearer(TOKEN))
    ).status_code == status.HTTP_204_NO_CONTENT

    async with workspace.database.session() as session:
        for attempt_id in (first_attempt["id"], second_attempt["id"], third_attempt["id"]):
            remaining = await session.execute(
                select(CardSetAttempt).where(CardSetAttempt.id == uuid.UUID(attempt_id))
            )
            assert remaining.scalars().all() == []
            rows = await session.execute(
                select(CardAttempt).where(CardAttempt.attempt_id == uuid.UUID(attempt_id))
            )
            assert rows.scalars().all() == []


# ------------------------------------------------------------------ §16.3's generation route ---


async def test_generating_a_set_twice_under_one_key_produces_one_set(
    api: httpx2.AsyncClient,
    generator: str,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """Generation costs a model call, so a client that retried after a dropped connection must
    be handed the set the first attempt wrote rather than buying a second answer."""
    document = await api.post(
        "/v1/documents",
        json={
            "kind": "doc",
            "title": "Cells",
            "content": {"blocks": [{"type": "paragraph", "runs": [{"text": "Cells divide."}]}]},
        },
        headers=bearer(generator),
    )
    source_id = document.json()["id"]
    set_body = json.dumps(
        {
            "title": "Cells",
            "cards": [
                {"kind": "flashcard", "prompt": "What divides?", "answer": "The cell"},
                {"kind": "flashcard", "prompt": "What is a nucleus?", "answer": "The core."},
            ],
        }
    )
    answering.say("agent_task", answer(set_body))
    request = {"source": "document", "source_id": source_id, "kind": "flashcards", "count": 2}

    first = await api.post(
        "/v1/card-sets/generate",
        json=request,
        headers={**bearer(generator), "Idempotency-Key": "gen-1"},
    )
    second = await api.post(
        "/v1/card-sets/generate",
        json=request,
        headers={**bearer(generator), "Idempotency-Key": "gen-1"},
    )

    assert first.status_code == status.HTTP_201_CREATED, first.text
    assert second.status_code == status.HTTP_201_CREATED, second.text
    assert first.json()["id"] == second.json()["id"]
    assert (first.json()["kind"], first.json()["created_by"]) == ("flashcards", "generated")
    assert len(answering.bodies("agent_task")) == 1
    listed = await api.get("/v1/card-sets", headers=bearer(generator))
    assert [item["id"] for item in listed.json()] == [first.json()["id"]]


async def test_a_generated_quiz_takes_its_kind_from_its_cards(
    api: httpx2.AsyncClient,
    generator: str,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """The student asked for a quiz and the assistant answered with checkable questions: the set
    is a quiz because its cards are, and a set can never disagree with what it holds."""
    document = await api.post(
        "/v1/documents",
        json={
            "kind": "doc",
            "title": "Cells",
            "content": {"blocks": [{"type": "paragraph", "runs": [{"text": "Cells divide."}]}]},
        },
        headers=bearer(generator),
    )
    answering.say(
        "agent_task",
        answer(
            json.dumps(
                {
                    "title": "Cells",
                    "cards": [
                        {
                            "kind": "multiple_choice",
                            "prompt": "Where is ATP made?",
                            "answer": "Mitochondrion",
                            "choices": ["Nucleus", "Mitochondrion"],
                        }
                    ],
                }
            )
        ),
    )

    generated = await api.post(
        "/v1/card-sets/generate",
        json={
            "source": "document",
            "source_id": document.json()["id"],
            "kind": "quiz",
            "count": 1,
        },
        headers=bearer(generator),
    )

    assert generated.status_code == status.HTTP_201_CREATED, generated.text
    assert generated.json()["kind"] == "quiz"


async def _cells(api: httpx2.AsyncClient, token: str) -> str:
    """A one-paragraph document, and its id — the source for the concurrency tests."""
    document = await api.post(
        "/v1/documents",
        json={
            "kind": "doc",
            "title": "Cells",
            "content": {"blocks": [{"type": "paragraph", "runs": [{"text": "Cells divide."}]}]},
        },
        headers=bearer(token),
    )
    assert document.status_code == status.HTTP_201_CREATED, document.text
    return str(document.json()["id"])


def _flashcard_answer() -> str:
    return json.dumps(
        {
            "title": "Cells",
            "cards": [{"kind": "flashcard", "prompt": "What divides?", "answer": "The cell"}],
        }
    )


async def test_two_overlapping_generations_under_one_key_make_one_call(
    api: httpx2.AsyncClient,
    generator: str,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """**The single-flight property, which is what a key is for and what it did not have.**

    Two requests in flight at the same instant under one key: the lease lets exactly one of them
    reach the provider, so the key makes the *spend* once and not only the *write*. The loser's
    answer depends on how the interleaving fell — the set, if the holder finished between its
    claim attempt and its read, or `too_many_actions`, whose remedy is to ask again — and both are
    correct; what must hold either way is one call, one set, and no 5xx.
    """
    source_id = await _cells(api, generator)
    answering.say("agent_task", answer(_flashcard_answer()))
    request = {"source": "document", "source_id": source_id, "kind": "flashcards", "count": 1}

    headers = {**bearer(generator), "Idempotency-Key": "overlap-1"}
    first, second = await asyncio.gather(
        api.post("/v1/card-sets/generate", json=request, headers=headers),
        api.post("/v1/card-sets/generate", json=request, headers=headers),
    )

    accepted = {response.status_code for response in (first, second)}
    allowed = {status.HTTP_201_CREATED, status.HTTP_429_TOO_MANY_REQUESTS}
    assert accepted <= allowed
    assert status.HTTP_201_CREATED in accepted
    assert len(answering.bodies("agent_task")) == 1
    winner = first if first.status_code == status.HTTP_201_CREATED else second
    listed = await api.get("/v1/card-sets", headers=bearer(generator))
    assert [item["id"] for item in listed.json()] == [winner.json()["id"]]
    for response in (first, second):
        if response.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
            assert response.json()["error"]["code"] == "too_many_actions"


async def test_a_blank_idempotency_key_is_not_a_key(
    api: httpx2.AsyncClient,
    generator: str,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """Two generations with an empty key are two generations, not one deduplicated twice.

    `(user_id, idempotency_key)` is unique and an empty string is not null, so a blank header
    stored verbatim would put every keyless set a student makes behind one index entry: their
    second ask would be handed their first answer. It is also what a client sends when it builds
    the header from a variable that was never set — the case most likely to be shipped.
    """
    source_id = await _cells(api, generator)
    answering.say("agent_task", answer(_flashcard_answer()))
    request = {"source": "document", "source_id": source_id, "kind": "flashcards", "count": 1}
    headers = {**bearer(generator), "Idempotency-Key": ""}

    first = await api.post("/v1/card-sets/generate", json=request, headers=headers)
    second = await api.post("/v1/card-sets/generate", json=request, headers=headers)

    assert first.status_code == status.HTTP_201_CREATED, first.text
    assert second.status_code == status.HTTP_201_CREATED, second.text
    assert first.json()["id"] != second.json()["id"]
    assert len(answering.bodies("agent_task")) == 2
    listed = await api.get("/v1/card-sets", headers=bearer(generator))
    assert len(listed.json()) == 2


async def test_two_callers_that_both_reach_the_write_leave_one_set_and_one_charge(
    api: httpx2.AsyncClient,
    generator: str,
    workspace: WorkspaceRuntime,
    answering: Provider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**The lease's backstop, under real concurrency.**

    The lease is the first line — a caller that cannot take it does not spend — and it can lapse:
    a Redis failover, a clock jump, a call that outran its fifteen minutes. The claim is disabled
    here so both callers win it and both reach the provider, which is exactly that failure.

    What must hold either way is the arithmetic: **one set, and at most one charge.** The unique
    index gives the first; `DuplicateSetError` released inside its own hold gives the second. If
    the winner finished before the loser's read, the loser spends nothing at all and answers with
    the same set — the other correct outcome, and the one the lease usually produces.
    """
    source_id = await _cells(api, generator)
    answering.say("agent_task", answer(_flashcard_answer()))
    request = {"source": "document", "source_id": source_id, "kind": "flashcards", "count": 1}
    headers = {**bearer(generator), "Idempotency-Key": "race-1"}

    @asynccontextmanager
    async def always_free(*_args: object, **_kwargs: object) -> AsyncIterator[bool]:
        yield True

    monkeypatch.setattr(Claims, "hold", always_free)

    first, second = await asyncio.gather(
        api.post("/v1/card-sets/generate", json=request, headers=headers),
        api.post("/v1/card-sets/generate", json=request, headers=headers),
    )

    assert first.status_code == status.HTTP_201_CREATED, first.text
    assert second.status_code == status.HTTP_201_CREATED, second.text
    assert first.json()["id"] == second.json()["id"]
    listed = await api.get("/v1/card-sets", headers=bearer(generator))
    assert [item["id"] for item in listed.json()] == [first.json()["id"]]

    user_id = uuid.UUID((await api.get("/v1/me", headers=bearer(generator))).json()["id"])
    async with workspace.database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == user_id)
        )
        entries = list(found.scalars().all())
    settled = [entry for entry in entries if entry.status is LedgerStatus.SETTLED]
    assert len(settled) == 1
    assert all(
        entry.charged_credits == 0 for entry in entries if entry.status is LedgerStatus.RELEASED
    )
    # **The invariant, stated as the sum**: whatever the interleaving, everything charged for
    # this key together equals the one action that settled.
    assert sum(entry.charged_credits or 0 for entry in entries) == settled[0].charged_credits


async def test_a_second_winner_under_one_key_stores_nothing_and_is_charged_nothing(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    generator: str,
    answering: Provider,
) -> None:
    """**The same failure, driven deterministically at the service.**

    Two generations run to completion under one key — which is what two callers whose lease
    lapsed both do. The second's write finds the first's row and raises `DuplicateSetError`, so:

    - **one set exists**, and the second caller is handed it rather than a second artifact;
    - **the second caller's hold is released**, because the raise happens inside it, so the
      student pays for one answer and not two;
    - and the discarded answer's cost is on Eulen's ledger as `FAILED_ACTION` rather than
      nowhere, which is what made the old behaviour silent rather than merely wrong.

    The runtime is read off the application rather than taken as a fixture, because `answering`
    installs the provider *after* the workspace fixture captured it — a service called on the
    stale runtime would fail with no provider configured instead of exercising the race.
    """
    workspace = workspace_of(api_app)
    answering.say("agent_task", answer(_flashcard_answer()))
    user_id = uuid.UUID((await api.get("/v1/me", headers=bearer(generator))).json()["id"])

    async def generate() -> str:
        async with workspace.database.session() as session:
            subscription = await resolve_subscription(session, user_id)
        card_set = await card_generation.generate(
            workspace.database,
            metered=workspace.metered,
            subscription=subscription,
            owner_user_id=user_id,
            material=whole("Cells divide."),
            title="Cells",
            kind=CardSetKind.FLASHCARDS,
            count=1,
            language=Language.EN,
            idempotency_key="race-1",
        )
        return str(card_set.id)

    first = await generate()
    second = await generate()

    # The losing caller is handed the winner rather than a second artifact — which is what
    # `generate` does with the `DuplicateSetError` the write raised, the exception being an
    # internal signal rather than something a caller sees.
    assert second == first
    listed = await api.get("/v1/card-sets", headers=bearer(generator))
    assert [item["id"] for item in listed.json()] == [first]

    async with workspace.database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == user_id)
        )
        entries = list(found.scalars().all())
        lines = await session.execute(select(LedgerLine).where(LedgerLine.user_id == user_id))
        ledger_lines = list(lines.scalars().all())
    settled = [entry for entry in entries if entry.status is LedgerStatus.SETTLED]
    released = [entry for entry in entries if entry.status is LedgerStatus.RELEASED]
    assert len(settled) == 1 and settled[0].charged_credits is not None
    assert len(released) == 1 and released[0].charged_credits == 0
    # The discarded answer is recorded and attributed to Eulen.
    platform = [line for line in ledger_lines if line.attribution is Attribution.PLATFORM]
    assert len(platform) == 1
    assert platform[0].cause is AbsorbedCause.FAILED_ACTION
    assert platform[0].credits > 0
    # **Reported, not estimated** — the exact opposite of an abandoned call, and the distinction
    # the flag exists to draw: the provider answered this one, so its usage is real and its price
    # is exact. What makes the cost Eulen's is that the artifact was *discarded*, not that the
    # cost is unknown.
    assert platform[0].estimated is False


def _long_document(paragraphs: int = 40) -> str:
    body = [f"Paragraph {number}: the cell divides again." for number in range(paragraphs)]
    return "\n\n".join([*body, "The final fact is that omega closes the book."])


async def _generate_long(api_app: FastAPI, user_id: uuid.UUID) -> None:
    workspace = workspace_of(api_app)
    async with workspace.database.session() as session:
        subscription = await resolve_subscription(session, user_id)
    await card_generation.generate(
        workspace.database,
        metered=workspace.metered,
        subscription=subscription,
        owner_user_id=user_id,
        material=whole(_long_document()),
        title="Cells",
        kind=CardSetKind.FLASHCARDS,
        count=5,
        language=Language.EN,
    )


async def test_a_long_source_is_read_to_its_end_under_one_hold(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    generator: str,
    answering: Provider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§32.134: every section reaches a call, the last one's fact included; one action pays for
    all of them; and a retry under the same key is handed the same set and buys nothing."""
    monkeypatch.setattr(card_generation, "_window", lambda metered, frame: 120)
    workspace = workspace_of(api_app)
    created = await api.post(
        "/v1/documents",
        json={
            "kind": "doc",
            "title": "Cells",
            "content": {
                "blocks": [
                    {"type": "paragraph", "runs": [{"text": paragraph}]}
                    for paragraph in _long_document().split("\n\n")
                ]
            },
        },
        headers=bearer(generator),
    )
    async with workspace.database.session() as session:
        document = await session.get(Document, uuid.UUID(created.json()["id"]))
        assert document is not None
        text = card_generation.document_material(
            document, diagram_max_characters=workspace.diagram_max_characters
        ).text
    sections = card_generation._sections(text, 120)
    assert len(sections) > 2
    answering.say(
        "agent_task",
        *(
            answer(
                json.dumps(
                    {
                        "title": f"Part {number}",
                        "cards": [
                            {"kind": "flashcard", "prompt": f"Q{number}?", "answer": "It does."}
                        ],
                    }
                )
            )
            for number in range(len(sections))
        ),
        answer(json.dumps({"title": "Cell division", "keep": [1, len(sections)]})),
    )
    request = {
        "source": "document",
        "source_id": created.json()["id"],
        "kind": "flashcards",
        "count": 2,
    }
    headers = {**bearer(generator), "Idempotency-Key": "long-1"}

    first = await api.post("/v1/card-sets/generate", json=request, headers=headers)
    again = await api.post("/v1/card-sets/generate", json=request, headers=headers)

    assert first.is_success, first.text
    assert again.json()["id"] == first.json()["id"]
    assert first.json()["card_count"] == 2
    # The last message is the answer's schema; the material is in the one before it.
    prompts = [body["messages"][-2]["content"] for body in answering.bodies("agent_task")]
    assert len(prompts) == len(sections) + 1
    for section in sections:
        assert any(section in prompt for prompt in prompts)
    assert any("omega closes the book" in prompt for prompt in prompts)
    # Every section is told the language of the whole by the same words, and says it last.
    assert len({prompt.split("only repeat the answer.")[-1] for prompt in prompts[:-1]}) == 1
    assert "Write the set in the main language of that whole text" in prompts[0]
    assert "Write the title in the main language of the cards" in prompts[-1]

    user_id = uuid.UUID((await api.get("/v1/me", headers=bearer(generator))).json()["id"])
    async with workspace.database.session() as session:
        entries = (
            await session.scalars(
                select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == user_id)
            )
        ).all()
    assert [entry.status for entry in entries] == [LedgerStatus.SETTLED]


async def test_a_section_that_fails_stores_nothing_and_releases_the_whole_hold(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    generator: str,
    answering: Provider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(card_generation, "_window", lambda metered, frame: 120)
    answering.say("agent_task", answer(_flashcard_answer()), unavailable())
    user_id = uuid.UUID((await api.get("/v1/me", headers=bearer(generator))).json()["id"])

    with pytest.raises(InferenceError):
        await _generate_long(api_app, user_id)

    assert (await api.get("/v1/card-sets", headers=bearer(generator))).json() == []
    async with workspace_of(api_app).database.session() as session:
        entries = (
            await session.scalars(
                select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == user_id)
            )
        ).all()
    [entry] = entries
    assert entry.status is LedgerStatus.RELEASED
    assert entry.charged_credits == 0


async def test_a_lease_that_lapses_frees_the_key_for_the_next_attempt(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    generator: str,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """**Crash recovery, with nothing to repair.** A worker killed mid-call never releases its
    claim, so the lease is what makes the work available again — no sweep, no stale row, no
    operator. Held, the key answers `too_many_actions` and spends nothing; once the lease has
    lapsed the same key runs; and the dead holder's own release is refused rather than freeing a
    claim that is no longer its own.

    The lease is long and is ended in Redis, so that no request has to beat it.
    """
    source_id = await _cells(api, generator)
    user_id = (await api.get("/v1/me", headers=bearer(generator))).json()["id"]
    answering.say("agent_task", answer(_flashcard_answer()))
    request = {"source": "document", "source_id": source_id, "kind": "flashcards", "count": 1}
    headers = {**bearer(generator), "Idempotency-Key": "lapse-1"}
    claim = ("card-generation", str(user_id), "lapse-1")
    key = namespaced_key(KeyRole.CACHE, *claim)
    redis = api_app.state.redis.client

    dead = workspace.claims.hold(*claim, ttl=timedelta(minutes=10))
    assert await dead.__aenter__() is True
    blocked = await api.post("/v1/card-sets/generate", json=request, headers=headers)
    assert blocked.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert answering.bodies("agent_task") == []

    assert await redis.pexpire(key, 0), "the claim was still held until now"
    retried = await api.post("/v1/card-sets/generate", json=request, headers=headers)

    assert retried.status_code == status.HTTP_201_CREATED, retried.text
    assert len(answering.bodies("agent_task")) == 1

    async with workspace.claims.hold(*claim, ttl=timedelta(minutes=10)) as held:
        assert held
        await dead.__aexit__(None, None, None)
        assert await redis.exists(key), "a dead holder's release must free nobody else's claim"


async def test_a_retry_returns_the_set_even_where_the_kind_was_derived_differently(
    api: httpx2.AsyncClient,
    generator: str,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """The requested kind is a hint to the prompt; the set's kind is what its cards are. A retry
    must be handed the answer the first attempt paid for rather than refused for the model's
    choice of card — the key names an attempt, not a shape."""
    document = await api.post(
        "/v1/documents",
        json={
            "kind": "doc",
            "title": "Cells",
            "content": {"blocks": [{"type": "paragraph", "runs": [{"text": "Cells divide."}]}]},
        },
        headers=bearer(generator),
    )
    answering.say(
        "agent_task",
        answer(
            json.dumps(
                {
                    "title": "Cells",
                    "cards": [
                        {
                            "kind": "short_answer",
                            "prompt": "What divides?",
                            "answer": "The cell",
                        }
                    ],
                }
            )
        ),
    )
    request = {
        "source": "document",
        "source_id": document.json()["id"],
        "kind": "flashcards",
        "count": 1,
    }

    first = await api.post(
        "/v1/card-sets/generate",
        json=request,
        headers={**bearer(generator), "Idempotency-Key": "gen-derived"},
    )
    second = await api.post(
        "/v1/card-sets/generate",
        json=request,
        headers={**bearer(generator), "Idempotency-Key": "gen-derived"},
    )

    assert first.status_code == status.HTTP_201_CREATED, first.text
    assert first.json()["kind"] == "quiz"
    assert second.status_code == status.HTTP_201_CREATED, second.text
    assert second.json()["id"] == first.json()["id"]
    assert len(answering.bodies("agent_task")) == 1


# ------------------------------------------------------------------------------ skills ---


async def _generation_source(api: httpx2.AsyncClient, generator: str) -> str:
    document = await api.post(
        "/v1/documents",
        json={
            "kind": "doc",
            "title": "Cells",
            "content": {"blocks": [{"type": "paragraph", "runs": [{"text": "Cells divide."}]}]},
        },
        headers=bearer(generator),
    )
    return str(document.json()["id"])


SET_BODY = json.dumps(
    {
        "title": "Cells",
        "cards": [{"kind": "flashcard", "prompt": "What divides?", "answer": "The cell"}],
    }
)


@pytest.mark.parametrize("said", [False, True])
async def test_a_set_made_from_a_filed_item_is_filed_with_it_unless_the_request_says_otherwise(
    api: httpx2.AsyncClient,
    generator: str,
    workspace: WorkspaceRuntime,
    answering: Provider,
    said: bool,
) -> None:
    """`course_id: null` is the student filing it nowhere; an absent one is not."""
    course_id = await catalogue_course(workspace.database)
    async with workspace.database.session() as session:
        owner = await session.scalar(select(User.id).order_by(User.created_at.desc()).limit(1))
        assert owner is not None
        document = await corpus.add_document(
            session,
            kind=DocumentKind.USER_UPLOAD,
            title="Waves",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            owner_user_id=owner,
        )
        await corpus.add_chunk(
            session,
            document,
            body="Cells divide.",
            order_index=0,
            english_configuration="english",
            arabic_configuration="arabic",
        )
        session.add(
            LibraryItem(
                id=document.id,
                user_id=owner,
                kind=LibraryItemKind.UPLOAD,
                title="Waves",
                course_ids=[course_id],
            )
        )
        item_id = document.id
    answering.say("agent_task", answer(SET_BODY))
    body: dict[str, object] = {
        "source": "library_item",
        "source_id": str(item_id),
        "kind": "flashcards",
        "count": 1,
    }
    if said:
        body["course_id"] = None

    generated = await api.post("/v1/card-sets/generate", json=body, headers=bearer(generator))

    assert generated.status_code == status.HTTP_201_CREATED, generated.text
    assert generated.json()["course_id"] == (None if said else str(course_id))


async def test_a_generated_set_follows_the_students_skill_and_records_it(
    api: httpx2.AsyncClient,
    generator: str,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """A set follows the skills the request names (§15.3), with the instruction ahead of the
    request, and says so; with the only category filled nothing is selected."""
    source_id = await _generation_source(api, generator)
    answering.say("agent_task", answer(SET_BODY))

    generated = await api.post(
        "/v1/card-sets/generate",
        json={
            "source": "document",
            "source_id": source_id,
            "kind": "flashcards",
            "count": 1,
            "title": "Cells, cited in APA",
            "skills": ["apa"],
        },
        headers=bearer(generator),
    )

    assert generated.status_code == status.HTTP_201_CREATED, generated.text
    assert generated.json()["skills"] == ["apa"]
    [body] = answering.bodies("agent_task")
    assert body["messages"][-2]["content"].startswith(skill_library.get("apa").body)
    assert answering.bodies("skill_selection") == []


async def test_a_set_selects_only_from_words_the_student_gave_it(
    api: httpx2.AsyncClient,
    generator: str,
    workspace: WorkspaceRuntime,
    answering: Provider,
) -> None:
    """With no title there is no request to read, so no selection is made; with one, Eulen reads
    it for a category the student left free (§15.5)."""
    source_id = await _generation_source(api, generator)
    answering.say("agent_task", answer(SET_BODY))
    answering.say("skill_selection", answer(json.dumps({"skills": ["mla"]})))
    request = {"source": "document", "source_id": source_id, "kind": "flashcards", "count": 1}

    untitled = await api.post("/v1/card-sets/generate", json=request, headers=bearer(generator))
    titled = await api.post(
        "/v1/card-sets/generate",
        json={**request, "title": "Poetry cards with MLA sources"},
        headers=bearer(generator),
    )

    assert untitled.status_code == status.HTTP_201_CREATED, untitled.text
    assert titled.status_code == status.HTTP_201_CREATED, titled.text
    assert untitled.json()["skills"] == []
    assert titled.json()["skills"] == ["mla"]
    [selection] = answering.bodies("skill_selection")
    assert "Poetry cards with MLA sources" in json.dumps(selection["messages"])
