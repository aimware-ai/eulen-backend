"""Judge C's blinded packets and the way back in, against the committed evidence.

`emit` over the committed generations, with §12c's three exclusions, must draw exactly the
committed manifest; `ingest` over the committed manifest and score files must produce exactly
the judge-C rows committed to `judgments/primary.jsonl`. Between them that is the whole
round trip, and the blinding is checked on what `emit` actually writes.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from tools import thinking_subagent as subagent
from tools.thinking_judge import RUBRIC_BLOCK, SYSTEM_PROMPT

EXCLUDED = ("bio-biofilm-nanodecoy", "med-nafld-mafld", "epi-covid-periodicity")


def _judge_c(path: Path) -> list[dict[str, Any]]:
    """Judge C's rows, in (unit, turn) order.

    Ordered rather than compared as written, because the committed file was built by several
    `ingest` runs as score files arrived — each run appends what is new — so its row order is
    the order the sub-agents finished in, which no single re-run reproduces. Every row's
    content is compared exactly.
    """
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return sorted(
        (row for row in rows if row["judge"] == subagent.JUDGE_NAME),
        key=lambda row: (row["unit"], row["turn"]),
    )


def test_emit_draws_the_committed_subsample_and_blinds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    committed = json.loads(
        (subagent.SUBAGENT / "primary" / "manifest.json").read_text(encoding="utf-8")
    )
    monkeypatch.setattr(subagent, "SUBAGENT", tmp_path)
    (tmp_path / "primary").mkdir()
    (tmp_path / "primary" / "batch-99.json").write_text("stale", encoding="utf-8")

    arguments = ["emit", "--split", "primary"]
    for scenario in EXCLUDED:
        arguments += ["--exclude-scenario", scenario]
    assert subagent.main(arguments) == 0

    drawn = json.loads((tmp_path / "primary" / "manifest.json").read_text(encoding="utf-8"))
    assert drawn == committed
    assert not (tmp_path / "primary" / "batch-99.json").exists()

    batches = sorted((tmp_path / "primary").glob("batch-*.json"))
    assert len(batches) == -(-len(committed["items"]) // subagent.BATCH_SIZE)
    identifying = {"arm", "unit", "effort", "scenario_id", "answer_characters", "latency"}
    for batch in batches:
        payload = json.loads(batch.read_text(encoding="utf-8"))
        assert payload["instructions"] == SYSTEM_PROMPT
        assert payload["rubric"] == RUBRIC_BLOCK
        for item in payload["items"]:
            assert not identifying & set(item)
            assert item["candidate_id"] in committed["items"]


def test_ingest_reproduces_the_committed_judge_c_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    committed = _judge_c(subagent.THINKING / "judgments" / "primary.jsonl")
    monkeypatch.setattr(subagent, "THINKING", tmp_path)

    assert subagent.main(["ingest", "--split", "primary"]) == 0

    assert _judge_c(tmp_path / "judgments" / "primary.jsonl") == committed

    # A second ingest writes nothing twice.
    assert subagent.main(["ingest", "--split", "primary"]) == 0
    assert _judge_c(tmp_path / "judgments" / "primary.jsonl") == committed


def test_ingest_refuses_what_it_cannot_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = subagent.SUBAGENT / "primary"
    working = tmp_path / "subagent"
    (working / "primary").mkdir(parents=True)
    shutil.copy(source / "manifest.json", working / "primary" / "manifest.json")
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))["items"]
    first, second = list(manifest)[:2]
    good = json.loads((source / "scores-01.json").read_text(encoding="utf-8"))
    by_id = {entry["candidate_id"]: entry for entry in good}
    entry = by_id.get(first) or good[0]
    (working / "primary" / "scores-01.json").write_text(
        json.dumps(
            [
                entry,
                entry,  # a duplicate id
                {"candidate_id": "X-unknown"},
                {"candidate_id": second, "scores": "not a judgment"},
            ]
        ),
        encoding="utf-8",
    )
    (working / "primary" / "scores-02.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(subagent, "SUBAGENT", working)
    monkeypatch.setattr(subagent, "THINKING", tmp_path / "thinking")

    payload = subagent.ingest("primary")

    assert payload["ingested"] == 1
    errors = [failure["error"] for failure in payload["failures"]]
    assert any(error.startswith("duplicate id") for error in errors)
    assert any(error.startswith("unknown id") for error in errors)
    assert any("JSONDecodeError" in error for error in errors)
    assert any(failure.get("id") == second for failure in payload["failures"])
    assert payload["missing_count"] == len(manifest) - 2


def test_nothing_to_emit_or_ingest_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subagent, "SUBAGENT", tmp_path)
    assert subagent.main(["ingest", "--split", "holdout"]) == 2
    monkeypatch.setattr(subagent, "THINKING", tmp_path)
    assert subagent.main(["emit", "--split", "holdout"]) == 2
