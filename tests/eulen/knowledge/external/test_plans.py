"""The retrieval plan: one plan for every question language, and a fallback for one case (C4).

`eulen/knowledge/external/plans.py` used to hold an English plan and an Arabic one, and the Arabic
one asked the Arabic-capable indexes in Arabic. The held-out round measured what that cost, and the
plan is now the same whatever language the student writes in: the English representation of the
question, asked of the providers the evidence supports. These tests hold `select` to that sentence
— which providers, for which languages, when English terms exist and when they do not — and hold
the tables to the properties that make them safe (neutral weights, parked providers never asked).
"""

from __future__ import annotations

import pytest

from eulen.knowledge.external import plans, query
from eulen.knowledge.external.plans import (
    ENRICHMENT,
    NATIVE,
    PARKED,
    PRIMARY,
    ProviderPlan,
    select,
)

EVERYTHING = frozenset(
    {"openalex", "crossref", "doaj", "pubmed", "arxiv", "springer", "core", "semanticscholar"}
)


def names(policies: tuple[ProviderPlan, ...]) -> list[str]:
    return [policy.provider for policy in policies]


def test_an_english_question_is_asked_the_primary_providers_in_english() -> None:
    chosen = select("en", available=EVERYTHING, translated=False)

    assert chosen == PRIMARY
    assert {policy.language for policy in chosen} == {"en"}


def test_an_arabic_question_with_english_terms_adds_one_native_source() -> None:
    """The student's language does not decide the plan: the same providers are asked, in English.
    What an Arabic question adds is one Arabic-native source, asked once more in Arabic."""
    arabic = select("ar", available=EVERYTHING, translated=True)

    assert arabic == (*PRIMARY, *NATIVE)
    assert [policy.language for policy in arabic] == ["en", "en", "ar"]
    assert names(arabic) == ["openalex", "crossref", "openalex"]


def test_an_arabic_question_with_no_english_terms_is_asked_only_the_native_source() -> None:
    """Asking an English index the raw Arabic question is what the probes measured returning a
    `404`, a `406` or an arbitrary slice of a whole subset."""
    chosen = select("ar", available=EVERYTHING, translated=False)

    assert chosen == NATIVE
    assert {policy.language for policy in chosen} == {"ar"}


@pytest.mark.parametrize("language", ["fr", "tr", "de-CH", "xx", ""])
def test_another_language_is_planned_like_english_even_without_terms(language: str) -> None:
    """An unrecognised language is a detection failure, and the honest response to it is the widest
    plan, not none: there is no Arabic-native surface to add for a French question."""
    assert select(language, available=EVERYTHING, translated=False) == PRIMARY
    assert select(language, available=EVERYTHING, translated=True) == PRIMARY


@pytest.mark.parametrize(
    ("declared", "expected"),
    [("ar-JO", ["en", "en", "ar"]), ("AR", ["en", "en", "ar"]), ("en-GB", ["en", "en"])],
)
def test_a_regional_subtag_is_planned_by_its_primary_part(
    declared: str, expected: list[str]
) -> None:
    chosen = select(declared, available=EVERYTHING, translated=True)

    assert [policy.language for policy in chosen] == expected


def test_a_source_is_the_provider_and_the_language_it_is_asked_in() -> None:
    """OpenAlex asked twice on an Arabic turn is two sources: keyed by provider alone, the second
    answer would overwrite the first in the fusion and in the log."""
    sources = [policy.source for policy in select("ar", available=EVERYTHING, translated=True)]

    assert sources == ["openalex-en", "crossref-en", "openalex-ar"]
    assert len(set(sources)) == len(sources)


def test_selection_only_narrows_what_the_deployment_can_call() -> None:
    assert names(select("en", available=frozenset({"openalex"}), translated=False)) == ["openalex"]
    assert names(select("en", available=frozenset({"crossref"}), translated=False)) == ["crossref"]
    assert select("en", available=frozenset(), translated=False) == ()
    assert (
        select("ar", available=frozenset({"crossref"}), translated=False) == ()
    )  # no native source


def test_a_parked_provider_is_never_selected_for_any_question() -> None:
    parked = set(names(PARKED))

    for language in ("en", "ar", "fr"):
        for translated in (True, False):
            asked = names(select(language, available=EVERYTHING, translated=translated))
            assert not parked & set(asked)


def test_the_baseline_selection_never_returns_an_enrichment_provider() -> None:
    """Enrichment is offered by `select_enrichment` alone, to a deployment that names it."""
    enrichment = set(names(ENRICHMENT))

    for language in ("en", "ar", "fr"):
        for translated in (True, False):
            asked = names(select(language, available=EVERYTHING, translated=translated))
            assert not enrichment & set(asked)


