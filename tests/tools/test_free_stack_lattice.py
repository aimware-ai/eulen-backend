"""The language-agnostic family's sources, configurations and pages (C4 close-out).

`FREE_STACK_LANGUAGE_AGNOSTIC_PREREGISTRATION.md` §4 defines the family; these pin it. What matters
most is what a configuration's page *is*: the fusion of its primary sources that were measured for
that query, the fallback's where none was, and nothing where neither — a missing page, not an empty
one — and that the plan as shipped before C4 (A0) is replayed under the language check it had while
every other configuration is replayed without it.
"""

from __future__ import annotations

import pytest

from tests.tools.v2 import cell, record, work
from tools import free_stack_data as data
from tools import free_stack_lattice as lattice
from tools.free_stack_trace import Outcome

YEAR = 2026


def arabic_question(**overrides: dict[str, data.Cell]) -> data.QueryRecord:
    """An Arabic question with an English representation: every source recorded."""
    after = {
        "openalex": cell("openalex", ["ar-1", "shared", "ar-3"]),
        "doaj": cell("doaj", ["ar-d1", "ar-d2"]),
        "crossref": cell("crossref", ["shared", "cr-2"]),
        "pubmed": cell("pubmed", ["pm-1"], extra=True),
        "springer": cell("springer", ["sp-1"], extra=True),
        "arxiv": cell("arxiv", ["ax-1"], extra=True),
    }
    english = {
        "openalex": cell("openalex", ["shared", "en-2", "en-3"]),
        "doaj": cell("doaj", ["dj-en-1"]),
    }
    return record(
        "ho-ar-001",
        language="ar",
        after=overrides.get("after", after),
        english=overrides.get("english", english),
    )


def test_an_arabic_questions_lists_are_named_by_provider_and_query_language() -> None:
    cells = lattice.source_cells(arabic_question())

    assert set(cells) == set(lattice.AR_SOURCES) | set(lattice.EN_SOURCES)
    assert [w.key for w in cells["openalex-ar"].works] == ["ar-1", "shared", "ar-3"]
    assert [w.key for w in cells["openalex-en"].works] == ["shared", "en-2", "en-3"]
    assert [w.key for w in cells["crossref-en"].works] == ["shared", "cr-2"]


def test_an_english_questions_lists_are_all_english() -> None:
    after = {name: cell(name, [f"{name}-1"]) for name in data.PROVIDERS}

    cells = lattice.source_cells(record("ho-en-001", language="en", after=after))

    assert set(cells) == set(lattice.EN_SOURCES)


def test_an_arabic_question_with_no_english_representation_has_only_the_arabic_sources() -> None:
    after = {"openalex": cell("openalex", ["a"]), "doaj": cell("doaj", ["b"])}

    cells = lattice.source_cells(record("ho-ar-002", language="ar", after=after))

    assert set(cells) == {"openalex-ar", "doaj-ar"}


# ------------------------------------------------------------ the family's shape ---


def test_the_lattice_is_every_primary_subset_crossed_with_two_fallbacks() -> None:
    configs = lattice.lattice()

    assert len(configs) == 63 * 2
    assert len({config.name for config in configs}) == len(configs)
    assert all(config.primary <= set(lattice.EN_SOURCES) for config in configs)
    assert {config.fallback for config in configs} == set(lattice.FALLBACKS)
    assert len(lattice.everything()) == 6 + 5 + 126


def test_the_named_configurations_are_the_preregistered_ones() -> None:
    named = lattice.NAMED

    assert named["A0"].primary == {"openalex-ar", "doaj-ar", "crossref-en"}
    assert named["A0"].gated and named["A0"].fallback == frozenset()
    assert named["A5"].primary == named["A0"].primary and not named["A5"].gated
    assert named["A1"].primary == {"openalex-en"}
    assert named["A3"].primary == {
        "openalex-en",
        "doaj-en",
        "crossref-en",
        "arxiv-en",
        "springer-en",
    }
    assert named["A4"].primary == {"openalex-en", "crossref-en", "openalex-ar"}
    assert lattice.CONFIRMATORY == ("A5", "A1", "A2", "A3", "A4")
    assert not any(config.gated for name, config in named.items() if name != "A0")


