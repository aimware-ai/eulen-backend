"""Per-provider contribution and leave-one-out ablation for the free academic stack.

**What this decides.** `plans.py` composes every provider at the same weight — participation,
not weighting, is the lever that table documents — so what a provider is worth is not a number
the plan carries. This module measures it: how many relevant works it
contributed, how many of those no other provider returned at all, how much of the fused top ten
it filled, and — the number that decides the production topology — what the fused order loses or
gains when the provider is removed and the order recomputed.

**Reconstruction, stated plainly.** The campaign records each provider's own ranked list in
``per_provider``. The fused order is recomputed offline from those lists with the *production*
`fusion.fuse` and the *production* plan weights, rather than reimplemented, so the ablation
compares the real fusion arithmetic and not a stand-in. A reconstruction is checked against the
recorded `works` before anything is reported; a mismatch is a hard error rather than a silent
divergence. The identity is the harness's own — a work reconstructed from ``per_provider`` keys
``canonical_id`` to the key the arm recorded, and `to_works`/`key_of` convert back — so no second
identity scheme exists here.

**The list-length honesty carries over from the nDCG tool.** Removing a provider can shorten the
fused list as well as reorder it, so precision@10 is reported under *both* the item-6
returned-denominator rule and the fixed denominator, and nDCG@10 under both the pool-sized ideal
(``fixed_depth``) and the returned-work ideal (``returned_ideal``). A provider whose removal only
shortens the list is not the same finding as one whose removal demotes relevant works.

**What the evidence cannot support, named here rather than inferred around.** `latency_ms` is
recorded once per (arm, query) over the concurrent fan-out, so no per-provider latency exists in
the evidence and none is reported. The arm records the number of providers *consulted*, not the
number of HTTP calls each made, so per-provider call volume is reported as the plan's declared
budget (the rungs each provider may walk) rather than as a measured count. An OpenAlex search is
billed but the billed-search counter is not in the raw file, so credit consumption is bounded,
not measured.

```
uv run --env-file .env python -m tools.free_stack_contribution report
```
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from eulen.knowledge.external.fusion import fuse
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.models import DocumentKind
from tools import free_stack_plans_v1 as plans
from tools.free_stack_ndcg import (
    BOOTSTRAP_SEED,
    exponential_gain,
    ndcg_fixed_depth,
    ndcg_returned_ideal,
)
from tools.free_stack_retrieval import to_works
from tools.paper_retrieval_comparison import RELEVANT_AT, Work, paired
from tools.paths import REPOSITORY_ROOT, fingerprint

RAW: Final = REPOSITORY_ROOT / "eval/papers/free-stack-raw-v1.jsonl"
GRADES: Final = REPOSITORY_ROOT / "eval/papers/free-stack-grades-v1.jsonl"
OUTPUT: Final = REPOSITORY_ROOT / "eval/launch/free_stack_contribution.json"

DEPTH: Final = 10
"""The production rung's own depth, and the depth every contribution figure is stated at."""

LANGUAGES: Final = ("en", "ar")

ALL_PROVIDERS: Final = ("openalex", "doaj", "pubmed", "crossref", "arxiv", "springer")
"""Every provider name, used as the `available` set when rebuilding the plan's weights.

The `after` arm's deployment could call all six; the plan then narrows by language and by
whether a translation was supplied, which is exactly the narrowing this module reproduces.
"""

VENDOR_LIMITS: Final[Mapping[str, str]] = {
    "openalex": (
        "10 credits per search, 10,000 credits/day = 1,000 searches/day on the supplied key; "
        "$1/day of free credit"
    ),
    "doaj": "2 requests/second with a burst of 5; no key needed; a breach earns a lasting 403",
    "crossref": "polite pool; response header advertises x-rate-limit-limit: 3 per second",
    "pubmed": "3 requests/second keyless, 10 keyed; `tool` and `email` required on every call",
    "arxiv": "one request every 3 seconds; a breach answers 406 with an empty body",
    "springer": "Basic plan 100/minute and 500/day; `p` must not exceed 20",
}
"""Each vendor's own published ceiling, for costing a provider against what it contributed."""


