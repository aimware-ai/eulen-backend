"""B6's decision record derives from its evidence, and the live half records what it asked.

`tools.memory_eval report --check` re-derives the whole record byte for byte in its own CI step,
because its full ranking grid under coverage tracing outruns a test timeout. These tests hold the
same derivation inside the suite on a narrowed grid — the adopted and incumbent configurations —
which is every rule the record applies except the search itself, and they drive the extraction
measurement against a provider that answers from the test.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from eulen.inference.client import InferenceRequest, Usage
from eulen.inference.structured import StructuredOutputError, StructuredResult
from eulen.knowledge.evaluation import memory as gold_set
from eulen.memory.lifecycle import MemoryAction
from tools import memory_eval

RECORD = json.loads(memory_eval.RECORD.read_text(encoding="utf-8"))


@pytest.mark.timeout(900)
def test_every_decision_derives_from_the_committed_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a grid of the adopted and incumbent configurations, the record's own rules reach the
    record's own decisions — embedding, corpus, cap, ceiling, extraction and the production
    block Tier 1 reproduces."""
    adopted = memory_eval.production_ranking()
    monkeypatch.setattr(memory_eval, "grid", lambda: [adopted, memory_eval.INCUMBENT_RANKING])

    derived = memory_eval.derive()

    decisions = derived["decisions"]
    for name in ("embedding", "corpus", "cap", "ceiling", "extraction"):
        assert decisions[name] == RECORD["decisions"][name], name
    assert decisions["ranking"]["adopted"] == RECORD["decisions"]["ranking"]["adopted"]
    assert decisions["ranking"]["space"]["configurations"] == 2
    assert derived["production"] == RECORD["production"]
    assert derived["gold"] == RECORD["gold"]


def test_report_checks_the_record_against_what_derives(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(memory_eval, "derive", lambda: RECORD)
    assert memory_eval.report(check=True)[0] == memory_eval.EXIT_OK

    monkeypatch.setattr(memory_eval, "derive", lambda: {**RECORD, "schema": 0})
    status, payload = memory_eval.report(check=True)
    assert status == memory_eval.EXIT_INCOMPLETE
    assert "does not derive" in payload["error"]

    written = tmp_path / "eval" / "launch" / "memory_parameters.json"
    written.parent.mkdir(parents=True)
    monkeypatch.setattr(memory_eval, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(memory_eval, "RECORD", written)
    assert memory_eval.report(check=False)[0] == memory_eval.EXIT_OK
    assert json.loads(written.read_text(encoding="utf-8")) == {**RECORD, "schema": 0}


def test_the_command_line_reports_and_refuses_an_unrecorded_model(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(memory_eval, "derive", lambda: RECORD)
    assert memory_eval.main(["report", "--check"]) == memory_eval.EXIT_OK
    assert "checked" in json.loads(capsys.readouterr().out)

    refused = memory_eval.main(["measure", "--run", "r", "--similar-vectors", "no/such-model"])
    assert refused == memory_eval.EXIT_UNRUNNABLE
    assert "no recorded vectors" in json.loads(capsys.readouterr().out)["error"]


class _Spend:
    def __init__(self) -> None:
        self.recorded: list[int] = []

    async def record(self, usage: Any, **_: Any) -> None:
        self.recorded.append(usage.input_tokens)


class _Judge:
    """A provider that keeps every request and answers each case as the case expects, except
    that it refuses every call the incumbent arm makes."""

    def __init__(self) -> None:
        self.requests: list[InferenceRequest] = []

    async def parse(self, request: InferenceRequest, schema: type[Any]) -> StructuredResult[Any]:
        self.requests.append(request)
        if schema is memory_eval.IncumbentJudgement:
            thrown_away = Usage(input_tokens=7, cached_input_tokens=0, output_tokens=1)
            raise StructuredOutputError("refused", discarded=(thrown_away,))
        return StructuredResult(
            value=schema(action=MemoryAction.NOOP),
            usage=Usage(input_tokens=11, cached_input_tokens=3, output_tokens=2),
        )


def test_the_extraction_measurement_records_each_answer_and_its_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D10's stage, end to end: its own inputs are merged with the recorded evidence, every
    case is put to every arm, the marked arm alone carries the mark, and a refused call is
    recorded as an error with the attempts it threw away still charged."""
    gold = gold_set.load(memory_eval.DIRECTORY)
    judge = _Judge()
    monkeypatch.setattr(memory_eval, "StructuredOutput", lambda _client: judge)
    monkeypatch.setattr(memory_eval, "build_inference_client", lambda _settings: None)
    confirm = json.loads(
        (memory_eval.EVIDENCE / "confirm-inputs-37132468754.json").read_text(encoding="utf-8")
    )
    inputs = memory_eval.ConfirmInputs(
        vectors={key: gold_set.decode_vector(value) for key, value in confirm["vectors"].items()},
        lexemes=confirm["lexemes"],
    )
    settings: Any = type("Settings", (), {"inference_model": "judge/model"})()
    arms = [memory_eval.Arm.parse(name) for name in ("P1c-similar", "P1d-similar", "P0-recent")]
    spend: Any = _Spend()

    rows = asyncio.run(
        memory_eval.measure_extraction(
            settings,
            gold,
            gold_set.CONFIRM,
            arms,
            1,
            spend,
            memory_eval._named("Qwen/Qwen3-Embedding-0.6B:plain"),
            inputs,
        )
    )

    confirming = [case for case in gold.cases if case.split == gold_set.CONFIRM]
    assert len(rows) == len(confirming) * len(arms)
    answered = [row for row in rows if row["arm"] != "P0-recent"]
    assert all(row["error"] is None and row["action"] == "noop" for row in answered)
    assert all(row["error"] == "StructuredOutputError" for row in rows if row["arm"] == "P0-recent")
    assert sorted(set(spend.recorded)) == [7, 11]
    bodies = [request.messages[-1].content for request in judge.requests]
    assert any(memory_eval.CONTRADICTED in body for body in bodies)
    assert sum(memory_eval.CONTRADICTED in body for body in bodies) <= len(confirming)
