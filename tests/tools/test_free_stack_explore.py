"""The larger family, its scores and the shortlist it freezes (pre-registration §5, §9).

What is held here is the procedure: the family is every subset, the screening set is the union the
pre-registration names and stops at its cap, the shortlist is closed under the joint-plan rule, and
a page is computed the same way whether it is asked for one at a time or in bulk. The scores
themselves are evidence, reproduced from the committed files.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.tools.v2 import cell, record
from tools import free_stack_data as data
from tools import free_stack_explore as explore
from tools import free_stack_lattice as lattice
from tools.free_stack_metrics import Grades

ARABIC_FAMILY = 2**12 - 1
ENGLISH_FAMILY = 2**8 - 1


def test_the_family_is_every_non_empty_subset_of_the_recorded_sources() -> None:
    arabic = explore.family("ar")
    english = explore.family("en")

    assert len(arabic) == ARABIC_FAMILY
    assert len(english) == ENGLISH_FAMILY
    assert len({config.name for config in arabic}) == ARABIC_FAMILY
    assert all(source.endswith("-en") for config in english for source in config.primary)
    assert {source for config in arabic for source in config.primary} == set(
        explore.sources_for("ar")
    )


def test_the_family_is_enumerated_in_a_fixed_order_smallest_first() -> None:
    names = [config.name for config in explore.family("ar")]

    assert names == [config.name for config in explore.family("ar")]
    sizes = [len(config.primary) for config in explore.family("ar")]
    assert sizes == sorted(sizes)
    assert sizes[0] == 1
    assert sizes[-1] == 12


def test_the_shipping_plan_is_a_member_of_the_family_in_each_language() -> None:
    assert explore.shipping("en").primary == {"openalex-en", "crossref-en"}
    assert explore.shipping("ar").primary == {"openalex-en", "crossref-en", "openalex-ar"}
    for language in ("ar", "en"):
        assert explore.shipping(language).name in {c.name for c in explore.family(language)}


def test_the_references_hold_a4_a2_every_single_source_and_a4_plus_each_addition() -> None:
    names = {config.name for config in explore.references("ar")}
    a4 = explore.shipping("ar").primary

    assert explore.shipping("ar").name in names
    assert lattice.family_config({"openalex-en", "crossref-en"}).name in names
    assert {lattice.family_config({source}).name for source in explore.sources_for("ar")} <= names
    for extra in explore.ADDITIONS:
        assert lattice.family_config(a4 | set(extra)).name in names


def test_an_english_question_has_no_arabic_addition_among_its_references() -> None:
    names = {config.name for config in explore.references("en")}

    assert not any("-ar" in name for name in names)
    assert lattice.family_config({"openalex-en", "crossref-en", "core-en"}).name in names


def scores_table(language: str, means: dict[str, float]) -> dict[str, dict[str, object]]:
    return {
        name: {
            "sources": sorted(lattice.lookup(name).primary),
            "queries": 10,
            "mean_fused_ndcg": mean,
        }
        for name, mean in means.items()
    }


def test_the_screening_set_is_the_union_the_preregistration_names() -> None:
    universe = explore.family("ar")
    means = {config.name: 0.1 + index / 100_000 for index, config in enumerate(universe)}
    table = scores_table("ar", means)

    chosen = explore.screening_set(table, "ar")

    assert len(chosen) <= explore.SCREENING_CAP
    assert {config.name for config in explore.references("ar")} <= set(chosen)
    top = sorted(means, key=lambda name: (-means[name], lattice.lookup(name).size, name))
    assert top[0] in chosen
    by_size = {lattice.lookup(name).size for name in chosen}
    assert set(explore.BEST_BY_SIZE) <= by_size


def test_the_screening_set_is_capped_by_dropping_the_top_twelve_before_the_references() -> None:
    universe = explore.family("ar")
    means = {config.name: 0.1 + index / 100_000 for index, config in enumerate(universe)}
    table = scores_table("ar", means)

    tight = explore.screening_set(table, "ar", cap=len(explore.references("ar")))

    assert {config.name for config in explore.references("ar")} <= set(tight)


def test_the_screening_set_is_deterministic_under_ties() -> None:
    universe = explore.family("en")
    table = scores_table("en", {config.name: 0.5 for config in universe})

    assert explore.screening_set(table, "en") == explore.screening_set(
        dict(reversed(table.items())), "en"
    )


def test_the_english_closure_of_an_arabic_plan_is_its_english_sources_alone() -> None:
    arabic = [
        explore.shipping("ar").name,
        lattice.family_config({"core-en", "openalex-en", "core-ar"}).name,
        lattice.family_config({"openalex-ar"}).name,
    ]

    closure = explore.english_closure(arabic)

    assert lattice.family_config({"openalex-en", "crossref-en"}).name in closure
    assert lattice.family_config({"core-en", "openalex-en"}).name in closure
    assert len(closure) == 2, "a plan with no English source has no English half"


def test_the_shortlist_is_the_six_best_reranked_plus_the_references() -> None:
    screening = [config.name for config in explore.references("en")]
    extra = [lattice.family_config({"openalex-en", "core-en", "arxiv-en"}).name]
    reranked = {name: 0.5 + index / 1000 for index, name in enumerate([*screening, *extra])}

    shortlist = explore.shortlist_of([*screening, *extra], reranked, "en")

    assert shortlist == sorted(shortlist)
    assert {config.name for config in explore.references("en")} <= set(shortlist)
    assert extra[0] in shortlist, "the top of the reranked order is shortlisted"


# --------------------------------------------------------------------- scoring ---


def arabic_record(query_id: str, lists: dict[str, list[str]]) -> data.QueryRecord:
    return record(
        query_id,
        language="ar",
        after={name: cell(name, keys) for name, keys in lists.items() if name in data.PROVIDERS},
    )


def test_a_page_is_the_same_whether_asked_alone_or_in_bulk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    from tests.tools.v2 import event, write_lines

    events = [
        event("ho-en-001", "openalex", keys=["a", "b", "c"]),
        event("ho-en-001", "crossref", keys=["c", "d"]),
    ]
    write_lines(data.calls_path(data.Split.HELD_OUT), events)
    calls = data.load_calls(data.calls_path(data.Split.HELD_OUT))
    configs = [
        lattice.family_config({"openalex-en"}),
        lattice.family_config({"crossref-en"}),
        lattice.family_config({"openalex-en", "crossref-en"}),
    ]

    bulk = explore.compute_pages(
        data.Split.HELD_OUT, ["ho-en-001"], configs, now_year=2026, workers=1
    )
    alone = lattice.pages(calls["ho-en-001"], configs, now_year=2026)

    for config in configs:
        assert bulk.page("ho-en-001", config.name) == alone[config.name]
    assert bulk.keys("ho-en-001") == {"a", "b", "c", "d"}
    assert bulk.queries() == ["ho-en-001"]


def test_a_query_with_an_ungraded_page_or_an_incomplete_pool_is_left_out_not_scored_as_zero() -> (
    None
):
    pages = explore.Pages()
    pages.add("q1", ["a", "b"], {"F:openalex-en": (0, 1), "F:crossref-en": (0,)})
    pages.add("q2", ["x"], {"F:openalex-en": (0,), "F:crossref-en": (0,)})
    pages.add("q3", ["y"], {"F:openalex-en": (0,), "F:crossref-en": None})
    grades = Grades(
        {
            ("q1", "a"): 3,
            ("q1", "b"): 0,
            ("q2", "x"): -1,
            ("q3", "y"): 2,
        }
    )
    configs = [lattice.family_config({"openalex-en"}), lattice.family_config({"crossref-en"})]

    scored = explore.score_family(pages, grades, configs)

    assert scored["F:openalex-en"]["queries"] == 2, "q2's pool has an ungraded pair"
    assert scored["F:crossref-en"]["queries"] == 1, "q3 has no page for this configuration"
    assert scored["F:openalex-en"]["providers"] == 1


def test_a_configuration_no_query_could_score_has_no_mean_rather_than_a_zero() -> None:
    pages = explore.Pages()
    pages.add("q1", ["a"], {"F:openalex-en": (0,)})
    scored = explore.score_family(
        pages, Grades({("q1", "a"): -1}), [lattice.family_config({"openalex-en"})]
    )

    assert scored["F:openalex-en"]["mean_fused_ndcg"] is None


# ---------------------------------------------------------------- the frozen shortlist ---


def test_the_sealed_sets_pool_is_the_shortlist_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(explore, "OUTPUT_DIRECTORY", tmp_path)
    document = {
        "languages": {
            "ar": {"shortlist": [explore.shipping("ar").name]},
            "en": {"shortlist": [explore.shipping("en").name]},
        }
    }
    (tmp_path / "shortlist.json").write_text(json.dumps(document), encoding="utf-8")

    assert [c.name for c in explore.pool_configs(data.Split.CONFIRM, "ar")] == [
        explore.shipping("ar").name
    ]
    assert len(explore.pool_configs(data.Split.HELD_OUT, "en")) == ENGLISH_FAMILY


def test_a_sealed_set_cannot_be_pooled_before_the_shortlist_is_frozen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(explore, "OUTPUT_DIRECTORY", tmp_path)

    with pytest.raises(FileNotFoundError, match="frozen before v3"):
        explore.pool_configs(data.Split.CONFIRM, "ar")
