"""The reasoning-effort sweep, through the shipping turn path with a recorded provider.

What is held: every turn of a unit goes out at the arm's pinned wire effort, is metered and
settled like a student's, and is written with its settlement read back from the production
rows; a resumed sweep skips what is complete and clean; a provider failure stops the unit at
the failing turn rather than asking later turns without their context.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from config.base import AppSettings
from tests.eulen.chat.conftest import answering, failing
from tests.eulen.inference.conftest import Recorder
from tests.tools.product_path import harness_settings, recorded_route
from tools import thinking_effort as sweep

SCENARIO = "chem-diprotic-titration"


@pytest.fixture
def configured(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AppSettings:
    settings = harness_settings(api_settings)
    monkeypatch.setattr(sweep, "load_settings", lambda environment: settings)
    monkeypatch.setattr(sweep, "RUNS_DIRECTORY", tmp_path)
    return settings


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _efforts(recorder: Recorder) -> list[str | None]:
    bodies = [json.loads(request.content) for request in recorder.requests]
    return [body.get("reasoning_effort") for body in bodies if body.get("stream")]


def test_a_unit_is_answered_metered_and_settled_at_its_pinned_effort(
    configured: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    recorder = Recorder()
    recorded_route(monkeypatch, answering(recorder=recorder))

    arguments = ["--split", "primary", "--scenario", SCENARIO, "--arm", "xhigh"]
    assert sweep.main([*arguments, "--language", "en"]) == 0

    rows = _rows(tmp_path / "primary.jsonl")
    assert [row["turn"] for row in rows] == [1, 2, 3]
    assert {row["arm"] for row in rows} == {"xhigh"}
    assert all(row["error"] is None and row["answer"] for row in rows)
    assert {row["ledger_status"] for row in rows} == {"settled"}
    assert all(row["settled_credits"] is not None for row in rows)
    assert _efforts(recorder) == ["xhigh"] * 3
    assert {row["wire_effort"] for row in rows} == {"xhigh"}

    # A resumed sweep finds the unit complete and asks the provider nothing.
    asked = len(recorder.requests)
    assert sweep.main([*arguments, "--language", "en", "--resume"]) == 0
    assert len(recorder.requests) == asked
    assert len(_rows(tmp_path / "primary.jsonl")) == 3


def test_a_provider_failure_stops_the_unit_at_that_turn(
    configured: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    recorded_route(monkeypatch, failing(503))

    assert (
        sweep.main(["--scenario", SCENARIO, "--arm", "low", "--language", "ar", "--label", "x"])
        == 0
    )

    (row,) = _rows(tmp_path / "x.jsonl")
    assert row["turn"] == 1
    assert row["error"] is not None
    assert row["answer"] == ""


def test_nothing_to_run_or_nowhere_to_run_is_unrunnable(
    configured: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sweep.main(["--scenario", "no-such-scenario"]) == 2
    unrouted = configured.model_copy(update={"inference_base_url": None})
    monkeypatch.setattr(sweep, "load_settings", lambda environment: unrouted)
    assert sweep.main(["--scenario", SCENARIO]) == 2
    undatabased = configured.model_copy(update={"database_url": None})
    monkeypatch.setattr(sweep, "load_settings", lambda environment: undatabased)
    assert sweep.main(["--scenario", SCENARIO]) == 2


def test_resume_counts_only_complete_clean_units(tmp_path: Path) -> None:
    path = tmp_path / "runs.jsonl"
    rows = [
        {"unit": "a", "turn": 1, "error": None},
        {"unit": "a", "turn": 2, "error": "provider_unavailable"},
        {"unit": "a", "turn": 2, "error": None},
        {"unit": "a", "turn": 3, "error": None},
        {"unit": "b", "turn": 1, "error": None},
        {"unit": "c", "turn": 1, "error": None},
        {"unit": "c", "turn": 2, "error": None},
        {"unit": "c", "turn": 3, "error": "provider_unavailable"},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n\n", encoding="utf-8")
    assert sweep._already_done(path) == {"a"}
    assert sweep._already_done(tmp_path / "absent.jsonl") == set()


def test_a_retried_turn_keeps_its_answer_over_a_later_failure() -> None:
    """A failed row has no usage, cost or answer; letting it shadow a real answer would
    silently drop the measurement. Between two answers, or two failures, the later wins."""
    rows = [
        {"unit": "a", "turn": 1, "error": None, "answer": "first"},
        {"unit": "a", "turn": 1, "error": "provider_unavailable", "answer": ""},
        {"unit": "b", "turn": 1, "error": "provider_unavailable", "answer": ""},
        {"unit": "b", "turn": 1, "error": None, "answer": "recovered"},
        {"unit": "c", "turn": 1, "error": None, "answer": "old"},
        {"unit": "c", "turn": 1, "error": None, "answer": "new"},
    ]

    kept = {row["unit"]: row["answer"] for row in sweep.deduplicate(rows)}

    assert kept == {"a": "first", "b": "recovered", "c": "new"}
