"""§16.3's task-produced card set, and the provenance a client reads (§14, §16.3).

`CardSetCreator` and `CardSet.source_task_id` existed from Phase 11 and nothing ever set them:
a set could only be one a student typed. A deadline-prep run now stores one from the material
it retrieved, tagged with the task it came from — this is that write path, the shape rules it
shares with a hand-written set, and the run key that makes a redelivered run store one set
rather than two (§24.3).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.workspace import card_generation, cards
from eulen.workspace.card_generation import GeneratedCard, GeneratedSet, TaskDraft
from eulen.workspace.card_material import Material, Piece
from eulen.workspace.models import CardKind, CardSetCreator, CardSetKind

pytestmark = pytest.mark.usefixtures("database")


async def _user(session: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user


MATERIAL = Material(
    pieces=(
        Piece(
            text="Alpha is the threshold below which a p-value is called significant.",
            page=12,
            title="Statistics for Students",
        ),
    )
)


def _draft(**generated: Any) -> TaskDraft:
    return TaskDraft(generated=GeneratedSet(**generated), material=MATERIAL)


def _flashcards() -> TaskDraft:
    return _draft(
        title="Hypothesis tests",
        cards=[
            GeneratedCard(kind="flashcard", prompt="What is a p-value?", answer="A tail area."),
            GeneratedCard(
                kind="flashcard",
                prompt="What is alpha?",
                answer="A threshold.",
                explanation="A smaller p-value is called significant.",
                quote="Alpha is the threshold below which",
            ),
        ],
    )


async def test_a_task_produced_set_is_stored_and_tagged_with_its_task(
    session: AsyncSession,
) -> None:
    user = await _user(session)
    task_id = uuid.uuid4()

    card_set = await card_generation.store_task_set(
        session,
        owner_user_id=user.id,
        task_id=task_id,
        run_id=uuid.uuid4(),
        draft=_flashcards(),
    )

    assert card_set is not None
    assert card_set.created_by is CardSetCreator.AGENT_TASK
    assert card_set.source_task_id == task_id
    # The cards are the student's, in order, through the same reader a hand-written set uses.
    rows = await cards.list_cards(session, user.id, card_set.id)
    assert [row.order_index for row in rows] == [0, 1]
    assert [row.kind for row in rows] == [CardKind.FLASHCARD, CardKind.FLASHCARD]
    # Each says where its answer is written, where the passage it quoted holds the words.
    assert [(row.source_title, row.source_page) for row in rows] == [
        (None, None),
        ("Statistics for Students", 12),
    ]
    assert rows[1].explanation == "A smaller p-value is called significant."


async def test_a_redelivered_run_stores_one_set(session: AsyncSession) -> None:
    """At-least-once delivery means the same run can execute twice — a worker that died between
    the model call and the checkpoint. Without the run key the student would be handed two
    identical sets they cannot tell apart, and a second model call would have been paid for."""
    user = await _user(session)
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()

    first = await card_generation.store_task_set(
        session,
        owner_user_id=user.id,
        task_id=task_id,
        run_id=run_id,
        draft=_flashcards(),
    )
    second = await card_generation.store_task_set(
        session,
        owner_user_id=user.id,
        task_id=task_id,
        run_id=run_id,
        draft=_flashcards(),
    )

    assert first is not None and second is not None
    assert first.id == second.id
    assert [card_set.id for card_set in (await cards.list_sets(session, user.id)).items] == [
        first.id
    ]


async def test_a_mixed_answer_is_not_stored(session: AsyncSession) -> None:
    """A task whose prose was fine must not fail for a set it could not make: the increment is
    the result, and the set is an extra. The run says so by storing nothing."""
    user = await _user(session)

    stored = await card_generation.store_task_set(
        session,
        owner_user_id=user.id,
        task_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        draft=_draft(
            title="Mismatched",
            cards=[
                GeneratedCard(kind="flashcard", prompt="Which?", answer="a"),
                GeneratedCard(
                    kind="multiple_choice", prompt="Which?", answer="a", choices=["a", "b"]
                ),
            ],
        ),
    )

    assert stored is None
    assert (await cards.list_sets(session, user.id)).items == ()


async def test_one_students_task_set_is_not_another_students(session: AsyncSession) -> None:
    mine = await _user(session)
    theirs = await _user(session)
    await card_generation.store_task_set(
        session,
        owner_user_id=mine.id,
        task_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        draft=_flashcards(),
    )

    assert (await cards.list_sets(session, theirs.id)).items == ()


async def test_two_different_runs_under_one_task_are_two_sets(session: AsyncSession) -> None:
    """The key is the *run*, not the task: a daily task is supposed to produce a new set each
    time it runs, and keying it on the task would make every run after the first a no-op."""
    user = await _user(session)
    task_id = uuid.uuid4()

    first = await card_generation.store_task_set(
        session,
        owner_user_id=user.id,
        task_id=task_id,
        run_id=uuid.uuid4(),
        draft=_flashcards(),
    )
    second = await card_generation.store_task_set(
        session,
        owner_user_id=user.id,
        task_id=task_id,
        run_id=uuid.uuid4(),
        draft=_flashcards(),
    )

    assert first is not None and second is not None
    assert first.id != second.id
    assert CardSetKind.FLASHCARDS is first.kind
