"""Chinese characters a call was not given, in what Council, Deep Research and an agent task
write (§32.154).

No database: each seam is given a stand-in for the action's metered turn. What a whole session
or run stores and delivers is held against real Postgres in `test_council_lifecycle.py` and
`test_run_lifecycle.py`; these hold what each seam decides: which text the call was given, whose
words switch the check off, and which purpose the rewriting call carries.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

from eulen.accounts.ledger import Purpose
from eulen.agent import council, deep_research, tasks
from eulen.chat import script_guard
from eulen.inference.client import Completion, InferenceRequest, ProviderError, Usage
from eulen.inference.metered import Turn
from eulen.inference.reasoning import ReasoningLevels
from eulen.inference.wire import Message
from tests.eulen.inference.conftest import LEVELS


@dataclass
class _Turn:
    """An action's metered turn: answers from `answers` in order and keeps what it was sent. An
    exception among the answers is raised instead."""

    answers: list[str | Exception]
    sent: list[InferenceRequest] = field(default_factory=list)
    levels: ReasoningLevels = LEVELS

    async def complete(self, request: InferenceRequest, **_: Any) -> Completion:
        self.sent.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Completion(
            message=Message.assistant(answer),
            usage=Usage(input_tokens=1, cached_input_tokens=0, output_tokens=1),
            finish_reason="stop",
            provider_request_id=f"request-{len(self.sent)}",
        )


def _request(purpose: Purpose, *messages: Message) -> InferenceRequest:
    return InferenceRequest(messages=messages, purpose=purpose, effort=LEVELS.default)


# -------------------------------------------------------------------------------- Council ---


async def _council_wrote(turn: _Turn, question: str, request: InferenceRequest) -> str:
    execution = SimpleNamespace(turn=turn, claimed=SimpleNamespace(question=question))
    text, _ = await council._Execution._written(cast(council._Execution, execution), request)
    return text


async def test_a_council_take_is_repaired_by_a_call_under_the_takes_own_purpose() -> None:
    turn = _Turn(["Dark matter is 所以 unproven. It may be a particle.", "therefore unproven."])
    request = _request(Purpose.COUNCIL_TAKE, Message.user("Is dark matter a particle?"))

    assert await _council_wrote(turn, "Is dark matter a particle?", request) == (
        "Dark matter is therefore unproven. It may be a particle."
    )
    _, again = turn.sent
    assert again.purpose is Purpose.COUNCIL_TAKE
    assert again.effort == LEVELS.internal
    assert again.messages[0].content == script_guard.REWRITE_INSTRUCTION
    assert "Is dark matter a particle?" in again.messages[1].content


async def test_a_council_asked_in_chinese_is_not_checked() -> None:
    turn = _Turn(["暗物质尚未被证实。"])
    request = _request(Purpose.COUNCIL_SYNTHESIS, Message.user("暗物质是粒子吗"))

    assert await _council_wrote(turn, "暗物质是粒子吗", request) == "暗物质尚未被证实。"
    assert len(turn.sent) == 1


async def test_a_repair_that_fails_does_not_fail_the_session() -> None:
    written = "Dark matter is 所以 unproven."
    turn = _Turn([written, ProviderError("the provider is unavailable")])
    request = _request(Purpose.COUNCIL_REVIEW, Message.user("Is dark matter a particle?"))

    assert await _council_wrote(turn, "Is dark matter a particle?", request) == written


# -------------------------------------------------------------------------- Deep Research ---


def _run(turn: _Turn, query: str) -> deep_research._Execution:
    return cast(
        deep_research._Execution, SimpleNamespace(turn=turn, claimed=SimpleNamespace(query=query))
    )


async def test_what_a_tasks_searches_brought_back_is_what_its_note_was_given() -> None:
    """A term quoted from a passage the task found passes; a word no passage holds is written
    again under the round's purpose."""
    request = _request(Purpose.DEEP_RESEARCH_ROUND, Message.user("Find out: how is tea fixed?"))
    found = (Message.tool_result(tool_call_id="call-1", content="The 回潮 step follows."),)
    turn = _Turn(["therefore the leaves soften."])
    guard = deep_research._Execution._guarded(_run(turn, "How is tea fixed?"), request, found)

    assert await guard.text('- The source names "回潮".') == '- The source names "回潮".'
    assert turn.sent == []
    assert await guard.text("After 回潮 所以 the leaves soften.") == (
        "After 回潮 therefore the leaves soften."
    )
    [again] = turn.sent
    assert again.purpose is Purpose.DEEP_RESEARCH_ROUND


async def test_a_plans_sub_questions_are_repaired_where_they_are_read() -> None:
    request = _request(Purpose.DEEP_RESEARCH_PLAN, Message.user("How is tea fixed?"))
    turn = _Turn(["is the fixing step"])
    plan = deep_research.DeepResearchPlan(angles=["what 是 the fixing step", "why heat is used"])

    planned = await deep_research._Execution._guarded(
        _run(turn, "How is tea fixed?"), request
    ).value(plan)

    assert planned.angles == ["what is the fixing step", "why heat is used"]


# ---------------------------------------------------------------------------- agent tasks ---


async def test_a_tasks_digest_is_repaired_on_the_runs_own_turn() -> None:
    request = _request(Purpose.AGENT_TASK, Message.user("The page changed: new exam dates."))
    turn = _Turn(["The page 所以 lists new exam dates.", "now lists new exam dates."])

    assert await tasks._phrase(cast(Turn, turn), request) == "The page now lists new exam dates."
    assert turn.sent[1].purpose is Purpose.AGENT_TASK
