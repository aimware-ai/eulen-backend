"""§10.7's query analysis at its edges: phrases, the ladder's guards, language crossing, and
rendering a member list longer than any provider will take.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from eulen.knowledge.external.query import (
    MAX_ANALYSED_CHARACTERS,
    MAX_QUERY_CHARACTERS,
    Rung,
    build,
    fold,
    phrases,
    render,
)


def test_a_repeated_phrase_is_kept_once_and_a_leading_number_starts_none() -> None:
    found = phrases("loop henle loop henle 2021 results")

    assert found.count("loop henle") == 1
    assert not any(phrase.startswith("2021") for phrase in found)


@pytest.mark.parametrize(
    ("question", "searched"),
    [
        (
            "What causes tremor in Parkinson\u2019s disease?",
            ("causes tremor", "Parkinson's disease", "causes", "tremor", "Parkinson's", "disease"),
        ),
        ("Why doesn't ice sink in water?", ("ice sink", "ice", "sink", "water")),
        ("What's 'osmosis' in the cells' walls?", ("cells walls", "osmosis", "cells", "walls")),
        ("I've read the Qur'an", ("read", "Qur'an")),
    ],
)
def test_an_apostrophe_never_leaves_a_lone_letter_behind(
    question: str, searched: tuple[str, ...]
) -> None:
    plan = build(question)

    assert plan.phrases + plan.terms == searched


@pytest.mark.parametrize(
    "message",
    [
        "Could you help me understand osmosis?",
        "can you please explain osmosis",
        "do you know what osmosis is?",
        "What do I need to know about osmosis?",
        "I would like to know what osmosis is",
        "I'd like to know what osmosis is",
        "We\u2019d like to understand osmosis",
        "I also want you to explain osmosis",
        "i just need osmosis explained",
        "I do not understand osmosis",
        "I cannot understand osmosis",
        "Would you explain osmosis?",
        "Will you explain osmosis?",
        "can you help? whats osmosis",
        "i want to understand osmosis",
        "I really don\u2019t understand osmosis",
        "we cant understand osmosis",
        "what if i cant do osmosis",
        "need help with osmosis",
        "help me with osmosis",
        "Help with osmosis please",
        "hi, whats osmosis? thank you",
        "hey osmosis explained simply",
        "Thanks! What about osmosis?",
        "osmosis\nhello, what is Osmosis?",
        "مرحبا، شو هي osmosis؟ شكراً",
        "السلام عليكم، ماهي osmosis",
        "لو سمحتي اشرحلي الـ osmosis",
        "بدي أفهم اهميه osmosis",
    ],
)
def test_nothing_is_searched_for_but_what_is_asked_about(message: str) -> None:
    plan = build(message)

    assert plan.phrases + plan.terms == ("osmosis",)


@pytest.mark.parametrize(
    ("question", "searched"),
    [
        ("Attention Is All You Need", ("You Need", "Attention", "You", "Need")),
        ("need for achievement", ("need", "achievement")),
        ("help-seeking", ("help seeking", "help", "seeking")),
        ("How is an HI titer read?", ("HI titer", "titer read", "HI", "titer", "read")),
        ("What is HER-2?", ("HER 2", "HER")),
        ("What is type I collagen?", ("type I", "I collagen", "type", "collagen")),
        ("Can I take ibuprofen?", ("take ibuprofen", "take", "ibuprofen")),
        ("Should I take ibuprofen?", ("take ibuprofen", "take", "ibuprofen")),
        ("Did I solve the integral?", ("solve", "integral")),
        ("What does photosystem I do?", ("photosystem I", "photosystem")),
        ("Does weed need water?", ("weed need", "need water", "weed", "need", "water")),
        ("Hi-C", ("Hi C", "Hi")),
        ("HI titer", ("HI titer", "HI", "titer")),
        ("I-131", ("I 131",)),
        ("محمد علي", ("محمد علي", "محمد", "علي")),
        ("فان دير فالس", ("فان دير", "دير فالس", "فان", "دير", "فالس")),
    ],
)
def test_a_subject_that_only_looks_like_asking_is_searched_for(
    question: str, searched: tuple[str, ...]
) -> None:
    plan = build(question)

    assert plan.phrases + plan.terms == searched


@pytest.mark.parametrize(
    "name", ["common law", "general relativity", "effect size", "explained variance"]
)
def test_a_word_of_asking_that_begins_a_name_is_part_of_it(name: str) -> None:
    word, rest = name.split()

    assert build(f"what is {name}").terms == (word, rest)
    assert build(f"what is {name}").phrases == (name,)
    assert build(f"asthma {name}").terms == ("asthma", rest)
    assert build(f"asthma in {word}").terms == ("asthma",)


@pytest.mark.parametrize(
    ("question", "searched"),
    [
        ("What is the greenhouse effect?", ("greenhouse effect", "greenhouse", "effect")),
        ("RSA public key", ("RSA public", "public key", "RSA", "public", "key")),
        ("the effect of caffeine", ("caffeine",)),
        ("caffeine effect on sleep", ("caffeine", "sleep")),
        ("Doppler effect explained", ("Doppler effect", "Doppler", "effect")),
        ("photosynthesis key points", ("photosynthesis", "points")),
        ("list the linked list", ("linked list", "linked", "list")),
        ("state the steady state", ("steady state", "steady", "state")),
        ("صحة عامة", ("صحة عامة", "صحة", "عامة")),
        ("صحه عامه", ("صحه عامه", "صحه", "عامه")),
        ("نظم معلومات", ("نظم معلومات", "نظم", "معلومات")),
        ("نظرة عامة عن السكري", ("السكري",)),
    ],
)
def test_a_word_of_asking_that_ends_a_name_is_part_of_it(
    question: str, searched: tuple[str, ...]
) -> None:
    plan = build(question)

    assert plan.phrases + plan.terms == searched


@pytest.mark.parametrize(
    ("question", "found"),
    [
        *((f"mitosis{mark} meiosis", ()) for mark in ",;:.!?)]،؛؟…"),
        *((f"mitosis {mark}meiosis", ()) for mark in "([–—-"),
        ("mitosis\nmeiosis", ()),
        ("Which is longest?\nA. prophase\nE. metaphase", ()),
        ("prophase (b) metaphase", ()),
        ("Fe(III) in PM2.5", ("Fe III",)),
        ("Industry 4.0. Web 2.0", ("Industry 4.0", "Web 2.0")),
        ("CRISPR-Cas9", ("CRISPR Cas9",)),
        ("How does E. coli resist?", ("E coli", "coli resist")),
        ("E. coli", ("E coli",)),
        ("bacteria\nS. aureus", ("S aureus",)),
        ("see part b. mitosis", ("see part", "part b")),
        ("type (2) diabetes", ("type 2",)),
        ("فيتامين (د) والكالسيوم", ("فيتامين د",)),
        ("COVID - 19 vaccine", ("COVID 19",)),
    ],
)
def test_no_phrase_crosses_from_one_clause_to_the_next(
    question: str, found: tuple[str, ...]
) -> None:
    assert phrases(question) == found


def test_only_the_point_inside_a_number_is_part_of_it() -> None:
    assert build("Is PM2.5 at 7.4 in fig.3?").terms == ("PM2.5", "fig")
    assert fold("type 2.") == fold("type 2")


def test_a_term_of_another_language_keeps_the_name_a_letter_or_number_belongs_to() -> None:
    plan = build("شو فيتامين د", translated=("vitamin D", "COVID-19 vaccine", "Act 1945"))

    assert plan.translated == ("vitamin D", "COVID 19", "vitamin", "COVID", "vaccine", "Act")


def test_a_pasted_page_is_read_only_as_far_as_a_question_goes() -> None:
    assert build("the " * MAX_ANALYSED_CHARACTERS + "osmosis").empty


def test_a_possessive_is_the_same_word_where_eulen_compares_two() -> None:
    assert fold("Ohm\u2019s law") == fold("Ohm law")


@pytest.mark.parametrize(
    ("members", "operator", "message"),
    [((), "AND", "carries no members"), (("a",), "XOR", "unknown operator")],
)
def test_a_rung_refuses_what_no_provider_could_render(
    members: tuple[str, ...], operator: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        Rung(name="strict", members=members, operator=operator)


def test_a_plan_of_translations_alone_ladders_on_them_and_an_empty_plan_has_none() -> None:
    translated_only = replace(
        build("photosynthesis", translated=("photosynthesis", "chlorophyll")),
        terms=(),
        phrases=(),
    )

    [strict, *_] = translated_only.ladder()

    assert strict.members == translated_only.translated
    with pytest.raises(ValueError, match="empty plan"):
        build("").ladder()


def test_an_overlong_member_list_keeps_whole_members_and_never_a_half_word() -> None:
    members = tuple(f"term{index:04d}" for index in range(200))

    rendered = render(members, "OR")

    assert len(rendered) <= MAX_QUERY_CHARACTERS
    assert not rendered.endswith(" OR")
    assert all(part.startswith("term") and len(part) == 8 for part in rendered.split(" OR "))


def test_a_single_member_longer_than_the_ceiling_is_cut_to_it() -> None:
    rendered = render(("x" * (MAX_QUERY_CHARACTERS + 50),), "AND")

    assert len(rendered) == MAX_QUERY_CHARACTERS


def test_nothing_to_render_is_refused() -> None:
    with pytest.raises(ValueError, match="empty member list"):
        render((), "AND")
