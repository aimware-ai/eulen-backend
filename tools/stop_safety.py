"""Exact stopping-safety bounds over independently sampled case clusters.

Arrival permutations, retries, translations and other dependent runs must carry the
same cluster identifier. Any premature stop makes that cluster a failure. This
conservative cluster event bounds per-run risk only for the preregistered sampling
population; cluster identifiers alone cannot prove independence or label validity.
The command refuses unresolved adjudication rather than excluding difficult cases.

Run with `python -m tools.stop_safety observations.json --registration runs.json --out bounds.json`.
The input is an array of adjudicated observations, not calibration replay counts.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator
from scipy.stats import binomtest

TARGET = 0.0025
ALPHA = 0.05


class RegisteredRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    run_id: str = Field(min_length=1)
    cluster: str = Field(min_length=1)
    language: Literal["ar", "en"]


class Observation(RegisteredRun):
    early_stop: bool
    premature: bool
    adjudicated: bool

    @model_validator(mode="after")
    def consistent(self) -> Observation:
        if self.premature and not self.early_stop:
            raise ValueError("A premature early stop must be an early-stop event.")
        return self


def upper_bound(failures: int, trials: int, *, alpha: float = ALPHA) -> float:
    """One-sided exact Clopper-Pearson upper limit, including zero/all failures."""
    if trials < 1 or not 0 <= failures <= trials or not 0.0 < alpha < 1.0:
        raise ValueError("A bound requires positive trials, valid failures and 0 < alpha < 1.")
    result = binomtest(failures, trials, alternative="less")
    return float(result.proportion_ci(confidence_level=1.0 - alpha, method="exact").high)


def report(
    observations: list[Observation], *, registered: list[RegisteredRun]
) -> dict[str, object]:
    if not observations or len({row.run_id for row in observations}) != len(observations):
        raise ValueError("Observations must be nonempty and have unique run identifiers.")
    expected = {row.run_id: (row.cluster, row.language) for row in registered}
    if not expected or len(expected) != len(registered):
        raise ValueError("Preregistration requires a nonempty set of unique run identifiers.")
    actual = {row.run_id: (row.cluster, row.language) for row in observations}
    if actual != expected:
        raise ValueError(
            "Observations must include every preregistered run with its fixed cluster."
        )
    if not all(row.adjudicated for row in observations):
        raise ValueError("Unresolved adjudications prevent a stopping-safety result.")
    languages: dict[str, object] = {}
    for language in ("ar", "en"):
        rows = [row for row in observations if row.language == language]
        if not rows:
            raise ValueError("Both preregistered languages must be represented.")
        clusters = {row.cluster for row in rows}
        failed = {row.cluster for row in rows if row.premature}
        stopped = {row.cluster for row in rows if row.early_stop}
        marginal = upper_bound(len(failed), len(clusters))
        # Bonferroni allocates alpha/2 to each language. This remains valid when
        # translations or shared subjects make Arabic and English results dependent.
        simultaneous = upper_bound(len(failed), len(clusters), alpha=ALPHA / 2)
        languages[language] = {
            "runs": len(rows),
            "independent_clusters_assumed": len(clusters),
            "failed_clusters": len(failed),
            "stopped_clusters": len(stopped),
            "one_sided_95_upper": marginal,
            "simultaneous_95_upper": simultaneous,
            "bound_meets_target": simultaneous <= TARGET,
            "conditional_on_stopping_upper": (
                upper_bound(len(failed), len(stopped)) if stopped else None
            ),
        }
    return {
        "target": TARGET,
        "method": "One-sided exact Clopper-Pearson; Bonferroni across two languages",
        "sampling_unit": "Independent case cluster; any failed dependent run fails its cluster",
        "limits": (
            "Bounds assume independent representative cluster sampling, frozen policy and valid "
            "independent adjudication. This calculation cannot establish those assumptions, "
            "held-out isolation, answer quality or efficiency. No stopping yields no conditional "
            "safety evidence and cannot establish useful stopping."
        ),
        "languages": languages,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("--registration", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    rows = TypeAdapter(list[Observation]).validate_json(
        args.observations.read_text(encoding="utf-8")
    )
    registered = TypeAdapter(list[RegisteredRun]).validate_json(
        args.registration.read_text(encoding="utf-8")
    )
    args.out.write_text(
        json.dumps(report(rows, registered=registered), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
