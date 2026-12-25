"""The tool-calling loop, and its guards against a runaway one (§14.4).

## Model Experience

**Model-visible text:** each tool's declaration (`inference/tools.py`'s concern, carried
through unchanged) plus, for a call that is not run or comes back with nothing, one of the
short notices below — `REPEAT_TOOL_REMINDER`, `TOOL_CALL_CEILING_NOTICE`,
`TOOL_TIMEOUT_NOTICE`, `TOOL_FAILED_NOTICE`, `UNKNOWN_TOOL_NOTICE`, or a line saying why its
arguments could not be read — returned as that call's own `role: 'tool'` result rather than as
a system aside, so the model reads it exactly where it reads every other tool's answer.

**Token effect:** proportional to how many rounds a run actually takes, bounded above
by the round ceiling regardless of what the model does — a runaway loop costs at most
one ceiling's worth of calls, never an unbounded conversation.

**KV cache effect:** every round appends the assistant's tool-call message and each
result as trailing `tool` messages (§9.4's append-never-prepend rule, applied one layer
in); nothing here rewrites or reorders a message already sent. A continued answer
(`CONTINUATIONS`) replays the request that was cut off, with the same tools, and appends the
answer so far, so it reads the whole of that request from cache.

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
   repeat. A call seen before is never re-executed; the model is told so and asked to
   try something else, which is the "advisory" half — nothing here refuses the model's
   turn over a repeat, it only stops paying for the same answer twice. Bookkeeping
   tools opt out (`ToolExecution.counts_toward_repeat_guard=False`) so a tool whose
   whole point is being called identically many times is never read as a loop.
   **A call holds its identity only while it is in flight and only if it answered.** A
   call that timed out, raised, or was never parsed produced no result, so its identity is
   released (`_release`) and the model asking for it again is asking for the first time — a
   retry after a timeout is the case this exists for, and answering it with a reminder that
   claims a result above would refuse the very retry that would have worked. Nothing is
   re-executed after a call that *did* answer; that is the property the guard is for.
2. **The round ceiling**, a hard backstop behind the reminder: a model that ignores
   every reminder still stops, because that is what "a runaway loop spends the
   student's credits directly" (§14.4) requires regardless of how well-behaved the
   model is expected to be.

**The repeat guard is one loop's.** Deep Research runs a loop per task, and what the run's
earlier tasks searched is its search tool's own to remember
(`research_tools.ResearchBudget.asked`), with what each search showed.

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
from dataclasses import dataclass, field, replace
from typing import Any, Final

from eulen.accounts.ledger import Purpose
from eulen.inference.client import Completion, InferenceRequest, answer_of, answered, truncated
from eulen.inference.metered import HoldExhaustedError
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.tools import ToolDefinition, ToolRegistry, select_tools
from eulen.inference.wire import Message as WireMessage

logger = logging.getLogger(__name__)

REPEAT_TOOL_REMINDER: Final = (
    "You already called this tool with these exact arguments and got the result above. "
    "Calling it again will not produce anything new — try a different query, a "
    "different tool, or move on to writing your answer."
)
"""§14.4's advisory loop-breaker, as the text a repeated call receives instead of being
re-executed.

