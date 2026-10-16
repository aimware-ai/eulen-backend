from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import stop_safety
from tools.stop_safety import Observation, RegisteredRun, report, upper_bound


def test_zero_failures_is_not_proof_and_1197_independent_trials_are_required() -> None:
    assert upper_bound(0, 10) > 0.25
    assert upper_bound(0, 1196) > 0.0025
    assert upper_bound(0, 1197) <= 0.0025
    assert upper_bound(0, 1197, alpha=0.025) > 0.0025
    assert upper_bound(0, 1474, alpha=0.025) <= 0.0025
    assert upper_bound(1, 1197) > 0.0025
    assert upper_bound(10, 10) == 1.0


def _rows() -> list[Observation]:
    return [
        Observation(
            run_id=f"{language}-{index}",
            cluster="one-related-question",
            language=language,
            early_stop=True,
            premature=index == 3,
            adjudicated=True,
        )
        for language in ("ar", "en")
        for index in range(20)
    ]


def _registered() -> list[RegisteredRun]:
    return [
        RegisteredRun(run_id=row.run_id, cluster=row.cluster, language=row.language)
        for row in _rows()
    ]


def test_correlated_variants_are_one_trial_and_one_failure_is_not_diluted() -> None:
    result = report(_rows(), registered=_registered())
    assert result["languages"] == {
        language: {
            "runs": 20,
            "independent_clusters_assumed": 1,
            "failed_clusters": 1,
            "stopped_clusters": 1,
            "one_sided_95_upper": 1.0,
            "simultaneous_95_upper": 1.0,
            "bound_meets_target": False,
            "conditional_on_stopping_upper": 1.0,
        }
        for language in ("ar", "en")
    }


def test_unresolved_labels_and_duplicate_runs_cannot_be_excluded_to_pass() -> None:
    rows = _rows()
    rows[0] = rows[0].model_copy(update={"adjudicated": False})
    with pytest.raises(ValueError, match="adjudication"):
        report(rows, registered=_registered())
    with pytest.raises(ValueError, match="unique"):
        report([*_rows(), _rows()[0]], registered=_registered())


def test_missing_runs_and_reassigned_clusters_cannot_improve_the_bound() -> None:
    with pytest.raises(ValueError, match="preregistered"):
        report(_rows()[1:], registered=_registered())
    rows = _rows()
    rows[0] = rows[0].model_copy(update={"cluster": "fake-independent-trial"})
    with pytest.raises(ValueError, match="preregistered"):
        report(rows, registered=_registered())


@pytest.mark.parametrize("failures,trials", [(0, 0), (-1, 10), (11, 10)])
def test_invalid_counts_cannot_produce_a_bound(failures: int, trials: int) -> None:
    with pytest.raises(ValueError):
        upper_bound(failures, trials)


def test_a_premature_stop_must_be_an_early_stop() -> None:
    with pytest.raises(ValueError, match="must be an early-stop event"):
        Observation(
            run_id="r",
            cluster="c",
            language="en",
            early_stop=False,
            premature=True,
            adjudicated=True,
        )


def test_an_empty_preregistration_proves_nothing() -> None:
    with pytest.raises(ValueError, match="nonempty set of unique run identifiers"):
        report(_rows(), registered=[])


def test_a_bound_needs_both_preregistered_languages() -> None:
    english = [row for row in _rows() if row.language == "en"]
    registered = [
        RegisteredRun(run_id=row.run_id, cluster=row.cluster, language=row.language)
        for row in english
    ]
    with pytest.raises(ValueError, match="Both preregistered languages"):
        report(english, registered=registered)


def test_the_command_bounds_adjudicated_observations_against_their_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observations = tmp_path / "observations.json"
    observations.write_text(json.dumps([row.model_dump() for row in _rows()]), encoding="utf-8")
    registration = tmp_path / "runs.json"
    registration.write_text(
        json.dumps([row.model_dump() for row in _registered()]), encoding="utf-8"
    )
    out = tmp_path / "bounds.json"
    argv = ["stop_safety", str(observations), "--registration", str(registration)]
    monkeypatch.setattr("sys.argv", [*argv, "--out", str(out)])

    stop_safety.main()

    assert json.loads(out.read_text(encoding="utf-8")) == json.loads(
        json.dumps(report(_rows(), registered=_registered()))
    )
