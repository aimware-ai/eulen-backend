"""§14.4's tool loop, as Deep Research now drives it: the calls of one turn run together, the
repeat guard spans the run, and a caller can stop the loop between steps (F3, F6 of the
agentic-boundary audit)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from eulen.accounts.ledger import Purpose
from eulen.agent.toolloop import (
    REPEAT_TOOL_REMINDER,
    TOOL_CALL_CEILING_NOTICE,
    TOOL_FAILED_NOTICE,
    TOOL_TIMEOUT_NOTICE,
    StopRequestedError,
    ToolExecution,
    ToolRunSet,
    canonicalise,
    run_tool_loop,
)
from eulen.inference.client import Completion, Usage
from eulen.inference.metered import HoldExhaustedError
from eulen.inference.reasoning import ReasoningEffort
from eulen.inference.tools import ToolDefinition
from eulen.inference.wire import Message, ToolCall

DEFINITION = ToolDefinition(
    name="search",
    description="search for something",
    parameters={
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
)


def _completion(*, content: str, tool_calls: tuple[ToolCall, ...] = ()) -> Completion:
    return Completion(
        message=Message.assistant(content, tool_calls=tool_calls),
        usage=Usage(input_tokens=10, cached_input_tokens=0, output_tokens=5),
        finish_reason="stop",
        provider_request_id=None,
    )


class _ScriptedTurn:
    def __init__(self, script: list[Completion]) -> None:
        self._script = list(script)
        self.calls_made = 0

    async def complete(self, request: object, **_: object) -> Completion:
        self.calls_made += 1
        return self._script.pop(0)


def _call(query: str, call_id: str) -> ToolCall:
    return ToolCall(id=call_id, name="search", arguments=f'{{"query": "{query}"}}')


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("failure", [StopRequestedError(), HoldExhaustedError("no credit")])
async def test_control_flow_errors_escape_tools_before_another_provider_call(
    grouped: bool, failure: Exception
) -> None:
    async def single(arguments: dict[str, Any]) -> str:
        raise failure

    async def group(arguments: list[dict[str, Any]]) -> list[str]:
        raise failure

    tools = ToolRunSet(
        (ToolExecution(definition=DEFINITION, run=single, run_group=group if grouped else None),)
    )
    turn = _ScriptedTurn([_completion(content="", tool_calls=(_call("a", "c1"),))])
    with pytest.raises(type(failure)):
        await _loop(turn, tools)
    assert turn.calls_made == 1


def _group_tools(
    received: list[list[dict[str, Any]]], *, texts: list[str] | None = None, delay: float = 0.0
) -> ToolRunSet:
    async def single(arguments: dict[str, Any]) -> str:
        return "single"

    async def group(calls: list[dict[str, Any]]) -> list[str]:
        received.append(calls)
        if delay:
            await asyncio.sleep(delay)
        return texts if texts is not None else [f"answer {call['query']}" for call in calls]

    return ToolRunSet((ToolExecution(definition=DEFINITION, run=single, run_group=group),))


async def _loop(
    turn: _ScriptedTurn,
    tools: ToolRunSet,
    *,
    ceiling: int = 10,
    timeout: float = 5.0,
    seen: set[tuple[str, str]] | None = None,
    should_stop: Any = None,
) -> list[str]:
    result = await run_tool_loop(
        turn,  # type: ignore[arg-type]
        messages=(Message.user("q"),),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort=ReasoningEffort.LOW,
        tools=tools,
        call_ceiling=ceiling,
        default_timeout_seconds=timeout,
        seen=seen,
        should_stop=should_stop,
    )
    return [message.content for message in result.messages if message.tool_call_id]


async def test_the_calls_of_one_turn_reach_a_group_tool_together_and_are_answered_in_order() -> (
    None
):
    received: list[list[dict[str, Any]]] = []
    turn = _ScriptedTurn(
        [
            _completion(
                content="",
                tool_calls=(
                    _call("a", "c1"),
                    _call("b", "c2"),
                    ToolCall(id="c3", name="nowhere", arguments="{}"),
                    _call("a", "c4"),
                ),
            ),
            _completion(content="done"),
        ]
    )

    results = await _loop(turn, _group_tools(received))

    assert received == [[{"query": "a"}, {"query": "b"}]]
    assert results[:2] == ["answer a", "answer b"]
    assert "No tool by this name" in results[2]
    # The fourth call repeats the first and is reminded, not run.
    assert results[3] == REPEAT_TOOL_REMINDER


async def test_the_ceiling_is_applied_call_by_call_inside_a_group() -> None:
    received: list[list[dict[str, Any]]] = []
    turn = _ScriptedTurn(
        [
            _completion(
                content="", tool_calls=(_call("a", "c1"), _call("b", "c2"), _call("c", "c3"))
            ),
            _completion(content="done"),
        ]
    )

    results = await _loop(turn, _group_tools(received), ceiling=2)

    assert received == [[{"query": "a"}, {"query": "b"}]]
    assert results == ["answer a", "answer b", TOOL_CALL_CEILING_NOTICE]


async def test_a_group_that_fails_or_times_out_answers_every_call_it_covered() -> None:
    async def broken(calls: list[dict[str, Any]]) -> list[str]:
        raise RuntimeError("the group failed")

    async def single(arguments: dict[str, Any]) -> str:
        return ""

    failing = ToolRunSet((ToolExecution(definition=DEFINITION, run=single, run_group=broken),))
    cases = (
        (failing, TOOL_FAILED_NOTICE, 5.0),
        (_group_tools([], delay=0.5), TOOL_TIMEOUT_NOTICE, 0.05),
        # A group that answers the wrong number of calls has answered none of them.
        (_group_tools([], texts=["only one"]), TOOL_FAILED_NOTICE, 5.0),
    )
    for tools, expected, timeout in cases:
        turn = _ScriptedTurn(
            [
                _completion(content="", tool_calls=(_call("a", "c1"), _call("b", "c2"))),
                _completion(content="done"),
            ]
        )
        assert await _loop(turn, tools, timeout=timeout) == [expected, expected]


async def test_a_repeat_is_remembered_across_loops_when_the_caller_shares_the_guard() -> None:
    """Deep Research runs one loop per batch; a query an earlier batch ran is not run again."""
    seen: set[tuple[str, str]] = set()
    received: list[list[dict[str, Any]]] = []

    async def one_loop() -> list[str]:
        turn = _ScriptedTurn(
            [_completion(content="", tool_calls=(_call("a", "c1"),)), _completion(content="done")]
        )
        return await _loop(turn, _group_tools(received), seen=seen)

    assert await one_loop() == ["answer a"]
    assert await one_loop() == [REPEAT_TOOL_REMINDER]
    assert received == [[{"query": "a"}]]
    assert seen == {canonicalise("search", '{"query": "a"}')}


async def _always() -> bool:
    return True


async def test_a_stop_request_ends_the_loop_before_another_provider_call() -> None:
    turn = _ScriptedTurn([_completion(content="never asked for")])

    with pytest.raises(StopRequestedError):
        await _loop(turn, _group_tools([]), should_stop=_always)

    assert turn.calls_made == 0


async def test_a_stop_request_after_the_model_asks_for_a_search_means_the_search_never_runs() -> (
    None
):
    received: list[list[dict[str, Any]]] = []
    stop = {"now": False}
    scripted = _ScriptedTurn([_completion(content="", tool_calls=(_call("a", "c1"),))])
    complete = scripted.complete

    async def complete_then_stop(request: object, **kwargs: object) -> Completion:
        completion = await complete(request, **kwargs)
        stop["now"] = True
        return completion

    scripted.complete = complete_then_stop  # type: ignore[method-assign]

    async def asked() -> bool:
        return stop["now"]

    with pytest.raises(StopRequestedError):
        await _loop(scripted, _group_tools(received), should_stop=asked)

    assert scripted.calls_made == 1
    assert received == []
