"""§16.3's flashcard and quiz shape rules, and CSV export."""

from __future__ import annotations

import uuid

import pytest

from eulen.workspace import cards
from eulen.workspace.models import Card, CardKind


def test_a_multiple_choice_card_needs_at_least_two_choices() -> None:
    with pytest.raises(cards.CardShapeError):
        cards._validate_card(CardKind.MULTIPLE_CHOICE, "Q", "A", ["A"])


def test_a_multiple_choice_cards_answer_must_be_one_of_its_choices() -> None:
    with pytest.raises(cards.CardShapeError):
        cards._validate_card(CardKind.MULTIPLE_CHOICE, "Q", "C", ["A", "B"])


def test_a_valid_multiple_choice_card_is_accepted() -> None:
    cards._validate_card(CardKind.MULTIPLE_CHOICE, "Q", "A", ["A", "B"])


def test_a_flashcard_may_not_carry_choices() -> None:
    with pytest.raises(cards.CardShapeError):
        cards._validate_card(CardKind.FLASHCARD, "Q", "A", ["A", "B"])


def test_a_card_needs_a_non_empty_prompt_and_answer() -> None:
    with pytest.raises(cards.CardShapeError):
        cards._validate_card(CardKind.FLASHCARD, "   ", "A", None)
    with pytest.raises(cards.CardShapeError):
        cards._validate_card(CardKind.FLASHCARD, "Q", "   ", None)


def test_to_csv_produces_question_answer_pairs() -> None:
    rows = (
        Card(
            id=uuid.uuid4(),
            card_set_id=uuid.uuid4(),
            order_index=0,
            kind=CardKind.FLASHCARD,
            prompt="What is 2+2?",
            answer="4",
        ),
        Card(
            id=uuid.uuid4(),
            card_set_id=uuid.uuid4(),
            order_index=1,
            kind=CardKind.FLASHCARD,
            prompt="What is the capital of Jordan?",
            answer="Amman",
        ),
    )
    csv_text = cards.to_csv(rows)
    lines = csv_text.strip().splitlines()
    assert lines[0] == "question,answer"
    assert lines[1] == "What is 2+2?,4"
    assert lines[2] == "What is the capital of Jordan?,Amman"
