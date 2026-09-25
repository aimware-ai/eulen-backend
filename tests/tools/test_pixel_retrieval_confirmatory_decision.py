"""The confirmatory pre-registration's §4 decision rule, applied mechanically.

The committed decision must be what the rule produces from the committed report, and every
branch of the rule — both hypotheses holding and the pre-registered tie-break choosing
between them, only the primary holding, neither, a language significantly worse — must
decide the way §4 states.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tools import pixel_retrieval_confirmatory_decision as confirmatory
from tools.paths import REPOSITORY_ROOT

COMMITTED = REPOSITORY_ROOT / "eval/pixel/confirmatory-v1"


def test_the_committed_decision_is_reproduced(tmp_path: Path) -> None:
    out = tmp_path / "decision.json"

    assert confirmatory.main(["--report", str(COMMITTED / "report.json"), "--out", str(out)]) == 0

    assert out.read_text(encoding="utf-8") == (COMMITTED / "confirmatory_decision.json").read_text(
        encoding="utf-8"
    )


def _entry(mean: float, *, significant: bool, half_width: float = 0.01) -> dict[str, Any]:
    return {
        "mean": mean,
        "significant": significant,
        "ci95": [mean - half_width, mean + half_width],
    }


def _report(**arms: dict[str, Any]) -> dict[str, Any]:
    """A report summary in `tools.pixel_retrieval`'s shape, from per-arm scope entries."""
    pooled: dict[str, Any] = {}
    by_language: dict[str, dict[str, Any]] = {"en": {}, "ar": {}}
    for name, scopes in arms.items():
        arm = name.replace("_plus_", "+")
        pooled[arm] = {"ndcg@10": {"minus_text": scopes["pooled"]}}
        for language in ("en", "ar"):
            by_language[language][arm] = {"ndcg@10": {"minus_text": scopes[language]}}
    return {"summary": {"pooled": pooled, "by_language": by_language}}


def _holds(gain: float, *, half_width: float = 0.01) -> dict[str, Any]:
    return {
        "pooled": _entry(gain, significant=True, half_width=half_width),
        "en": _entry(gain, significant=True),
        "ar": _entry(gain / 2, significant=False),
    }


@pytest.mark.parametrize(
    ("visual_gain", "expected"),
    [(0.20, "visual+text"), (0.101, "fusion+text")],
    ids=["visual-clears-the-combined-error", "within-the-combined-error"],
)
def test_both_holding_is_settled_by_the_preregistered_tie_break(
    visual_gain: float, expected: str
) -> None:
    decision = confirmatory.decide(
        _report(fusion_plus_text=_holds(0.10), visual_plus_text=_holds(visual_gain))
    )
    assert decision["outcome"] == "adopt"
    assert decision["production_configuration"] == expected
    assert decision["h2_arabic_note"]["inconclusive_underpowered"] is True
    assert decision["h2_arabic_note"]["h2_pooled_and_english_hold_regardless"] is True


def test_only_the_primary_holding_adopts_fusion() -> None:
    worse_in_arabic = {
        "pooled": _entry(0.05, significant=True),
        "en": _entry(0.08, significant=True),
        "ar": _entry(-0.04, significant=True),
    }
    decision = confirmatory.decide(
        _report(fusion_plus_text=_holds(0.10), visual_plus_text=worse_in_arabic)
    )
    assert decision["h2_visual_plus_text"]["languages_significantly_worse"] == ["ar"]
    assert decision["h2_visual_plus_text"]["passes_rule"] is False
    assert decision["outcome"] == "adopt"
    assert decision["production_configuration"] == "fusion+text"


def test_a_primary_that_does_not_separate_is_not_adopted() -> None:
    flat = {
        "pooled": _entry(0.01, significant=False),
        "en": _entry(0.01, significant=False),
        "ar": _entry(0.02, significant=True),
    }
    decision = confirmatory.decide(_report(fusion_plus_text=flat, visual_plus_text=_holds(0.2)))
    assert decision["outcome"] == "do_not_adopt"
    assert decision["production_configuration"] is None
    assert decision["h2_arabic_note"]["significant_positive"] is False


def test_the_decision_is_written_beside_the_report_by_default(tmp_path: Path) -> None:
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps(_report(fusion_plus_text=_holds(0.1), visual_plus_text=_holds(0.1))),
        encoding="utf-8",
    )
    assert confirmatory.main(["--report", str(report)]) == 0
    written = json.loads((tmp_path / "confirmatory_decision.json").read_text(encoding="utf-8"))
    assert written["outcome"] == "adopt"


def test_a_missing_report_is_unrunnable(tmp_path: Path) -> None:
    assert confirmatory.main(["--report", str(tmp_path / "absent.json")]) == 2
