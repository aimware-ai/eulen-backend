"""The production-visible academic order, replayed from the committed campaign (§10.7).

**What this decides.** `candidate_ranking.rank`'s composition — fused relevance as the spine,
§10.7's credibility signals as a refinement of exact ties — makes the order a student sees a
function of the evidence a rung actually retrieved. That is what lets the order be *evaluated*
at all: this tool replays it from the campaign's recorded per-provider lists with the shipping
`plans.py`, and reports the metrics a topology decision is read against, per language, under
every possible refinement of a tie.

**The spine, exactly as production composes it.** `fusion.fuse` over the recorded per-provider
lists at the shipping weight (`plans.py`, every weight `1.0`), restricted to the providers the
language's plan selects. A provider absent from a record was not consulted on that query.

**The refinement, and why this tool reports a range.** Ties are groups of exactly-equal fused
scores; production orders them by `credibility.adjustment` — DOAJ membership, citation count,
recency. Those signals are not in the raw file (the harness recorded works, not their
`source_records`), so no replay can know which order production produced. What it *can* compute,
exactly, is the worst and best order over every tie group (sorted by the grade the work was
given) and report the envelope beside the deterministic identifier order `fuse` emits. A
conclusion that holds across the envelope holds under every refinement, including the shipping
one, which is the strongest statement this evidence supports.

**The decision rule, declared before the numbers.** A provider is removed from the plan only if,
in English: (1) removing it raises nDCG@10 `fixed_depth` under the reference order with a paired
interval excluding zero; (2) the change is still non-negative under the worst-case tie order;
and (3) precision@10 `fixed_depth` is not lowered under any tie order. Arabic is a veto — its
shipping order must be unchanged. `decide` applies that rule mechanically and records the
numbers that produced its verdict.

```
uv run --env-file .env python -m tools.free_stack_production report
```
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from eulen.knowledge.external.fusion import fuse
from tools import free_stack_plans_v1 as plans
from tools.free_stack_contribution import (
    ProviderRecord,
    graded_pool,
    load_grades,
    load_records,
    precision_fixed,
    precision_returned,
    relevance,
    to_candidate,
)
from tools.free_stack_ndcg import (
    BOOTSTRAP_SEED,
    exponential_gain,
    ndcg_fixed_depth,
    ndcg_returned_ideal,
)
from tools.free_stack_retrieval import load_queries
from tools.paper_retrieval_comparison import RELEVANT_AT, Work, paired
from tools.paths import REPOSITORY_ROOT, fingerprint

RAW: Final = REPOSITORY_ROOT / "eval/papers/free-stack-raw-v1.jsonl"
GRADES: Final = REPOSITORY_ROOT / "eval/papers/free-stack-grades-v1.jsonl"
OUTPUT: Final = REPOSITORY_ROOT / "eval/launch/free_stack_production.json"

DEPTH: Final = 10
"""The production rung's own depth, and the depth the decision is read at."""

DEPTHS: Final[tuple[int, ...]] = (5, 10, 20)
LANGUAGES: Final[tuple[str, ...]] = ("en", "ar")

CAMPAIGN_PROVIDERS: Final[tuple[str, ...]] = (
    "openalex",
    "doaj",
    "pubmed",
    "crossref",
    "arxiv",
    "springer",
)
"""Every provider the campaign asked, in the plan table's order.

The *participation* question is the plan's, and this tool reports it as two blocks: the shipping
plan's own order, and the campaign set's — the latter so a provider the plan does not consult can
still have its contribution measured. Both compose at the shipping weight value, `1.0`."""

TIE_ORDERS: Final[tuple[str, ...]] = ("identifier", "best_case", "worst_case")
"""The three within-tie orders every metric is reported under.

`identifier` is the reference — `fuse`'s own order, score descending then canonical identifier
ascending. `best_case` and `worst_case` sort each exactly-equal-score group by the grade the
work was given, which bounds what *any* refinement of ties can do — including the shipping one,
whose signals this evidence does not carry."""

INTERVAL_METRICS: Final[tuple[str, ...]] = ("ndcg_at_10_fixed", "precision_at_10_fixed")
"""The metrics the leave-one-out carries paired intervals for — the two the rule reads."""

DECISION_RULE: Final = (
    "removal must raise nDCG@10 fixed_depth with a paired interval excluding zero, hold "
    "non-negative under the worst-case tie order, and not lower precision@10 fixed_depth "
    "under any tie order"
)
"""The removal rule, stated once so the verdict and the record cite the same sentence."""


def now() -> datetime:
    """The clock every record this tool writes is stamped with.

    One seam rather than a call at each field, so a reproduction test can hold time still and
    compare a regenerated record with the committed one byte for byte.
    """
    return datetime.now(UTC)


