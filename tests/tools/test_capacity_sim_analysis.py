"""`tools/capacity_sim/analysis.py` and `report.py` over a run directory built here.

The run is small and synthetic so every expected figure can be worked out by hand; the shapes are
exactly what `driver.py`, `sampler.py` and `provider.py` write.
"""

from __future__ import annotations

import gzip
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from tools.capacity_sim import analysis, capacity, report
from tools.capacity_sim.provider import CHAT_MODEL


def write_lines(path: Path, rows: list[dict[str, Any]], *, compressed: bool = False) -> None:
    text = "".join(json.dumps(row) + "\n" for row in rows)
    if compressed:
        path.with_name(path.name + ".gz").write_bytes(gzip.compress(text.encode()))
    else:
        path.write_text(text, "utf-8")


def turn(session: int, nonce: str, sent: float, end: float, **extra: Any) -> dict[str, Any]:
    return {
        "nonce": nonce,
        "session": session,
        "index": 0,
        "phase": "steady",
        "tier": extra.pop("tier", "idle"),
        "kind": "chat",
        "large": False,
        "prompt_characters": 10,
        "sent": sent,
        "response": sent + 0.1,
        "status": 200,
        "queued": extra.pop("queued", None),
        "queued_events": extra.pop("queued_events", 0),
        "queued_payloads_empty": extra.pop("queued_payloads_empty", True),
        "first_token": sent + 2.0,
        "first_delta": sent + 3.0,
        "end": end,
        "terminal": extra.pop("terminal", "done"),
        "error_code": extra.pop("error_code", None),
        "reasoning_events": 5,
        "delta_events": 5,
        "queued_after_token": False,
        **extra,
    }


@pytest.fixture
def run(tmp_path: Path) -> Path:
    """One 100-second phase (10 s warm-up), 30 completed turns, two failures, one refusal."""
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "scenario": {"name": "synthetic"},
                "runner": {"cpus_logical": 8, "memory_total": 2**34},
                "egress": {"1.1.1.1:443": "refused:ConnectionRefusedError"},
                "database": {"credit_ledger": {"settled": 30, "released": 2}},
                "sweeper_closures": 0,
                "exited_during_run": [],
            }
        ),
        "utf-8",
    )
    write_lines(
        tmp_path / "phases.jsonl",
        [
            {"phase": "steady", "kind": "closed", "level": 10, "start": 0.0, "seconds": 100.0,
             "warmup_seconds": 10.0, "provider": {}},
            {"phase": "drain", "start": 100.0},
        ],
    )  # fmt: skip
    turns = [
        turn(session=i % 10, nonce=f"{i:016x}", sent=10.0 + i * 2, end=10.0 + i * 2 + 20.0)
        for i in range(30)
    ]
    turns.append(
        turn(10, "f" * 16, 20.0, 25.0, terminal="error", error_code="provider_unavailable")
    )
    turns.append(turn(11, "e" * 16, 21.0, 21.5, terminal="transport_error"))
    turns.append(
        turn(12, "d" * 16, 22.0, 22.1, terminal="http_error", error_code="window_exhausted")
    )
    turns[0]["queued_events"] = 1
    turns[0]["queued"] = 10.5
    write_lines(tmp_path / "turns.jsonl", turns, compressed=True)
    samples = [
        {
            "t": float(t),
            "admission": {"leases": 5 if t < 50 else 10, "waiting": 3 if t < 60 else 0},
            "broker": {
                "interactive": 1 if t < 60 else 0,
                "post_turn": 0,
                "long_running": 0,
                "long_running_agent": 2 if t < 60 else 0,
            },
            "generations": {"queued": 1 if t < 60 else 0, "streaming": 5},
            "provider": {"in_flight": {CHAT_MODEL: 10 if t < 50 else 4}},
            "redis": {"commands_per_sec": 1000.0, "cpu_percent": 10.0, "used_memory": 2**20},
            "postgres": {"total": 40, "lock_waiting": 0},
            "processes": {
                "provider": {"cpu": 20.0, "rss": 2**27},
                "driver": {"cpu": 30.0, "rss": 2**27},
            },
            "host": {"cpu": 50.0},
        }
        for t in range(0, 100)
    ]
    write_lines(tmp_path / "timeseries.jsonl", samples)
    requests = []
    for i in range(30):
        nonce = f"{i:016x}"
        start = 1000.0 + 10.0 + i * 2  # provider clock = run clock + 1000
        requests.append(
            {
                "t": start,
                "route": "chat",
                "purpose": "router",
                "outcome": "ok",
                "nonce": nonce,
                "duration": 4.0,
                "model": CHAT_MODEL,
            }
        )
        requests.append(
            {
                "t": start + 5.0,
                "route": "chat",
                "purpose": "chat",
                "outcome": "ok",
                "nonce": nonce,
                "duration": 15.0,
                "model": CHAT_MODEL,
            }
        )
    requests.append({"t": 1050.0, "route": "chat", "purpose": "chat", "outcome": "busy_429"})
    write_lines(tmp_path / "provider-requests.jsonl", requests)  # fmt: skip
    (tmp_path / "provider-summary.json").write_text(
        json.dumps(
            {
                "peak_in_flight": {CHAT_MODEL: 10},
                "outcomes": {"ok": 60, "busy_429": 1},
                "final_behaviour": {"concurrency_limit": 10},
            }
        ),
        "utf-8",
    )
    (tmp_path / "clock.json").write_text(json.dumps({"provider_elapsed_at_run_start": 1000.0}))
    return tmp_path


