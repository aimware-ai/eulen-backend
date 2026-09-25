"""Ranking-sensitive metrics (nDCG) for the free academic stack, before and after.

**Why a ranking metric on top of precision@10.** Precision@10 counts how many relevant works an
arm returned and says nothing about *where* it placed them. The change this measures replaced an
arbitrary UUID order with reciprocal-rank fusion, whose entire claim is about order, so a set
metric can neither confirm nor refute it. nDCG@k is the standard graded-relevance ranking metric:
it accumulates each work's gain discounted by its rank, so a relevant work at position 1 is worth
more than the same work at position 10 — precisely the property fusion exists to improve.

**Gain and discount, and why the gain choice is not load-bearing.** The primary gain is the
textbook exponential ``2**rel - 1``, which makes a grade-3 work worth seven times a grade-1 work
and is the convention of the original nDCG formulation. Because an exponential gain is a strong
assumption about what the 0-3 scale means, the **linear** gain ``rel`` is reported beside every
number, and any conclusion that depends on which gain is used is flagged rather than hidden. The
discount is ``1 / log2(rank + 1)`` with rank counted from 1 — the standard formulation — and is
not varied, because it is not in question.

**Three conventions for the arms' differing list lengths, all reported.** The ``after`` arm
returns fewer than ten works on some queries (DOAJ was serving 403 through the campaign), and an
arm that returns four works cannot be scored at depth ten on the same footing as one that returns
ten. Three readings are computed rather than one picked:

- ``fixed_depth`` — **missing positions as zero gain**. The arm's list is read at depth ``k`` and
  the positions it did not fill contribute nothing; the ideal is the query's whole graded pool at
  depth ``k``. This is textbook nDCG@k, and it is *recall-aware*: an arm that returned four good
  works is scored below one that returned ten, because it did not retrieve the rest.
- ``truncated`` — **to the returned length**. The whole computation, numerator *and* ideal, is
  taken at depth ``min(k, len(list))``. This removes the empty-slot penalty but still compares
  against what the query's pool made possible, so it is the closest reading of ``fixed_depth``
  that does not punish an arm for a short list.
- ``returned_ideal`` — **self-normalised over the returned works**. Both the score and its ideal
  come from the works this arm actually returned, so the number measures *ordering quality alone*.
  An arm whose four works are all relevant and correctly ordered scores 1.0 here however short it
  is. This is the reading that isolates what fusion does, and the one the shuffle control uses.

A conclusion is only reported as such when it holds under every convention appropriate to it.

**The shuffle control.** The `after` order is compared against a random permutation of its own
works, per query, under a fixed seed and with a paired interval. If the fused order ranks rather
than merely retrieves, the true order must beat a shuffle of itself; if it does not, the fused
score is doing no work and the nDCG says so.

```
uv run --env-file .env python -m tools.free_stack_ndcg report
```
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from tools.paper_retrieval_comparison import BOOTSTRAP, RELEVANT_AT, paired
from tools.paths import REPOSITORY_ROOT, fingerprint

RAW: Final = REPOSITORY_ROOT / "eval/papers/free-stack-raw-v1.jsonl"
GRADES: Final = REPOSITORY_ROOT / "eval/papers/free-stack-grades-v1.jsonl"
OUTPUT: Final = REPOSITORY_ROOT / "eval/launch/free_stack_ndcg.json"

DEPTHS: Final[tuple[int, ...]] = (5, 10, 20)
"""The depths reported. Ten is the production rung's own depth; five and twenty bound the
question of whether the candidate depth should move, which the brief leaves open."""

BOOTSTRAP_SEED: Final = 20260919
"""The pre-registered interval seed. `tools.paper_retrieval_comparison.paired` is reused with it
so these intervals and the precision@10 intervals in `free_stack_retrieval.json` are drawn the
same way on the same queries."""

SHUFFLE_SEED: Final = 20260919
"""The control's permutation seed. Fixed, so the shuffle is reproducible rather than re-drawn."""

LANGUAGES: Final[tuple[str, ...]] = ("en", "ar")

type Gain = Callable[[int], float]


def exponential_gain(relevance: int) -> float:
    """``2**rel - 1``: the textbook gain, and this report's primary convention."""
    return 2.0**relevance - 1.0


def linear_gain(relevance: int) -> float:
    """``rel``: the gain that treats the 0-3 scale as a plain ordered count.

    Reported alongside the exponential one so no conclusion rests on the shape of the gain
    curve. Where the two disagree the disagreement is named rather than resolved silently.
    """
    return float(relevance)


