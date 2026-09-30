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
from eulen.knowledge.external.plans import FALLBACK, PARKED, PRIMARY, ProviderPlan, select

EVERYTHING = frozenset({"openalex", "crossref", "doaj", "pubmed", "arxiv", "springer"})


def names(policies: tuple[ProviderPlan, ...]) -> list[str]:
    return [policy.provider for policy in policies]


def test_an_english_question_is_asked_the_primary_providers_in_english() -> None:
    chosen = select("en", available=EVERYTHING, translated=False)

    assert chosen == PRIMARY
    assert {policy.language for policy in chosen} == {"en"}


def test_an_arabic_question_with_english_terms_is_asked_exactly_what_an_english_one_is() -> None:
    """The student's language does not decide the plan: the same providers are asked, in English."""
    arabic = select("ar", available=EVERYTHING, translated=True)

    assert arabic == select("en", available=EVERYTHING, translated=False)
    assert {policy.language for policy in arabic} == {"en"}


def test_an_arabic_question_with_no_english_terms_is_asked_the_arabic_native_fallback() -> None:
    """Asking an English index the raw Arabic question is what the probes measured returning a
    `404`, a `406` or an arbitrary slice of a whole subset."""
    chosen = select("ar", available=EVERYTHING, translated=False)

    assert chosen == FALLBACK
    assert {policy.language for policy in chosen} == {"ar"}


@pytest.mark.parametrize("language", ["fr", "tr", "de-CH", "xx", ""])
def test_another_language_is_planned_like_english_even_without_terms(language: str) -> None:
    """An unrecognised language is a detection failure, and the honest response to it is the widest
    plan, not none: there is no Arabic-native surface to fall back to for a French question."""
    assert select(language, available=EVERYTHING, translated=False) == PRIMARY
    assert select(language, available=EVERYTHING, translated=True) == PRIMARY


@pytest.mark.parametrize(("declared", "expected"), [("ar-JO", "ar"), ("AR", "ar"), ("en-GB", "en")])
def test_a_regional_subtag_is_planned_by_its_primary_part(declared: str, expected: str) -> None:
    chosen = select(declared, available=EVERYTHING, translated=False)

    assert {policy.language for policy in chosen} == {expected}


def test_a_plan_is_one_table_or_the_other_never_both() -> None:
    for language in ("en", "ar", "fr"):
        for translated in (True, False):
            chosen = select(language, available=EVERYTHING, translated=translated)
            assert chosen in (PRIMARY, FALLBACK)


def test_selection_only_narrows_what_the_deployment_can_call() -> None:
    assert names(select("en", available=frozenset({"openalex"}), translated=False)) == ["openalex"]
    assert names(select("en", available=frozenset({"crossref"}), translated=False)) == ["crossref"]
    assert select("en", available=frozenset(), translated=False) == ()
    assert select("ar", available=frozenset({"crossref"}), translated=False) == ()  # no fallback


def test_a_parked_provider_is_never_selected_for_any_question() -> None:
    parked = set(names(PARKED))

    for language in ("en", "ar", "fr"):
        for translated in (True, False):
            asked = names(select(language, available=EVERYTHING, translated=translated))
            assert not parked & set(asked)


def test_every_provider_is_named_by_a_plan_or_parked_never_neither_and_never_both() -> None:
    planned = set(names(PRIMARY)) | set(names(FALLBACK))
    parked = set(names(PARKED))

    assert planned | parked == EVERYTHING
    assert not planned & parked


def test_the_shipping_providers_are_the_ones_the_evidence_supports() -> None:
    """The selection rule is pre-registered: among the configurations non-inferior to the best, the
    one with the fewest providers. Changing this set is a decision with a measurement behind it."""
    assert names(PRIMARY) == ["openalex", "crossref"]
    assert names(FALLBACK) == ["openalex"]
    assert {"doaj", "pubmed", "arxiv", "springer"} == set(names(PARKED))


def test_every_weight_is_neutral() -> None:
    """Under rank decay a weight below about 0.87 is an elimination, not a preference."""
    assert {policy.weight for policy in (*PRIMARY, *FALLBACK, *PARKED)} == {1.0}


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
    plan = query.build(ARABIC_QUESTION, language="ar", translated=ENGLISH_TERMS)
    (strict, *_) = plans.rungs_for(plan, PRIMARY[0])

    members = plans.members_for(plan, PRIMARY[0], strict, question_language="ar")

    assert members == plan.translated
    assert all(term.isascii() for term in members)


def test_the_arabic_fallback_searches_the_students_own_terms() -> None:
    plan = query.build(ARABIC_QUESTION, language="ar")
    (strict, *_) = plans.rungs_for(plan, FALLBACK[0])

    members = plans.members_for(plan, FALLBACK[0], strict, question_language="ar")

    assert members == plan.phrases + plan.terms
    assert not any(term.isascii() for term in members)


def test_an_english_question_searches_its_own_terms() -> None:
    plan = query.build("how do thylakoid membranes drive ATP synthesis", language="en")
    (strict, *_) = plans.rungs_for(plan, PRIMARY[0])

    assert plans.members_for(plan, PRIMARY[0], strict, question_language="en") == (
        plan.phrases + plan.terms
    )


def test_a_relaxed_rung_keeps_only_the_leading_members() -> None:
    plan = query.build("thylakoid membrane proton gradient atp synthase chloroplast", language="en")
    relaxed = next(rung for rung in plan.ladder() if rung.name == "relaxed")

    kept = plans.members_for(plan, PRIMARY[0], relaxed, question_language="en")

    assert len(kept) <= query.RELAXED_TERMS


def test_a_rung_the_analysis_did_not_produce_is_absent_not_an_error() -> None:
    plan = query.build("photosynthesis", language="en")  # one term: no relaxed rung
    policy = ProviderPlan("openalex", "en", 1.0, ("strict", "relaxed", "broad"), max_calls=2)

    assert [rung.name for rung in plans.rungs_for(plan, policy)] == ["strict"]