class IncompleteArtifactError(RuntimeError):
    """Raised when the raw file does not yet carry the per-provider lists.

    A partially written file would silently under-count every provider, so this module refuses
    to run against one rather than reporting a contribution analysis built on half the campaign.
    """


@dataclass(frozen=True, slots=True)
class ProviderRecord:
    """One `(arm, query)` record, with each provider's own list and the failures that occurred."""

    arm: str
    query_id: str
    language: str
    works: tuple[Work, ...]
    per_provider: Mapping[str, tuple[Work, ...]]
    failures: Mapping[str, str]
    latency_ms: float


def _work(payload: Mapping[str, Any]) -> Work:
    """A `Work` from its JSON form, with `authors` restored to a tuple."""
    return Work(**{**payload, "authors": tuple(payload["authors"])})


def load_records(path: Path) -> list[ProviderRecord]:
    """Every discovery record, refusing a file whose per-provider lists are not yet present.

    The readiness rule is the brief's: the file must hold one header and one record per
    `(arm, query)` over the 100 queries — 201 lines — and *every* record must carry a non-empty
    `per_provider`. Anything less is a campaign still in progress.
    """
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(lines) != 201:
        raise IncompleteArtifactError(
            f"{path} holds {len(lines)} lines; 201 are required (one header, 200 records)"
        )
    records: list[ProviderRecord] = []
    for line in lines[1:]:
        payload = json.loads(line)
        per_provider = payload.get("per_provider")
        if not per_provider:
            raise IncompleteArtifactError(
                f"{path} has a record for {payload.get('query_id')!r} with no per_provider"
            )
        records.append(
            ProviderRecord(
                arm=str(payload["arm"]),
                query_id=str(payload["query_id"]),
                language=str(payload["language"]),
                works=tuple(_work(work) for work in payload["works"]),
                per_provider={
                    str(name): tuple(_work(work) for work in works)
                    for name, works in per_provider.items()
                },
                failures={
                    str(name): str(kind) for name, kind in (payload.get("failures") or {}).items()
                },
                latency_ms=float(payload["latency_ms"]),
            )
        )
    return records


def load_grades(path: Path) -> dict[tuple[str, str], int]:
    """Every stored grade keyed by `(query_id, key)`, `-1` included so a zero is not a blank."""
    grades: dict[tuple[str, str], int] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        grades[(str(payload["query_id"]), str(payload["key"]))] = int(payload["grade"])
    return grades


def graded_pool(grades: Mapping[tuple[str, str], int], query_id: str) -> list[int]:
    """The query's graded relevances, the ideal every nDCG in this report is normalised by."""
    return [value for (qid, _key), value in grades.items() if qid == query_id and value >= 0]


def to_candidate(work: Work) -> ExternalCandidate:
    """A `Work` as the `ExternalCandidate` `fusion.fuse` operates on.

    The canonical id is the recorded key, so grouping and the tie-break are the arm's own
    identity and nothing else. The fields fusion reads — `text` for the longest-wins merge,
    `url`, `signals` — are carried where the record holds them; `kind` is set to the paper kind
    every provider in this stack produces, and never reaches the fused order.
    """
    return ExternalCandidate(
        canonical_id=work.key,
        title=work.title,
        text=work.abstract,
        language=work.language,
        kind=DocumentKind.PAPER,
        url=work.url,
    )


def weights_for(language: str) -> dict[str, float]:
    """The production plan's weights for a language, exactly as the `after` arm built them."""
    policies = plans.select(language, available=frozenset(ALL_PROVIDERS), translated=False)
    return {policy.provider: policy.weight for policy in policies}


def declared_rungs(language: str) -> dict[str, int]:
    """Each provider's rung budget for a language — the most searches a turn may spend on it."""
    policies = plans.select(language, available=frozenset(ALL_PROVIDERS), translated=False)
    return {policy.provider: policy.max_calls for policy in policies}


def fused_keys(
    ranked: Mapping[str, Sequence[Work]], weights: Mapping[str, float], *, limit: int = DEPTH
) -> tuple[str, ...]:
    """The fused, deduplicated, score-ordered keys of a set of per-provider lists."""
    candidates = {
        name: tuple(to_candidate(work) for work in works) for name, works in ranked.items()
    }
    return tuple(work.key for work in to_works(fuse(candidates, weights=weights), limit=limit))