def test_the_phase_report(run: Path) -> None:
    result = analysis.analyse(run)
    phase = result["phases"][0]
    assert phase["window_seconds"] == 90.0
    # 30 turns end between t=30 and t=88, all inside the window: 30 / 1.5 min.
    assert phase["throughput"]["completed"] == 30
    assert phase["throughput"]["turns_per_minute"]["estimate"] == pytest.approx(20.0)
    assert phase["latency_end_to_end"]["n"] == 30
    assert phase["latency_end_to_end"]["p50"]["estimate"] == 20.0
    assert phase["latency_first_token"]["p95"]["estimate"] == 2.0
    errors = phase["errors"]
    assert errors["turns"] == 33
    assert errors["entitlement_refusals"] == 1
    assert errors["failures"] == 2
    assert errors["outcomes"]["error:provider_unavailable"] == 1
    assert errors["outcomes"]["transport_error"] == 1
    assert 0 < errors["failure_rate"]["estimate"] < errors["failure_rate"]["high"]


def test_queueing_saturation_and_provider_join(run: Path) -> None:
    phase = analysis.analyse(run)["phases"][0]
    queueing = phase["queueing"]
    assert queueing["admission_waiting"]["max"] == 3
    assert queueing["provider_in_flight"]["max"] == 10
    # Leases 5 against 10 in flight before t=50, then 10 against 4: the mean of -5 and +6
    # weighted by 40 and 50 samples of the window.
    assert queueing["leased_but_idle_at_provider"]["mean"] == pytest.approx(
        (40 * -5 + 50 * 6) / 90, abs=1e-3
    )
    # Samples at t = 10..49 are at the limit of 10: 40 of the 90 in the window.
    assert queueing["share_of_time_at_limit"] == pytest.approx(40 / 90, abs=1e-4)
    assert queueing["turns_announcing_queued"] == 1
    assert queueing["long_running_agent_backlog"]["max"] == 2
    provider = phase["provider"]
    assert provider["chat_route_outcomes"] == {"ok": 60, "busy_429": 1}
    assert provider["answer_calls_per_completed_turn"] == {"1": 30}
    occupancy = phase["occupancy"]
    assert occupancy["slot_seconds_per_turn"]["estimate"] == 19.0
    assert occupancy["turns"] == 30
    gaps = phase["admission_gap_by_tier"]["idle"]
    # Router ends at start + 4; the answer arrives at start + 5.
    assert gaps["p50"]["estimate"] == pytest.approx(1.0)


