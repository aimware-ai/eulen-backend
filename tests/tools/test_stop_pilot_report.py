"""The pilot report reads receipts honestly: measured cost per arm, retained holds for
unpriced calls, clause coverage only where an adjudication exists, and exact bounds."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tools import stop_calibration, stop_pilot_report
from tools.paths import REPOSITORY_ROOT

GOLD, CASES = stop_calibration.load_cases(REPOSITORY_ROOT / "eval" / "stop" / "v1")
DOCUMENTS = {document.id: document for document in GOLD.documents}


def chunk_of(document: str) -> str:
    return str(DOCUMENTS[document].chunks[0].uuid())


def write(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def call(identifier: str, phase: str, usd: str, *, priced: bool = True) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {"event": "intent", "id": identifier, "phase": phase, "bound_usd": "0.01"},
        {"event": "receipt", "id": identifier, "phase": phase, "latency_seconds": 0.5},
    ]
    if priced:
        rows.append(
            {
                "event": "priced",
                "id": identifier,
                "phase": phase,
                "model": "deepseek-ai/DeepSeek-V4-Flash-0731",
                "catalogued_usd": usd,
                "usage": {"input_tokens": 100, "cached_input_tokens": 10, "output_tokens": 5},
            }
        )
    return rows


def run(case: str, arm: str, rounds: list[list[str]], stop: str, seconds: float) -> dict[str, Any]:
    return {
        "event": "run",
        "case": case,
        "arm": arm,
        "status": "completed",
        "latency_seconds": seconds,
        "report": "report",
        "checkpoint": {
            "stop": stop,
            "rounds": [
                {"number": index + 1, "passages": passages, "coverage": None}
                for index, passages in enumerate(rounds)
            ],
        },
    }


@pytest.fixture
def pilot(tmp_path: Path) -> tuple[Path, Path, str]:
    english = next(case for case in CASES if case.language == "en")
    arabic = next(case for case in CASES if case.language == "ar")
    first, second = english.document_ids()[:2]
    rows = [
        *call("a", f"{english.id}:candidate", "0.002"),
        *call("b", f"{english.id}:baseline", "0.003"),
        *call("c", f"{english.id}:baseline", "0", priced=False),
        *call("d", f"{arabic.id}:candidate", "0.001"),
        *call("e", f"{arabic.id}:baseline", "0.004"),
        run(english.id, "candidate", [[chunk_of(first)]], "saturated", 10.0),
        run(english.id, "baseline", [[chunk_of(first)], [chunk_of(second)]], "batch_ceiling", 30.0),
        run(arabic.id, "candidate", [[]], "saturated", 12.0),
        run(arabic.id, "baseline", [[], []], "batch_ceiling", 20.0),
        {"event": "complete"},
    ]
    adjudication = {
        "event": "adjudicated",
        "case": english.id,
        "final": {
            "answer_sufficient": True,
            "clauses": [
                {
                    "requirement": f"clause {document}",
                    "status": "supported",
                    "evidence": [{"source": document, "stance": "support"}],
                }
                for document in (first, second)
            ],
        },
    }
    return (
        write(tmp_path / "workload.jsonl", rows),
        write(tmp_path / "judges.jsonl", [adjudication]),
        english.id,
    )


def test_measured_cost_unverified_holds_pairs_and_coverage(pilot: tuple[Path, Path, str]) -> None:
    journal, judges, english = pilot
    result = stop_pilot_report.report(journal, [judges], [], Decimal(2), [])

    runs = {(row["case"], row["arm"]): row for row in result["runs"]}
    baseline = runs[(english, "baseline")]
    assert baseline["usd"] == "0.003"
    assert baseline["unverified_bound_usd"] == "0.01"
    candidate = runs[(english, "candidate")]["clause_coverage"]
    assert (candidate["clauses_with_support"], candidate["clauses_covered"]) == (2, 1)
    assert candidate["missing_available_evidence"] is True
    assert baseline["clause_coverage"]["missing_available_evidence"] is False
    assert all(row["clause_coverage"] is None for row in result["runs"] if row["case"] != english)
    assert result["paired"][english]["rounds_saved"] == 1
    assert result["aggregates"]["candidate:all"]["saturated_stops"] == 2
    assert result["accounted_usd_all_attempts"] == "0.020"


def test_bounds_and_sample_sizes_use_the_exact_audited_function(
    pilot: tuple[Path, Path, str],
) -> None:
    journal, _, _ = pilot
    feasibility = stop_pilot_report.report(journal, [], [], Decimal(2), [])["feasibility"]

    assert feasibility["required_clusters"]["0"] == {
        "pooled_95": 1197,
        "per_language_simultaneous_95": 1474,
    }
    assert feasibility["required_clusters"]["1"]["pooled_95"] == 1896
    assert Decimal(feasibility["usd_per_cluster"]) == Decimal("0.005")
    assert feasibility["affordable_clusters_within_remaining_cap"] == 396


def test_an_incomplete_pilot_is_refused(tmp_path: Path) -> None:
    journal = write(tmp_path / "workload.jsonl", call("a", "x:candidate", "0.001"))
    with pytest.raises(ValueError, match="incomplete pilot"):
        stop_pilot_report.report(journal, [], [], Decimal(2), [])


def test_nearest_rank_percentiles() -> None:
    assert stop_pilot_report.nearest_rank([3.0, 1.0, 2.0, 4.0], 0.5) == 2.0
    assert stop_pilot_report.nearest_rank([3.0, 1.0, 2.0, 4.0], 0.95) == 4.0
