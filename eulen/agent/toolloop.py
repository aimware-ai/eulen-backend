"""The tool-calling loop, and its guards against a runaway one (§14.4).

## Model Experience

**Model-visible text:** each tool's declaration (`inference/tools.py`'s concern, carried
through unchanged) plus, on a repeat or an exhausted budget, one of the three short
notices below — `REPEAT_TOOL_REMINDER`, `TOOL_CALL_CEILING_NOTICE`,
`TOOL_TIMEOUT_NOTICE` — returned as that call's own `role: 'tool'` result rather than as
a system aside, so the model reads it exactly where it reads every other tool's answer.

**Token effect:** proportional to how many rounds a run actually takes, bounded above
by the round ceiling regardless of what the model does — a runaway loop costs at most
one ceiling's worth of calls, never an unbounded conversation.

**KV cache effect:** every round appends the assistant's tool-call message and each
result as trailing `tool` messages (§9.4's append-never-prepend rule, applied one layer
in); nothing here rewrites or reorders a message already sent.

---

**This is the mechanism §14.4 describes, activated for the first time in this backend.**
Ordinary Chat's baseline retrieval is a deterministic, code-orchestrated hierarchy walk
(`eulen/knowledge/retrieval.py::descend`) with no wire tool-calling in it at all — "no
LLM-driven browsing" (§32.43) governs how a single URL is *fetched*, and it holds
unchanged here too. What this module adds is the layer above that: Deep Research's own
research step lets the model decide *what to search for*, each request offering the
tools `eulen/agent/research_tools.py` registers, through the plumbing
`eulen/inference/tools.py` and `eulen/inference/wire.py` already carry `ToolCall`s over
but that no earlier phase populated.

**Two independent guards, from the same verified reference implementation §14.4 cites:**

1. **Repeat-tool-reminder.** A tool call is canonicalised as `(name, arguments)` — the
   arguments re-serialised with sorted keys, so key order never manufactures a false
   repeat. A call whose result the model was **actually shown** is never re-executed; the
   model is told so and asked to try something else, which is the "advisory" half — nothing
   here refuses the model's turn over a repeat, it only stops paying for the same answer
   twice. Bookkeeping tools opt out (`ToolExecution.counts_toward_repeat_guard=False`) so a
   tool whose whole point is being called identically many times is never read as a loop.
   **A call that produced no result is not remembered**, because §14.4's rule is that
   "evidence the model was not shown is never counted as seen": a call that timed out, failed
   or carried unreadable arguments is one it may legitimately ask for again, and answering
   that retry with "you already called this tool and got the result above" was a claim the
   transcript contradicts. The retries such a caller might make are bounded by the round
   ceiling below, exactly as a model that ignores a genuine reminder is.
2. **The round ceiling**, a hard backstop behind the reminder: a model that ignores
   every reminder still stops, because that is what "a runaway loop spends the
   student's credits directly" (§14.4) requires regardless of how well-behaved the
   model is expected to be.

**The repeat guard spans the run, not one loop.** `run_tool_loop` takes the set of calls
already made (`seen`) from its caller and adds to it, so Deep Research — which runs one loop
per batch — does not pay a second time for a query an earlier batch already ran. The set is
plain data, and a checkpoint stores it.

**Calls of one model turn may run together.** A tool that declares `run_group` is given every
call of the turn at once and answers them in order; Deep Research's search uses this to run its
queries concurrently and to merge their evidence round-robin under one budget
(`research_tools.run_searches`). Admission — the ceiling, the repeat guard, argument
parsing — is still decided call by call, in order, before any of them runs.

**A caller can stop the loop between steps** (`should_stop`): it is asked before every model
call and before every group of tool calls, and `StopRequestedError` ends the loop without
another provider call being made. A cancelled run therefore waits for at most the one call
already in flight.

**Cooperative per-tool timeouts** are declared by the tool itself
(`ToolExecution.timeout_seconds`), with `default_timeout_seconds` as the fallback for a
tool that declares none (§14.4) — never one uniform timeout imposed from here.

**Hidden, non-model-facing budgets — search result count, query count, output
characters — are deliberately not this module's concern.** They live inside
`research_tools.py`'s own executors, which is what keeps the tool *schema* stable
regardless of how a budget is tuned (§14.4): a budget change here would be a parameter
this loop would have to expose, and the whole point is that it never does.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final

from eulen.accounts.ledger import Purpose
from eulen.inference.client import Completion, InferenceRequest
from eulen.inference.metered import HoldExhaustedError
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.reasoning import ReasoningEffort
from eulen.inference.tools import ToolDefinition, ToolRegistry
from eulen.inference.wire import Message as WireMessage

logger = logging.getLogger(__name__)

REPEAT_TOOL_REMINDER: Final = (
    "You already called this tool with these exact arguments and got the result above. "
    "Calling it again will not produce anything new — try a different query, a "
    "different tool, or move on to writing your answer."
)
"""§14.4's advisory loop-breaker, as the text a repeated call receives instead of being
re-executed."""

TOOL_CALL_CEILING_NOTICE: Final = (
    "The tool-call budget for this task has been used up. Write your best answer now "
    "from what you have already found, rather than requesting anything further."
)
"""The hard backstop's own notice, returned once the round ceiling binds."""