def plan_weights(language: str) -> dict[str, float]:
    """The shipping plan's weights for a language — participation and preference in one map."""
    return {
        policy.provider: policy.weight
        for policy in plans.select(
            language, available=frozenset(CAMPAIGN_PROVIDERS), translated=False
        )
    }


def fused_pairs(
    ranked: Mapping[str, Sequence[Work]], weights: Mapping[str, float]
) -> tuple[tuple[str, float], ...]:
    """One query's fused order, as `(canonical key, fused score)` pairs.

    Through the production `fusion.fuse`, so the arithmetic this measures is the arithmetic
    production runs and not a stand-in for it.
    """
    candidates = {
        name: tuple(to_candidate(work) for work in works) for name, works in ranked.items()
    }
    return tuple(
        (candidate.canonical_id, candidate.score) for candidate in fuse(candidates, weights=weights)
    )


def orders_for(
    records: Sequence[ProviderRecord], providers: Sequence[str], weights: Mapping[str, float]
) -> dict[str, tuple[tuple[str, float], ...]]:
    """The fused pairs per query for one provider set — the shipping set, or a leave-one-out."""
    wanted = set(providers)
    return {
        record.query_id: fused_pairs(
            {name: works for name, works in record.per_provider.items() if name in wanted}, weights
        )
        for record in records
    }


def ordered_keys(
    pairs: Sequence[tuple[str, float]],
    grades: Mapping[tuple[str, str], int],
    query_id: str,
    *,
    rule: str,
) -> tuple[str, ...]:
    """The fused pairs in one within-tie order.

    Ties are *exactly* equal fused scores. The score is a sum of `w / (K + rank)` terms, so a
    pair whose rank profiles differ only in the order the terms were accumulated can differ in
    the last bit of the float; such a pair counts as separated here, exactly as production's
    own comparison treats it.

    The case orders read the stored grades, deliberately: they are an *envelope* over the
    refinement, not a ranking this tool proposes — the point is to know how much of any metric
    a tie-break rule can move without knowing which rule ran.
    """
    if rule == "identifier":
        return tuple(key for key, _ in pairs)
    if rule not in ("best_case", "worst_case"):
        raise ValueError(f"unknown tie order {rule!r}")
    best_first = rule == "best_case"
    ordered: list[str] = []
    for group in _tie_groups(pairs):
        ordered.extend(
            sorted(
                group,
                key=lambda key: grades.get((query_id, key), -1),
                reverse=best_first,
            )
        )
    return tuple(ordered)


def _tie_groups(pairs: Sequence[tuple[str, float]]) -> list[list[str]]:
    """`pairs`' keys, grouped where the fused score is exactly equal, in score order."""
    groups: list[list[str]] = []
    previous: float | None = None
    for key, score in pairs:
        if previous is None or score != previous:
            groups.append([])
            previous = score
        groups[-1].append(key)
    return groups


def metrics_for(
    order: Sequence[str],
    grades: Mapping[tuple[str, str], int],
    pool: Sequence[int],
    query_id: str,
) -> dict[str, float]:
    """Every metric this tool reports, for one query's order."""
    values = relevance(order, grades, query_id)
    measured: dict[str, float] = {
        "precision_at_10_fixed": precision_fixed(values),
        "precision_at_10_returned": precision_returned(values),
        "relevant_at_10": float(sum(1 for value in values[:DEPTH] if value >= RELEVANT_AT)),
    }
    for depth in DEPTHS:
        measured[f"ndcg_at_{depth}_fixed"] = ndcg_fixed_depth(
            values[:depth], pool, depth, exponential_gain
        )
        measured[f"ndcg_at_{depth}_returned_ideal"] = ndcg_returned_ideal(
            values[:depth], depth, exponential_gain
        )
    return measured


def _measure(
    records: Sequence[ProviderRecord],
    grades: Mapping[tuple[str, str], int],
    weights: Mapping[str, float],
    providers: Sequence[str],
) -> dict[str, Any]:
    """One provider set's order over a language: metrics per tie order, and what surfaced."""
    orders = orders_for(records, providers, weights)
    measured: dict[str, Any] = {}
    for rule in TIE_ORDERS:
        series: dict[str, list[float]] = {}
        surfaced: set[str] = set()
        lengths: list[float] = []
        for record in sorted(records, key=lambda row: row.query_id):
            query_id = record.query_id
            pairs = orders[query_id]
            lengths.append(float(len(pairs)))
            keys = ordered_keys(pairs, grades, query_id, rule=rule)
            measured_here = metrics_for(keys, grades, graded_pool(grades, query_id), query_id)
            for name, value in measured_here.items():
                series.setdefault(name, []).append(value)
            surfaced.update(
                key for key in keys[:DEPTH] if (grades.get((query_id, key)) or -1) >= RELEVANT_AT
            )
        measured[rule] = {
            **{name: round(statistics.fmean(values), 4) for name, values in sorted(series.items())},
            "mean_returned": round(statistics.fmean(lengths), 3),
            "surfaced_relevant_union": len(surfaced),
        }
    measured["queries"] = len(records)
    return measured