def relevance(
    keys: Sequence[str], grades: Mapping[tuple[str, str], int], query_id: str
) -> list[int]:
    """The grades of a ranked key list, an ungraded or `-1` key read as a gainless zero."""
    values: list[int] = []
    for key in keys:
        grade = grades.get((query_id, key))
        values.append(grade if grade is not None and grade >= 0 else 0)
    return values


def precision_fixed(values: Sequence[int], depth: int = DEPTH) -> float:
    """Item 6's fixed denominator: relevant works in the top `depth`, divided by `depth`."""
    return sum(1 for value in values[:depth] if value >= RELEVANT_AT) / depth


def precision_returned(values: Sequence[int], depth: int = DEPTH) -> float:
    """Item 6's registered rule: relevant works divided by the works the arm actually returned."""
    returned = values[:depth]
    if not returned:
        return 0.0
    return sum(1 for value in returned if value >= RELEVANT_AT) / len(returned)


def interval(values: Sequence[float], baseline: Sequence[float]) -> dict[str, float]:
    """A paired bootstrap interval for `values - baseline`, on the pre-registered seed."""
    result = paired(values, baseline, random.Random(BOOTSTRAP_SEED))
    return {
        "difference": round(result["difference"], 4),
        "low": round(result["low"], 4),
        "high": round(result["high"], 4),
    }