def test_each_extension_is_the_winning_hybrid_with_one_more_source() -> None:
    """A provider parked beside one configuration but never tried beside the shipping one is parked
    on nothing, so each is added to the hybrid and scored by the same rule."""
    hybrid = lattice.NAMED["A4"].primary

    assert set(lattice.EXTENSIONS) == {
        "A4+doaj-en",
        "A4+doaj-ar",
        "A4+arxiv-en",
        "A4+springer-en",
        "A4+pubmed-en",
    }
    for extension in lattice.EXTENSIONS.values():
        assert hybrid < extension.primary
        assert len(extension.primary - hybrid) == 1
        assert not extension.gated


def test_a_configurations_size_counts_providers_not_sources() -> None:
    """`openalex-ar` beside `openalex-en` is one provider, which is what §6's simplicity rule
    minimises — a hybrid that asks OpenAlex twice is still one vendor to run and pay."""
    assert lattice.NAMED["A4"].size == 2
    assert lattice.NAMED["A1"].size == 1
    assert lattice.NAMED["A3"].size == 5


# ------------------------------------------------------------------------- pages ---


def page_of(name: str, query: data.QueryRecord | None = None) -> list[str] | None:
    found = lattice.pages(query or arabic_question(), [lattice.NAMED[name]], now_year=YEAR)
    return found[name]


def test_a_configurations_page_is_the_fusion_of_its_primary_sources() -> None:
    page = page_of("A1")

    assert page == ["shared", "en-2", "en-3"]  # openalex-en alone, in its own order


def test_a_work_two_sources_both_return_outranks_one_only_one_returned() -> None:
    """Reciprocal-rank fusion sums a work's positions: `shared` is second in `openalex-ar` and first
    in `crossref-en`, so it leads a page that fuses them."""
    page = page_of("A5")

    assert page is not None and page[0] == "shared"


def test_the_fallback_stands_in_only_where_no_primary_source_was_measured() -> None:
    no_english = {
        "openalex": cell("openalex", ["ar-1", "ar-2"]),
        "doaj": cell("doaj", ["ar-d1"]),
    }
    query = record("ho-ar-003", language="ar", after=no_english)

    fallback = page_of("A1", query)
    assert fallback is not None and set(fallback) == {"ar-1", "ar-d1", "ar-2"}  # the Arabic sources
    assert page_of("A1") == ["shared", "en-2", "en-3"]  # the primary answered: no fallback


def test_a_source_that_was_asked_and_refused_is_not_a_measurement() -> None:
    refused = cell("openalex", [], outcome=Outcome.RATE_LIMITED)
    query = arabic_question(english={"openalex": refused})

    # No measured primary source, so the fallback answers — exactly what production does.
    page = page_of("A1", query)
    assert page is not None and set(page) == {"ar-1", "ar-d1", "shared", "ar-d2", "ar-3"}
    assert set(page[:2]) == {"ar-1", "ar-d1"}  # each fallback source's first work leads


def test_a_query_nothing_could_answer_has_no_page_rather_than_an_empty_one() -> None:
    query = record("ho-ar-004", language="ar", after={})

    assert page_of("A5", query) is None
    assert page_of("A1", query) is None


def test_only_the_shipped_plan_is_replayed_under_the_language_check_it_had() -> None:
    """A0 drops a work whose recorded `verified` flag is false — an English abstract the pre-C4
    check removed from an Arabic turn — and A5, the same three providers, keeps it."""
    after = {
        "openalex": cell("openalex", ["a", work("english-abstract", 1, verified=False), "c"]),
        "doaj": cell("doaj", ["d"]),
        "crossref": cell("crossref", ["e"]),
    }
    query = record("ho-ar-005", language="ar", after=after)

    a0 = page_of("A0", query)
    a5 = page_of("A5", query)

    assert a0 is not None and "english-abstract" not in a0
    assert a5 is not None and "english-abstract" in a5


def test_the_hybrid_fuses_the_same_provider_asked_in_two_languages() -> None:
    """A4 asks OpenAlex in English and in Arabic: two sources, one provider. A work both return is
    one work whose two positions are summed."""
    page = page_of("A4")

    assert page is not None and page[0] == "shared"
    assert len(page) == len(set(page))


