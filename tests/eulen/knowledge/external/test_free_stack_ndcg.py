"""The free-stack nDCG tool: gain, discount, the three list-length conventions and the report.

The arithmetic is asserted against hand-computed values rather than against the tool's own
output, so a change to the discount or the ideal changes a failing test rather than a silently
different number. The report is asserted to be reproducible: the same evidence and the same seeds
must produce the same document, because a metric whose interval moves between runs measures the
run.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from tools.free_stack_ndcg import (
    analyse,
    discounted,
    exponential_gain,
    ideal_discounted,
    linear_gain,
    load_discoveries,
    load_grades,
    ndcg_fixed_depth,
    ndcg_returned_ideal,
    ndcg_truncated,
)


def test_exponential_gain_is_the_textbook_curve() -> None:
    """`2**rel - 1`: 0, 1, 3, 7 — the sevenfold grade-3-to-grade-1 ratio nDCG means by it."""
    assert [exponential_gain(rel) for rel in range(4)] == [0.0, 1.0, 3.0, 7.0]


def test_linear_gain_is_the_plain_relevance() -> None:
    assert [linear_gain(rel) for rel in range(4)] == [0.0, 1.0, 2.0, 3.0]


def test_discounting_places_more_value_on_earlier_ranks() -> None:
    """The same relevant work at rank 1 must outweigh it at rank 2."""
    assert discounted([3, 0], exponential_gain) == 7.0  # 7 / log2(2)
    assert discounted([0, 3], exponential_gain) == pytest.approx(7.0 / math.log2(3))
    assert discounted([3, 0], exponential_gain) > discounted([0, 3], exponential_gain)


def test_the_ideal_is_the_best_ordering_of_the_grades_available() -> None:
    assert ideal_discounted([0, 2, 3, 1], 3, exponential_gain) == discounted(
        [3, 2, 1], exponential_gain
    )


def test_a_perfect_ranking_scores_one() -> None:
    """A list that is already the ideal order scores exactly 1 under the pool conventions."""
    pool = [3, 2, 1]
    ranked = [3, 2, 1]
    assert ndcg_fixed_depth(ranked, pool, 3, exponential_gain) == pytest.approx(1.0)
    assert ndcg_truncated(ranked, pool, 3, exponential_gain) == pytest.approx(1.0)


def test_an_empty_pool_scores_zero_rather_than_raising() -> None:
    """No relevant work anywhere leaves the ratio undefined; it is reported as zero."""
    assert ndcg_fixed_depth([1, 0], [], 10, exponential_gain) == 0.0
    assert ndcg_truncated([1, 0], [], 10, exponential_gain) == 0.0


def test_fixed_depth_penalises_a_short_list_where_truncation_does_not() -> None:
    """**The list-length convention's whole point, made explicit.**

    Four relevant works were available and the arm returned two of them, both relevant. Truncation
    (evaluate at the returned length) calls that a perfect ranking; fixed depth (missing positions
    as zero gain) records that half the reachable gain was never retrieved.
    """
    pool = [3, 3, 3, 3]
    ranked = [3, 3]
    assert ndcg_truncated(ranked, pool, 4, exponential_gain) == pytest.approx(1.0)
    assert ndcg_fixed_depth(ranked, pool, 4, exponential_gain) < 1.0


def test_truncation_and_fixed_depth_agree_for_a_full_list() -> None:
    """The two conventions differ only when the arm left slots empty."""
    pool = [3, 2, 1, 0]
    ranked = [3, 2, 1, 0]
    assert ndcg_fixed_depth(ranked, pool, 4, exponential_gain) == pytest.approx(
        ndcg_truncated(ranked, pool, 4, exponential_gain)
    )


def test_returned_ideal_measures_order_alone() -> None:
    """Self-normalised: the same works, reordered, must move the number."""
    assert ndcg_returned_ideal([3, 2], 2, exponential_gain) == pytest.approx(1.0)
    assert ndcg_returned_ideal([2, 3], 2, exponential_gain) < 1.0
    # A relevant work demoted behind an irrelevant one is a worse order, even though the set is
    # unchanged — which is exactly what the shuffle control relies on.
    assert ndcg_returned_ideal([0, 3, 2], 3, exponential_gain) < ndcg_returned_ideal(
        [3, 2, 0], 3, exponential_gain
    )


def _raw(records: list[dict[str, object]]) -> str:
    lines = [json.dumps({"_set": "test", "_limit": 10})]
    lines.extend(json.dumps(record) for record in records)
    return "\n".join(lines) + "\n"


def test_the_loaders_read_the_record_shape(tmp_path: Path) -> None:
    raw = tmp_path / "raw.jsonl"
    raw.write_text(
        _raw(
            [
                {
                    "arm": "after",
                    "query_id": "en-01",
                    "language": "en",
                    "works": [{"key": "doi:10.1/a"}, {"key": "doi:10.1/b"}],
                }
            ]
        ),
        encoding="utf-8",
    )
    grades = tmp_path / "grades.jsonl"
    grades.write_text(
        json.dumps({"query_id": "en-01", "key": "doi:10.1/a", "grade": 3}) + "\n",
        encoding="utf-8",
    )

    arms, languages = load_discoveries(raw)

    assert languages == {"en-01": "en"}
    assert len(arms) == 1
    assert arms[0].keys == ("doi:10.1/a", "doi:10.1/b")
    parsed = load_grades(grades)
    assert [(grade.query_id, grade.key, grade.grade) for grade in parsed] == [
        ("en-01", "doi:10.1/a", 3)
    ]


def test_the_report_is_reproducible(tmp_path: Path) -> None:
    """Same evidence and seeds, same document: the only field that may move is the timestamp."""
    records: list[dict[str, object]] = []
    for query_id, language in (("en-01", "en"), ("ar-01", "ar")):
        records.append(
            {
                "arm": "before",
                "query_id": query_id,
                "language": language,
                "works": [{"key": f"{query_id}-b1"}, {"key": f"{query_id}-b2"}],
            }
        )
        records.append(
            {
                "arm": "after",
                "query_id": query_id,
                "language": language,
                "works": [{"key": f"{query_id}-b2"}, {"key": f"{query_id}-b1"}],
            }
        )
    raw = tmp_path / "raw.jsonl"
    raw.write_text(_raw(records), encoding="utf-8")
    grades = tmp_path / "grades.jsonl"
    grades.write_text(
        "\n".join(
            json.dumps({"query_id": query_id, "key": f"{query_id}-{suffix}", "grade": grade})
            for query_id in ("en-01", "ar-01")
            for suffix, grade in (("b1", 0), ("b2", 3))
        )
        + "\n",
        encoding="utf-8",
    )

    first = analyse(raw, grades)
    second = analyse(raw, grades)
    first.pop("_at")
    second.pop("_at")

    assert first == second
    # The `after` arm put the relevant work first and the `before` arm did not, so the paired
    # difference at every depth must be strictly positive on this toy evidence.
    for language in ("en", "ar"):
        for depth in ("5", "10", "20"):
            row = first["summary"][language]["conventions"]["fixed_depth"]["exponential"][depth]
            assert row["difference"] > 0.0