def test_every_provider_is_named_by_a_plan_or_parked_never_neither_and_never_both() -> None:
    baseline = set(names(PRIMARY)) | set(names(NATIVE))
    enrichment = set(names(ENRICHMENT))
    parked = set(names(PARKED))

    assert baseline | enrichment | parked == EVERYTHING
    assert not baseline & enrichment
    assert not baseline & parked
    assert not enrichment & parked


def test_the_shipping_providers_are_the_ones_the_evidence_supports() -> None:
    """The selection rule is pre-registered: among the configurations non-inferior to the best, the
    one with the fewest providers. Changing this set is a decision with a measurement behind it."""
    assert names(PRIMARY) == ["openalex", "crossref"]
    assert names(NATIVE) == ["openalex"]
    assert {"core", "semanticscholar"} == set(names(ENRICHMENT))
    assert {"doaj", "pubmed", "arxiv", "springer"} == set(names(PARKED))


def test_every_weight_is_neutral() -> None:
    """Under rank decay a weight below about 0.87 is an elimination, not a preference."""
    assert {policy.weight for policy in (*PRIMARY, *NATIVE, *ENRICHMENT, *PARKED)} == {1.0}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"weight": -0.1},
        {"rungs": ()},
        {"max_calls": 0},
        {"max_calls": plans.MAX_CALLS_CEILING + 1},
    ],
)
def test_a_malformed_plan_entry_is_refused(kwargs: dict[str, object]) -> None:
    fields: dict[str, object] = {
        "provider": "openalex",
        "language": "en",
        "weight": 1.0,
        "rungs": ("strict",),
        "max_calls": 1,
    }
    fields.update(kwargs)

    with pytest.raises(ValueError):
        ProviderPlan(**fields)  # type: ignore[arg-type]


# ------------------------------------------------------------------- what is searched ---


ARABIC_QUESTION = "كيف تعمل أغشية الثايلاكويد في البناء الضوئي"
ENGLISH_TERMS = ("thylakoid membrane", "photosynthesis")


def test_an_english_policy_searches_the_english_terms_of_an_arabic_question() -> None:
    plan = query.build(ARABIC_QUESTION, translated=ENGLISH_TERMS)
    (strict, *_) = plans.rungs_for(plan, PRIMARY[0])

    members = plans.members_for(plan, PRIMARY[0], strict, question_language="ar")

    assert members == plan.translated
    assert all(term.isascii() for term in members)


def test_the_arabic_native_source_searches_the_students_own_terms() -> None:
    plan = query.build(ARABIC_QUESTION, translated=ENGLISH_TERMS)
    (strict, *_) = plans.rungs_for(plan, NATIVE[0])

    members = plans.members_for(plan, NATIVE[0], strict, question_language="ar")

    assert members == plan.phrases + plan.terms
    assert not any(term.isascii() for term in members)


def test_an_english_question_searches_its_own_terms() -> None:
    plan = query.build("how do thylakoid membranes drive ATP synthesis")
    (strict, *_) = plans.rungs_for(plan, PRIMARY[0])

    assert plans.members_for(plan, PRIMARY[0], strict, question_language="en") == (
        plan.phrases + plan.terms
    )


def test_a_question_with_no_words_of_its_own_is_searched_for_in_the_routers() -> None:
    plan = query.build("Can you explain more?", translated=ENGLISH_TERMS)

    assert plan.members_for("en", question_language="en") == plan.translated


def test_a_relaxed_rung_keeps_only_the_leading_members() -> None:
    plan = query.build("thylakoid membrane proton gradient atp synthase chloroplast")
    relaxed = next(rung for rung in plan.ladder() if rung.name == "relaxed")

    kept = plans.members_for(plan, PRIMARY[0], relaxed, question_language="en")

    assert len(kept) <= query.RELAXED_TERMS


@pytest.mark.parametrize(
    ("translated", "steps"),
    [
        (("osmosis",), ["strict"]),
        (("osmosis", "membrane"), ["strict", "broad"]),
        (("osmosis", "membrane", "water potential"), ["strict", "relaxed", "broad"]),
    ],
)
def test_one_word_is_asked_in_as_many_steps_as_its_translation_needs(
    translated: tuple[str, ...], steps: list[str]
) -> None:
    plan = query.build("الأسموزية", translated=translated)

    assert [rung.name for rung in plan.ladder()] == steps


def test_a_rung_the_analysis_did_not_produce_is_absent_not_an_error() -> None:
    plan = query.build("photosynthesis")  # one term: no relaxed rung
    policy = ProviderPlan("openalex", "en", 1.0, ("strict", "relaxed", "broad"), max_calls=2)

    assert [rung.name for rung in plans.rungs_for(plan, policy)] == ["strict"]