def _leave_one_out(
    records: Sequence[ProviderRecord],
    grades: Mapping[tuple[str, str], int],
    weights: Mapping[str, float],
    providers: Sequence[str],
) -> dict[str, Any]:
    """Each provider's marginal contribution to the campaign set's order, per tie order."""
    full = orders_for(records, providers, weights)
    blocked: dict[str, Any] = {}
    for provider in providers:
        without = orders_for(records, [name for name in providers if name != provider], weights)
        changed = sum(
            1
            for record in records
            if ordered_keys(full[record.query_id], grades, record.query_id, rule="identifier")
            != ordered_keys(without[record.query_id], grades, record.query_id, rule="identifier")
        )
        rules: dict[str, Any] = {}
        for rule in TIE_ORDERS:
            series: dict[str, list[float]] = {}
            series_without: dict[str, list[float]] = {}
            for record in sorted(records, key=lambda row: row.query_id):
                query_id = record.query_id
                pool = graded_pool(grades, query_id)
                full_keys = ordered_keys(full[query_id], grades, query_id, rule=rule)
                without_keys = ordered_keys(without[query_id], grades, query_id, rule=rule)
                for name, value in metrics_for(full_keys, grades, pool, query_id).items():
                    series.setdefault(name, []).append(value)
                for name, value in metrics_for(without_keys, grades, pool, query_id).items():
                    series_without.setdefault(name, []).append(value)
            entry: dict[str, Any] = {}
            for name, values in sorted(series.items()):
                result: dict[str, float] = {
                    "full": round(statistics.fmean(values), 4),
                    "without": round(statistics.fmean(series_without[name]), 4),
                }
                if name in INTERVAL_METRICS:
                    interval = paired(series_without[name], values, random.Random(BOOTSTRAP_SEED))
                    result.update(
                        {
                            "difference": round(interval["difference"], 4),
                            "low": round(interval["low"], 4),
                            "high": round(interval["high"], 4),
                        }
                    )
                else:
                    result["difference"] = round(
                        statistics.fmean(series_without[name]) - statistics.fmean(values), 4
                    )
                entry[name] = result
            rules[rule] = entry
        blocked[provider] = {
            "queries": len(records),
            "queries_whose_order_changed": changed,
            "metrics": rules,
        }
    return blocked


def decide(block: Mapping[str, Any]) -> dict[str, Any]:
    """The pre-declared removal rule, applied mechanically to one provider's leave-one-out.

    A verdict of `remove from the plan` requires all three clauses of the module docstring's rule
    to hold; anything else is `keep in the plan`, and the numbers that produced either verdict
    travel with it.
    """
    identifier = block["metrics"]["identifier"]["ndcg_at_10_fixed"]
    worst = block["metrics"]["worst_case"]["ndcg_at_10_fixed"]
    precision_anywhere = min(
        block["metrics"][rule]["precision_at_10_fixed"]["difference"] for rule in TIE_ORDERS
    )
    remove = (
        identifier["difference"] > 0.0
        and identifier["low"] > 0.0
        and worst["difference"] >= 0.0
        and precision_anywhere >= 0.0
    )
    return {
        "verdict": "remove from the plan" if remove else "keep in the plan",
        "rule": DECISION_RULE,
        "ndcg_at_10_fixed": identifier,
        "ndcg_at_10_fixed_worst_case": worst,
        "precision_at_10_fixed_worst_case": block["metrics"]["worst_case"]["precision_at_10_fixed"],
    }


def _per_discipline(
    records: Sequence[ProviderRecord],
    grades: Mapping[tuple[str, str], int],
    weights: Mapping[str, float],
    providers: Sequence[str],
    without: Sequence[str],
    disciplines: Mapping[str, str],
) -> dict[str, Any]:
    """The removal's nDCG@10 change, split by the discipline the query came from.

    The mechanism a topic-restricted provider is hypothesised to have — helpful where its corpus
    lives, harmful everywhere else — is visible here or it is not; the aggregate decision does
    not depend on this table, but a re-entry decision would.
    """
    full = orders_for(records, providers, weights)
    reduced = orders_for(records, without, weights)
    by_discipline: dict[str, list[float]] = {}
    for record in sorted(records, key=lambda row: row.query_id):
        query_id = record.query_id
        pool = graded_pool(grades, query_id)
        full_keys = ordered_keys(full[query_id], grades, query_id, rule="identifier")
        reduced_keys = ordered_keys(reduced[query_id], grades, query_id, rule="identifier")
        with_value = metrics_for(full_keys, grades, pool, query_id)["ndcg_at_10_fixed"]
        without_value = metrics_for(reduced_keys, grades, pool, query_id)["ndcg_at_10_fixed"]
        by_discipline.setdefault(disciplines.get(query_id, "unknown"), []).append(
            without_value - with_value
        )
    return {
        discipline: {
            "queries": len(values),
            "difference_without_minus_with": round(statistics.fmean(values), 4),
        }
        for discipline, values in sorted(by_discipline.items())
    }


