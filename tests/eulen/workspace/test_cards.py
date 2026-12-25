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


def test_a_multiple_choice_cards_choices_must_differ_as_they_are_graded() -> None:
    """Two options the grader would read as one answer cannot both be offered."""
    with pytest.raises(cards.CardShapeError, match="different"):
        cards._validate_card(CardKind.MULTIPLE_CHOICE, "Q", "The cell", ["The cell", " The  cell"])
    with pytest.raises(cards.CardShapeError, match="different"):
        cards._validate_card(CardKind.MULTIPLE_CHOICE, "Q", "A", ["A", "B", "B"])


@pytest.mark.parametrize(
    "choices", [["AA", "Aa", "aa"], ["n", "n!", "2n"], ["=", "==", "!="], ["CO", "Co"]]
)
def test_choices_that_differ_only_in_case_or_a_symbol_are_different(choices: list[str]) -> None:
    """Genotypes, formulas and operators: each is its own answer, offered and graded as one."""
    for answer in choices:
        cards._validate_card(CardKind.MULTIPLE_CHOICE, "Q", answer, choices)
        card = _card(CardKind.MULTIPLE_CHOICE, "Q", answer, choices)
        assert [choice for choice in choices if cards.graded(card, choice)] == [answer]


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


def _card(kind: CardKind, prompt: str, answer: str, choices: list[str] | None = None) -> Card:
    return Card(
        id=uuid.uuid4(),
        card_set_id=uuid.uuid4(),
        order_index=0,
        kind=kind,
        prompt=prompt,
        answer=answer,
        choices=choices,
    )


def test_to_csv_produces_question_answer_pairs() -> None:
    rows = (
        _card(CardKind.FLASHCARD, "What is 2+2?", "4"),
        _card(CardKind.FLASHCARD, "What is the capital of Jordan?", "Amman"),
    )
    lines = cards.to_csv(rows).strip().splitlines()
    assert lines[0] == "question,answer,choices,explanation,source,page"
    assert lines[1] == "What is 2+2?,4,,,,"
    assert lines[2] == "What is the capital of Jordan?,Amman,,,,"


def test_a_multiple_choice_cards_options_are_exported() -> None:
    """Dropping `choices` left the exported quiz impossible to sit (§16.3)."""
    row = _card(CardKind.MULTIPLE_CHOICE, "Which is closest to Earth?", "Venus", ["Venus", "Mars"])
    line = cards.to_csv((row,)).strip().splitlines()[1]
    assert line == "Which is closest to Earth?,Venus,Venus | Mars,,,"


def test_a_formula_shaped_field_is_neutralised_and_a_number_is_not() -> None:
    """§16.4's CSV is opened in a spreadsheet: `=1+1` would be evaluated, `-2` is a number."""
    rows = (
        _card(CardKind.FLASHCARD, "=1+1", "2"),
        _card(CardKind.FLASHCARD, "What is 3-5?", "-2"),
    )
    lines = cards.to_csv(rows).strip().splitlines()
    assert lines[1] == "'=1+1,2,,,,"
    assert lines[2] == "What is 3-5?,-2,,,,"


def test_why_an_answer_is_right_and_where_it_is_written_are_exported() -> None:
    row = _card(CardKind.FLASHCARD, "What divides?", "The cell")
    row.explanation = "=Only cells divide."
    row.source_title = "Cells, chapter 7"
    row.source_page = 42
    assert cards.to_csv((row,)).strip().splitlines()[1] == (
        'What divides?,The cell,,\'=Only cells divide.,"Cells, chapter 7",42'
    )
