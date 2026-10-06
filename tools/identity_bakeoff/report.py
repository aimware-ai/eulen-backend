"""Turn the runs' result files into one comparison, and the decision the rule gives.

```
python -m tools.identity_bakeoff.report --runs <dir> [<dir> ...] --out <report.md>
```

Each directory holds the three `<candidate>.json` files one run produced. A check counts as
passed only if it passed in **every** run given: a check that passes in some runs and not others
is reported as flaky, and a flaky gate does not count as met, because Eulen's sign-in cannot be
"usually" correct.

**The decision rule, fixed before the first run was made.**

1. A *gate* is a check marked `gate` in `suite.py` — a requirement of Eulen's identity contract.
   The candidate that meets the most gates wins. A gate that fails, errors, is unsupported, or is
   flaky is not met.
2. If gate counts tie: the candidate with fewer failed or unsupported *security* checks (the
   `social-security` and `captcha` groups) wins.
3. If that also ties: the one needing fewer configuration workarounds wins, then the one with the
   lower peak memory (identity plus database) under load, then the lower CPU time per thousand
   sign-ins.

Nothing here weights price. Resource figures and workaround counts are reported in full whichever
way the rule decides.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

CANDIDATES = ("supabase", "keycloak", "logto")
PASSED = "pass"
SECURITY_GROUPS = ("social-security", "captcha")


def load(directories: list[Path]) -> dict[str, list[dict[str, Any]]]:
    runs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for directory in directories:
        for candidate in CANDIDATES:
            matches = sorted(directory.rglob(f"{candidate}.json"))
            for path in matches:
                runs[candidate].append(json.loads(path.read_text(encoding="utf-8")))
    return runs


def consensus(statuses: list[str]) -> str:
    """One status for a check across runs: all-equal, or `flaky` when they disagree."""
    unique = set(statuses)
    if len(unique) == 1:
        return statuses[0]
    return "flaky"


def check_table(runs: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    """`{check id: {title, group, gate, statuses: {candidate: consensus}, details}}`."""
    table: dict[str, dict[str, Any]] = {}
    for candidate, candidate_runs in runs.items():
        by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for run in candidate_runs:
            for check in run["checks"]:
                by_id[check["id"]].append(check)
        for check_id, checks in by_id.items():
            entry = table.setdefault(
                check_id,
                {
                    "title": checks[0]["title"],
                    "group": checks[0]["group"],
                    "gate": checks[0]["gate"],
                    "statuses": {},
                    "details": {},
                },
            )
            entry["statuses"][candidate] = consensus([c["status"] for c in checks])
            failing = next((c for c in checks if c["status"] != PASSED), checks[0])
            entry["details"][candidate] = failing["detail"]
    return table


def gate_scores(table: dict[str, dict[str, Any]]) -> dict[str, tuple[int, int]]:
    scores: dict[str, tuple[int, int]] = {}
    gates = {cid: entry for cid, entry in table.items() if entry["gate"]}
    for candidate in CANDIDATES:
        met = sum(1 for e in gates.values() if e["statuses"].get(candidate) == PASSED)
        scores[candidate] = (met, len(gates))
    return scores


def security_failures(table: dict[str, dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for candidate in CANDIDATES:
        out[candidate] = sum(
            1
            for e in table.values()
            if e["group"] in SECURITY_GROUPS
            and e["statuses"].get(candidate) not in (PASSED, "info")
        )
    return out


def median(values: list[float]) -> float | None:
    return round(statistics.median(values), 2) if values else None


def window_value(run: dict[str, Any], window: str, part: str, key: str) -> float | None:
    value = run.get("numbers", {}).get("windows", {}).get(window, {}).get(part, {}).get(key)
    return float(value) if isinstance(value, int | float) else None


def check_data(run: dict[str, Any], check_id: str) -> dict[str, Any]:
    for check in run["checks"]:
        if check["id"] == check_id:
            data: dict[str, Any] = check["data"]
            return data
    return {}


def resources(runs: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, float | None]]:
    out: dict[str, dict[str, float | None]] = {}
    for candidate, candidate_runs in runs.items():
        picks: dict[str, list[float]] = defaultdict(list)
        for run in candidate_runs:
            numbers = run.get("numbers", {})
            boot = numbers.get("boot", {})
            sign = check_data(run, "load.sign_in")
            refresh = check_data(run, "load.refresh")
            verify = check_data(run, "load.verify_throughput")
            operations = float(sign.get("succeeded") or 0)
            refreshes = float(refresh.get("succeeded") or 0)
            size = numbers.get("database", {}).get("size_bytes")
            database_mib = size / 1024**2 if isinstance(size, int) else None
            samples: list[tuple[str, float | None]] = [
                ("image_mib", (boot.get("image_bytes") or 0) / 1024**2),
                ("boot_seconds", boot.get("seconds_to_ready")),
                ("boot_cpu_seconds", boot.get("identity_cpu_seconds_to_ready")),
                ("boot_memory_mib", boot.get("identity_memory_peak_mib")),
                (
                    "idle_identity_memory_mib",
                    window_value(run, "idle_after_load", "identity", "memory_current_mib"),
                ),
                (
                    "idle_identity_cpu_seconds_per_hour",
                    (window_value(run, "idle_after_load", "identity", "cpu_seconds") or 0.0)
                    / max(window_value(run, "idle_after_load", "identity", "wall_seconds") or 1, 1)
                    * 3600,
                ),
                (
                    "idle_database_memory_mib",
                    window_value(run, "idle_after_load", "database", "memory_current_mib"),
                ),
                (
                    "peak_identity_memory_mib",
                    window_value(run, "load_sign_in", "identity", "memory_peak_mib"),
                ),
                (
                    "peak_database_memory_mib",
                    window_value(run, "load_sign_in", "database", "memory_peak_mib"),
                ),
                ("sign_in_per_second", sign.get("per_second")),
                ("sign_in_p50_ms", sign.get("p50_ms")),
                ("sign_in_p95_ms", sign.get("p95_ms")),
                ("refresh_per_second", refresh.get("per_second")),
                ("refresh_p95_ms", refresh.get("p95_ms")),
                ("verify_microseconds", verify.get("microseconds_each")),
                ("token_bytes", verify.get("token_bytes")),
                (
                    "restart_seconds_to_ready",
                    check_data(run, "ops.restart_keeps_sessions").get("seconds_to_ready"),
                ),
                ("database_bytes_mib", database_mib),
                ("setup_workarounds", float(run.get("setup", {}).get("workaround_count", 0))),
                ("setup_api_calls", float(run.get("setup", {}).get("api_calls", 0))),
                ("setup_seconds", run.get("setup", {}).get("seconds")),
            ]  # fmt: skip
            if operations:
                identity_cpu = window_value(run, "load_sign_in", "identity", "cpu_seconds")
                database_cpu = window_value(run, "load_sign_in", "database", "cpu_seconds")
                if identity_cpu is not None:
                    samples.append(
                        ("signin_identity_cpu_s_per_1000", identity_cpu / operations * 1000)
                    )
                if identity_cpu is not None and database_cpu is not None:
                    samples.append(
                        (
                            "signin_total_cpu_s_per_1000",
                            (identity_cpu + database_cpu) / operations * 1000,
                        )
                    )
            if refreshes:
                identity_cpu = window_value(run, "load_refresh", "identity", "cpu_seconds")
                if identity_cpu is not None:
                    samples.append(
                        ("refresh_identity_cpu_s_per_1000", identity_cpu / refreshes * 1000)
                    )
            for key, value in samples:
                if value is not None:
                    picks[key].append(float(value))
        out[candidate] = {key: median(values) for key, values in picks.items()}
    return out


def decide(
    table: dict[str, dict[str, Any]],
    usage: dict[str, dict[str, float | None]],
) -> tuple[str, list[str]]:
    gates = gate_scores(table)
    security = security_failures(table)
    reasons: list[str] = []

    def key(candidate: str) -> tuple[float, ...]:
        peak = (usage[candidate].get("peak_identity_memory_mib") or 0) + (
            usage[candidate].get("peak_database_memory_mib") or 0
        )
        return (
            -gates[candidate][0],
            security[candidate],
            usage[candidate].get("setup_workarounds") or 0,
            peak,
            usage[candidate].get("signin_total_cpu_s_per_1000") or 0,
        )

    ranked = sorted(CANDIDATES, key=key)
    winner = ranked[0]
    reasons.append(
        "gates met: " + ", ".join(f"{c} {gates[c][0]}/{gates[c][1]}" for c in CANDIDATES)
    )
    top = [c for c in ranked if key(c)[0] == key(winner)[0]]
    if len(top) > 1:
        reasons.append(
            "gate tie broken on security failures: " + ", ".join(f"{c} {security[c]}" for c in top)
        )
    return winner, reasons


STATUS_MARK = {
    "pass": "✅",
    "fail": "❌",
    "error": "⚠️ error",
    "unsupported": "🚫",
    "info": "info",
    "flaky": "〰️ flaky",
}


def render(runs: dict[str, list[dict[str, Any]]]) -> tuple[str, dict[str, Any]]:
    table = check_table(runs)
    usage = resources(runs)
    winner, reasons = decide(table, usage)
    gates = gate_scores(table)
    lines: list[str] = ["# Identity provider bake-off — results", ""]
    counts = ", ".join(f"{c}: {len(runs.get(c, []))} run(s)" for c in CANDIDATES)
    lines += [f"Runs per candidate — {counts}.", ""]
    lines += ["## Gate scoreboard", "", "| Candidate | Gates met |", "|---|---|"]
    for candidate in CANDIDATES:
        lines.append(f"| {candidate} | {gates[candidate][0]} / {gates[candidate][1]} |")
    lines += ["", f"**Winner by the pre-registered rule: {winner}.** " + "; ".join(reasons), ""]

    lines += [
        "## Checks",
        "",
        "| Check | Gate | " + " | ".join(CANDIDATES) + " |",
        "|---|---|---|---|---|",
    ]
    current = None
    for check_id in sorted(table, key=lambda i: (table[i]["group"], i)):
        entry = table[check_id]
        if entry["group"] != current:
            current = entry["group"]
            lines.append(f"| **{current}** | | | | |")
        cells = [STATUS_MARK.get(entry["statuses"].get(c, "?"), "?") for c in CANDIDATES]
        lines.append(f"| {check_id} | {'●' if entry['gate'] else ''} | " + " | ".join(cells) + " |")

    lines += ["", "## Why a check did not pass", ""]
    for check_id in sorted(table):
        entry = table[check_id]
        for candidate in CANDIDATES:
            status = entry["statuses"].get(candidate)
            if status in ("fail", "error", "unsupported", "flaky"):
                detail = entry["details"][candidate][:300]
                lines.append(f"- `{check_id}` — **{candidate}** ({status}): {detail}")

    lines += [
        "",
        "## Resources (median across runs)",
        "",
        "| Measure | " + " | ".join(CANDIDATES) + " |",
        "|---|---|---|---|",
    ]
    labels = [
        ("image_mib", "Image size (MiB, uncompressed)"),
        ("boot_seconds", "Start to ready (s)"),
        ("boot_cpu_seconds", "CPU consumed starting (s)"),
        ("boot_memory_mib", "Peak memory while starting (MiB)"),
        ("idle_identity_memory_mib", "Idle memory, identity (MiB)"),
        ("idle_database_memory_mib", "Idle memory, its Postgres (MiB)"),
        ("idle_identity_cpu_seconds_per_hour", "Idle CPU, identity (s/hour)"),
        ("peak_identity_memory_mib", "Peak memory under sign-in load, identity (MiB)"),
        ("peak_database_memory_mib", "Peak memory under sign-in load, Postgres (MiB)"),
        ("sign_in_per_second", "Sign-ins per second (c=8)"),
        ("sign_in_p50_ms", "Sign-in p50 (ms)"),
        ("sign_in_p95_ms", "Sign-in p95 (ms)"),
        ("signin_identity_cpu_s_per_1000", "CPU seconds per 1,000 sign-ins, identity"),
        ("signin_total_cpu_s_per_1000", "CPU seconds per 1,000 sign-ins, identity + Postgres"),
        ("refresh_per_second", "Refreshes per second (c=16)"),
        ("refresh_p95_ms", "Refresh p95 (ms)"),
        ("refresh_identity_cpu_s_per_1000", "CPU seconds per 1,000 refreshes, identity"),
        ("verify_microseconds", "Eulen verification, µs per token"),
        ("token_bytes", "Access token size (bytes)"),
        ("restart_seconds_to_ready", "Restart to ready (s)"),
        ("database_bytes_mib", "Database size after the run (MiB)"),
        ("setup_workarounds", "Configuration workarounds needed"),
        ("setup_api_calls", "Configuration API calls / statements"),
        ("setup_seconds", "Configuration time (s)"),
    ]
    for key, label in labels:
        cells = [str(usage[c].get(key, "—")) for c in CANDIDATES]
        lines.append(f"| {label} | " + " | ".join(cells) + " |")

    lines += ["", "## Workarounds each candidate needed", ""]
    for candidate in CANDIDATES:
        runs_for = runs.get(candidate, [])
        if not runs_for:
            continue
        lines.append(f"**{candidate}**")
        for item in runs_for[0].get("setup", {}).get("workarounds", []):
            lines.append(f"- {item}")
        lines.append("")

    payload = {
        "winner": winner,
        "reasons": reasons,
        "gates": {c: {"met": gates[c][0], "of": gates[c][1]} for c in CANDIDATES},
        "resources": usage,
        "checks": {
            check_id: {"gate": e["gate"], "statuses": e["statuses"], "group": e["group"]}
            for check_id, e in table.items()
        },
    }
    return "\n".join(lines) + "\n", payload


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, nargs="+", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    markdown, payload = render(load(args.runs))
    args.out.write_text(markdown, encoding="utf-8")
    args.out.with_suffix(".json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
