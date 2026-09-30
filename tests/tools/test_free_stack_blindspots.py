"""The blind-spot analysis: its arithmetic, and that its committed output is the evidence's.

The decomposition is a claim about where a retrieval plan loses — coverage, reach or ranking — and
it decides what the next piece of work is, so each of its pieces is held to a case small enough to
check by hand, and the committed figures to a byte-for-byte reproduction.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import free_stack_blindspots as blindspots
from tools import free_stack_data as data
from tools.free_stack_metrics import Grades


def test_a_perfect_ranking_of_what_a_source_set_holds_is_its_ceiling() -> None:
    grades = Grades({("q", "a"): 3, ("q", "b"): 2, ("q", "c"): 1, ("q", "d"): 0, ("q", "e"): 3})

    everything = blindspots.oracle(grades, "q", {"a", "b", "c", "d", "e"})
    partial = blindspots.oracle(grades, "q", {"b", "c", "d"})
    nothing = blindspots.oracle(grades, "q", set())

    assert everything == pytest.approx(1.0)
    assert 0.0 < partial < everything
    assert nothing == 0.0


def test_a_work_nobody_graded_is_not_counted_in_the_ceiling() -> None:
    grades = Grades({("q", "a"): 3, ("q", "b"): 0})

    assert blindspots.oracle(grades, "q", {"a", "never-graded"}) == blindspots.oracle(
        grades, "q", {"a"}
    )


@pytest.mark.parametrize(
    ("page", "pool", "anywhere", "by_plan", "cause"),
    [
        (0, 0, 0, 0, "nothing_relevant_in_the_pool"),
        (0, 5, 0, 0, "no_source_returned_a_relevant_work"),
        (0, 5, 3, 0, "source_blind_spot"),
        (0, 5, 3, 2, "ranking_blind_spot"),
        (1, 5, 3, 2, "partial"),
    ],
)
def test_a_struggling_question_is_classified_by_the_first_place_it_lost_the_work(
    page: int, pool: int, anywhere: int, by_plan: int, cause: str
) -> None:
    assert blindspots.classify(page, pool, anywhere, by_plan) == cause


def test_a_mean_of_no_rows_is_absent_not_zero() -> None:
    assert blindspots.mean_of([], "ndcg") is None
    assert blindspots.mean_of([{"ndcg": 0.25}, {"ndcg": 0.75}], "ndcg") == 0.5


def test_the_committed_analysis_is_what_the_committed_evidence_gives(tmp_path: Path) -> None:
    """Regenerated from the recorded lists, the pool and the grades, byte for byte."""
    from tools import free_stack_v2 as campaign

    document = blindspots.analyse(
        data.Split.HELD_OUT, now_year=campaign.discovery_year(data.Split.HELD_OUT)
    )
    regenerated = json.dumps(document, indent=2, ensure_ascii=False) + "\n"

    committed = blindspots.output_path(data.Split.HELD_OUT).read_text(encoding="utf-8")
    assert regenerated == committed.replace("\r\n", "\n")
