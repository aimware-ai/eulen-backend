"""Structured output: JSON-object mode with the schema inlined, validated locally (§9.6, §32.10).

## Model Experience

**Model-visible text:** one trailing user message, `SCHEMA_INSTRUCTION` below, with the response
model's JSON Schema interpolated into it.

**Token effect:** the schema's own serialized size plus about thirty tokens of instruction, paid
once per structured call. The schemas this carries are small — the subsystems §9.6 names classify
rather than compose — so it is a few hundred tokens, not a few thousand.

**KV cache effect:** neutral. The instruction is **appended as a trailing user message**, never
prepended and never folded into the system prompt, so the shared prefix in front of it is
unchanged and stays cached (§9.4, §32.32). The retry after an invalid answer sends the same body
again, so it is read from the cache the first attempt persisted.

---

**Why JSON-object mode and nothing else.** The served route documents `response_format` as
`text` or `json_object` and refuses `json_schema` with `400` on every call
(`eval/launch/deepseek_api_contract.json`, `structured_output`; `eval/reservations/AUDIT.md` R18).
JSON-object mode guarantees a JSON document, not an instance of the schema, so the schema travels
in the prompt and the instance is validated here with Pydantic, after `json-repair` has closed
whatever the model left unbalanced. The route replaces output that is not JSON with whitespace, so
a blank answer is the route's way of saying the model did not produce JSON; it is discarded like
an invalid one.

**One retry, for an answer that did not validate** (§9.6). The attempt whose output is thrown
away was Eulen's failure, so its tokens are platform cost (§18.9 Group B): `StructuredResult.
discarded` and `StructuredOutputError.discarded` carry them, and `parse(..., on_discarded=...)`
reports each the moment it is thrown away, because what runs next — the retry, at the provider —
can end in a `ProviderError`, a cancellation or a shutdown that escapes as itself and could not
carry the earlier attempt's tokens out with it. `allow_retry=False` withholds the retry once a
student's absorbed budget is spent. An answer cut off at its output bound is not retried: the same
prompt in front of the same reasoning would spend a second bound on it. Nor is one the provider
interrupted: that is an outage, so it is reported as spent and raised as itself, for §20.5's
breaker to count.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Final

import json_repair
from pydantic import BaseModel, ValidationError

from eulen.inference.client import (
    Completion,
    EmptyResponseError,
    InferenceClient,
    InferenceError,
    InferenceRequest,
    InterruptedResponseError,
    Usage,
    truncated,
)
from eulen.inference.wire import Message

logger = logging.getLogger(__name__)

SCHEMA_INSTRUCTION: Final = (
    "Reply with one JSON object and nothing else — no explanation, no code fence. "
    "It must be an instance of this JSON Schema, not the schema itself:\n\n{schema}"
)
"""§9.6's inlined-schema instruction.

