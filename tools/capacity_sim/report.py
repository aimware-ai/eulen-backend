"""Every run's analysis and the analytic model, merged into one report.

```
uv run --frozen python -m tools.capacity_sim.report --runs <dir> --out <dir>
```

`--runs` holds one directory per scenario run (each with its `analysis.json`; any run without
one is analysed first). Writes `report.json` and `report.md`. The Markdown is a reading aid; the
JSON is the record.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tools.capacity_sim import analysis, capacity


def _interval(value: Mapping[str, Any] | None, digits: int = 1) -> str:
    if not value:
        return "–"
    return f"{value['estimate']:.{digits}f} [{value['low']:.{digits}f}, {value['high']:.{digits}f}]"


def _cell(node: Mapping[str, Any] | None, key: str, digits: int = 1) -> str:
    if not node or node.get(key) is None:
        return "–"
    return f"{float(node[key]):.{digits}f}"


def phase_rows(run: Mapping[str, Any]) -> list[str]:
    rows = [
        "| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures "
        "| failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for phase in run["phases"]:
        e2e = phase.get("latency_end_to_end") or {}
        first = phase.get("latency_first_token") or {}
        errors = phase["errors"]
        queueing = phase["queueing"]
        rate = errors.get("failure_rate")
        occupancy = phase.get("occupancy") or {}
        rows.append(
            "| {name} | {level:g} | {tput} | {p50} | {p95} | {p99} | {f95} | {fail}/{turns} | "
            "{rate} | {wait} | {inflight} | {limit} | {slot} |".format(
                name=phase["phase"],
                level=phase["level"],
                tput=_interval(phase["throughput"]["turns_per_minute"]),
                p50=_interval(e2e.get("p50")),
                p95=_interval(e2e.get("p95")),
                p99=_interval(e2e.get("p99")),
                f95=_interval(first.get("p95")),
                fail=errors["failures"],
                turns=errors["turns"],
                rate=_interval(rate, 4) if rate else "–",
                wait=_cell(queueing.get("admission_waiting"), "max", 0),
                inflight=_cell(queueing.get("provider_in_flight"), "max", 0),
                limit=(
                    f"{queueing['share_of_time_at_limit']:.0%}"
                    if queueing.get("share_of_time_at_limit") is not None
                    else "–"
                ),
                slot=_interval(occupancy.get("slot_seconds_per_turn")),
            )
        )
    return rows


def invariant_rows(run: Mapping[str, Any]) -> list[str]:
    rows = ["| invariant | holds | evidence |", "|---|---|---|"]
    for name, check in run["invariants"].items():
        evidence = {key: value for key, value in check.items() if key != "holds"}
        rows.append(
            f"| {name} | {'yes' if check['holds'] else '**no**'} | `{json.dumps(evidence)}` |"
        )
    return rows


def render(runs: Sequence[Mapping[str, Any]], model: Mapping[str, Any]) -> str:
    lines = ["# Capacity simulation report", ""]
    default = model["by_level"]["high"]
    slots = model["slots"]
    lines += [
        "## Analytic model (default reasoning setting)",
        "",
        f"- Slot-seconds per turn: {default['slot_seconds']}",
        f"- Break-even concurrent sessions at {slots} slots: {default['break_even_sessions']}",
        f"- Tokens per minute at all {slots} slots: {default['tokens_per_minute_at_all_slots']}",
        "",
        f"| demand | sessions | slots demanded | × of {slots} | backlog growth (turns/min) |",
        "|---|---|---|---|---|",
    ]
    for name, row in [
        *((f"launch {row['sessions']:g}", row) for row in default["launch"]),
        *default["growth"].items(),
    ]:
        lines.append(
            f"| {name} | {row['sessions']:g} | {row['slots_demanded']} | {row['ratio_to_slots']} | "
            f"{row.get('backlog_growth_turns_per_minute', '–')} |"
        )
    for run in runs:
        lines += ["", f"## Scenario `{run['scenario']}`", ""]
        if run.get("failure"):
            lines += [f"**The run failed before completing:** {run['failure']}", ""]
        runner = run.get("runner") or {}
        lines += [
            f"Runner: {runner.get('cpus_logical')} logical CPUs, "
            f"{(runner.get('memory_total') or 0) / 2**30:.1f} GiB, revision "
            f"`{str(runner.get('git_revision'))[:12]}`, run `{runner.get('github_run_id')}`.",
            "",
            *phase_rows(run),
            "",
            *invariant_rows(run),
        ]
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    arguments = parser.parse_args(argv)
    arguments.out.mkdir(parents=True, exist_ok=True)
    runs: list[dict[str, Any]] = []
    analyses: list[Path] = []
    for directory in sorted(path for path in arguments.runs.iterdir() if path.is_dir()):
        if not (directory / "manifest.json").is_file():
            continue
        target = directory / "analysis.json"
        if not target.is_file():
            target.write_text(json.dumps(analysis.analyse(directory), indent=2), "utf-8")
        runs.append(json.loads(target.read_text("utf-8")))
        analyses.append(target)
    model = capacity.model(analyses)
    (arguments.out / "capacity.json").write_text(json.dumps(model, indent=2), "utf-8")
    (arguments.out / "report.json").write_text(
        json.dumps({"runs": runs, "capacity": model}, indent=2), "utf-8"
    )
    (arguments.out / "report.md").write_text(render(runs, model), "utf-8")
    return 0


__all__ = ["main", "render"]

if __name__ == "__main__":
    raise SystemExit(main())
