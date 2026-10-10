"""`tools/capacity_sim/capacity.py`: Little's law and Erlang C, and the model built on them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.capacity_sim import capacity
from tools.capacity_sim.capacity import PROVIDER_SLOTS, break_even, demand, erlang_c


def test_erlang_c_matches_closed_forms() -> None:
    # M/M/1: the probability of waiting is the utilisation.
    assert erlang_c(1, 0.6) == pytest.approx(0.6)
    # M/M/2 at one Erlang: 1/3 (Kleinrock, Queueing Systems I, eq. 3.40).
    assert erlang_c(2, 1.0) == pytest.approx(1 / 3)
    # Unstable: everyone waits.
    assert erlang_c(200, 200.0) == 1.0
    assert erlang_c(200, 250.0) == 1.0


def test_demand_is_littles_law() -> None:
    row = demand(sessions=600, slot_seconds=100.0, turns=3, seconds=600)
    # 600 sessions × 3 turns / 600 s = 3 turns/s; × 100 s = 300 slots.
    assert row["turns_per_second"] == 3.0
    assert row["slots_demanded"] == 300.0
    assert row["fits"] is False
    # Excess arrivals: 3/s against 200 slots / 100 s = 2/s served → 60 turns/min of backlog.
    assert row["backlog_growth_turns_per_minute"] == 60.0
    under = demand(sessions=100, slot_seconds=100.0, turns=3, seconds=600)
    assert under["fits"] is True
    assert under["mean_wait_seconds"] == pytest.approx(0.0, abs=1e-6)


def test_break_even_inverts_demand() -> None:
    sessions = break_even(slot_seconds=150.0, turns=3, seconds=600)
    assert demand(sessions, 150.0, 3, 600)["slots_demanded"] == pytest.approx(PROVIDER_SLOTS)


def test_the_model_runs_on_the_committed_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(capacity, "DRAWS", 2_000)
    analysis = tmp_path / "analysis.json"
    analysis.write_text(
        json.dumps(
            {
                "scenario": "stepped",
                "phases": [
                    {
                        "phase": "step-100",
                        "occupancy": {
                            "slot_seconds_per_turn": {
                                "estimate": 180.0,
                                "low": 170.0,
                                "high": 190.0,
                            }
                        },
                    },
                    {"phase": "step-200", "occupancy": None},
                ],
            }
        ),
        "utf-8",
    )
    result = capacity.model([analysis])
    medium = result["by_dial"]["medium"]
    parts = medium["slot_seconds"]
    assert parts["total"] == pytest.approx(
        parts["router"] + parts["answer"] + parts["memory_judge"] + parts["title_amortised"],
        abs=0.05,
    )
    assert result["by_dial"]["high"]["slot_seconds"]["answer"] > parts["answer"]
    assert result["from_simulation"] == [
        {
            "run": "stepped",
            "phase": "step-100",
            "slot_seconds_per_turn": {"estimate": 180.0, "low": 170.0, "high": 190.0},
            "break_even_sessions": round(break_even(180.0, 3.0, 600.0)),
            "conservative_year1": demand(1_692, 180.0, 3.0, 600.0),
        }
    ]
    assert result["session_shape"]["status"] == "ASSUMED"
    assert len(result["timing_model"]["provenance"]) == 4


def test_main_writes_the_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capacity, "DRAWS", 500)
    assert capacity.main(["--out", str(tmp_path)]) == 0
    written = json.loads((tmp_path / "capacity.json").read_text("utf-8"))
    assert written["provider_slots"] == 200