def test_the_keys_any_configuration_could_show_are_what_has_to_be_graded() -> None:
    keys = lattice.keys_on_pages(arabic_question(), lattice.everything(), now_year=YEAR)

    assert {"ar-1", "shared", "en-2", "dj-en-1", "pm-1", "sp-1", "ax-1", "cr-2"} <= keys
    assert lattice.keys_on_pages(arabic_question(), [], now_year=YEAR) == set()


@pytest.mark.parametrize("depth", [1, 3, 10])
def test_a_page_is_cut_at_the_depth_asked_for(depth: int) -> None:
    found = lattice.pages(arabic_question(), [lattice.NAMED["A3"]], now_year=YEAR, depth=depth)

    assert len(found["A3"] or []) <= depth


# ------------------------------------------------- CORE and Semantic Scholar, and the family ---


def test_the_added_arms_are_named_by_provider_and_language_beside_the_original_lists() -> None:
    after = {"openalex": cell("openalex", ["a"]), "doaj": cell("doaj", ["b"])}
    added_en = {
        "core": cell("core", ["c-en"]),
        "semanticscholar": cell("semanticscholar", ["s-en"]),
    }
    added_ar = {
        "core": cell("core", ["c-ar"]),
        "semanticscholar": cell("semanticscholar", ["s-ar"]),
    }
    arabic = record("ho-ar-003", language="ar", after=after)
    arabic.arms["added-en"] = added_en
    arabic.arms["added-ar"] = added_ar

    cells = lattice.source_cells(arabic)

    assert set(cells) == {
        "openalex-ar",
        "doaj-ar",
        "core-en",
        "core-ar",
        "semanticscholar-en",
        "semanticscholar-ar",
    }
    assert [w.key for w in cells["core-ar"].works] == ["c-ar"]
    assert [w.key for w in cells["semanticscholar-en"].works] == ["s-en"]


def test_an_english_question_has_only_the_english_lists_of_the_added_providers() -> None:
    after = {name: cell(name, [f"{name}-1"]) for name in data.PROVIDERS}
    english = record("ho-en-002", language="en", after=after)
    english.arms["added-en"] = {
        "core": cell("core", ["c"]),
        "semanticscholar": cell("semanticscholar", ["s"]),
    }

    cells = lattice.source_cells(english)

    assert set(cells) == set(lattice.EN_SOURCES) | {"core-en", "semanticscholar-en"}


def test_the_c4_lattice_is_unchanged_by_the_added_sources() -> None:
    """Its decision is reproduced from this definition, so the larger family is added beside it."""
    assert len(lattice.everything()) == 6 + 5 + 126
    assert lattice.EN_SOURCES == (
        "openalex-en",
        "doaj-en",
        "crossref-en",
        "pubmed-en",
        "springer-en",
        "arxiv-en",
    )
    assert lattice.ADDED_SOURCES == (
        "core-en",
        "core-ar",
        "semanticscholar-en",
        "semanticscholar-ar",
    )


def test_a_family_configuration_carries_its_own_definition_in_its_name() -> None:
    config = lattice.family_config({"openalex-en", "crossref-en", "openalex-ar"})

    assert config.name == "F:crossref-en+openalex-ar+openalex-en"
    assert config.primary == {"openalex-en", "crossref-en", "openalex-ar"}
    assert config.fallback == {"openalex-ar"}
    assert config.size == 2, "providers, not sources: OpenAlex asked twice is one provider"
    assert lattice.lookup(config.name) == config


def test_lookup_finds_the_named_the_extension_and_the_lattice_configurations() -> None:
    assert lattice.lookup("A4") is lattice.NAMED["A4"]
    assert lattice.lookup("A4+doaj-en") is lattice.EXTENSIONS["A4+doaj-en"]
    assert lattice.lookup("L1:openalex+crossref").primary == {"openalex-en", "crossref-en"}
    with pytest.raises(ValueError, match="no such configuration"):
        lattice.lookup("A9")


@pytest.mark.parametrize("sources", [[], ["openalex-en", "nonsense-en"]])
def test_a_family_configuration_of_no_or_unknown_sources_is_refused(sources: list[str]) -> None:
    with pytest.raises(ValueError, match="not a set of sources"):
        lattice.family_config(sources)
