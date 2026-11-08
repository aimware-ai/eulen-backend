"""The recorded evidence behind reservations is what the committed files say it is (§32.108)."""

from __future__ import annotations

from tools import reservation_evidence


def test_the_committed_predictions_and_report_match_their_evidence() -> None:
    assert reservation_evidence.main(["derive", "--check"]) == 0


def test_every_input_estimate_stayed_inside_the_tolerance() -> None:
    estimator = reservation_evidence.report()["input_estimator"]

    assert estimator["exceedances_of_tolerance"] == 0
    assert estimator["largest_ratio"] < 1.25