def analyse(raw: Path, grades_path: Path) -> dict[str, Any]:
    """The whole computation, from the two evidence files to the report document."""
    records = [record for record in load_records(raw) if record.arm == "after"]
    grades = load_grades(grades_path)
    disciplines = {str(row["id"]): str(row["discipline"]) for row in load_queries(0)}

    by_language: dict[str, list[ProviderRecord]] = {}
    for record in records:
        by_language.setdefault(record.language, []).append(record)

    campaign_weights = dict.fromkeys(CAMPAIGN_PROVIDERS, 1.0)
    orders: dict[str, Any] = {}
    for language in LANGUAGES:
        language_records = by_language.get(language, [])
        if not language_records:
            continue
        shipping = plan_weights(language)
        leave_one_out = _leave_one_out(
            language_records, grades, campaign_weights, CAMPAIGN_PROVIDERS
        )
        block: dict[str, Any] = {
            "shipping": _measure(language_records, grades, shipping, tuple(shipping)),
            "campaign": _measure(language_records, grades, campaign_weights, CAMPAIGN_PROVIDERS),
            "leave_one_out": leave_one_out,
            "decisions": {
                provider: decide(leave_one_out[provider])
                for provider in CAMPAIGN_PROVIDERS
                if provider in leave_one_out
            },
        }
        if any("pubmed" in record.per_provider for record in language_records):
            block["pubmed_per_discipline"] = _per_discipline(
                language_records,
                grades,
                campaign_weights,
                CAMPAIGN_PROVIDERS,
                [name for name in CAMPAIGN_PROVIDERS if name != "pubmed"],
                disciplines,
            )
        orders[language] = block

    return {
        "_set": "free-stack-production-v1",
        "_at": now().isoformat(),
        "_what": (
            "The production-visible academic order under the shipping plan, replayed from the "
            "committed campaign: fused relevance as the spine, every within-tie refinement "
            "bounded, per language, with each provider's leave-one-out and the mechanical "
            "verdict of the pre-declared removal rule."
        ),
        "_source": {"raw": fingerprint(raw), "grades": fingerprint(grades_path)},
        "_method": {
            "spine": (
                "`fusion.fuse` over the recorded per-provider lists at the shipping weight "
                "(`plans.py`, every weight 1.0). The shipping block is restricted to the "
                "providers the language's plan selects; the campaign block composes all six "
                "recorded providers at the same weight so a provider the plan excludes can "
                "still be attributed."
            ),
            "refinement": (
                "Production orders exactly-equal fused scores by `credibility.adjustment` "
                "(DOAJ membership, log-scaled citations, recency). Those signals are not in the "
                "raw file, so the tool reports the identifier-order reference beside the worst "
                "and best order over every tie group — an envelope that holds for every "
                "possible refinement, including the shipping one."
            ),
            "tie_orders": {
                "identifier": "fuse's own order: fused score descending, canonical id ascending",
                "best_case": "each exactly-equal group ordered by stored grade descending",
                "worst_case": "each exactly-equal group ordered by stored grade ascending",
            },
            "shipping_plan": {language: plan_weights(language) for language in LANGUAGES},
            "decision_rule": DECISION_RULE,
        },
        "_bootstrap": {"resamples": 10_000, "seed": BOOTSTRAP_SEED},
        "orders": orders,
    }


def report(raw: Path, grades: Path, output: Path) -> int:
    """Compute the production-order record and write it, returning the process exit code."""
    document = analyse(raw, grades)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for language, block in document["orders"].items():
        shipping = block["shipping"]["identifier"]
        print(  # noqa: T201 — this is a CLI
            f"{language}: nDCG@10 {shipping['ndcg_at_10_fixed']:.4f} "
            f"P@10 {shipping['precision_at_10_fixed']:.4f} "
            f"returned {shipping['mean_returned']}"
        )
    print(  # noqa: T201 — this is a CLI
        json.dumps(
            {language: block["decisions"] for language, block in document["orders"].items()},
            indent=2,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("report", help="compute the production order and write the record")
    run.add_argument("--raw", type=Path, default=RAW)
    run.add_argument("--grades", type=Path, default=GRADES)
    run.add_argument("--out", type=Path, default=OUTPUT)
    arguments = parser.parse_args(argv)
    return report(arguments.raw, arguments.grades, arguments.out)


if __name__ == "__main__":
    raise SystemExit(main())