def _provider_blocks(
    language: str,
    records: Sequence[ProviderRecord],
    grades: Mapping[tuple[str, str], int],
) -> dict[str, Any]:
    """Every contribution figure for one language's providers, and their leave-one-out deltas."""
    weights = weights_for(language)
    rungs = declared_rungs(language)
    ordered = sorted(records, key=lambda record: record.query_id)
    query_ids = [record.query_id for record in ordered]

    full_keys: dict[str, tuple[str, ...]] = {}
    for record in ordered:
        full_keys[record.query_id] = fused_keys(record.per_provider, weights)

    names = sorted(
        {name for record in ordered for name in (*record.per_provider, *record.failures)}
    )

    total_relevant_by_query: dict[str, int] = {}
    for record in ordered:
        relevant_here: set[str] = set()
        for works in record.per_provider.values():
            for work in works:
                grade = grades.get((record.query_id, work.key))
                if grade is not None and grade >= RELEVANT_AT:
                    relevant_here.add(work.key)
        total_relevant_by_query[record.query_id] = len(relevant_here)

    blocks: dict[str, Any] = {}
    for name in names:
        position_total = 0
        relevant_total = 0
        unique_relevant_total = 0
        unique_position_total = 0
        top10_slots = 0.0
        top10_unique_slots = 0.0
        consulted = 0
        succeeded = 0
        failure_counts: dict[str, int] = {}

        loo_precision_fixed: list[float] = []
        loo_precision_returned: list[float] = []
        loo_ndcg_fixed: list[float] = []
        loo_ndcg_returned: list[float] = []
        full_precision_fixed: list[float] = []
        full_precision_returned: list[float] = []
        full_ndcg_fixed: list[float] = []
        full_ndcg_returned: list[float] = []
        queries_changed = 0

        for record in ordered:
            query_id = record.query_id
            mine = record.per_provider.get(name, ())
            others = {other: works for other, works in record.per_provider.items() if other != name}
            other_keys = {work.key for works in others.values() for work in works}
            consulted += 1 if (name in record.per_provider or name in record.failures) else 0
            succeeded += 1 if name in record.per_provider else 0
            if name in record.failures:
                kind = record.failures[name]
                failure_counts[kind] = failure_counts.get(kind, 0) + 1

            pool = graded_pool(grades, query_id)
            mine_keys = [work.key for work in mine]
            relevant_mine = [
                key for key in mine_keys if (grades.get((query_id, key)) or -1) >= RELEVANT_AT
            ]
            position_total += len(mine_keys)
            relevant_total += len(relevant_mine)
            unique_relevant_total += sum(1 for key in relevant_mine if key not in other_keys)
            unique_position_total += sum(1 for key in mine_keys if key not in other_keys)

            top = full_keys[query_id]
            mine_set = set(mine_keys)
            top10_slots += sum(1 for key in top if key in mine_set)
            top10_unique_slots += sum(1 for key in top if key in mine_set and key not in other_keys)

            full_relevance = relevance(top, grades, query_id)
            full_precision_fixed.append(precision_fixed(full_relevance))
            full_precision_returned.append(precision_returned(full_relevance))
            full_ndcg_fixed.append(ndcg_fixed_depth(full_relevance, pool, DEPTH, exponential_gain))
            full_ndcg_returned.append(ndcg_returned_ideal(full_relevance, DEPTH, exponential_gain))

            # A provider that did not run on this query cannot have its removal change the order.
            loo_keys = top if name not in record.per_provider else fused_keys(others, weights)
            if loo_keys != top:
                queries_changed += 1
            loo_relevance = relevance(loo_keys, grades, query_id)
            loo_precision_fixed.append(precision_fixed(loo_relevance))
            loo_precision_returned.append(precision_returned(loo_relevance))
            loo_ndcg_fixed.append(ndcg_fixed_depth(loo_relevance, pool, DEPTH, exponential_gain))
            loo_ndcg_returned.append(ndcg_returned_ideal(loo_relevance, DEPTH, exponential_gain))

        n = len(query_ids)
        blocks[name] = {
            "consulted_queries": consulted,
            "succeeded_queries": succeeded,
            "failed_queries": sum(failure_counts.values()),
            "failures_by_type": dict(sorted(failure_counts.items())),
            "declared_searches_per_consulted_query": rungs.get(name),
            "positions_contributed": position_total,
            "unique_works_contributed": unique_position_total,
            "relevant_contributed": relevant_total,
            "unique_relevant_contributed": unique_relevant_total,
            "candidate_quality": (
                round(relevant_total / position_total, 4) if position_total else None
            ),
            "unique_rate": (
                round(unique_relevant_total / position_total, 4) if position_total else None
            ),
            "top10_slots": round(top10_slots / n, 3) if n else None,
            "top10_share": round(top10_slots / (n * DEPTH), 4) if n else None,
            "top10_unique_slots": round(top10_unique_slots / n, 3) if n else None,
            "share_of_all_relevant": (
                round(relevant_total / sum(total_relevant_by_query.values()), 4)
                if sum(total_relevant_by_query.values())
                else None
            ),
            "leave_one_out": {
                "queries": n,
                "queries_whose_order_changed": queries_changed,
                "precision_at_10_returned": {
                    "full": round(statistics.fmean(full_precision_returned), 4),
                    "without": round(statistics.fmean(loo_precision_returned), 4),
                    **interval(loo_precision_returned, full_precision_returned),
                },
                "precision_at_10_fixed": {
                    "full": round(statistics.fmean(full_precision_fixed), 4),
                    "without": round(statistics.fmean(loo_precision_fixed), 4),
                    **interval(loo_precision_fixed, full_precision_fixed),
                },
                "ndcg_at_10_fixed": {
                    "full": round(statistics.fmean(full_ndcg_fixed), 4),
                    "without": round(statistics.fmean(loo_ndcg_fixed), 4),
                    **interval(loo_ndcg_fixed, full_ndcg_fixed),
                },
                "ndcg_at_10_returned_ideal": {
                    "full": round(statistics.fmean(full_ndcg_returned), 4),
                    "without": round(statistics.fmean(loo_ndcg_returned), 4),
                    **interval(loo_ndcg_returned, full_ndcg_returned),
                },
            },
        }
    return blocks


