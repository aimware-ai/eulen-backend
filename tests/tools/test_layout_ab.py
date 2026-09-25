"""The prompt-layout A/B: its committed verdict reproduced, and its run on the real turn path.

`report` over the committed generations and judgments must rebuild
`eval/layout/statistics.json` byte for byte. `run` drives both layouts through the shipping
turn path with a recorded provider; the `legacy` arm must be the shipping assembly with the
passage block moved back in front of the history — the same messages, one permuted.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from config.base import AppSettings
from eulen.knowledge.passages import GROUNDING_OPEN
from tests.tools.product_path import Provider, harness_settings, recorded_route
from tools import layout_ab

GROUNDED = "ml-load-forecasting"


def test_the_committed_verdict_is_reproduced(tmp_path: Path) -> None:
    out = tmp_path / "statistics.json"

    assert layout_ab.main(["report", "--out", str(out)]) == 0

    committed = layout_ab.REPORT_DIRECTORY / "statistics.json"
    assert out.read_text(encoding="utf-8") == committed.read_text(encoding="utf-8")


def _position_of_passages(body: dict[str, Any]) -> int | None:
    for index, message in enumerate(body["messages"]):
        content = message.get("content")
        if isinstance(content, str) and GROUNDING_OPEN in content:
            return index
    return None


def test_both_layouts_run_and_only_the_passage_block_moves(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = harness_settings(api_settings)
    monkeypatch.setattr(layout_ab, "load_settings", lambda environment: settings)
    monkeypatch.setattr(layout_ab, "RUNS_DIRECTORY", tmp_path)
    provider = Provider(needs_retrieval=True)
    recorded_route(monkeypatch, provider.respond)
    out = tmp_path / "run.json"

    arguments = ["run", "--label", "ab", "--scenario", GROUNDED, "--concurrency", "1"]
    assert layout_ab.main([*arguments, "--out", str(out)]) == 0

    rows = [json.loads(line) for line in (tmp_path / "ab.jsonl").read_text("utf-8").splitlines()]
    assert {row["arm"] for row in rows} == {"legacy", "current"}
    assert len(rows) == 12  # two layouts x two languages x three dependent turns
    assert all(row["error"] is None for row in rows)
    manifest = json.loads(out.read_text(encoding="utf-8"))
    assert manifest["units_in_output"] == 4
    assert manifest["rows_in_output"] == 12

    generations = provider.bodies("chat")
    positions = [_position_of_passages(body) for body in generations]
    grounded = [(body, at) for body, at in zip(generations, positions, strict=True) if at]
    assert grounded, "no turn grounded; the reorder was never exercised"
    # In the shipping order the passages sit immediately before the question; in the legacy
    # order they sit before the history. On a later turn the two cannot coincide.
    later = [(body, at) for body, at in grounded if len(body["messages"]) > 4]
    assert {at == len(body["messages"]) - 2 for body, at in later} == {True, False}

    # A resumed run over a finished label stands nothing up and refreshes the manifest.
    asked = len(provider.requests)
    assert layout_ab.main([*arguments, "--resume", "--out", str(out)]) == 0
    assert len(provider.requests) == asked
    assert json.loads(out.read_text(encoding="utf-8"))["units_this_invocation"] == 0


def test_nothing_to_run_or_nowhere_to_run_is_unrunnable(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert layout_ab.main(["run", "--scenario", "no-such-scenario"]) == 2
    settings = harness_settings(api_settings)
    for broken in ({"inference_base_url": None}, {"database_url": None}):
        unusable = settings.model_copy(update=broken)
        monkeypatch.setattr(layout_ab, "load_settings", lambda environment, s=unusable: s)
        assert layout_ab.main(["run", "--scenario", GROUNDED]) == 2


def test_no_command_prints_help() -> None:
    assert layout_ab.main([]) == 2


def test_an_assembly_without_passages_is_left_alone() -> None:
    from eulen.inference.context import Assembly
    from eulen.inference.wire import Message, WireRole

    assembled = Assembly(
        messages=(
            Message(role=WireRole.SYSTEM, content="A"),
            Message(role=WireRole.USER, content="Q"),
        ),
        estimated_tokens=2,
        context_hash="h",
        dropped_history_messages=0,
        dropped_memories=0,
        dropped_passages=0,
    )
    assert layout_ab._reordered(assembled) is assembled
