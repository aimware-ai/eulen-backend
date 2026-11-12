"""Structured output: `instructor` first, and Eulen's own JSON-object retry beneath it
(§9.6, §32.10).

## Model Experience

**Model-visible text:** on the primary path, nothing — `json_schema` mode carries the
schema in `response_format`, outside the message array. On the fallback path, one
trailing user message: `SCHEMA_INSTRUCTION` below, with the response model's JSON Schema
interpolated into it.

**Token effect:** zero on the primary path. On the fallback, the schema's own serialized
size plus about thirty tokens of instruction, paid once per structured call for as long
as the route rejects `json_schema`. The schemas this carries are small — the four
subsystems §9.6 names classify rather than compose — so the fallback is a few hundred
tokens, not a few thousand.

**KV cache effect:** neutral. The instruction is **appended as a trailing user message**,
never prepended and never folded into the system prompt, so the shared prefix in front of
it is unchanged and stays cached (§9.4, §32.32).

---

**The library's own JSON mode is deliberately not used, and this is the one place that
matters.** `instructor`'s `Mode.JSON` inlines the schema by inserting or extending a
**system** message — which places divergence *before* the shared content and invalidates
the provider's prefix cache in front of the whole conversation. That is the exact
behaviour §32.32 forbids, and it is the single largest identified input-token lever in
the product. So the mode selection §32.10 adopts `instructor` for is used for its primary
path, and the retry §9.6 specifies is Eulen's: same JSON-object mode, same inlined
schema, appended rather than prepended, then local Pydantic validation.

**The documented failure this exists for.** Some OpenAI-compatible routes reject
`response_format={"type":"json_schema"}` outright at request time. §32.10 requires that
be **reproduced against the real route before the stack is relied on** rather than assumed
handled — `tests/eulen/inference/test_live_provider.py` is that reproduction, and it runs
against the configured endpoint or skips, never against a stub.

**`instructor` retries validation exactly zero times** — `max_retries=0`, which in this
library means one attempt and no reask. Two reasons, and both are architectural rather
than tidiness. §9.6 specifies **one** retry and this module owns it, so a library retry
on top would be a second one nobody decided on; and instructor's own reask for this mode
rewrites the message array, which is the prefix-cache behaviour §32.32 rules out. The
side benefit is that `last_completion.usage` is then exactly one attempt's tokens rather
than a running total, so §18.9's Group B gets a real number.

**Attempts whose output is thrown away are platform cost, not the student's** (§18.9
Group B). `StructuredResult.discarded` carries them so the caller records them against
the platform rather than the turn — a student is not charged for Eulen's own retry. The
callback `parse(..., on_discarded=...)` reports each of them the moment it is thrown
away, because what happens next can take them off the ledger: the retry after an invalid
answer goes to the provider, and a `ProviderError`, a cancellation or a shutdown there
escapes as itself — correctly, since it is the provider failure the caller degrades on —
but an escaping exception cannot carry the earlier attempt's tokens out with it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Final

import instructor
import json_repair
import openai
from instructor.core.exceptions import IncompleteOutputException, InstructorRetryException
from pydantic import BaseModel, ValidationError

from eulen.inference.client import (
    EmptyResponseError,
    InferenceClient,
    InferenceError,
    InferenceRequest,
    ProviderTimeoutError,
    Usage,
    translate,
    truncated,
    usage_from,
)
from eulen.inference.wire import Message

logger = logging.getLogger(__name__)

SCHEMA_INSTRUCTION: Final = (
    "Reply with one JSON object and nothing else — no explanation, no code fence. "
    "It must be an instance of this JSON Schema, not the schema itself:\n\n{schema}"
)
"""§9.6's inlined-schema instruction, for the JSON-object fallback.

Appended as a trailing user message (§32.32). The two negatives are load-bearing rather
than defensive padding: a model asked for JSON in prose mode routinely wraps it in a code
fence or explains it first, and while `json-repair` recovers both, recovering costs output
tokens the instruction prevents spending.
"""

JSON_OBJECT_FORMAT: Final[dict[str, Any]] = {"type": "json_object"}
"""The fallback's `response_format` — the mode §9.6 documents as the working retry."""


class StructuredOutputError(InferenceError):
    """Neither the primary path nor the retry produced a valid instance.

    Distinct from a provider failure: the provider answered, and what it said did not
    validate. §20.5's breaker is for a provider that is not answering, and counting this
    toward it would trip admission over a schema the model finds hard.

    **Carries every attempt it threw away.** The provider billed each of them, and a failure
    that dropped their usage would lose the cost from the register entirely (§18.9) — which
    is what happened before this error carried them.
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

    Platform cost, recorded through `CreditService.record_platform_call` rather than
    settled against the turn: a student is not charged for Eulen's own retry. Usually
    empty — a route that rejects `json_schema` rejects it at request time and spends no
    tokens doing so.
    """

    fallback_used: bool = False
    """Whether §9.6's JSON-object retry was needed.

    Recorded because it answers §32.10's open question with a measurement: if this is
    always true on the real route, the primary path is dead weight and the mode selection
    should be inverted. Assuming either way is what §32.10 rules out.
    """