Appended as a trailing user message (§32.32). It also satisfies the route's own rule that a
JSON-object request must ask for JSON in its prompt. The two negatives are load-bearing rather
than defensive padding: a model asked for JSON routinely wraps it in a code fence or explains it
first, and while `json-repair` recovers both, recovering costs output tokens the instruction
prevents spending.
"""

JSON_OBJECT_FORMAT: Final[dict[str, Any]] = {"type": "json_object"}
"""The `response_format` every structured call carries."""


class StructuredOutputError(InferenceError):
    """No attempt produced a valid instance.

    Distinct from a provider failure: the provider answered, and what it said did not validate.
    §20.5's breaker is for a provider that is not answering, and counting this toward it would
    trip admission over a schema the model finds hard.

    **Carries every attempt it threw away.** The provider billed each of them, and a failure that
    dropped their usage would lose the cost from the register entirely (§18.9).
    """

    def __init__(self, message: str, *, discarded: tuple[Usage, ...] = ()) -> None:
        super().__init__(message)
        self.discarded = discarded


@dataclass(frozen=True, slots=True)
class StructuredResult[T: BaseModel]:
    """A validated instance, and everything the ledger needs about how it was obtained."""

    value: T
    usage: Usage
    """The accepted call's tokens — the student's, attributed to the triggering turn."""

    discarded: tuple[Usage, ...] = field(default_factory=tuple)
    """Attempts whose output was thrown away (§18.9 Group B).

    Platform cost, recorded through `CreditService.record_platform_call` rather than settled
    against the turn: a student is not charged for Eulen's own retry. Usually empty.
    """


class _RejectedAnswerError(Exception):
    """One attempt's answer was not an instance, and why; its usage is the attempt's cost."""

    def __init__(self, reason: str, usage: Usage, *, final: bool) -> None:
        super().__init__(reason)
        self.usage = usage
        self.final = final
        """Whether a retry would only repeat it (an answer cut off at its bound)."""


class StructuredOutput:
    """§9.6's stack: JSON-object mode, `json-repair`, and Pydantic validation.

    One instance per process, over the same client every other call uses — the same endpoint,
    the same credential reference, the same timeout and the same retry policy.
    """

    def __init__(self, client: InferenceClient) -> None:
        self._client = client

    async def parse[T: BaseModel](
        self,
        request: InferenceRequest,
        response_model: type[T],
        *,
        allow_retry: bool = True,
        on_discarded: Callable[[Usage], None] | None = None,
    ) -> StructuredResult[T]:
        """One structured call, with §9.6's single retry for an answer that did not validate.

        `on_discarded` is told about every attempt whose output is thrown away **at the moment
        it is thrown away**, before anything that could fail next runs (see the module
        docstring).
        """
        instruction = Message.user(
            SCHEMA_INSTRUCTION.format(
                schema=json.dumps(response_model.model_json_schema(), ensure_ascii=False)
            )
        )
        call = replace(
            request,
            messages=(*request.messages, instruction),
            response_format=JSON_OBJECT_FORMAT,
        )
        discarded: tuple[Usage, ...] = ()
        attempts = 2 if allow_retry else 1
        for attempt in range(1, attempts + 1):
            try:
                completion = await self._answer(call)
                value = _validated(completion, response_model)
            except InterruptedResponseError as interrupted:
                _notify(on_discarded, (interrupted.usage,))
                raise
            except _RejectedAnswerError as rejected:
                discarded = (*discarded, rejected.usage)
                _notify(on_discarded, (rejected.usage,))
                if rejected.final or attempt == attempts:
                    raise StructuredOutputError(
                        f"{rejected} ({response_model.__name__}).", discarded=discarded
                    ) from rejected
                logger.info(
                    "Structured response failed validation; retrying once",
                    extra={"model_purpose": request.purpose.value},
                )
                continue
            return StructuredResult(value=value, usage=completion.usage, discarded=discarded)
        raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises

    async def _answer(self, call: InferenceRequest) -> Completion:
        """One attempt, with a blank or cut-off answer turned into the rejection it is."""
        try:
            completion = await self._client.complete(call)
        except InterruptedResponseError:
            raise
        except EmptyResponseError as empty:
            raise _RejectedAnswerError(
                "The structured response was empty", empty.usage, final=False
            ) from empty
        if truncated(completion.finish_reason):
            # `json-repair` closes whatever the provider left open, so an answer that stopped at
            # the output bound comes back as a complete-looking object: a field never reached
            # takes its default, and a number stopped short ("9" for 95) validates as itself.
            # Only `finish_reason` knows the difference.
            raise _RejectedAnswerError(
                "The structured response was cut off at its output bound",
                completion.usage,
                final=True,
            )
        return completion


def _validated[T: BaseModel](completion: Completion, response_model: type[T]) -> T:
    """`completion`'s answer repaired and validated as `response_model`, or rejected."""
    try:
        repaired: object = json_repair.repair_json(completion.message.content)
        # `repair_json` returns the repaired document as a string with its default arguments; a
        # non-string would mean a bare scalar, which is not an instance of the schema.
        if not isinstance(repaired, str):  # pragma: no cover - library contract
            raise _RejectedAnswerError(
                "The structured response was not an object", completion.usage, final=False
            )
        return response_model.model_validate_json(repaired)
    except (ValidationError, RecursionError) as invalid:  # a runaway answer nests without end
        raise _RejectedAnswerError(
            "The structured response did not validate", completion.usage, final=False
        ) from invalid


def _notify(on_discarded: Callable[[Usage], None] | None, usages: tuple[Usage, ...]) -> None:
    """Report discarded attempts to the caller at the moment their output is thrown away."""
    if on_discarded is None:
        return
    for usage in usages:
        on_discarded(usage)
