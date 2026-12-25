"""§16.3's review surface: how a card's verdict is decided, and by whom.

Pure, and deliberately small — this is the whole of what "correct" means here, and it differs by
the card's kind because the two surfaces do. A flashcard is flip/reveal, so the answer is on the
back and the student's own report is the verdict; a quiz card is checkable, so the server holds
the answer and grades the submission. The one exception is a short-answer card the student says
they had right beside their answer, and it is recorded as theirs (`self_graded`), never as
Eulen's.
"""

from __future__ import annotations

import time
import uuid

import pytest

from eulen.workspace.cards import AttemptError, Submitted, graded, verdict
from eulen.workspace.models import Card, CardKind


def _card(kind: CardKind, *, answer: str = "The cell", choices: list[str] | None = None) -> Card:
    return Card(
        id=uuid.uuid4(),
        card_set_id=uuid.uuid4(),
        order_index=0,
        kind=kind,
        prompt="What divides?",
        answer=answer,
        choices=choices,
    )


def test_a_flashcard_records_the_students_own_report_and_no_answer() -> None:
    found = verdict(_card(CardKind.FLASHCARD), Submitted(correct=True))

    assert found.answer is None
    assert found.correct is True
    assert found.self_graded is False


def test_a_flashcard_without_a_report_is_refused() -> None:
    with pytest.raises(AttemptError):
        verdict(_card(CardKind.FLASHCARD), Submitted(correct=None))


def test_a_quiz_card_cannot_be_self_reported_correct() -> None:
    """A client sending `correct: true` for a checkable question is not graded on its word: the
    card's kind decides, and the missing answer is the refusal."""
    with pytest.raises(AttemptError):
        verdict(_card(CardKind.SHORT_ANSWER), Submitted(correct=True))


def test_a_short_answer_is_graded_leniently_but_exactly() -> None:
    card = _card(CardKind.SHORT_ANSWER, answer="The cell")

    for typed in ("  the   CELL. ", "the cell!", "The cell !", "the cell?!"):
        assert verdict(card, Submitted(answer=typed)).correct is True
    assert verdict(card, Submitted(answer="The cell divides")).correct is False


@pytest.mark.parametrize(
    ("right", "wrong"), [("n!", "n"), ("5!", "5"), ("!=", "="), (".5", "5"), (";", ":")]
)
def test_punctuation_that_is_part_of_a_typed_answer_counts(right: str, wrong: str) -> None:
    card = _card(CardKind.SHORT_ANSWER, answer=right)

    assert verdict(card, Submitted(answer=f" {right} ")).correct is True
    assert verdict(card, Submitted(answer=wrong)).correct is False


def test_an_answer_of_nothing_but_punctuation_is_graded_at_once() -> None:
    started = time.thread_time()

    assert graded(_card(CardKind.SHORT_ANSWER), "." * 50_000 + "a") is False
    assert time.thread_time() - started < 1


def test_arabic_punctuation_is_trimmed_too() -> None:
    card = _card(CardKind.SHORT_ANSWER, answer="الخلية")

    assert verdict(card, Submitted(answer="الخلية؟")).correct is True


def test_a_multiple_choice_answer_is_compared_to_the_cards_own_answer() -> None:
    card = _card(
        CardKind.MULTIPLE_CHOICE, answer="Mitochondrion", choices=["Nucleus", "Mitochondrion"]
    )

    assert verdict(card, Submitted(answer="Mitochondrion")).correct is True
    assert verdict(card, Submitted(answer="Nucleus")).correct is False
    # Not one of the card's choices at all is simply wrong — not an error, which would make a
    # client's malformed request a server fault.
    assert verdict(card, Submitted(answer="Ribosome")).correct is False


def test_the_students_answer_is_recorded_as_they_wrote_it() -> None:
    found = verdict(_card(CardKind.SHORT_ANSWER), Submitted(answer="  The   CELL. "))

    assert found.answer == "  The   CELL. "


def test_a_short_answer_may_be_self_graded_beside_its_answer() -> None:
    """A near miss the exact comparison cannot accept is the student's to call — recorded with
    their answer and marked as their verdict, either way."""
    card = _card(CardKind.SHORT_ANSWER, answer="The mitochondrion")

    right = verdict(card, Submitted(answer="mitochondria", correct=True))
    wrong = verdict(card, Submitted(answer="The mitochondrion", correct=False))

    assert (right.answer, right.correct, right.self_graded) == ("mitochondria", True, True)
    assert (wrong.correct, wrong.self_graded) == (False, True)


def test_a_multiple_choice_card_refuses_a_self_reported_verdict() -> None:
    card = _card(
        CardKind.MULTIPLE_CHOICE, answer="Mitochondrion", choices=["Nucleus", "Mitochondrion"]
    )

    with pytest.raises(AttemptError, match="multiple-choice"):
        verdict(card, Submitted(answer="Nucleus", correct=True))


def test_a_flashcard_refuses_an_answer() -> None:
    with pytest.raises(AttemptError, match="flashcard"):
        verdict(_card(CardKind.FLASHCARD), Submitted(answer="The cell", correct=True))


def test_graded_is_the_rule_an_attempt_uses() -> None:
    card = _card(CardKind.SHORT_ANSWER, answer="The cell")

    assert graded(card, "the cell!") is True
    assert graded(card, "a cell") is False