TOOL_TIMEOUT_NOTICE: Final = (
    "This tool call took too long and was abandoned. Treat it as though it returned "
    "nothing, and try a narrower request if you need this information."
)

UNKNOWN_TOOL_NOTICE: Final = "No tool by this name is available."
TOOL_FAILED_NOTICE: Final = "This tool call failed and returned nothing."


def _normalise(value: Any) -> Any:
    """One parsed argument value, folded to its repeat-detection identity (§14.4).

    String values are case-folded with runs of whitespace collapsed, and objects and
    arrays are normalised recursively. The fold is deliberately lossy and applies **only
    to the identity a call is compared by**, never to the arguments an executor receives:
    a model that asks the same search twice with different casing or spacing has asked the
    same question, and paying for it twice is the loop this guard exists to break.
    """
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    if isinstance(value, dict):
        return {str(key): _normalise(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_normalise(item) for item in value]
    return value


def canonicalise(name: str, arguments: str) -> tuple[str, str]:
    """A tool call's identity for repeat detection (§14.4).

    Arguments are parsed and re-serialised with sorted keys so `{"a": 1, "b": 2}` and
    `{"b": 2, "a": 1}` canonicalise identically — the provider's own JSON encoding order
    is an implementation detail, not a fact about what the model asked for. Parsed string
    values are then folded (case and whitespace, `_normalise`) so the same request spelled
    differently is recognised as the same request. Arguments that fail to parse as JSON are
    compared as their folded raw text instead, which still detects the common case (the
    model repeating near byte-for-byte) without raising on a malformed call the executor
    will reject anyway.
    """
    try:
        parsed = json.loads(arguments)
    except (json.JSONDecodeError, TypeError):
        return (name, " ".join(arguments.split()).casefold())
    return (name, json.dumps(_normalise(parsed), sort_keys=True, ensure_ascii=False))


GroupFn = Callable[[list[dict[str, Any]]], Awaitable[list[str]]]
"""A tool's execution of every call one model turn made to it: the parsed arguments of each, in
order, and one answer for each, in the same order."""

ToolFn = Callable[[dict[str, Any]], Awaitable[str]]
"""One tool's execution: parsed arguments in, the text the model reads back out.

Errors are the executor's own to turn into an honest result string — this module never
lets an executor's exception reach the model as a stack trace; see `run_tool_loop`."""


@dataclass(frozen=True, slots=True)
class ToolExecution:
    """One tool, its declaration and its execution, paired (§14.4).

    Paired rather than looked up separately, because a tool this module can select but
    not execute — or execute but not declare — is a wiring bug that should fail at
    registration rather than at the first call.
    """

    definition: ToolDefinition
    run: ToolFn
    timeout_seconds: float | None = None
    """This tool's own cooperative timeout, or `None` to take the loop's default
    (§14.4: "declared by the tool itself rather than imposed uniformly")."""

    counts_toward_repeat_guard: bool = True
    """Whether a repeat of this exact call should be treated as a loop (§14.4).
    `False` for a bookkeeping tool whose whole point is being called identically many
    times — a genuine "note this down" call is not laundering a loop."""

    run_group: GroupFn | None = None
    """This tool's execution of a whole turn's calls to it at once, or `None` to have them run
    one after another through `run`. Declared by a tool whose calls share a budget they must
    divide fairly between them."""


class StopRequestedError(Exception):
    """The caller asked the loop to stop (`run_tool_loop`'s `should_stop`)."""


class DuplicateToolExecutionError(ValueError):
    def __init__(self, name: str) -> None:
        super().__init__(f"A tool execution named {name!r} is already registered.")


class ToolRunSet:
    """Every tool one agentic surface offers this run, declaration and execution
    together (§14.4).

    Builds an `inference.tools.ToolRegistry` internally so `InferenceRequest.tools`
    reads from the same `ToolDefinition` objects the executors are keyed by — one
    source rather than two lists that could drift apart.
    """

    def __init__(self, executions: tuple[ToolExecution, ...]) -> None:
        self._by_name: dict[str, ToolExecution] = {}
        registry = ToolRegistry()
        for execution in executions:
            name = execution.definition.name
            if name in self._by_name:
                raise DuplicateToolExecutionError(name)
            self._by_name[name] = execution
            registry.register(execution.definition)
        self._registry = registry

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        return self._registry.tools

    def get(self, name: str) -> ToolExecution | None:
        return self._by_name.get(name)


@dataclass(slots=True)
class ToolLoopResult:
    """What one tool-calling loop produced (§14.4)."""

    final: Completion
    """The model's answer once it stopped calling tools, or was made to stop."""

    tool_calls_made: int = 0
    messages: list[WireMessage] = field(default_factory=list)
    """Every message the loop appended beyond the caller's own prefix — the assistant's
    tool-call turns and every tool result — so a caller that wants the full transcript
    (Deep Research's own progress log) does not have to reconstruct it."""


async def run_tool_loop(
    turn: MeteredTurn,
    *,
    messages: tuple[WireMessage, ...],
    purpose: Purpose,
    effort: ReasoningEffort,
    tools: ToolRunSet,
    call_ceiling: int,
    default_timeout_seconds: float,
    seen: set[tuple[str, str]] | None = None,
    should_stop: Callable[[], Awaitable[bool]] | None = None,
) -> ToolLoopResult:
    """Run one model-driven tool-calling loop to completion (§14.4).

    Appends, never prepends (§9.4): `messages` is replayed exactly as given and every
    round adds to its end, so a caller that assembled its own stable prefix keeps that
    prefix cached across every round of one run.

    Stops when the model produces an answer with no tool calls, or when `call_ceiling`
    binds — at which point tools are withdrawn from the request entirely and one final
    call asks the model to answer from what it has, rather than being told to stop
    while still holding the means to keep going.

    `seen` is the run's repeat guard, shared with the caller across loops (see the module
    docs); `should_stop` is asked between steps and raises `StopRequestedError` when true.
    """
    transcript = list(messages)
    appended: list[WireMessage] = []
    made: set[tuple[str, str]] = seen if seen is not None else set()
    calls_made = 0

    while True:
        if should_stop is not None and await should_stop():
            raise StopRequestedError
        offer_tools = calls_made < call_ceiling
        request = InferenceRequest(
            messages=tuple(transcript),
            purpose=purpose,
            effort=effort,
            tools=tools.definitions if offer_tools else (),
        )
        completion = await turn.complete(request)

        if not completion.message.tool_calls:
            return ToolLoopResult(final=completion, tool_calls_made=calls_made, messages=appended)

        assistant_turn = WireMessage.assistant(
            completion.message.content,
            reasoning_content=completion.message.reasoning_content,
            tool_calls=completion.message.tool_calls,
        )
        transcript.append(assistant_turn)
        appended.append(assistant_turn)

        if should_stop is not None and await should_stop():
            raise StopRequestedError
        answers: list[str | None] = []
        runnable: list[_Runnable] = []
        claimed: set[tuple[str, str]] = set()
        for call in completion.message.tool_calls:
            if calls_made >= call_ceiling:
                answers.append(TOOL_CALL_CEILING_NOTICE)
                continue
            calls_made += 1
            # `made | claimed`: the guard as it will read once this turn's calls have run.
            # A model that names the same call twice in one message gets the reminder for the
            # second, because the first is about to answer it — and that is a repeat whether or
            # not the first succeeded, so `claimed` is per-pass and never outlives it.
            decided = _admit(call.name, call.arguments, tools, made | claimed)
            if isinstance(decided, str):
                answers.append(decided)
                continue
            if decided.key is not None:
                claimed.add(decided.key)
            runnable.append(_Runnable(len(answers), decided))
            answers.append(None)

        # **Only what the model was shown becomes a repeat** (§14.4). The identities come
        # back from execution rather than being written at admission, because admission
        # happens before anything runs: a call that timed out, failed or carried arguments
        # nothing could parse produced no result, and a model asking for it again is asking
        # for something it has not been given.
        made.update(await _run_admitted(runnable, answers, default_timeout_seconds))

        for call, answer in zip(completion.message.tool_calls, answers, strict=True):
            result = WireMessage.tool_result(tool_call_id=call.id, content=answer or "")
            transcript.append(result)
            appended.append(result)


@dataclass(frozen=True, slots=True)
class _Admitted:
    """A call that passed admission: its tool, its parsed arguments, and its identity.

    `key` is the repeat-guard identity the call *will* have, held here rather than written
    into the guard at admission: a call is only a repeat once the model has been shown what
    it returned (`run_tool_loop`).
    """

    execution: ToolExecution
    arguments: dict[str, Any]
    key: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class _Runnable:
    index: int
    call: _Admitted


def _admit(
    name: str, arguments: str, tools: ToolRunSet, seen: set[tuple[str, str]]
) -> _Admitted | str:
    """Decide one call before anything runs: the text the model reads back for a call that is
    not going to run, or the call itself. Never raises (§14.4)."""
    execution = tools.get(name)
    if execution is None:
        return UNKNOWN_TOOL_NOTICE

    key: tuple[str, str] | None = None
    if execution.counts_toward_repeat_guard:
        key = canonicalise(name, arguments)
        if key in seen:
            return REPEAT_TOOL_REMINDER

    try:
        parsed = json.loads(arguments) if arguments.strip() else {}
        if not isinstance(parsed, dict):
            raise TypeError("Tool arguments must be a JSON object.")
    except (json.JSONDecodeError, TypeError) as error:
        # Not remembered as a repeat, for the reason `run_tool_loop` records: the executor
        # never ran, so the model has been shown a parse failure and nothing else — and the
        # parse failure is the more useful answer if it asks again.
        return f"These arguments could not be read: {error}."
    return _Admitted(execution=execution, arguments=parsed, key=key)


async def _run_admitted(
    runnable: list[_Runnable], answers: list[str | None], default_timeout_seconds: float
) -> set[tuple[str, str]]:
    """Run the admitted calls and write each answer into its place.

    Calls to a tool that declares `run_group` run together, one group per tool; every other
    call runs on its own, in order. A failure or a timeout becomes the text the model reads
    back, for each call it covers — a tool executor's exception is not the model's concern and
    must not become one.

    **Returns the identities of the calls whose results were delivered**, which is what the
    caller adds to the run's repeat guard. A timeout and a failure return nothing here: the
    notice they leave in `answers` says the call produced nothing, and §14.4 does not let
    evidence the model was never shown count as seen.
    """
    delivered: set[tuple[str, str]] = set()
    grouped: dict[str, list[_Runnable]] = {}
    for item in runnable:
        if item.call.execution.run_group is not None:
            grouped.setdefault(item.call.execution.definition.name, []).append(item)
            continue
        text, answered = await _run_one(item.call, default_timeout_seconds)
        answers[item.index] = text
        if answered and item.call.key is not None:
            delivered.add(item.call.key)

    for members in grouped.values():
        execution = members[0].call.execution
        group = execution.run_group
        assert group is not None
        timeout = (
            execution.timeout_seconds
            if execution.timeout_seconds is not None
            else default_timeout_seconds
        )
        answered = True
        try:
            texts = await asyncio.wait_for(
                group([member.call.arguments for member in members]), timeout=timeout
            )
            if len(texts) != len(members):
                raise ValueError("A group execution must answer every call it was given.")
        except (StopRequestedError, HoldExhaustedError):
            raise
        except TimeoutError:
            answered = False
            texts = [TOOL_TIMEOUT_NOTICE] * len(members)
        except Exception:
            answered = False
            logger.warning(
                "Tool group execution failed",
                exc_info=True,
                extra={"tool_name": execution.definition.name},
            )
            texts = [TOOL_FAILED_NOTICE] * len(members)
        for member, text in zip(members, texts, strict=True):
            answers[member.index] = text
            if answered and member.call.key is not None:
                delivered.add(member.call.key)
    return delivered


async def _run_one(call: _Admitted, default_timeout_seconds: float) -> tuple[str, bool]:
    """One call's text and whether it is a result the model was actually shown.

    `False` for the two notices this loop writes itself — a timeout and a failure — since
    neither is a result and both are the cases a model may legitimately ask again for.
    """
    execution = call.execution
    timeout = (
        execution.timeout_seconds
        if execution.timeout_seconds is not None
        else default_timeout_seconds
    )
    try:
        return await asyncio.wait_for(execution.run(call.arguments), timeout=timeout), True
    except (StopRequestedError, HoldExhaustedError):
        raise
    except TimeoutError:
        return TOOL_TIMEOUT_NOTICE, False
    except Exception:
        logger.warning(
            "Tool execution failed", exc_info=True, extra={"tool_name": execution.definition.name}
        )
        return TOOL_FAILED_NOTICE, False


__all__ = [
    "REPEAT_TOOL_REMINDER",
    "TOOL_CALL_CEILING_NOTICE",
    "TOOL_FAILED_NOTICE",
    "TOOL_TIMEOUT_NOTICE",
    "UNKNOWN_TOOL_NOTICE",
    "DuplicateToolExecutionError",
    "GroupFn",
    "StopRequestedError",
    "ToolExecution",
    "ToolFn",
    "ToolLoopResult",
    "ToolRunSet",
    "canonicalise",
    "run_tool_loop",
]
