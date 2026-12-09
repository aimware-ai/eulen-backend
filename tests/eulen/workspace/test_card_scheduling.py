"""§16.3's schedule: the grade a recorded answer gives, and what FSRS does with it.

Pure — the reference scheduler, deterministic with fuzzing off — so the intervals asserted here
are the library's own defaults, not numbers this module chose: the learning steps (one minute,
ten minutes) and a first review interval measured in days.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fsrs import Card as MemoryState
from fsrs import Rating, State

from eulen.workspace.card_scheduling import SCHEDULER, rating

AT = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)


def test_a_wrong_answer_is_again_whatever_the_confidence() -> None:
    assert rating(correct=False, confident=None) is Rating.Again
    assert rating(correct=False, confident=True) is Rating.Again
    assert rating(correct=False, confident=False) is Rating.Again


def test_a_guess_is_hard_and_any_other_right_answer_is_good() -> None:
    assert rating(correct=True, confident=False) is Rating.Hard
    assert rating(correct=True, confident=True) is Rating.Good
    assert rating(correct=True, confident=None) is Rating.Good


def test_easy_is_never_given() -> None:
    grades = {
        rating(correct=correct, confident=confident)
        for correct in (True, False)
        for confident in (True, False, None)
    }
    assert Rating.Easy not in grades


def test_a_new_card_is_scheduled_by_the_default_learning_steps() -> None:
    """Again goes back to the first step; Hard sits between the two; Good moves to the second."""
    due = {
        grade: SCHEDULER.review_card(MemoryState(card_id=0, due=AT), grade, AT)[0].due
        for grade in (Rating.Again, Rating.Hard, Rating.Good)
    }

    assert due[Rating.Again] == AT + timedelta(minutes=1)
    assert due[Rating.Hard] == AT + timedelta(minutes=5, seconds=30)
    assert due[Rating.Good] == AT + timedelta(minutes=10)


def test_good_twice_graduates_the_card_to_days_and_again_brings_it_back() -> None:
    first, _ = SCHEDULER.review_card(MemoryState(card_id=0, due=AT), Rating.Good, AT)
    later = AT + timedelta(minutes=10)
    graduated, _ = SCHEDULER.review_card(first, Rating.Good, later)

    assert graduated.state is State.Review
    assert graduated.due - later >= timedelta(days=1)

    forgotten, _ = SCHEDULER.review_card(graduated, Rating.Again, graduated.due)
    assert forgotten.state is State.Relearning
    assert forgotten.due == graduated.due + timedelta(minutes=10)


def test_the_schedule_is_deterministic() -> None:
    """No fuzz: the same history lands on the same date, so a due date can be explained."""
    runs = {
        SCHEDULER.review_card(
            SCHEDULER.review_card(MemoryState(card_id=0, due=AT), Rating.Good, AT)[0],
            Rating.Good,
            AT + timedelta(minutes=10),
        )[0].due
        for _ in range(5)
    }
    assert len(runs) == 1
