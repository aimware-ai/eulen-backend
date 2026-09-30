"""Pages and per-query metrics for the v2 campaign (C4).

Metric values are worked by hand from the definitions in `tools/free_stack_ndcg.py`, so a test
states the arithmetic instead of restating the function it tests.
"""

from __future__ import annotations

import pytest

from tests.tools.v2 import cell, record
from tools.free_stack_metrics import (
    Arms,
    Grades,
    UngradedError,
    before_page,
    extras,
    fully_measured,
    planned,
)
from tools.free_stack_trace import Outcome

QUERY = "q1"


def graded(marks: dict[str, int]) -> Grades:
    return Grades({(QUERY, key): mark for key, mark in marks.items()})


def test_a_page_is_scored_against_the_queries_whole_graded_pool() -> None:
    """Page a=3, b=0, c=2 against a pool holding d=3 and e=1 as well.

    DCG = 7/log2(2) + 0 + 3/log2(4) = 8.5. The ideal top of the pool [3, 3, 2, 1, 0] gives
    7 + 7/log2(3) + 3/2 + 1/log2(5) = 13.3472, so nDCG@10 = 0.6368. Relevant (grade >= 2): a, c.
    """
    grades = graded({"a": 3, "b": 0, "c": 2, "d": 3, "e": 1})

    scored = grades.score(QUERY, ["a", "b", "c"])

    assert scored.ndcg == pytest.approx(0.6368, abs=1e-4)
    assert scored.p10 == pytest.approx(0.2)
    assert scored.p10_returned == pytest.approx(2 / 3)
    assert scored.returned == 3 and scored.relevant == 2


def test_ordering_alone_is_scored_against_the_pages_own_best_arrangement() -> None:
    """The same page's ideal is [3, 2, 0]: 7 + 3/log2(3) = 8.8928, so ndcg_self = 8.5 / 8.8928."""
    grades = graded({"a": 3, "b": 0, "c": 2, "d": 3, "e": 1})

    assert grades.score(QUERY, ["a", "b", "c"]).ndcg_self == pytest.approx(0.9558, abs=1e-4)
    assert grades.score(QUERY, ["a", "c", "b"]).ndcg_self == pytest.approx(1.0)


def test_only_the_first_ten_works_are_read() -> None:
    grades = graded({f"w{i}": 3 for i in range(12)})

    scored = grades.score(QUERY, [f"w{i}" for i in range(12)])

    assert scored.returned == 10 and scored.p10 == 1.0


def test_a_query_with_no_relevant_pool_scores_zero_rather_than_dividing_by_it() -> None:
    assert graded({"a": 0, "b": 0}).score(QUERY, ["a", "b"]).ndcg == 0.0


def test_an_empty_page_is_a_zero_not_an_error() -> None:
    scored = graded({"a": 3}).score(QUERY, [])

    assert scored.ndcg == 0.0 and scored.p10 == 0.0 and scored.p10_returned == 0.0


@pytest.mark.parametrize("mark", [None, -1])
def test_an_ungraded_work_on_a_page_is_an_error_not_an_irrelevant_one(mark: int | None) -> None:
    """The tuning campaign scored an ungraded work as irrelevant and overstated an arm's failure by
    0.100 before anyone noticed. Here the page cannot be scored at all."""
    marks = {"a": 3} if mark is None else {"a": 3, "b": mark}

    with pytest.raises(UngradedError, match="q1: 1 ungraded work"):
        graded(marks).score(QUERY, ["a", "b"])


def test_ungraded_pairs_are_reported_and_left_out_of_the_pool() -> None:
    grades = graded({"a": 3, "b": -1, "c": 1})

    assert sorted(grades.pool(QUERY)) == [1, 3]
    assert grades.ungraded(QUERY) == {"b"}
    assert grades.pool("unknown") == []


def test_a_query_is_incomplete_when_any_pooled_pair_is_ungraded() -> None:
    grades = Grades({("q1", "a"): 3, ("q1", "b"): -1, ("q2", "a"): 0, ("q2", "b"): 1})

    assert grades.incomplete() == {"q1"}
    assert Grades({}).incomplete() == frozenset()


def test_the_before_page_concatenates_in_legacy_order_distinct_and_cut_at_ten() -> None:
    cells = {
        "arxiv": cell("arxiv", ["x1", "shared"]),
        "openalex": cell("openalex", [f"o{i}" for i in range(9)]),
        "crossref": cell("crossref", ["shared", "c1"]),
    }

    page = before_page(cells)

    assert page[:9] == [f"o{i}" for i in range(9)]
    assert page[9] == "shared"  # crossref before arxiv, and the duplicate only once
    assert len(page) == 10


def test_a_refused_provider_contributes_nothing_to_the_before_page() -> None:
    cells = {
        "openalex": cell("openalex", ["a"]),
        "arxiv": cell("arxiv", [], outcome=Outcome.RATE_LIMITED, call_ms=None),
    }

    assert before_page(cells) == ["a"]


def test_planned_and_extra_providers_are_told_apart_and_ordered_as_the_campaign_orders_them() -> (
    None
):
    cells = {
        "springer": cell("springer", ["s"], extra=True),
        "openalex": cell("openalex", ["o"]),
        "pubmed": cell("pubmed", ["p"], extra=True),
        "crossref": cell("crossref", ["c"]),
    }

    assert planned(cells) == ("openalex", "crossref")
    assert extras(cells) == ("pubmed", "springer")


def test_a_query_is_fully_measured_only_when_every_planned_provider_answered() -> None:
    answered = {"openalex": cell("openalex", ["o"]), "crossref": cell("crossref", [])}
    refused = {
        "openalex": cell("openalex", ["o"]),
        "arxiv": cell("arxiv", [], outcome=Outcome.RATE_LIMITED, call_ms=None),
    }

    assert fully_measured(answered)
    assert not fully_measured(refused)
    assert not fully_measured({})
    # An extra that was refused does not make the plan's own answers less complete.
    assert fully_measured(
        {
            "openalex": cell("openalex", ["o"]),
            "pubmed": cell("pubmed", [], outcome=Outcome.RATE_LIMITED, extra=True, call_ms=None),
        }
    )


def test_the_arms_of_a_query_are_replayed_from_its_recorded_cells() -> None:
    built = record(
        QUERY,
        after={
            "openalex": cell("openalex", ["a", "b"]),
            "crossref": cell("crossref", ["c"]),
            "pubmed": cell("pubmed", ["p"], extra=True),
        },
        before={"openalex": cell("openalex", ["a"])},
    )

    arms = Arms(built, now_year=2026)

    assert arms.planned == ("openalex", "crossref") and arms.extras == ("pubmed",)
    assert set(arms.production) == {"a", "b", "c"}
    assert set(arms.without("crossref")) == {"a", "b"}
    assert "p" in arms.with_("pubmed") and "p" not in arms.production
    assert arms.with_("springer") == arms.production  # not asked, so nothing to add
    assert arms.measured("openalex") and not arms.measured("arxiv")
    assert arms.before == ["a"]


def test_a_query_with_no_before_arm_has_no_before_page() -> None:
    assert (
        Arms(record(QUERY, after={"openalex": cell("openalex", ["a"])}), now_year=2026).before
        is None
    )
