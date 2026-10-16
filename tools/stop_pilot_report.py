"""Summarise a paired development pilot from its receipt journals; no provider calls.

Development evidence only. The pilot's questions are calibration-era cases, so nothing
here is held-out evidence or a population safety bound. Clause coverage reuses earlier
blinded adjudications of the same cases, and only where one exists.

Run with `python -m tools.stop_pilot_report JOURNAL --adjudications J1 J2 --judges J1 J2
--cap-usd 2 --out report.json`. Later adjudication journals supersede earlier ones.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from statistics import mean
from typing import Any

from tools import stop_calibration
from tools.paths import REPOSITORY_ROOT
from tools.stop_evidence import prior_spend
from tools.stop_safety import TARGET, upper_bound

SATURATED = "saturated"


def events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def nearest_rank(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def latency(values: list[float]) -> dict[str, Any]:
    return {
        "n": len(values),
        "p50_seconds": nearest_rank(values, 0.5),
        "p95_seconds": nearest_rank(values, 0.95),
        "note": "Nearest-rank order statistics; with n this small P95 is the maximum.",
    }


def required_clusters(failures: int, alpha: float) -> int:
    """The fewest independent clusters whose exact one-sided bound reaches the target.

    The exact upper bound falls as trials grow with failures fixed, so bisection finds the
    same smallest count a linear scan would."""
    low, high = failures + 1, failures + 2
    while upper_bound(failures, high, alpha=alpha) > TARGET:
        low, high = high, high * 2
    while low < high:
        middle = (low + high) // 2
        if upper_bound(failures, middle, alpha=alpha) > TARGET:
            low = middle + 1
        else:
            high = middle
    return low


def adjudications(paths: list[Path]) -> dict[str, dict[str, Any]]:
    final: dict[str, dict[str, Any]] = {}
    for path in paths:
        for event in events(path):
            if event["event"] == "adjudicated":
                final[event["case"]] = event["final"]
    return final


def judge_cost(paths: list[Path]) -> dict[str, Any]:
    spent = sum((prior_spend([path]) for path in paths), Decimal(0))
    adjudicated = {
        (path.name, event["case"])
        for path in paths
        for event in events(path)
        if event["event"] == "adjudicated"
    }
    return {
        "accounted_usd": str(spent),
        "adjudicated_cases": len(adjudicated),
        "usd_per_adjudicated_case": str(spent / len(adjudicated)) if adjudicated else None,
        "note": "All-in: includes rejected or invalid judge calls across every attempt.",
    }


def coverage(shown_documents: set[str], final: dict[str, Any]) -> dict[str, Any]:
    clauses = []
    for clause in final["clauses"]:
        support = {
            item["source"] for item in clause.get("evidence", []) if item["stance"] == "support"
        }
        clauses.append(
            {
                "requirement": clause["requirement"],
                "status": clause["status"],
                "support_sources": sorted(support),
                "covered": bool(support & shown_documents) if support else None,
            }
        )
    supported = [clause for clause in clauses if clause["covered"] is not None]
    return {
        "answer_sufficient_in_corpus": final["answer_sufficient"],
        "clauses": clauses,
        "clauses_with_support": len(supported),
        "clauses_covered": sum(1 for clause in supported if clause["covered"]),
        "missing_available_evidence": any(not clause["covered"] for clause in supported),
    }


def report(
    journal: Path,
    adjudication_paths: list[Path],
    judge_paths: list[Path],
    cap: Decimal,
    priors: list[Path],
) -> dict[str, Any]:
    gold, cases = stop_calibration.load_cases(REPOSITORY_ROOT / "eval" / "stop" / "v1")
    language = {case.id: case.language for case in cases}
    document_of = {
        str(chunk.uuid()): document.id for document in gold.documents for chunk in document.chunks
    }
    final = adjudications(adjudication_paths)
    rows = events(journal)
    if not any(row["event"] == "complete" for row in rows):
        raise ValueError("An incomplete pilot cannot be summarised as a paired comparison.")
    intents = {row["id"]: row for row in rows if row["event"] == "intent"}
    receipts = {row["id"]: row for row in rows if row["event"] == "receipt"}
    priced = {row["id"]: row for row in rows if row["event"] == "priced"}
    usage: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"usd": Decimal(0), "unverified_bound_usd": Decimal(0), "models": {}}
    )
    for identifier, intent in intents.items():
        phase = usage[intent["phase"]]
        if identifier not in priced:
            phase["unverified_bound_usd"] += Decimal(intent["bound_usd"])
            continue
        receipt = priced[identifier]
        phase["usd"] += Decimal(receipt["catalogued_usd"])
        model = phase["models"].setdefault(
            receipt["model"],
            {"calls": 0, "input": 0, "cached_input": 0, "output": 0, "latency_seconds": []},
        )
        model["calls"] += 1
        model["input"] += receipt["usage"]["input_tokens"]
        model["cached_input"] += receipt["usage"]["cached_input_tokens"]
        model["output"] += receipt["usage"]["output_tokens"]
        model["latency_seconds"].append(receipts[identifier]["latency_seconds"])

    runs = []
    for row in rows:
        if row["event"] != "run":
            continue
        checkpoint = row["checkpoint"]
        shown = {
            document_of[chunk]
            for record in checkpoint["rounds"]
            for chunk in record["passages"]
            if chunk in document_of
        }
        spent = usage[f"{row['case']}:{row['arm']}"]
        runs.append(
            {
                "case": row["case"],
                "language": language[row["case"]],
                "arm": row["arm"],
                "status": row["status"],
                "stop": checkpoint["stop"],
                "rounds": len(checkpoint["rounds"]),
                "coverage_by_round": [record["coverage"] for record in checkpoint["rounds"]],
                "documents_shown": len(shown),
                "report_characters": len(row["report"] or ""),
                "latency_seconds": row["latency_seconds"],
                "usd": str(spent["usd"]),
                "unverified_bound_usd": str(spent["unverified_bound_usd"]),
                "models": {
                    name: {
                        **{key: value for key, value in model.items() if key != "latency_seconds"},
                        "mean_call_latency_seconds": mean(model["latency_seconds"]),
                    }
                    for name, model in spent["models"].items()
                },
                "clause_coverage": coverage(shown, final[row["case"]])
                if row["case"] in final
                else None,
            }
        )

    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for run in runs:
        groups[(run["arm"], run["language"])].append(run)
        groups[(run["arm"], "all")].append(run)
    aggregates = {
        f"{arm}:{lang}": {
            "runs": len(members),
            "saturated_stops": sum(1 for run in members if run["stop"] == SATURATED),
            "mean_rounds": mean(run["rounds"] for run in members),
            "mean_usd": str(sum(Decimal(run["usd"]) for run in members) / len(members)),
            "latency": latency([run["latency_seconds"] for run in members]),
        }
        for (arm, lang), members in sorted(groups.items())
    }
    by_case: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for run in runs:
        by_case[run["case"]][run["arm"]] = run
    paired = {
        case: {
            "language": arms["candidate"]["language"],
            "rounds_saved": arms["baseline"]["rounds"] - arms["candidate"]["rounds"],
            "usd_saved": str(Decimal(arms["baseline"]["usd"]) - Decimal(arms["candidate"]["usd"])),
            "latency_saved_seconds": arms["baseline"]["latency_seconds"]
            - arms["candidate"]["latency_seconds"],
        }
        for case, arms in sorted(by_case.items())
        if {"candidate", "baseline"} <= arms.keys()
    }

    accounted = prior_spend([*priors, journal])
    pair_usd = sum(
        (
            Decimal(arms["candidate"]["usd"]) + Decimal(arms["baseline"]["usd"])
            for arms in by_case.values()
        ),
        Decimal(0),
    ) / len(by_case)
    judges = judge_cost(judge_paths)
    judge_usd = Decimal(judges["usd_per_adjudicated_case"] or 0)
    per_cluster = pair_usd + judge_usd
    affordable = int((cap - accounted) // per_cluster) if per_cluster > 0 else 0
    return {
        "validity": (
            "Development pilot on calibration-era questions. Not held-out evidence, not a "
            "population safety bound, and not an answer-quality judgement."
        ),
        "journal": journal.name,
        "accounted_usd_all_attempts": str(accounted),
        "cap_usd": str(cap),
        "runs": runs,
        "aggregates": aggregates,
        "paired": paired,
        "judging": judges,
        "feasibility": {
            "target": TARGET,
            "measured_paired_runs_usd_per_cluster": str(pair_usd),
            "measured_judging_usd_per_cluster": str(judge_usd),
            "usd_per_cluster": str(per_cluster),
            "required_clusters": {
                str(failures): {
                    "pooled_95": required_clusters(failures, 0.05),
                    "per_language_simultaneous_95": required_clusters(failures, 0.025),
                }
                for failures in range(4)
            },
            "usd_for_zero_failure_pooled": str(required_clusters(0, 0.05) * per_cluster),
            "usd_for_zero_failure_simultaneous": str(2 * required_clusters(0, 0.025) * per_cluster),
            "affordable_clusters_within_remaining_cap": affordable,
            "zero_failure_upper_at_affordable": (
                upper_bound(0, affordable) if affordable else None
            ),
            "note": (
                "Costs are measured means from this pilot and recorded judge journals; held-out "
                "questions may differ. The remaining cap is approved for this pilot only."
            ),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    parser.add_argument("--adjudications", type=Path, nargs="*", default=[])
    parser.add_argument("--judges", type=Path, nargs="*", default=[])
    parser.add_argument("--prior-journal", type=Path, action="append", default=[])
    parser.add_argument("--cap-usd", type=Decimal, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = report(args.journal, args.adjudications, args.judges, args.cap_usd, args.prior_journal)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
