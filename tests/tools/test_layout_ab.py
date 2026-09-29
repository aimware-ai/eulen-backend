"""The prompt-layout A/B: its committed verdict reproduced, and its run on the real turn path.

`report` over the committed generations and judgments must rebuild
`eval/layout/statistics.json` byte for byte. `run` drives both layouts through the shipping
turn path with a recorded provider; the `legacy` arm must be the shipping assembly with the
passage block moved back in front of the history — the same messages, one permuted.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from config.base import AppSettings
from eulen.data.engine import Database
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


def test_a_unit_that_fails_or_mis_records_is_listed_and_the_run_is_incomplete(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One unit whose turns raise, one whose recorded assemblies do not pair with its rows:
    both are named in the manifest, neither writes a row, and the run exits incomplete."""
    from tools import thinking_effort

    settings = harness_settings(api_settings)
    monkeypatch.setattr(layout_ab, "load_settings", lambda environment: settings)
    monkeypatch.setattr(layout_ab, "RUNS_DIRECTORY", tmp_path)
    provider = Provider(needs_retrieval=True)
    recorded_route(monkeypatch, provider.respond)
    real_run_unit = thinking_effort.run_unit
    calls: list[int] = []

    async def faulty(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the unit fell over")
        rows = await real_run_unit(*args, **kwargs)
        return rows[:-1]  # one row lost after its assembly was recorded

    monkeypatch.setattr(thinking_effort, "run_unit", faulty)
    out = tmp_path / "run.json"

    status = layout_ab.main(
        ["run", "--label", "faulty", "--scenario", GROUNDED, "--limit", "2", "--out", str(out)]
    )

    assert status == layout_ab.EXIT_INCOMPLETE
    manifest = json.loads(out.read_text(encoding="utf-8"))
    assert manifest["units_this_invocation"] == 2
    assert manifest["rows_written_this_invocation"] == 0
    errors = [failure["error"] for failure in manifest["failures"]]
    assert errors[0] == "RuntimeError('the unit fell over')"
    assert errors[1] == "recorded 3 assemblies for 2 rows"
    assert (tmp_path / "faulty.jsonl").read_text(encoding="utf-8") == ""


def test_only_a_unit_with_three_clean_turns_counts_as_complete(tmp_path: Path) -> None:
    runs = tmp_path / "runs.jsonl"
    rows = [
        *({"unit": "a|en|current", "turn": turn, "error": None} for turn in (1, 2, 3)),
        {"unit": "b|en|current", "turn": 1, "error": None},
        {"unit": "b|en|current", "turn": 2, "error": "timeout"},
        {"unit": "b|en|current", "turn": 3, "error": None},
    ]
    runs.write_text("\n\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

    assert layout_ab._complete_units(runs) == {"a|en|current"}
    assert layout_ab._complete_units(tmp_path / "absent.jsonl") == set()


def test_a_label_without_generations_or_judgments_is_unrunnable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(layout_ab, "RUNS_DIRECTORY", tmp_path)
    monkeypatch.setattr(layout_ab, "REPOSITORY_ROOT", tmp_path)

    status, payload = layout_ab.analyse("unrun")
    assert status == layout_ab.EXIT_UNRUNNABLE
    assert "no generations" in payload["error"]
    # The report's `--out` defaults to the committed verdict; an unrunnable label writes nothing.
    verdict = tmp_path / "verdict" / "statistics.json"
    assert layout_ab.main(["report", "--label", "unrun", "--out", str(verdict)]) == 2
    assert not verdict.exists()

    (tmp_path / "unrun.jsonl").write_text(
        json.dumps({"unit": "a|en|current", "arm": "current", "turn": 1}) + "\n",
        encoding="utf-8",
    )
    status, payload = layout_ab.analyse("unrun")
    assert status == layout_ab.EXIT_UNRUNNABLE
    assert "tools.thinking_judge" in payload["error"]


def test_the_analysis_omits_what_nothing_measured(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The committed run, altered three ways: no turn grounded, one rubric dimension that no
    judge scored, and a judgment from outside the deciding panel. The report carries no
    grounded-turn metrics, no line for the unscored dimension, and ignores the outsider."""
    committed = layout_ab.RUNS_DIRECTORY / "layout-ab.jsonl"
    judged = layout_ab.REPOSITORY_ROOT / "eval" / "thinking" / "judgments" / "layout-ab.jsonl"
    runs = [json.loads(line) for line in committed.read_text(encoding="utf-8").splitlines()]
    judgments = [json.loads(line) for line in judged.read_text(encoding="utf-8").splitlines()]
    for row in runs:
        row["grounded"] = False
    for row in judgments:
        row["scores"]["usefulness"] = None
    judgments.append({**judgments[0], "judge": "outside-the-panel"})

    judgments_directory = tmp_path / "eval" / "thinking" / "judgments"
    judgments_directory.mkdir(parents=True)
    (tmp_path / "altered.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in runs), encoding="utf-8"
    )
    (judgments_directory / "altered.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in judgments),
        encoding="utf-8",
    )
    monkeypatch.setattr(layout_ab, "RUNS_DIRECTORY", tmp_path)
    monkeypatch.setattr(layout_ab, "REPOSITORY_ROOT", tmp_path)

    out = tmp_path / "statistics.json"
    assert layout_ab.main(["report", "--label", "altered", "--out", str(out)]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert json.loads(out.read_text(encoding="utf-8")) == payload
    assert "usefulness" not in payload["dimensions"]
    assert payload["objective"]["grounded_turns"] == {"current": {}, "legacy": {}}
    assert payload["judges"]["judgments"] == len(judgments)


def test_a_dimension_no_pair_scored_reports_only_the_per_judge_split() -> None:
    robustness = layout_ab._dimension_robustness([], "correctness")

    assert set(robustness) == {"per_judge"}
    assert all(entry["n_paired"] == 0 for entry in robustness["per_judge"].values())


async def test_a_generation_that_no_longer_exists_has_no_citation_metrics(
    database: Database,
) -> None:
    """A run record can outlive the generation it names — retention prunes the row, and a
    re-analysis replays an older campaign. There is then nothing to read, and the metric is
    empty rather than an error: a missing turn is not a failed one."""
    assert await layout_ab._citation_metrics(database, uuid.uuid4(), ()) == {}
