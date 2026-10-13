"""§16.3's card generation: the shape rules a generated set must satisfy before it is stored.

Pure, because everything asserted here is decided before a database is touched — the model's
answer is validated against `GeneratedSet` and then against the same rules a student's own
hand-written set passes. A generation that fails either is refused with a reason rather than
stored half-valid, which is what these pin.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from eulen.workspace.card_generation import (
    GeneratedCard,
    GeneratedSet,
    GenerationRefusedError,
    _rows_for,
)
from eulen.workspace.models import CardKind, CardSetKind


def _card(kind: str, *, choices: list[str] | None = None) -> GeneratedCard:
    return GeneratedCard(
        kind=kind,  # type: ignore[arg-type]
        prompt="What divides?",
        answer="The cell",
        choices=choices,
    )


def test_a_flashcard_set_maps_to_card_rows() -> None:
    generated = GeneratedSet(title="Cells", cards=[_card("flashcard")])

    rows = _rows_for(CardSetKind.FLASHCARDS, generated)

    assert rows == [(CardKind.FLASHCARD, "What divides?", "The cell", None)]


def test_a_quiz_accepts_multiple_choice_and_short_answer() -> None:
    generated = GeneratedSet(
        title="Cells",
        cards=[_card("multiple_choice", choices=["a", "b"]), _card("short_answer")],
    )

    rows = _rows_for(CardSetKind.QUIZ, generated)

    assert [row[0] for row in rows] == [CardKind.MULTIPLE_CHOICE, CardKind.SHORT_ANSWER]


def test_a_flashcard_set_cannot_contain_a_quiz_card() -> None:
    """A quiz question inside a flashcard set makes the set's own `kind` a lie, and a client
    renders the review surface from it."""
    generated = GeneratedSet(title="Cells", cards=[_card("multiple_choice", choices=["a", "b"])])

    with pytest.raises(GenerationRefusedError):
        _rows_for(CardSetKind.FLASHCARDS, generated)


def test_a_quiz_cannot_contain_a_plain_flashcard() -> None:
    generated = GeneratedSet(title="Cells", cards=[_card("flashcard")])

    with pytest.raises(GenerationRefusedError):
        _rows_for(CardSetKind.QUIZ, generated)


def test_a_generated_set_must_carry_at_least_one_card() -> None:
    with pytest.raises(ValidationError):
        GeneratedSet(title="Cells", cards=[])


def test_a_generated_card_must_carry_a_prompt_and_an_answer() -> None:
    with pytest.raises(ValidationError):
        GeneratedCard(kind="flashcard", prompt="", answer="x")
