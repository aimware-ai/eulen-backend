"""`knowledge.lexical`: which texts bear on a question, and whether any does."""

from __future__ import annotations

import pytest

from eulen.knowledge import lexical


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("classification", "classified"),
        ("hypotheses", "hypothesis"),
        ("samples", "sample"),
        ("الدراسة", "دراسات"),
        ("والمناعة", "مناعة"),
        ("أحكام", "احكام"),
    ],
)
def test_two_forms_of_a_word_compare_equal(one: str, other: str) -> None:
    assert lexical.stems(one) == lexical.stems(other)


def test_grammar_and_scaffolding_are_not_subject_matter() -> None:
    assert lexical.stems("What is the difference between mitosis and meiosis?") == (
        "mitosi",
        "meiosi",
    )
    assert lexical.stems("ما الفرق بين التضخم والانكماش؟") == ("تضخم", "انكم")


def test_numbers_are_kept_whole() -> None:
    assert lexical.stems("the 1967 war") == ("1967", "war")


def test_a_question_about_nothing_held_has_no_share_anywhere() -> None:
    """The score alone cannot say "none of these": something always comes first."""
    texts = [lexical.stems("The Krebs cycle oxidises acetyl-CoA."), lexical.stems("Mitosis.")]

    found = lexical.match(lexical.stems("tariffs in the Ottoman provinces"), texts)

    assert [m.share for m in found] == [0.0, 0.0]


def test_the_rarer_word_decides() -> None:
    texts = [
        lexical.stems("The study of bone density in athletes."),
        lexical.stems("The study of bone density in runners."),
        lexical.stems("The study of cortisol in runners."),
    ]

    found = lexical.match(lexical.stems("the cortisol study"), texts)

    assert max(range(3), key=lambda index: found[index].score) == 2
    assert found[2].share == pytest.approx(1.0)
    assert found[0].share < 0.5


def test_nothing_asked_or_nothing_held_matches_nothing() -> None:
    assert lexical.match((), [("a",)]) == (lexical.Match(0.0, 0.0),)
    assert lexical.match(("a",), []) == ()
    assert lexical.match(("a",), [()]) == (lexical.Match(0.0, 0.0),)
