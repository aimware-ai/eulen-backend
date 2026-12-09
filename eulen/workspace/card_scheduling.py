"""When each card is next due: FSRS over what the student actually did (§16.3).

**The model is the published one, not one written here.** FSRS (Free Spaced Repetition
Scheduler; Ye et al.) through `fsrs`, the reference implementation by the algorithm's own
authors, with its default parameters, a desired retention of 0.9 and its default learning and
relearning steps. Fuzzing is off: a due date the student can be told the reason for is worth
more than spreading a backlog by a day.

**The grade comes from the answer, never from a fifth question.** A wrong answer (or "Missed
it") is *Again*; a right answer the student marked as a guess is *Hard*; any other right answer
is *Good*. *Easy* is never given — two honest choices are easier to give consistently than four,
and a lucky guess must not count as knowing.

**One review per card per attempt, at the attempt's time**, in the attempt's transaction, so the
schedule is always exactly what the stored attempts imply. A card with no schedule is new: cards
reviewed before scheduling began start there, their past attempts kept but never replayed.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from fsrs import Card as MemoryState
from fsrs import Rating, Scheduler, State
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.workspace.models import CardSchedule, CardScheduleState

SCHEDULER: Final = Scheduler(desired_retention=0.9, enable_fuzzing=False)
"""Default FSRS-6 parameters and steps; deterministic, so the same review always lands on the
same due date."""

_STATES: Final[dict[State, CardScheduleState]] = {
    State.Learning: CardScheduleState.LEARNING,
    State.Review: CardScheduleState.REVIEW,
    State.Relearning: CardScheduleState.RELEARNING,
}
_FSRS_STATES: Final[dict[CardScheduleState, State]] = {
    stored: state for state, stored in _STATES.items()
}


def rating(*, correct: bool, confident: bool | None) -> Rating:
    """The FSRS grade for one recorded answer."""
    if not correct:
        return Rating.Again
    if confident is False:
        return Rating.Hard
    return Rating.Good


@dataclass(frozen=True, slots=True)
class Reviewed:
    """One card's recorded verdict, as the schedule needs it."""

    card_id: uuid.UUID
    correct: bool
    confident: bool | None


async def review(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    reviewed: Sequence[Reviewed],
    *,
    at: datetime,
) -> None:
    """Review each card once at `at` and store its new schedule.

    The caller holds the lock on every set these cards belong to (`cards.record_attempt`), so two
    attempts at the same cards are applied one after the other rather than both reading the same
    schedule. `at` never runs behind a card's last review: an attempt whose transaction began
    before a concurrent one committed would otherwise review a card "in the past".
    """
    if not reviewed:
        return
    found = await session.execute(
        select(CardSchedule).where(CardSchedule.card_id.in_([entry.card_id for entry in reviewed]))
    )
    existing = {row.card_id: row for row in found.scalars().all()}
    at = at.astimezone(UTC)
    for entry in reviewed:
        row = existing.get(entry.card_id)
        grade = rating(correct=entry.correct, confident=entry.confident)
        if row is None:
            before = MemoryState(card_id=0, due=at)
            when = at
        else:
            before = MemoryState(
                card_id=0,
                state=_FSRS_STATES[row.state],
                step=row.step,
                stability=row.stability,
                difficulty=row.difficulty,
                due=row.due_at.astimezone(UTC),
                last_review=row.last_reviewed_at.astimezone(UTC),
            )
            when = max(at, row.last_reviewed_at.astimezone(UTC))
        after, _ = SCHEDULER.review_card(before, grade, review_datetime=when)
        lapsed = row is not None and row.state is CardScheduleState.REVIEW and grade is Rating.Again
        if row is None:
            session.add(
                CardSchedule(
                    card_id=entry.card_id,
                    user_id=owner_user_id,
                    state=_STATES[after.state],
                    step=after.step,
                    stability=after.stability,
                    difficulty=after.difficulty,
                    due_at=after.due,
                    last_reviewed_at=when,
                    reps=1,
                    lapses=0,
                )
            )
            continue
        row.state = _STATES[after.state]
        row.step = after.step
        row.stability = after.stability
        row.difficulty = after.difficulty
        row.due_at = after.due
        row.last_reviewed_at = when
        row.reps += 1
        row.lapses += 1 if lapsed else 0
    await session.flush()


__all__ = ["SCHEDULER", "Reviewed", "rating", "review"]
