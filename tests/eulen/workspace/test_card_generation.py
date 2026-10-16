"""§16.3's card generation: the shape rules a generated set must satisfy before it is stored.

Pure, because everything asserted here is decided before a database is touched — the model's
answer is validated against `GeneratedSet`, and the set's own `kind` is then read off the cards
rather than asked for twice.

**That last part is the rule these pin.** A set's `kind` is what a client renders the review
surface from, so it has to be true of the cards it holds. Comparing a *requested* kind against
the cards and refusing when they disagreed made an unusable set out of an otherwise good answer;
the kind is derived, and the only answer that can be refused for its kinds is a mixed one.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from eulen.workspace.card_generation import (
    GeneratedCard,
    GeneratedSet,
    GenerationRefusedError,
    rows_for,
    set_kind_of,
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

    rows, kind = rows_for(generated)

    assert rows == [(CardKind.FLASHCARD, "What divides?", "The cell", None)]
    assert kind is CardSetKind.FLASHCARDS


def test_a_quiz_accepts_multiple_choice_and_short_answer() -> None:
    generated = GeneratedSet(
        title="Cells",
        cards=[_card("multiple_choice", choices=["a", "b"]), _card("short_answer")],
    )

    rows, kind = rows_for(generated)

    assert [row[0] for row in rows] == [CardKind.MULTIPLE_CHOICE, CardKind.SHORT_ANSWER]
    assert kind is CardSetKind.QUIZ


def test_any_non_flashcard_makes_the_set_a_quiz() -> None:
    """One checkable question is enough: the surface it needs is the quiz's, and a set that
    held it could not be rendered as a deck of flippable cards."""
    assert set_kind_of(GeneratedSet(title="Q", cards=[_card("short_answer")])) is CardSetKind.QUIZ


def test_a_mixed_answer_is_refused() -> None:
    """Neither surface can present it. Refused rather than coerced into one, because either
    coercion would make the set's own `kind` untrue of the cards it holds."""
    mixed = GeneratedSet(
        title="Cells",
        cards=[_card("flashcard"), _card("multiple_choice", choices=["a", "b"])],
    )

    with pytest.raises(GenerationRefusedError):
        rows_for(mixed)


def test_a_generated_set_must_carry_at_least_one_card() -> None:
    with pytest.raises(ValidationError):
        GeneratedSet(title="Cells", cards=[])


def test_a_generated_card_must_carry_a_prompt_and_an_answer() -> None:
    with pytest.raises(ValidationError):
        GeneratedCard(kind="flashcard", prompt="", answer="x")
