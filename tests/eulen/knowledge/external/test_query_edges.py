"""§10.7's query analysis at its edges: phrases, the ladder's guards, language crossing, and
rendering a member list longer than any provider will take.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from eulen.knowledge.external.query import (
    MAX_QUERY_CHARACTERS,
    Rung,
    build,
    phrases,
    render,
)


def test_a_repeated_phrase_is_kept_once_and_a_leading_number_starts_none() -> None:
    found = phrases("loop henle loop henle 2021 results")

    assert found.count("loop henle") == 1
    assert not any(phrase.startswith("2021") for phrase in found)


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
        build("photosynthesis", language="en", translated=("photosynthesis", "chlorophyll")),
        terms=(),
        phrases=(),
    )

    [strict, *_] = translated_only.ladder()

    assert strict.members == translated_only.translated
    with pytest.raises(ValueError, match="empty plan"):
        build("", language="en").ladder()


def test_terms_cross_into_the_translation_only_where_one_exists() -> None:
    plan = build("التمثيل الضوئي", language="ar", translated=("photosynthesis",))
    untranslated = build("التمثيل الضوئي", language="ar")

    assert plan.terms_in("en", question_language="ar") == plan.translated
    assert plan.terms_in("ar", question_language="ar") == plan.terms
    assert untranslated.terms_in("en", question_language="ar") == untranslated.terms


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
