"""The two provider-hosted judges' harness, over the committed generations and a recorded route.

What is held: the prompt carries no arm or configuration identity, a reply truncated at
`max_tokens` is retried rather than parsed, a judgment that never parses is a recorded failure
rather than a guessed score, a resumed run judges nothing twice, and the parser refuses what
the rubric does not allow.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from config.base import AppSettings
from eulen.accounts.pricing.catalog import ModelKey, default_catalog
from tools import thinking_judge as judge

VALID: dict[str, Any] = {
    "key_hits": [True] * 12,
    "correctness": 3,
    "completeness": 3,
    "reasoning": 4,
    "instruction_adherence": 4,
    "evidence_grounding": None,
    "usefulness": 3,
    "language_quality": 4,
    "hallucinations": 0,
    "traps_avoided": [True] * 12,
    "notes": "Covers the key.",
}


class Route:
    """The provider route, answering each judge from a script keyed by attempt."""

    def __init__(self, *, poison: str | None = None) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.poison = poison
        self._truncated_once = False

    def respond(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        prompt = body["messages"][1]["content"]
        finish, content = "stop", "```json\n" + json.dumps(VALID) + "\n```"
        if not self._truncated_once:
            self._truncated_once = True
            finish, content = "length", '{"key_hits": [true'
        elif self.poison is not None and self.poison in prompt:
            content = "I would rather not grade this."
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}, "finish_reason": finish}],
                "usage": {"prompt_tokens": 900, "completion_tokens": 300},
            },
        )


async def _no_wait(_seconds: float) -> None:
    """The retry pause is real; the test need not sit through it."""


@pytest.fixture
def routed(settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Route:
    configured = settings.model_copy(
        update={
            "inference_base_url": "https://inference.recorded/v1",
            "inference_api_key": "recorded",
            "model_gateway_base_url": "https://gateway.recorded/api/v1",
            "model_gateway_api_key": "recorded",
        }
    )
    monkeypatch.setattr(judge, "load_settings", lambda environment: configured)
    monkeypatch.setattr(judge, "JUDGMENTS_DIRECTORY", tmp_path)
    monkeypatch.setattr(asyncio, "sleep", _no_wait)
    route = Route()
    real = judge.Provider

    def provider(**options: Any) -> judge.Provider:
        return real(
            **options, client=httpx.AsyncClient(transport=httpx.MockTransport(route.respond))
        )

    monkeypatch.setattr(judge, "Provider", provider)
    return route


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_a_blinded_panel_scores_and_resumes(
    routed: Route, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert judge.main(["--split", "primary", "--limit", "6", "--concurrency", "2"]) == 0
    printed = capsys.readouterr().out
    spend = json.loads(printed[printed.index("{\n") :])["spend"]
    # §32.72: every answered reply is filed, the truncated one included.
    assert spend["activity"] == "reasoning_effort_evaluation"
    assert spend["calls"] == 7
    assert spend["output_tokens"] == 7 * 300

    written = _rows(tmp_path / "primary.jsonl")
    assert len(written) == 6
    assert {row["judge"] for row in written} <= {"A", "B"}
    # Six judgments plus the one truncated reply that was retried.
    assert len(routed.bodies) == 7
    units = {row["unit"] for row in judge.load_rows("primary")}
    for body in routed.bodies:
        prompt = body["messages"][1]["content"]
        assert body["temperature"] == judge.JUDGE_TEMPERATURE
        assert body["reasoning_effort"] == judge.JUDGE_EFFORT
        # A unit key names its arm (`scenario|language|effort`); none may reach a judge.
        assert not any(unit in prompt for unit in units)
    for row in written:
        assert row["scores"]["evidence_grounding"] is None
        assert row["judge_usage"] == {"prompt_tokens": 900, "completion_tokens": 300}
        assert 0 < row["composite"] <= 4

    asked = len(routed.bodies)
    assert judge.main(["--split", "primary", "--limit", "4", "--resume"]) == 0
    resumed = _rows(tmp_path / "primary.jsonl")
    keys = [(row["unit"], row["turn"], row["judge"]) for row in resumed]
    assert len(keys) == len(set(keys)) == 10
    assert len(routed.bodies) == asked + 4


@pytest.mark.parametrize("name", ["A", "B"])
def test_each_judge_is_priced_as_its_own_model(
    routed: Route, settings: AppSettings, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    assert judge.main(["--split", "primary", "--limit", "2", "--judge", name]) == 0
    printed = capsys.readouterr().out
    spend = json.loads(printed[printed.index("{\n") :])["spend"]

    [judged] = [each for each in judge.JUDGES if each.name == name]
    provider = settings.model_gateway_provider if judged.gateway else settings.inference_provider
    price = default_catalog().model_price(
        ModelKey(provider, judged.model, settings.inference_service_tier), datetime.now(UTC)
    )
    # Two judgments and the truncated reply that was retried, at 900 tokens in and 300 out.
    assert Decimal(spend["real_cost_usd"]) == 3 * price.cost_usd(
        input_tokens=900, cached_input_tokens=0, output_tokens=300
    )


def test_a_judgment_that_never_parses_is_a_failure_not_a_score(
    routed: Route, tmp_path: Path
) -> None:
    routed.poison = "Candidate answer id"

    assert judge.main(["--split", "primary", "--limit", "2", "--judge", "B"]) == 1

    assert _rows(tmp_path / "primary.jsonl") == []


def test_no_route_or_no_generations_is_unrunnable(
    routed: Route, settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert judge.main(["--split", "never-run"]) == 2
    monkeypatch.setattr(judge, "load_settings", lambda environment: settings)
    assert judge.main(["--split", "primary"]) == 2


class TestTheParser:
    def test_a_fenced_object_with_short_key_hits_is_read_as_returned(self) -> None:
        reply = "Here:\n```json\n" + json.dumps({**VALID, "key_hits": [True, False]}) + "\n```"
        parsed = judge.parse_judgment(reply, trap_count=2, key_count=5)
        assert parsed["key_hits"] == [True, False]
        assert parsed["traps_avoided"] == [True, True]

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"correctness": None}, "may not be null"),
            ({"reasoning": 5}, "out of range"),
            ({"key_hits": []}, "key_hits must be"),
        ],
    )
    def test_what_the_rubric_forbids_is_refused(self, change: dict[str, Any], message: str) -> None:
        with pytest.raises(ValueError, match=message):
            judge.parse_judgment(json.dumps({**VALID, **change}), trap_count=1, key_count=1)

    def test_a_missing_dimension_or_no_object_is_refused(self) -> None:
        incomplete = {key: value for key, value in VALID.items() if key != "usefulness"}
        with pytest.raises(ValueError, match="omitted 'usefulness'"):
            judge.parse_judgment(json.dumps(incomplete), trap_count=1, key_count=1)
        with pytest.raises(ValueError, match="no JSON object"):
            judge.parse_judgment("no object here", trap_count=1, key_count=1)

    def test_an_all_null_composite_is_zero(self) -> None:
        assert judge.composite({}) == 0.0


def test_the_prompt_carries_history_and_evidence_but_no_configuration() -> None:
    row = {
        "language": "ar",
        "question": "Q?",
        "answer": "",
        "retrieved_contexts": ["x" * 50],
        "arm": "xhigh",
    }
    prompt = judge.build_prompt(
        row=row,
        turn_spec={"key": ["k1"], "traps": ["t1"]},
        history=[("earlier?", "earlier.")],
        candidate_id="C-1",
        evidence_characters=10,
    )
    assert "CONVERSATION SO FAR" in prompt
    assert "x" * 10 in prompt and "x" * 11 not in prompt
    assert "(the assistant produced nothing)" in prompt
    assert "xhigh" not in prompt
