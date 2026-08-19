#!/usr/bin/env python3
"""Run the complete Eulen economic simulation suite and write a report.

Usage:
    python run.py [--out PATH]

With no arguments, writes `EULEN_ECONOMIC_SIMULATION_RESULTS.md` next to
this script and also prints a short summary to stdout.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from eulen_economics.providers import default_config
from eulen_economics.report import render_markdown
from eulen_economics.scenarios import run_all_scenarios


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).parent / "EULEN_ECONOMIC_SIMULATION_RESULTS.md",
    )
    args = parser.parse_args()

    config = default_config()
    suite = run_all_scenarios(config)
    report = render_markdown(suite)

    args.out.write_text(report, encoding="utf-8")
    print(f"Report written to {args.out}")
    print()
    print("--- Quick summary ---")
    for name, cap in suite.baseline.tier_capacities.items():
        print(
            f"{name:>8}: 5h={cap.bucket_5h_credits:,.0f} credits, "
            f"5d={cap.bucket_5d_credits:,.0f} credits, "
            f"cost/credit=${cap.cost_per_credit_usd:.6f}"
        )
    print(
        f"RunPod is {suite.provider_switch.baseline_cost_ratio_runpod_to_deepinfra:.1f}x "
        "the DeepInfra cost per message at current defaults."
    )
    print(
        f"Deep Research on Mach costs {suite.deep_research_on_mach.margin_delta * 100:.1f} "
        "percentage points of margin (heavy-usage simulation)."
    )
    print(
        f"Council on Mach costs {suite.council_on_mach.margin_delta * 100:.1f} "
        "percentage points of margin (heavy-usage simulation)."
    )


if __name__ == "__main__":
    main()