**Said only of a call that produced a result**, because "the result above" is what makes it
true — see `_release` for the timeout and failure it would otherwise be a lie about."""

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
    differently is recognised as the same request. Arguments that cannot be read as JSON, a
    runaway number or nesting among them, are compared as their folded raw text instead, which
    still detects the common case (the model repeating near byte-for-byte) without raising on a
    malformed call the executor will reject anyway.
    """
    try:
        parsed = _normalise(json.loads(arguments))
        return (name, json.dumps(parsed, sort_keys=True, ensure_ascii=False))
    except (ValueError, TypeError, RecursionError):
        return (name, " ".join(arguments.split()).casefold())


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

    failures: frozenset[str] = frozenset()
    """This tool's own answers to a call that failed, for a tool that answers for its failures
    itself: like the loop's own, they give up the call's claim on its identity (`_release`)."""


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
        return select_tools(self._registry)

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
    effort: str,
    tools: ToolRunSet,
    call_ceiling: int,
    default_timeout_seconds: float,
    should_stop: Callable[[], Awaitable[bool]] | None = None,
) -> ToolLoopResult:
    """Run one model-driven tool-calling loop to completion (§14.4).

    Appends, never prepends (§9.4): `messages` is replayed exactly as given and every
    round adds to its end, so a caller that assembled its own stable prefix keeps that
    prefix cached across every round of one run.

    Stops when the model produces an answer with no tool calls, or when `call_ceiling`
    binds — at which point tools are withdrawn from the request entirely and one final
    call asks the model to answer from what it has, rather than being told to stop
    while still holding the means to keep going. **An answer that carries nothing is not
    one** (`answer_of`): a completion with no text and no tool calls is refused as a
    provider-boundary failure rather than returned as the run's result, because every
    caller of this loop writes what it returns into a student's thread.

    `should_stop` is asked between steps and raises `StopRequestedError` when true.
    """
    transcript = list(messages)
    appended: list[WireMessage] = []
    made: set[tuple[str, str]] = set()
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
            completion = await _continued(turn, request, completion, should_stop=should_stop)
            # The loop's own answer, and the only place a completion *is* one: an empty or
            # output-bound-truncated final would otherwise be returned as the run's result
            # (`answer_of` refuses both, as `WireContractViolationError`, so a caller's
            # existing `except InferenceError` retries or refunds the run honestly).
            answer_of(completion)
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
        for call in completion.message.tool_calls:
            if calls_made >= call_ceiling:
                answers.append(TOOL_CALL_CEILING_NOTICE)
                continue
            calls_made += 1
            decided = _admit(call.name, call.arguments, tools, made)
            if isinstance(decided, str):
                answers.append(decided)
                continue
            runnable.append(_Runnable(len(answers), decided))
            answers.append(None)

        await _run_admitted(runnable, answers, default_timeout_seconds, made)

        for call, answer in zip(completion.message.tool_calls, answers, strict=True):
            result = WireMessage.tool_result(tool_call_id=call.id, content=answer or "")
            transcript.append(result)
            appended.append(result)


CONTINUATIONS: Final = 2
"""How many times a final answer cut off at the output bound is carried on (Prefix Completion).

The answer is a deliverable nobody has read yet, so a cut-off one fails the step
(`answer_of`, founder, 2026-10-17). Carrying it on from where it stopped turns most of those
into a whole answer for one more call each, held like every other step of the run
(`Turn.enable_steps`), rather than throwing the paid-for text away. Two, because an answer that
needs more than three output bounds is not one a single step should be writing; past that it
fails as before."""


async def _continued(
    turn: MeteredTurn,
    request: InferenceRequest,
    completion: Completion,
    *,
    should_stop: Callable[[], Awaitable[bool]] | None,
) -> Completion:
    """`completion`, carried on from where the output bound cut it off, up to `CONTINUATIONS`
    times. Returned unchanged where it finished, carries no answer text, or a continuation
    asked for a tool rather than writing (which is not an answer either)."""
    for _ in range(CONTINUATIONS):
        if not truncated(completion.finish_reason) or not answered(completion.message):
            return completion
        if should_stop is not None and await should_stop():
            raise StopRequestedError
        written = completion.message
        more = await turn.complete(
            replace(
                request,
                messages=(
                    *request.messages,
                    WireMessage.continuation(
                        written.content, reasoning_content=written.reasoning_content
                    ),
                ),
            )
        )
        if more.message.tool_calls:
            return completion
        completion = replace(
            more,
            message=replace(written, content=written.content + more.message.content),
        )
    return completion