@dataclass(frozen=True, slots=True)
class Arm:
    """One arm's ranked output for one query, reduced to the identity of its works in order."""

    arm: str
    query_id: str
    language: str
    keys: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Grade:
    """A stored grade for one `(query, work)` pair."""

    query_id: str
    key: str
    grade: int


def load_discoveries(path: Path) -> tuple[list[Arm], dict[str, str]]:
    """Every `(arm, query)` record's ranked keys, and the query-to-language map.

    Only ``works`` is read here: part A of the brief is computable from the arm's own ranked
    output and the grades alone and does not depend on ``per_provider``, which the campaign is
    still populating. The parser therefore does not require that field to be present.
    """
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    arms: list[Arm] = []
    languages: dict[str, str] = {}
    for line in lines[1:]:
        payload = json.loads(line)
        query_id = str(payload["query_id"])
        language = str(payload["language"])
        languages[query_id] = language
        arms.append(
            Arm(
                arm=str(payload["arm"]),
                query_id=query_id,
                language=language,
                keys=tuple(str(work["key"]) for work in payload["works"]),
            )
        )
    return arms, languages


def load_grades(path: Path) -> list[Grade]:
    """Every stored grade, `-1` included so an ungraded pair can be told from a graded zero."""
    grades: list[Grade] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        grades.append(
            Grade(
                query_id=str(payload["query_id"]),
                key=str(payload["key"]),
                grade=int(payload["grade"]),
            )
        )
    return grades


def discounted(grades: Sequence[int], gain: Gain) -> float:
    """Discounted cumulative gain of an already-ordered grade sequence.

    `grades[i]` is the grade at rank `i + 1`; the discount is `1 / log2(rank + 1)`. The sequence
    is consumed in the order given — this function never sorts, because *order* is the subject.
    """
    return sum(gain(grade) / math.log2(rank + 1) for rank, grade in enumerate(grades, start=1))


def ideal_discounted(grades: Sequence[int], depth: int, gain: Gain) -> float:
    """The best discounted gain `depth` positions can hold, over the grades available to it."""
    best = sorted(grades, reverse=True)[:depth]
    return discounted(best, gain)


def ndcg_fixed_depth(ranked: Sequence[int], pool: Sequence[int], depth: int, gain: Gain) -> float:
    """Textbook nDCG@`depth`: missing positions count as zero gain, the ideal is the whole pool.

    Recall-aware by construction. A zero ideal (no graded work in the pool is relevant) makes the
    ratio undefined and is reported as `0.0` rather than dropped, so the count of such queries is
    visible in the reach statistics instead of quietly shrinking the denominator.
    """
    numerator = discounted(ranked[:depth], gain)
    denominator = ideal_discounted(pool, depth, gain)
    return numerator / denominator if denominator > 0 else 0.0


def ndcg_truncated(ranked: Sequence[int], pool: Sequence[int], depth: int, gain: Gain) -> float:
    """nDCG taken at the shorter of `depth` and the arm's returned length, pool-sized ideal.

    The arm is not penalised for slots it left empty, but it is still measured against what the
    query's graded pool could have supplied at that depth.
    """
    effective = min(depth, len(ranked))
    numerator = discounted(ranked[:effective], gain)
    denominator = ideal_discounted(pool, effective, gain)
    return numerator / denominator if denominator > 0 else 0.0


def ndcg_returned_ideal(ranked: Sequence[int], depth: int, gain: Gain) -> float:
    """nDCG of the arm's own returned works against the ideal ordering of those same works.

    Ordering quality alone: a short list of relevant, well-ordered works scores 1.0. This is the
    reading the shuffle control uses, because a shuffle cannot change *which* works were returned
    and so any movement here is attributable to order and nothing else.
    """
    effective = min(depth, len(ranked))
    numerator = discounted(ranked[:effective], gain)
    denominator = ideal_discounted(ranked, effective, gain)
    return numerator / denominator if denominator > 0 else 0.0


CONVENTIONS: Final[Mapping[str, str]] = {
    "fixed_depth": (
        "nDCG@k with missing positions as zero gain; the ideal is the query's full graded pool at "
        "depth k. Textbook nDCG@k, recall-aware, so a short arm is scored below a full one."
    ),
    "truncated": (
        "nDCG at depth min(k, returned length) for numerator and ideal alike, against the query's "
        "full graded pool. Removes the empty-slot penalty but keeps the pool-sized ideal."
    ),
    "returned_ideal": (
        "nDCG of the returned works against the ideal ordering of those same works. Measures "
        "ordering quality alone; the reading the shuffle control uses."
    ),
}
"""The three list-length conventions, reported side by side so no single one is load-bearing."""

