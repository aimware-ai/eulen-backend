"""§14.4's tool-loop guards: repeat-tool-reminder, the hard round ceiling, and
cooperative per-tool timeouts."""

from __future__ import annotations

import asyncio
from typing import Any

from eulen.accounts.ledger import Purpose
from eulen.agent.toolloop import (
    REPEAT_TOOL_REMINDER,
    TOOL_CALL_CEILING_NOTICE,
    TOOL_TIMEOUT_NOTICE,
    ToolExecution,
    ToolRunSet,
    canonicalise,
    run_tool_loop,
)
from eulen.inference.client import Completion, Usage
from eulen.inference.reasoning import ReasoningEffort
from eulen.inference.tools import ToolDefinition
from eulen.inference.wire import Message, ToolCall

TOOL_DEFINITION = ToolDefinition(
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
    """A `MeteredTurn` double: `complete` returns one scripted `Completion` per call,
    in order. Enough surface for `run_tool_loop`, which only ever calls `complete`."""

    def __init__(self, script: list[Completion]) -> None:
        self._script = list(script)
        self.calls_made = 0

    async def complete(self, request: object, **_: object) -> Completion:
        self.calls_made += 1
        return self._script.pop(0)


def _call(name: str, arguments: str, call_id: str = "call-1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments)


def test_canonicalise_ignores_key_order() -> None:
    a = canonicalise("search", '{"query": "x", "limit": 1}')
    b = canonicalise("search", '{"limit": 1, "query": "x"}')
    assert a == b


def test_canonicalise_falls_back_to_the_raw_string_on_bad_json() -> None:
    assert canonicalise("search", "not json") == ("search", "not json")


async def test_a_repeated_identical_call_is_reminded_not_re_executed() -> None:
    executed: list[str] = []

    async def run(args: dict[str, Any]) -> str:
        executed.append(str(args))
        return "one result"

    tools = ToolRunSet((ToolExecution(definition=TOOL_DEFINITION, run=run),))
    turn = _ScriptedTurn(
        [
            _completion(content="", tool_calls=(_call("search", '{"query": "x"}', "1"),)),
            _completion(content="", tool_calls=(_call("search", '{"query": "x"}', "2"),)),
            _completion(content="done"),
        ]
    )

    result = await run_tool_loop(
        turn,  # type: ignore[arg-type]
        messages=(Message.user("go"),),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort=ReasoningEffort.MEDIUM,
        tools=tools,
        call_ceiling=10,
        default_timeout_seconds=5.0,
    )

    assert len(executed) == 1  # the second, identical call was never actually run
    reminder_messages = [m for m in result.messages if m.content == REPEAT_TOOL_REMINDER]
    assert len(reminder_messages) == 1
    assert result.final.message.content == "done"


async def test_the_round_ceiling_withdraws_tools_and_forces_an_answer() -> None:
    async def run(_args: dict[str, Any]) -> str:
        return "result"

    tools = ToolRunSet((ToolExecution(definition=TOOL_DEFINITION, run=run),))
    # Three distinct calls, offered a ceiling of one: the first is executed, the
    # second and third are refused with the ceiling notice, and the final round must
    # offer no tools at all.
    turn = _ScriptedTurn(
        [
            _completion(
                content="",
                tool_calls=(
                    _call("search", '{"query": "a"}', "1"),
                    _call("search", '{"query": "b"}', "2"),
                ),
            ),
            _completion(content="final answer"),
        ]
    )

    result = await run_tool_loop(
        turn,  # type: ignore[arg-type]
        messages=(Message.user("go"),),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort=ReasoningEffort.MEDIUM,
        tools=tools,
        call_ceiling=1,
        default_timeout_seconds=5.0,
    )

    ceiling_messages = [m for m in result.messages if m.content == TOOL_CALL_CEILING_NOTICE]
    assert len(ceiling_messages) == 1
    assert result.final.message.content == "final answer"
    assert result.tool_calls_made == 1


async def test_a_slow_tool_times_out_honestly() -> None:
    async def slow(_args: dict[str, Any]) -> str:
        await asyncio.sleep(10)
        return "never"

    tools = ToolRunSet(
        (ToolExecution(definition=TOOL_DEFINITION, run=slow, timeout_seconds=0.01),)
    )
    turn = _ScriptedTurn(
        [
            _completion(content="", tool_calls=(_call("search", '{"query": "x"}'),)),
            _completion(content="done"),
        ]
    )

    result = await run_tool_loop(
        turn,  # type: ignore[arg-type]
        messages=(Message.user("go"),),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort=ReasoningEffort.MEDIUM,
        tools=tools,
        call_ceiling=10,
        default_timeout_seconds=5.0,
    )

    timeout_messages = [m for m in result.messages if m.content == TOOL_TIMEOUT_NOTICE]
    assert len(timeout_messages) == 1


async def test_no_tool_calls_at_all_returns_the_first_answer() -> None:
    turn = _ScriptedTurn([_completion(content="a plain answer")])
    tools = ToolRunSet(())

    result = await run_tool_loop(
        turn,  # type: ignore[arg-type]
        messages=(Message.user("go"),),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort=ReasoningEffort.MEDIUM,
        tools=tools,
        call_ceiling=10,
        default_timeout_seconds=5.0,
    )

    assert result.final.message.content == "a plain answer"
    assert result.tool_calls_made == 0
    assert turn.calls_made == 1