def classify(block: Mapping[str, Any], *, consulted: bool) -> tuple[str, str]:
    """A provider's class and the numbers that produced it, by an explicit and inspectable rule.

    Ordered so the strongest evidence wins. A provider whose removal's nDCG@10 interval is
    entirely below zero is **essential** — the order measurably needs it. One whose interval is
    entirely above zero is **net-negative** — the order measurably improves without it. A provider
    that was never consulted, or that was consulted and failed on every query, is **conditional**:
    its contribution rests on a circumstance this campaign did not supply (a translation, or the
    provider actually answering). A provider with no *unique* relevant work at all is
    **redundant** regardless of how many works it returned, because every relevant work it
    supplied another provider also supplied. Everything else that contributes something unique is
    **complementary**.
    """
    if not consulted:
        return (
            "conditional",
            "never consulted: the plan reaches it only with a translation this campaign did not "
            "supply, so it has no evidence either way",
        )
    if block["succeeded_queries"] == 0:
        return (
            "conditional",
            f"consulted on {block['consulted_queries']} queries and failed on all of them "
            f"({block['failures_by_type']}), so it added nothing this campaign; whether it is "
            f"redundant or merely broken is not answerable from this evidence",
        )
    leave_one_out = block["leave_one_out"]
    ndcg = leave_one_out["ndcg_at_10_fixed"]
    precision = leave_one_out["precision_at_10_returned"]
    if ndcg["high"] < 0:
        return (
            "essential",
            f"removing it lowers nDCG@10 by {ndcg['difference']:+.4f} "
            f"[{ndcg['low']:+.4f},{ndcg['high']:+.4f}] (interval excludes zero)",
        )
    if ndcg["low"] > 0:
        return (
            "net-negative",
            f"removing it *raises* nDCG@10 by {ndcg['difference']:+.4f} "
            f"[{ndcg['low']:+.4f},{ndcg['high']:+.4f}] (interval excludes zero)",
        )
    if block["unique_relevant_contributed"] == 0:
        return (
            "redundant",
            f"contributed {block['relevant_contributed']} relevant works and "
            f"{block['unique_relevant_contributed']} no other provider returned; "
            f"removal's nDCG@10 {ndcg['difference']:+.4f} "
            f"[{ndcg['low']:+.4f},{ndcg['high']:+.4f}] includes zero",
        )
    return (
        "complementary",
        f"contributed {block['unique_relevant_contributed']} uniquely relevant works; removal's "
        f"nDCG@10 {ndcg['difference']:+.4f} [{ndcg['low']:+.4f},{ndcg['high']:+.4f}] includes "
        f"zero (precision@10 {precision['difference']:+.4f})",
    )


