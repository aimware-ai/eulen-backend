"""Apply `eval/pixel/confirmatory-v1/PREREGISTRATION.md` §4's decision rule to a
`tools.pixel_retrieval` report, mechanically.

```
uv run python -m tools.pixel_retrieval_confirmatory_decision \
    --report eval/pixel/confirmatory-v1/report.json
```

**Why this is a separate script rather than a change to `tools/pixel_retrieval.py:decide`.**
That function is the *discovery* run's own decision rule, hard-coded to the `fusion` arm
(`eval/launch/pixel_retrieval.json`'s pre-registered comparison) — changing it would be an
edit to a different experiment's already-settled result, not a surgical addition for this one.
This script reads the same `summary` block `tools.pixel_retrieval` already writes and applies
the *confirmatory* pre-registration's rule (§4) to `fusion+text` (H1, primary) and
`visual+text` (H2, secondary) instead, without touching anything about how the report itself
is produced.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Final

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2

METRIC: Final = "ndcg@10"


def _delta(scope: dict[str, Any], arm: str) -> dict[str, Any] | None:
    """The `minus_text` entry for one arm's nDCG@10, from one scope of the report's summary
    (`summary["pooled"]`, or one member of `summary["by_language"]`)."""
    entry: dict[str, Any] | None = scope.get(arm, {}).get(METRIC, {}).get("minus_text")
    return entry


def evaluate_hypothesis(summary: dict[str, Any], *, arm: str) -> dict[str, Any]:
    """§4's rule, applied to one arm: pooled positive-and-significant, neither language
    significantly negative."""
    pooled = _delta(summary["pooled"], arm)
    by_language = {
        lang: _delta(summary.get("by_language", {}).get(lang, {}), arm) for lang in ("en", "ar")
    }
    regressions = [
        lang
        for lang, entry in by_language.items()
        if entry is not None and entry["significant"] and entry["mean"] < 0
    ]
    passes = pooled is not None and pooled["significant"] and pooled["mean"] > 0 and not regressions
    return {
        "arm": arm,
        "metric": METRIC,
        "pooled_minus_text": pooled,
        "by_language_minus_text": by_language,
        "languages_significantly_worse": regressions,
        "passes_rule": passes,
    }


def decide(report: dict[str, Any]) -> dict[str, Any]:
    summary = report["summary"]
    h1 = evaluate_hypothesis(summary, arm="fusion+text")
    h2 = evaluate_hypothesis(summary, arm="visual+text")

    ar_h2 = h2["by_language_minus_text"].get("ar")
    ar_h2_significant_positive = bool(ar_h2 and ar_h2["significant"] and ar_h2["mean"] > 0)
    ar_h2_inconclusive = bool(ar_h2 and not ar_h2["significant"])
    # H2's Arabic cell is pre-registered as under-powered (PREREGISTRATION.md §5): a
    # non-significant Arabic visual+text result there is inconclusive, not disconfirming,
    # and must not by itself fail H2's overall record if pooled and English both hold. It is
    # recorded as its own field rather than silently folded into `passes_rule` so the reader
    # sees exactly what happened rather than a rule quietly relaxed after the fact.
    h2_pooled_and_english_hold = bool(
        h2["pooled_minus_text"]
        and h2["pooled_minus_text"]["significant"]
        and h2["pooled_minus_text"]["mean"] > 0
        and "en" not in h2["languages_significantly_worse"]
    )

    if h1["passes_rule"] and h2["passes_rule"]:
        # Tie-break, fixed in §4 before any result existed. Combined SE is recovered from
        # each arm's own CI half-width (independent-normal approximation) — the same
        # recovery PREREGISTRATION.md §5 uses on the discovery run's intervals, applied here
        # to this report's own.
        f_ci_low, f_ci_high = h1["pooled_minus_text"]["ci95"]
        v_ci_low, v_ci_high = h2["pooled_minus_text"]["ci95"]
        se_f = (f_ci_high - f_ci_low) / (2 * 1.96)
        se_v = (v_ci_high - v_ci_low) / (2 * 1.96)
        combined_se = (se_f**2 + se_v**2) ** 0.5
        gap = h2["pooled_minus_text"]["mean"] - h1["pooled_minus_text"]["mean"]
        recommendation = "visual+text" if gap > combined_se else "fusion+text"
        outcome = "adopt"
    elif h1["passes_rule"]:
        recommendation = "fusion+text"
        outcome = "adopt"
    else:
        recommendation = None
        outcome = "do_not_adopt"

    return {
        "rule": (
            "PREREGISTRATION.md §4: adopt fusion+text (H1, primary) if pooled ndcg@10 gain "
            "over text is positive with a 95% document-cluster-bootstrap interval excluding "
            "zero, and neither language is significantly worse. visual+text (H2, secondary) "
            "is evaluated identically, but a non-significant Arabic result for H2 specifically "
            "is read as inconclusive (pre-registered as under-powered, §5), not as a failure "
            "to replicate, and cannot by itself block adopting fusion+text under H1."
        ),
        "h1_fusion_plus_text": h1,
        "h2_visual_plus_text": h2,
        "h2_arabic_note": {
            "significant_positive": ar_h2_significant_positive,
            "inconclusive_underpowered": ar_h2_inconclusive,
            "h2_pooled_and_english_hold_regardless": h2_pooled_and_english_hold,
        },
        "outcome": outcome,
        "production_configuration": recommendation,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Apply the confirmatory pre-registration's decision rule to a "
        "pixel_retrieval report."
    )
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    arguments = parser.parse_args(argv)
    if not arguments.report.exists():
        sys.stderr.write(f"{arguments.report}: not found\n")
        return EXIT_UNRUNNABLE
    report = json.loads(arguments.report.read_text(encoding="utf-8"))
    decision = decide(report)
    rendered = json.dumps(decision, ensure_ascii=False, indent=2)
    out = arguments.out or arguments.report.parent / "confirmatory_decision.json"
    out.write_text(rendered + "\n", encoding="utf-8")
    sys.stdout.write(rendered + "\n")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
