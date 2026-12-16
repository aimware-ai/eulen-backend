"""§14.4's tool-loop guards: repeat-tool-reminder, the hard round ceiling, and
cooperative per-tool timeouts."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from eulen.accounts.ledger import Purpose
from eulen.agent.toolloop import (
    CONTINUATIONS,
    REPEAT_TOOL_REMINDER,
    TOOL_CALL_CEILING_NOTICE,
    TOOL_FAILED_NOTICE,
    TOOL_TIMEOUT_NOTICE,
    ToolExecution,
    ToolRunSet,
    canonicalise,
    run_tool_loop,
)
from eulen.inference.client import Completion, TruncatedCompletionError, Usage
from eulen.inference.tools import ToolDefinition
from eulen.inference.wire import Message, ToolCall, WireRole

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


def test_canonicalise_folds_case_and_whitespace() -> None:
    """The same search spelled differently is the same search (§14.4)."""
    a = canonicalise("search", '{"query": "Photosynthesis  IN  plants"}')
    b = canonicalise("search", '{"query": "photosynthesis in plants"}')
    assert a == b


async def test_a_repeat_across_two_loops_is_held_when_the_guard_is_shared() -> None:
    """§14.4: the repeat guard is the run's, not a batch's — a query asked in an earlier
    round is not executed, and charged, again in a later one."""
    executed: list[str] = []

    async def run(args: dict[str, Any]) -> str:
        executed.append(str(args))
        return "one result"

    tools = ToolRunSet((ToolExecution(definition=TOOL_DEFINITION, run=run),))
    guard: set[tuple[str, str]] = set()

    first = _ScriptedTurn(
        [
            _completion(content="", tool_calls=(_call("search", '{"query": "x"}', "1"),)),
            _completion(content="done"),
        ]
    )
    await run_tool_loop(
        first,  # type: ignore[arg-type]
        messages=(Message.user("go"),),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort="high",
        tools=tools,
        call_ceiling=10,
        default_timeout_seconds=5.0,
        seen=guard,
    )

    second = _ScriptedTurn(
        [
            _completion(content="", tool_calls=(_call("search", '{"query": "x"}', "2"),)),
            _completion(content="done"),
        ]
    )
    result = await run_tool_loop(
        second,  # type: ignore[arg-type]
        messages=(Message.user("go"),),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort="high",
        tools=tools,
        call_ceiling=10,
        default_timeout_seconds=5.0,
        seen=guard,
    )

    assert len(executed) == 1  # the second loop never re-ran the first loop's search
    assert any(m.content == REPEAT_TOOL_REMINDER for m in result.messages)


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
        effort="high",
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
        effort="high",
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

    tools = ToolRunSet((ToolExecution(definition=TOOL_DEFINITION, run=slow, timeout_seconds=0.01),))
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
        effort="high",
        tools=tools,
        call_ceiling=10,
        default_timeout_seconds=5.0,
    )

    timeout_messages = [m for m in result.messages if m.content == TOOL_TIMEOUT_NOTICE]
    assert len(timeout_messages) == 1


async def test_a_call_that_produced_nothing_is_retried_rather_than_held_as_a_repeat() -> None:
    """§14.4's guard holds answered calls, not attempted ones.

    A timeout and an executor failure both return text rather than a result, so the model
    asking for the same call again is asking for the first time — and a singleton timeout is
    exactly the case a retry exists for. The reminder is never the answer here: it claims a
    result above that does not exist.
    """
    attempts: list[str] = []
    timed_out = True

    async def flaky(arguments: dict[str, Any]) -> str:
        nonlocal timed_out
        attempts.append(str(arguments))
        if timed_out:
            timed_out = False
            await asyncio.sleep(10)
        return "the answer"

    async def broken(_arguments: dict[str, Any]) -> str:
        raise RuntimeError("the executor failed")

    tools = ToolRunSet(
        (
            ToolExecution(definition=TOOL_DEFINITION, run=flaky, timeout_seconds=0.01),
            ToolExecution(
                definition=ToolDefinition(
                    name="fetch",
                    description="fetch something",
                    parameters={"type": "object", "properties": {}},
                ),
                run=broken,
            ),
        )
    )
    turn = _ScriptedTurn(
        [
            _completion(
                content="",
                tool_calls=(
                    _call("search", '{"query": "x"}', "1"),
                    _call("fetch", "{}", "2"),
                ),
            ),
            _completion(
                content="",
                tool_calls=(
                    _call("search", '{"query": "x"}', "3"),
                    _call("fetch", "{}", "4"),
                ),
            ),
            _completion(content="done"),
        ]
    )

    result = await run_tool_loop(
        turn,  # type: ignore[arg-type]
        messages=(Message.user("go"),),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort="high",
        tools=tools,
        call_ceiling=10,
        default_timeout_seconds=5.0,
    )

    assert len(attempts) == 2  # the timed-out call ran again, and answered the second time
    contents = [message.content for message in result.messages]
    assert contents.count(TOOL_TIMEOUT_NOTICE) == 1
    assert contents.count(TOOL_FAILED_NOTICE) == 2  # the failure held nothing either
    assert contents.count("the answer") == 1
    assert REPEAT_TOOL_REMINDER not in contents
    assert result.final.message.content == "done"


async def test_no_tool_calls_at_all_returns_the_first_answer() -> None:
    turn = _ScriptedTurn([_completion(content="a plain answer")])
    tools = ToolRunSet(())

    result = await run_tool_loop(
        turn,  # type: ignore[arg-type]
        messages=(Message.user("go"),),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort="high",
        tools=tools,
        call_ceiling=10,
        default_timeout_seconds=5.0,
    )

    assert result.final.message.content == "a plain answer"
    assert result.tool_calls_made == 0
    assert turn.calls_made == 1


# ------------------------------------------------------------- one call's guards ---


async def test_one_call_is_guarded_whatever_the_model_sends() -> None:
    """§14.4: every failure of one call becomes text the model reads back, never an error."""
    from eulen.agent.toolloop import REPEAT_TOOL_REMINDER, UNKNOWN_TOOL_NOTICE, _admit, _run_one

    async def _execute(
        name: str, arguments: str, tools: ToolRunSet, seen: set[tuple[str, str]], timeout: float
    ) -> str:
        decided = _admit(name, arguments, tools, seen)
        return decided if isinstance(decided, str) else await _run_one(decided, timeout)

    async def echo(arguments: dict[str, Any]) -> str:
        return f"ran with {sorted(arguments)}"

    async def broken(arguments: dict[str, Any]) -> str:
        raise RuntimeError("the executor failed")

    bookkeeping = ToolDefinition(
        name="note",
        description="Note something down.",
        parameters={"type": "object", "properties": {}},
    )
    tools = ToolRunSet(
        (
            ToolExecution(definition=TOOL_DEFINITION, run=echo),
            ToolExecution(definition=bookkeeping, run=broken, counts_toward_repeat_guard=False),
        )
    )
    seen: set[tuple[str, str]] = set()

    assert await _execute("nowhere", "{}", tools, seen, 1.0) == UNKNOWN_TOOL_NOTICE
    assert await _execute(TOOL_DEFINITION.name, "", tools, seen, 1.0) == "ran with []"
    assert await _execute(TOOL_DEFINITION.name, "", tools, seen, 1.0) == REPEAT_TOOL_REMINDER
    assert "could not be read" in await _execute(TOOL_DEFINITION.name, "[1]", tools, seen, 1.0)
    assert "could not be read" in await _execute(TOOL_DEFINITION.name, "{not", tools, seen, 1.0)
    # A bookkeeping tool may be called identically again; its own failure is text too.
    for _ in range(2):
        assert await _execute("note", "{}", tools, seen, 1.0) == (
            "This tool call failed and returned nothing."
        )


def test_two_executions_under_one_name_are_refused_at_registration() -> None:
    from eulen.agent.toolloop import DuplicateToolExecutionError

    async def run(arguments: dict[str, Any]) -> str:
        return ""

    execution = ToolExecution(definition=TOOL_DEFINITION, run=run)
    with pytest.raises(DuplicateToolExecutionError, match=TOOL_DEFINITION.name):
        ToolRunSet((execution, execution))


async def test_a_duplicate_within_one_message_is_reminded_rather_than_run_twice() -> None:
    """The guard reads as it will once this turn's calls have run, not as it did before them.

    A model that names the same call twice in one message is asking one question twice, and
    the second is answered with the reminder rather than paid for again — which is only true
    if the first call counts as seen *within* the pass it was admitted in. Remembering it only
    after execution would let every duplicate inside one turn through.
    """
    runs = 0

    async def once(_args: dict[str, Any]) -> str:
        nonlocal runs
        runs += 1
        return "the answer"

    tools = ToolRunSet((ToolExecution(definition=TOOL_DEFINITION, run=once),))
    turn = _ScriptedTurn(
        [
            _completion(
                content="",
                tool_calls=(
                    _call("search", '{"query": "x"}', "1"),
                    _call("search", '{"query": "x"}', "2"),
                ),
            ),
            _completion(content="done"),
        ]
    )

    result = await run_tool_loop(
        turn,  # type: ignore[arg-type]
        messages=(Message.user("go"),),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort="high",
        tools=tools,
        call_ceiling=10,
        default_timeout_seconds=5.0,
    )

    results = [m.content for m in result.messages if m.role == WireRole.TOOL]
    assert runs == 1
    assert results == ["the answer", REPEAT_TOOL_REMINDER]


def _cut_off(content: str) -> Completion:
    return Completion(
        message=Message.assistant(content, reasoning_content="thought"),
        usage=Usage(input_tokens=10, cached_input_tokens=0, output_tokens=5),
        finish_reason="length",
        provider_request_id=None,
    )


class _RecordingTurn(_ScriptedTurn):
    def __init__(self, script: list[Completion]) -> None:
        super().__init__(script)
        self.requests: list[Any] = []

    async def complete(self, request: object, **_: object) -> Completion:
        self.requests.append(request)
        return await super().complete(request)


async def _final(turn: _ScriptedTurn) -> Completion:
    tools = ToolRunSet((ToolExecution(definition=TOOL_DEFINITION, run=_never),))
    result = await run_tool_loop(
        turn,  # type: ignore[arg-type]
        messages=(Message.user("go"),),
        purpose=Purpose.DEEP_RESEARCH_PLAN,
        effort="high",
        tools=tools,
        call_ceiling=10,
        default_timeout_seconds=5.0,
    )
    return result.final


async def _never(args: dict[str, Any]) -> str:
    raise AssertionError("no tool runs here")


async def test_an_answer_cut_off_at_the_bound_is_carried_on_from_its_prefix() -> None:
    turn = _RecordingTurn([_cut_off("The first half, "), _completion(content="and the end.")])

    final = await _final(turn)

    assert final.message.content == "The first half, and the end."
    assert final.finish_reason == "stop"
    continued = turn.requests[1]
    assert continued.messages[:-1] == turn.requests[0].messages
    assert continued.tools == turn.requests[0].tools
    prefix = continued.messages[-1]
    assert prefix.prefix is True
    assert prefix.content == "The first half, "
    assert prefix.reasoning_content == "thought"


async def test_an_answer_still_cut_off_after_every_continuation_fails_the_step() -> None:
    turn = _RecordingTurn([_cut_off("a"), _cut_off("b"), _cut_off("c")])

    with pytest.raises(TruncatedCompletionError):
        await _final(turn)
    assert len(turn.requests) == 1 + CONTINUATIONS


async def test_a_continuation_that_asks_for_a_tool_is_not_taken_as_the_answer() -> None:
    turn = _RecordingTurn(
        [_cut_off("partial"), _completion(content="", tool_calls=(_call("search", "{}"),))]
    )

    with pytest.raises(TruncatedCompletionError):
        await _final(turn)