GAINS: Final[Mapping[str, Gain]] = {
    "exponential": exponential_gain,
    "linear": linear_gain,
}


def score_by_convention(
    ranked: Sequence[int], pool: Sequence[int], depth: int, gain: Gain
) -> dict[str, float]:
    """All three conventions for one arm, one query, one depth and one gain."""
    return {
        "fixed_depth": ndcg_fixed_depth(ranked, pool, depth, gain),
        "truncated": ndcg_truncated(ranked, pool, depth, gain),
        "returned_ideal": ndcg_returned_ideal(ranked, depth, gain),
    }


def _grades_for(
    keys: Sequence[str], grade_of: Mapping[tuple[str, str], int], query_id: str
) -> tuple[list[int], int]:
    """The arm's ranked grades, with an ungraded work read as gainless, and the ungraded count.

    A stored `-1` means the grader returned no judgement; a missing key means this pair was never
    graded at all. Both are read as zero gain — the conservative choice, matching the harness's
    own `report()` — and counted, so the reader can see how much of a number rests on missing
    evidence rather than on a measured zero.
    """
    values: list[int] = []
    ungraded = 0
    for key in keys:
        grade = grade_of.get((query_id, key))
        if grade is None or grade < 0:
            values.append(0)
            ungraded += 1
        else:
            values.append(grade)
    return values, ungraded


def _interval(after: Sequence[float], before: Sequence[float]) -> dict[str, float]:
    """A paired bootstrap interval for `after - before`, drawn on the pre-registered seed."""
    return paired(after, before, random.Random(BOOTSTRAP_SEED))


def _round(interval: Mapping[str, float]) -> dict[str, float]:
    return {
        "difference": round(interval["difference"], 4),
        "low": round(interval["low"], 4),
        "high": round(interval["high"], 4),
    }