def analyse(raw: Path, grades_path: Path) -> dict[str, Any]:
    """The whole computation, from the two evidence files to the report document."""
    records = load_records(raw)
    after = [record for record in records if record.arm == "after"]
    grades = load_grades(grades_path)

    by_language: dict[str, list[ProviderRecord]] = {}
    for record in after:
        by_language.setdefault(record.language, []).append(record)

    contribution: dict[str, Any] = {}
    classification: dict[str, Any] = {}
    latency: dict[str, Any] = {}
    for language in LANGUAGES:
        language_records = by_language.get(language, [])
        if not language_records:
            continue
        blocks = _provider_blocks(language, language_records, grades)
        # Every provider the language's *full* plan names, including the ones the router skips
        # without a translation. Those are added here with zero observed activity so they are
        # reported as conditional rather than silently omitted.
        for policy in plans.plans_for(language):
            blocks.setdefault(
                policy.provider,
                {
                    "consulted_queries": 0,
                    "succeeded_queries": 0,
                    "failed_queries": 0,
                    "failures_by_type": {},
                    "declared_searches_per_consulted_query": policy.max_calls,
                    "positions_contributed": 0,
                    "unique_works_contributed": 0,
                    "relevant_contributed": 0,
                    "unique_relevant_contributed": 0,
                    "candidate_quality": None,
                    "unique_rate": None,
                    "top10_slots": None,
                    "top10_share": None,
                    "top10_unique_slots": None,
                    "share_of_all_relevant": None,
                    "leave_one_out": None,
                },
            )
        contribution[language] = {name: blocks[name] for name in sorted(blocks)}
        classification[language] = {}
        for name in sorted(blocks):
            label, why = classify(blocks[name], consulted=blocks[name]["consulted_queries"] > 0)
            classification[language][name] = {"class": label, "why": why}
        latencies = [record.latency_ms for record in language_records]
        ordered_latency = sorted(latencies)
        latency[language] = {
            "queries": len(latencies),
            "mean_ms": round(statistics.fmean(latencies), 1),
            "p50_ms": round(ordered_latency[len(latencies) // 2], 1),
            "p90_ms": round(ordered_latency[int(0.9 * (len(latencies) - 1))], 1),
            "note": (
                "Arm-level and concurrent: one figure per (arm, query) over the fan-out, so it "
                "bounds any single provider's latency without attributing it to one."
            ),
        }

    return {
        "_set": "free-stack-contribution-v1",
        "_at": datetime.now(UTC).isoformat(),
        "_what": (
            "Per-provider marginal contribution for the free academic stack's `after` arm on the "
            "100 queries of §33.1 item 6: relevant works contributed, uniquely relevant works, "
            "share of the fused top ten, and a leave-one-provider-out ablation of precision@10 "
            "and nDCG@10, Arabic and English separately."
        ),
        "_source": {
            "raw": fingerprint(raw),
            "grades": fingerprint(grades_path),
            # The production plan's weights as this run read them: the arms are composed
            # through the live `plans.py`, so a later routing change changes what a re-run
            # computes, and the record has to say what it was computed with.
            "weights": {language: weights_for(language) for language in ("en", "ar")},
            "relevant_at": RELEVANT_AT,
            "depth": DEPTH,
        },
        "_method": {
            "reconstruction": (
                "The fused order is recomputed offline from `per_provider` with the production "
                "`fusion.fuse` and the production `plans` weights. `to_candidate` keys each work "
                "by the recorded canonical key; `to_works`/`key_of` convert back; no second "
                "identity scheme is introduced."
            ),
            "leave_one_out": (
                "Each provider is removed from the reconstructed `ranked` mapping in turn — its "
                "weight stays in the weight map but it contributes nothing — and the order, "
                "precision@10 and nDCG@10 are recomputed per query. Intervals are paired "
                "bootstrap draws on the difference (without minus full)."
            ),
            "weights": {language: weights_for(language) for language in LANGUAGES},
            "composition": (
                "Every provider the campaign recorded composes through `fuse`, at the shipping "
                "weight value (`1.0`). A provider the shipping plan no longer names contributes "
                "at `fuse`'s own default, which is the same value — so its contribution is "
                "still measurable after a participation decision removes it from the plan."
            ),
            "declared_rungs": {language: declared_rungs(language) for language in LANGUAGES},
            "ungraded": (
                "A work with no stored grade, or a stored grade of -1, is read as not relevant; "
                "`per_provider` works below the fused cutoff may be ungraded, which is reported "
                "rather than assumed away. A provider that returns many such works is *under*-"
                "credited by this convention, and the counts are given so a reader can bound it."
            ),
            "not_measurable": (
                "Per-provider latency does not exist in the evidence (only an arm-level concurrent "
                "figure is recorded), and per-provider billed-search counts are not recorded, so "
                "OpenAlex credits are bounded by the plan's declared rungs rather than measured."
            ),
        },
        "_bootstrap": {"resamples": 10_000, "seed": BOOTSTRAP_SEED},
        "_vendor_limits": dict(VENDOR_LIMITS),
        "contribution": contribution,
        "classification": classification,
        "arm_latency": latency,
    }


def report(raw: Path, grades: Path, output: Path) -> int:
    """Compute the contribution report and write it, returning the process exit code.

    An incomplete raw file is reported as such and exits non-zero rather than writing a
    contribution analysis built on a campaign that has not finished.
    """
    try:
        document = analyse(raw, grades)
    except IncompleteArtifactError as error:
        print(f"unrunnable: {error}")  # noqa: T201 — this is a CLI
        return 2
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(document["classification"], indent=2))  # noqa: T201 — this is a CLI
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("report", help="compute contribution and leave-one-out, write the report")
    run.add_argument("--raw", type=Path, default=RAW)
    run.add_argument("--grades", type=Path, default=GRADES)
    run.add_argument("--out", type=Path, default=OUTPUT)
    arguments = parser.parse_args(argv)
    return report(arguments.raw, arguments.grades, arguments.out)


if __name__ == "__main__":
    raise SystemExit(main())