class StructuredOutput:
    """§9.6's stack: `instructor` + `json-repair`, validating into Pydantic models.

    One instance per process, over the same client every other call uses — the same
    endpoint, the same credential reference, the same timeout and the same retry policy.
    A second SDK client here would be a second configuration to keep in step, and the one
    that drifted would be the one nobody tested.
    """

    def __init__(self, client: InferenceClient) -> None:
        self._client = client
        self._instructor: instructor.AsyncInstructor | None = None

    def _patched(self) -> instructor.AsyncInstructor:
        """The `instructor` wrapper, built once.

        Lazily, because the client may be unconfigured in `local` and `test`, and
        building this must not be the thing that fails — the honest refusal is
        `InferenceNotConfiguredError` from the call itself.
        """
        if self._instructor is None:
            patched = instructor.from_openai(self._client.sdk, mode=instructor.Mode.JSON_SCHEMA)
            if not isinstance(patched, instructor.AsyncInstructor):  # pragma: no cover
                raise StructuredOutputError(
                    "An async client produced a synchronous instructor wrapper."
                )
            self._instructor = patched
        return self._instructor

    async def parse[T: BaseModel](
        self,
        request: InferenceRequest,
        response_model: type[T],
        *,
        allow_retry: bool = True,
        on_discarded: Callable[[Usage], None] | None = None,
    ) -> StructuredResult[T]:
        """One structured call, with §9.6's single documented retry beneath it.

        The order is the architecture's: native `json_schema` first because it is the
        mode that cannot go wrong when the route supports it, and the JSON-object retry
        second because it is the documented working fallback when the route rejects the
        first at request time.

        `allow_retry=False` withholds the retry that follows an answer that *did not
        validate* — the one attempt Eulen pays for, because the discarded answer was its
        own failure (§18.9) — once a student's absorbed budget is spent. A route that
        rejects `json_schema` outright is not that case: nothing was generated, and the
        fallback is simply the call.

        `on_discarded` is told about every attempt whose output is thrown away **at the
        moment it is thrown away**, before anything that could fail next runs. A caller
        that only reads `StructuredResult.discarded` or `StructuredOutputError.discarded`
        sees the same attempts on every path that returns or raises one of those; the
        callback additionally keeps them when the retry ends in a `ProviderError`, a
        cancellation or a shutdown, which is the case a metered caller cannot afford to
        lose.
        """
        body = self._client.prepare(request)
        try:
            # Bounded from outside, as `InferenceClient.complete` is, so a timed-out request
            # is never re-sent while the provider may still be generating it.
            async with asyncio.timeout(self._client.request_timeout):
                value, completion = await self._client.attempts(
                    lambda: self._patched().chat.completions.create_with_completion(
                        response_model=response_model,
                        max_retries=0,
                        timeout=self._client.transport_timeout,
                        **body,
                    )
                )
        except TimeoutError as expired:
            raise ProviderTimeoutError(
                "The provider did not answer within the request timeout."
            ) from expired
        except InstructorRetryException as invalid:
            # `instructor` wraps a provider failure in the same exception as an answer that
            # did not validate, and neither is that. A rejected mode is §32.10's documented
            # failure: nothing was generated, so nothing was spent, and the JSON-object call
            # that follows is the call itself rather than a retry anyone has to afford.
            if isinstance(invalid.__cause__, openai.BadRequestError):
                logger.info(
                    "Route rejected json_schema mode; retrying in JSON-object mode",
                    extra={"model_purpose": request.purpose.value},
                )
                return await self._retry(
                    request, response_model, discarded=(), on_discarded=on_discarded
                )
            # Any other provider failure is not an attempt that was thrown away: nothing came
            # back to discard, and the caller degrades on what it really is.
            if isinstance(invalid.__cause__, openai.OpenAIError):
                raise translate(invalid.__cause__) from invalid
            # The route accepted the mode and the answer did not validate. That attempt's
            # tokens were spent and thrown away — platform cost, not the student's.
            discarded = _discarded_usage(invalid)
            _notify(on_discarded, discarded)
            if not allow_retry:
                raise StructuredOutputError(
                    f"The structured response did not validate as {response_model.__name__}, "
                    "and no retry was allowed.",
                    discarded=discarded,
                ) from invalid
            logger.info(
                "Structured response failed validation; retrying in JSON-object mode",
                extra={"model_purpose": request.purpose.value},
            )
            return await self._retry(
                request, response_model, discarded=discarded, on_discarded=on_discarded
            )
        except IncompleteOutputException as cut_off:
            # The answer was cut off at the call's output bound — reasoning counts against
            # it — so there is no complete instance to validate, and the tokens up to the
            # bound were spent. A retry would put the same prompt in front of the same
            # reasoning and spend a second bound on it, so there is none: the attempt is
            # recorded as the discarded cost it is, and the caller meets an `InferenceError`
            # like any other failure it already degrades on (the router retrieves without
            # a classification; the memory judge remembers nothing). The library's own
            # exception is not one of them, and left to escape it failed a turn.
            discarded = _discarded_usage(cut_off)
            _notify(on_discarded, discarded)
            raise StructuredOutputError(
                f"The structured response was cut off at its output bound before it was "
                f"a complete {response_model.__name__}.",
                discarded=discarded,
            ) from cut_off
        except openai.OpenAIError as error:
            raise translate(error) from error

        usage = usage_from(completion.usage, model_served=getattr(completion, "model", None))
        if usage is None:
            raise StructuredOutputError(
                "The structured call returned no usage block, so it cannot be settled "
                "against real token counts (§9.3, §18.6)."
            )
        if not isinstance(value, response_model):  # pragma: no cover — library contract
            raise StructuredOutputError(
                f"The structured call returned {type(value).__name__}, not "
                f"{response_model.__name__}."
            )
        return StructuredResult(value=value, usage=usage)

    async def _retry[T: BaseModel](
        self,
        request: InferenceRequest,
        response_model: type[T],
        *,
        discarded: tuple[Usage, ...],
        on_discarded: Callable[[Usage], None] | None,
    ) -> StructuredResult[T]:
        """§9.6's retry: JSON-object mode, schema inlined, validated locally.

        The schema goes in a **trailing user message**. That is the whole reason this is
        Eulen's code rather than the library's — see the module docstring — and it is
        what keeps a structured call's prefix identical to every other call's.

        `discarded` holds the attempts that arrived here already thrown away (they were
        reported to `on_discarded` where they were discarded); anything this retry itself
        throws away is reported as it happens, so an exception escaping the call cannot
        carry it off.
        """
        instruction = Message.user(
            SCHEMA_INSTRUCTION.format(
                schema=json.dumps(response_model.model_json_schema(), ensure_ascii=False)
            )
        )
        try:
            completion = await self._client.complete(
                replace(
                    request,
                    messages=(*request.messages, instruction),
                    response_format=JSON_OBJECT_FORMAT,
                )
            )
        except EmptyResponseError as empty:
            # Discarded like an invalid answer, and for the same reason: the provider billed
            # it, and `metered.parse` files what reaches `on_discarded` — an empty response
            # escaping as itself would take the first attempt's cost with it.
            _notify(on_discarded, (empty.usage,))
            raise StructuredOutputError(
                f"The retry produced no {response_model.__name__}.",
                discarded=(*discarded, empty.usage),
            ) from empty
        if truncated(completion.finish_reason):
            # `json-repair` closes whatever the provider left open, so an answer that stopped
            # at the output bound comes back as a complete-looking object: a field never
            # reached takes its default, and a number stopped short ("9" for 95) validates as
            # itself. Only `finish_reason` knows the difference, and the primary path already
            # refuses the same case (`IncompleteOutputException`), so the two agree.
            _notify(on_discarded, (completion.usage,))
            raise StructuredOutputError(
                f"The retry was cut off at its output bound before it was a complete "
                f"{response_model.__name__}.",
                discarded=(*discarded, completion.usage),
            )
        repaired: object = json_repair.repair_json(completion.message.content)
        try:
            # `repair_json` is typed as returning any JSON value because it can be asked
            # to return parsed objects. With the default arguments it returns the
            # repaired document as a string, and a non-string here would mean the model
            # answered with a bare scalar -- which is not an instance of the schema and
            # is rejected as such rather than coerced.
            if not isinstance(repaired, str):  # pragma: no cover - library contract
                _notify(on_discarded, (completion.usage,))
                raise StructuredOutputError(
                    f"The retry produced no valid {response_model.__name__}.",
                    discarded=(*discarded, completion.usage),
                )
            value = response_model.model_validate_json(repaired)
        except ValidationError as invalid:
            _notify(on_discarded, (completion.usage,))
            raise StructuredOutputError(
                f"The retry produced no valid {response_model.__name__}.",
                discarded=(*discarded, completion.usage),
            ) from invalid
        return StructuredResult(
            value=value,
            usage=completion.usage,
            discarded=discarded,
            fallback_used=True,
        )


def _discarded_usage(
    error: InstructorRetryException | IncompleteOutputException,
) -> tuple[Usage, ...]:
    """Token counts from an attempt whose output was thrown away (§18.9 Group B).

    Read defensively: the attribute is the library's, not Eulen's, and an absent or
    reshaped `last_completion` must cost a measurement rather than a turn.
    """
    completion = getattr(error, "last_completion", None)
    usage = usage_from(
        getattr(completion, "usage", None), model_served=getattr(completion, "model", None)
    )
    return () if usage is None else (usage,)


def _notify(on_discarded: Callable[[Usage], None] | None, usages: tuple[Usage, ...]) -> None:
    """Report discarded attempts to the caller at the moment their output is thrown away.

    Called at every point an attempt becomes discarded cost, before whatever runs next can
    fail — the retry behind an invalid answer ends in a `ProviderError`, a cancellation or
    a shutdown often enough that a caller reading only the returned result or the escaping
    error would lose the earlier attempt from its ledger (§18.9 Group B).
    """
    if on_discarded is None:
        return
    for usage in usages:
        on_discarded(usage)