def test_recovery_and_resources(run: Path) -> None:
    phase = analysis.analyse(run)["phases"][0]
    # Admission waiters and unclaimed turns are zero from t=60; thirty quiet seconds later it
    # counts from 60.
    assert phase["recovery"]["recovered_after_seconds"] == 60.0
    resources = phase["resources"]
    assert resources["processes"]["driver"]["cpu_percent"]["max"] == 30.0
    assert resources["postgres_connections"]["max"] == 40


def test_invariants(run: Path) -> None:
    checks = analysis.analyse(run)["invariants"]
    assert checks["I1_never_exceeds_provider_limit"]["holds"] is True
    assert checks["I2_no_hard_failure_under_saturation"]["holds"] is False
    assert checks["I2_no_hard_failure_under_saturation"]["failures_outside_fault_phases"] == 2
    assert checks["I3_queued_is_bare_and_before_tokens"]["holds"] is True
    assert checks["I4_no_hold_left_open"]["holds"] is True
    assert checks["V1_harness_not_the_bottleneck"]["holds"] is True
    assert checks["V2_no_egress"]["holds"] is True
    assert checks["V3_no_entitlement_refusals"]["holds"] is False


def test_an_over_limit_answer_breaks_the_first_invariant(run: Path) -> None:
    summary = json.loads((run / "provider-summary.json").read_text("utf-8"))
    summary["outcomes"]["over_limit_429"] = 1
    (run / "provider-summary.json").write_text(json.dumps(summary), "utf-8")
    assert analysis.analyse(run)["invariants"]["I1_never_exceeds_provider_limit"]["holds"] is False


def test_the_report_renders_every_run(
    run: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(capacity, "DRAWS", 500)
    out = tmp_path_factory.mktemp("report")
    # A directory of its own: `run`'s parent is pytest's shared base, which holds every other
    # test's files, and `report` renders each directory under `--runs` that has a manifest.
    runs = tmp_path_factory.mktemp("runs")
    shutil.copytree(run, runs / "synthetic")
    assert report.main(["--runs", str(runs), "--out", str(out)]) == 0
    rendered = (out / "report.md").read_text("utf-8")
    assert "Scenario `synthetic`" in rendered
    assert "I2_no_hard_failure_under_saturation | **no**" in rendered
    assert (
        json.loads((out / "report.json").read_text("utf-8"))["runs"][0]["scenario"] == "synthetic"
    )
    assert (runs / "synthetic" / "analysis.json").is_file()


def test_main_writes_analysis(run: Path) -> None:
    assert analysis.main([str(run)]) == 0
    assert json.loads((run / "analysis.json").read_text("utf-8"))["scenario"] == "synthetic"


def test_refusal_retries_are_traced_per_turn_and_purpose() -> None:
    calls = [
        {"t": 1.0, "nonce": "a", "purpose": "chat", "outcome": "busy_429"},
        {"t": 1.6, "nonce": "a", "purpose": "chat", "outcome": "ok"},
        {"t": 2.0, "nonce": "b", "purpose": "router", "outcome": "outage_503"},
        {"t": 3.0, "nonce": "c", "purpose": "chat", "outcome": "ok"},
        {"t": 4.0, "nonce": "d", "purpose": "chat", "outcome": "busy_429"},
        {"t": 4.5, "nonce": "d", "purpose": "chat", "outcome": "busy_429"},
        {"t": 5.0, "purpose": "chat", "outcome": "busy_429"},
    ]
    traced = analysis.refusal_retries(calls)
    assert traced == {
        "calls_refused": 3,
        "retried": 2,
        "answered_after_retry": 1,
        "attempts_from_first_refusal": {"1": 1, "2": 2},
    }