def analyse(raw: Path, grades_path: Path) -> dict[str, Any]:
    """The whole computation, from the two evidence files to the report document."""
    arms, _languages = load_discoveries(raw)
    grades = load_grades(grades_path)
    grade_of = {(grade.query_id, grade.key): grade.grade for grade in grades}

    pool: dict[str, list[int]] = {}
    for grade in grades:
        if grade.grade >= 0:
            pool.setdefault(grade.query_id, []).append(grade.grade)

    by_arm: dict[tuple[str, str], dict[str, Arm]] = {}
    query_ids: dict[str, list[str]] = {}
    for record in arms:
        by_arm.setdefault((record.arm, record.language), {})[record.query_id] = record
        query_ids.setdefault(record.language, [])
        if record.query_id not in query_ids[record.language]:
            query_ids[record.language].append(record.query_id)
    ordered_queries = {language: sorted(ids) for language, ids in query_ids.items()}

    summary: dict[str, Any] = {}
    control: dict[str, Any] = {}
    reach: dict[str, Any] = {}
    per_query: dict[str, Any] = {}

    for language in LANGUAGES:
        ids = ordered_queries.get(language, [])
        if not ids:
            continue
        before_arms = by_arm.get(("before", language), {})
        after_arms = by_arm.get(("after", language), {})

        shuffle_rng = random.Random(SHUFFLE_SEED)
        before_ranked: dict[str, list[int]] = {}
        after_ranked: dict[str, list[int]] = {}
        shuffled_ranked: dict[str, list[int]] = {}
        ungraded_total = 0
        for query_id in ids:
            before_keys = before_arms[query_id].keys if query_id in before_arms else ()
            after_keys = after_arms[query_id].keys if query_id in after_arms else ()
            before_grades, before_ungraded = _grades_for(before_keys, grade_of, query_id)
            after_grades, after_ungraded = _grades_for(after_keys, grade_of, query_id)
            ungraded_total += before_ungraded + after_ungraded
            permutation = list(after_grades)
            shuffle_rng.shuffle(permutation)
            before_ranked[query_id] = before_grades
            after_ranked[query_id] = after_grades
            shuffled_ranked[query_id] = permutation
            per_query[query_id] = {
                "language": language,
                "before_returned": len(before_keys),
                "after_returned": len(after_keys),
                "before_relevant": sum(1 for value in before_grades if value >= RELEVANT_AT),
                "after_relevant": sum(1 for value in after_grades if value >= RELEVANT_AT),
                "pool_graded": len(pool.get(query_id, [])),
                "pool_relevant": sum(1 for value in pool.get(query_id, []) if value >= RELEVANT_AT),
            }

        reach[language] = {
            "queries": len(ids),
            "before_mean_returned": round(statistics.fmean(len(before_ranked[q]) for q in ids), 3),
            "after_mean_returned": round(statistics.fmean(len(after_ranked[q]) for q in ids), 3),
            "before_below_ten": sum(1 for q in ids if len(before_ranked[q]) < 10),
            "after_below_ten": sum(1 for q in ids if len(after_ranked[q]) < 10),
            "arm_positions_ungraded": ungraded_total,
        }

        convention_summary: dict[str, Any] = {}
        for convention in CONVENTIONS:
            per_gain: dict[str, Any] = {}
            for gain_name, gain in GAINS.items():
                depths: dict[str, Any] = {}
                for depth in DEPTHS:
                    before_values = [
                        score_by_convention(before_ranked[q], pool.get(q, []), depth, gain)[
                            convention
                        ]
                        for q in ids
                    ]
                    after_values = [
                        score_by_convention(after_ranked[q], pool.get(q, []), depth, gain)[
                            convention
                        ]
                        for q in ids
                    ]
                    intervals = _interval(after_values, before_values)
                    depths[str(depth)] = {
                        "before": round(statistics.fmean(before_values), 4),
                        "after": round(statistics.fmean(after_values), 4),
                        "n": len(ids),
                        **_round(intervals),
                    }
                per_gain[gain_name] = depths
            convention_summary[convention] = per_gain
        summary[language] = {
            "queries": len(ids),
            "conventions": convention_summary,
        }

        control_conventions: dict[str, Any] = {}
        for convention in CONVENTIONS:
            depths = {}
            for depth in DEPTHS:
                after_values = [
                    score_by_convention(after_ranked[q], pool.get(q, []), depth, exponential_gain)[
                        convention
                    ]
                    for q in ids
                ]
                shuffled_values = [
                    score_by_convention(
                        shuffled_ranked[q], pool.get(q, []), depth, exponential_gain
                    )[convention]
                    for q in ids
                ]
                intervals = _interval(after_values, shuffled_values)
                depths[str(depth)] = {
                    "after": round(statistics.fmean(after_values), 4),
                    "shuffled": round(statistics.fmean(shuffled_values), 4),
                    "n": len(ids),
                    **_round(intervals),
                }
            control_conventions[convention] = depths
        control[language] = control_conventions

    return {
        "_set": "free-stack-ndcg-v1",
        "_at": datetime.now(UTC).isoformat(),
        "_what": (
            "Ranking-sensitive nDCG@5/10/20 for the free academic stack's `before` and `after` "
            "arms on the 100 queries of §33.1 item 6, Arabic and English separately, with paired "
            "bootstrap intervals on the after-minus-before difference and a shuffled-order "
            "control for the `after` arm's fused order."
        ),
        "_source": {
            "raw": fingerprint(raw),
            "grades": fingerprint(grades_path),
            "relevant_at": RELEVANT_AT,
        },
        "_gain": {
            "primary": "2**rel - 1",
            "variant": "rel",
            "note": (
                "Both gains are reported for every number; a conclusion that depends on which is "
                "used is flagged in the investigation record rather than presented as a finding."
            ),
        },
        "_discount": "1 / log2(rank + 1), rank counted from 1 (the standard formulation)",
        "_depths": list(DEPTHS),
        "_bootstrap": {"resamples": BOOTSTRAP, "seed": BOOTSTRAP_SEED},
        "_conventions": dict(CONVENTIONS),
        "_ungraded_convention": (
            "A work with no stored grade, or a stored grade of -1, is read as zero gain and "
            "counted in `reach.arm_positions_ungraded`; the reader can then see how much of a "
            "number rests on missing evidence rather than a measured zero."
        ),
        "summary": summary,
        "control": control,
        "reach": reach,
        "per_query": per_query,
    }


def report(raw: Path, grades: Path, output: Path) -> int:
    """Compute the report and write it, returning the process exit code."""
    document = analyse(raw, grades)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(document["summary"], indent=2))  # noqa: T201 — this is a CLI
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("report", help="compute nDCG and write the report")
    run.add_argument("--raw", type=Path, default=RAW)
    run.add_argument("--grades", type=Path, default=GRADES)
    run.add_argument("--out", type=Path, default=OUTPUT)
    arguments = parser.parse_args(argv)
    return report(arguments.raw, arguments.grades, arguments.out)


if __name__ == "__main__":
    raise SystemExit(main())
