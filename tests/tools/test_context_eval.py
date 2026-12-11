"""The context measurement (`eval/context`): the recorded numbers are what the code produces."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.ledger import Purpose
from eulen.chat.compaction import COMPACTION_INSTRUCTION
from eulen.inference.client import Completion, InferenceRequest, Usage
from eulen.inference.wire import Message
from tests.eulen.inference.conftest import LEVELS
from tools import context_eval
from tools.paths import REPOSITORY_ROOT

RECORDED = REPOSITORY_ROOT / "eval/context/results-2026-12-11.json"


@pytest.fixture(scope="module")
def recorded() -> dict[str, Any]:
    read: dict[str, Any] = json.loads(RECORDED.read_text(encoding="utf-8"))
    return read


@pytest.mark.parametrize("language", context_eval.LANGUAGES)
def test_the_recorded_numbers_are_the_shipped_code_s(
    recorded: dict[str, Any], language: str
) -> None:
    """A change to the matcher, the words it ignores or the threshold moves these, and has to
    record what it moved. Latency is this machine's and is left out."""
    for split in ("tune", "held_out"):
        assert context_eval.coverage(language, split) == recorded[language]["coverage"][split]
    assert context_eval.restraint(language) == recorded[language]["restraint"]
    assert context_eval.evidence(language) == recorded[language]["evidence"]
    assert context_eval.short_thread(language) == recorded[language]["short_thread"]


@pytest.mark.parametrize("language", context_eval.LANGUAGES)
def test_every_probe_asks_for_words_its_own_answer_holds(language: str) -> None:
    """A probe whose words are nowhere would count as a miss the code could never avoid."""
    held = context_eval.conversation(language)
    answers = dict(zip(held.pairs, held.messages[1::2], strict=True))

    for probe in context_eval._read(context_eval.PROBES):
        if probe["language"] == language:
            assert probe["needle"] in answers[probe["about"]].content, probe["id"]


def _settings() -> AppSettings:
    return load_settings(Environment.TEST).model_copy(update={"inference_model": "deepseek-flash"})


class _Client:
    """The served model, answering with what its prompt holds."""

    levels = LEVELS

    def __init__(self) -> None:
        self.requests: list[InferenceRequest] = []

    async def complete(self, request: InferenceRequest) -> Completion:
        self.requests.append(request)
        text = "\n".join(message.content for message in request.messages)
        return Completion(
            message=Message.assistant("notes" if request.purpose is Purpose.COMPACTION else text),
            usage=Usage(input_tokens=1_000, cached_input_tokens=0, output_tokens=10),
            finish_reason="stop",
            provider_request_id=None,
        )


async def test_the_live_run_compares_the_same_question_from_every_arm(
    monkeypatch: pytest.MonkeyPatch, recorded: dict[str, Any]
) -> None:
    """A model that repeats its prompt is right exactly where its prompt held the words, so the
    live arms must agree with the free measurement."""
    client = _Client()
    monkeypatch.setattr(context_eval, "build_inference_client", lambda _: client)
    monkeypatch.setattr(context_eval, "load_settings", _settings)

    result = await context_eval.answered(Decimal(10))

    for language in context_eval.LANGUAGES:
        splits = recorded[language]["coverage"].values()
        found = {
            arm: sum(split["found"][arm] for split in splits) for arm in ("tail", "recall", "whole")
        }
        assert result["right"][language] == {
            "notes_before": found["tail"],
            "notes_before_and_recall": found["recall"],
            "notes_now": found["tail"],
            "notes_now_and_recall": found["recall"],
            "whole": found["whole"],
        }
    assert Decimal(result["cost_usd"]) > 0
    written = [r.messages[-1].content for r in client.requests if r.purpose is Purpose.COMPACTION]
    assert written == [context_eval.PREVIOUS_INSTRUCTION, COMPACTION_INSTRUCTION] * 2


async def test_the_live_run_stops_at_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Client()
    monkeypatch.setattr(context_eval, "build_inference_client", lambda _: client)
    monkeypatch.setattr(context_eval, "load_settings", _settings)

    with pytest.raises(context_eval.SpendLimitError):
        await context_eval.answered(Decimal("0.0001"))

    assert len(client.requests) == 1