@dataclass(frozen=True, slots=True)
class _Admitted:
    """A call that passed admission: its tool, its parsed arguments, and the identity it
    holds while it runs."""

    execution: ToolExecution
    arguments: dict[str, Any]
    key: tuple[str, str] | None = None
    """The repeat guard's identity for this call, or `None` for a tool that opts out. Held
    so the claim can be given up where the call produces no result (`_release`)."""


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
    except (ValueError, TypeError, RecursionError) as error:
        # Never claimed: an argument set that could not be read is not a call that ran, and
        # the model that fixes it and asks again is asking once.
        return f"These arguments could not be read: {error}."

    if key is not None:
        # Claimed while in flight, so a second identical call in the same turn is a repeat
        # rather than a second execution; given up in `_release` if nothing comes back.
        seen.add(key)
    return _Admitted(execution=execution, arguments=parsed, key=key)


_NO_RESULT_NOTICES: Final[frozenset[str]] = frozenset({TOOL_TIMEOUT_NOTICE, TOOL_FAILED_NOTICE})
"""The two answers that report a call produced nothing of its own."""


def _release(call: _Admitted, answer: str, seen: set[tuple[str, str]]) -> None:
    """Give up a call's claim on its identity where it produced no result (§14.4).

    The guard exists to avoid paying twice for the same *answer*. A call that timed out or
    failed has no answer, so a model that asks for the same call again is asking for the
    first time — and a reminder instead would both refuse a legitimate retry and claim a
    result that does not exist. Bookkeeping tools late to fail are unaffected: they never
    held a claim (`key is None`).
    """
    if call.key is not None and answer in _NO_RESULT_NOTICES | call.execution.failures:
        seen.discard(call.key)


async def _run_admitted(
    runnable: list[_Runnable],
    answers: list[str | None],
    default_timeout_seconds: float,
    seen: set[tuple[str, str]],
) -> None:
    """Run the admitted calls and write each answer into its place.

    Calls to a tool that declares `run_group` run together, one group per tool; every other
    call runs on its own, in order. A failure or a timeout becomes the text the model reads
    back, for each call it covers — a tool executor's exception is not the model's concern and
    must not become one — and releases the call's repeat-guard claim, because nothing was
    answered for it to have been a repeat of.
    """
    grouped: dict[str, list[_Runnable]] = {}
    for item in runnable:
        if item.call.execution.run_group is not None:
            grouped.setdefault(item.call.execution.definition.name, []).append(item)
            continue
        answer = await _run_one(item.call, default_timeout_seconds)
        answers[item.index] = answer
        _release(item.call, answer, seen)

    for members in grouped.values():
        execution = members[0].call.execution
        group = execution.run_group
        assert group is not None
        timeout = (
            execution.timeout_seconds
            if execution.timeout_seconds is not None
            else default_timeout_seconds
        )
        try:
            texts = await asyncio.wait_for(
                group([member.call.arguments for member in members]), timeout=timeout
            )
            if len(texts) != len(members):
                raise ValueError("A group execution must answer every call it was given.")
        except (StopRequestedError, HoldExhaustedError):
            raise
        except TimeoutError:
            texts = [TOOL_TIMEOUT_NOTICE] * len(members)
        except Exception:
            logger.warning(
                "Tool group execution failed",
                exc_info=True,
                extra={"tool_name": execution.definition.name},
            )
            texts = [TOOL_FAILED_NOTICE] * len(members)
        for member, text in zip(members, texts, strict=True):
            answers[member.index] = text
            _release(member.call, text, seen)


async def _run_one(call: _Admitted, default_timeout_seconds: float) -> str:
    execution = call.execution
    timeout = (
        execution.timeout_seconds
        if execution.timeout_seconds is not None
        else default_timeout_seconds
    )
    try:
        return await asyncio.wait_for(execution.run(call.arguments), timeout=timeout)
    except (StopRequestedError, HoldExhaustedError):
        raise
    except TimeoutError:
        return TOOL_TIMEOUT_NOTICE
    except Exception:
        logger.warning(
            "Tool execution failed", exc_info=True, extra={"tool_name": execution.definition.name}
        )
        return TOOL_FAILED_NOTICE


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
