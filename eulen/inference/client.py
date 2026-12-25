"""The provider client: a thin Eulen-owned serialization layer over `openai` (§9.1,
§9.2, §32.9).

**Thin, and owned.** There is no first-party Python SDK for the served model, so no
library implements its wire rules — the `null`-content bug, `reasoning_content`
round-tripping, `include_usage`, the effort vocabulary, purpose tagging. `wire.py` holds
the message rules; this module holds the request rules, the response rules and the
failure taxonomy. `litellm` is deliberately not the only layer (§32.9): if provider
fallback routing is ever added, this layer stays underneath it, because a wire-contract
detail lost inside an abstraction is a detail nobody notices losing.

**The endpoint and the model identifier are configuration, never hardcoded** (§9.1). No
vendor name appears in this module, and the model identifier is never disclosed through
the API (§1, §26.3) — it goes on the wire and into nothing a client can read.

**Order of operations, and why §9.3 fixes it.** Capability, then credential, then
payload, then network. A request to an unconfigured provider must cost no credential
resolution, no attachment assembly and no socket: doing the cheap refusal last is how a
rejected request produces wasted spend and a confusing error instead of an honest one.
`capability()` is therefore the first line of every entry point below.

**Credentials resolve per request from a reference, never a literal** (§9.3, §21.1). The
client holds a `CredentialReference`, not a key. It is resolved and format-checked before
the payload is built, and resolved again by the SDK at send time from the same reference
— so a rotated key takes effect on the next request rather than the next deploy, and no
key is ever stored on this object. **Every error names the failing entry point and never
the key**, which is why `CredentialError` carries a variable name and nothing else.

**`usage` precedes `finish`, operationally** (§9.3). The provider's own stream places the
usage chunk after the chunk carrying `finish_reason`; what the rule protects is the
consumer, so this client never signals completion before the token counts are in hand. It
consumes the stream to its end, emits `UsageReported` and only then emits `Finished`. A
stream that ends with no usage at all is a contract violation and is raised as one — with
no settle-time token counts, §18.6's reconciliation and §25.2's ledger have nothing to
reconcile against, and absorbing that silently would mean a turn that was free by
accident.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

import httpx
import openai
from openai import AsyncOpenAI, AsyncStream
from openai.types.chat import ChatCompletion, ChatCompletionChunk
from openai.types.completion_usage import CompletionUsage

from eulen.accounts.errors import ErrorCode
from eulen.accounts.ledger import CallPurpose, ComputePurpose, ModelCall, Purpose
from eulen.accounts.metering import FailureCause
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.reasoning import NONE, ReasoningLevels
from eulen.inference.tokens import count_prompt
from eulen.inference.tools import ToolDefinition
from eulen.inference.wire import Message, ToolCall, serialise

logger = logging.getLogger(__name__)

PURPOSE_HEADER: Final = "X-Eulen-Purpose"
"""§9.3's distinguishing transport header.

Every request carries its `purpose` twice, by design and not by redundancy: once here, so
the provider's own telemetry can separate Eulen's internal traffic from user-visible
generation, and once in `ModelCall` on the way to §25.2's ledger, which is where the
credit model's verification mechanism actually lives. Without the header, a discrepancy
between the two sides has no second account to be checked against.
"""

_CREDENTIAL_SHAPE: Final = re.compile(r"\A[\x21-\x7e]{16,}\Z")
"""A well-formed credential's shape: printable ASCII, no whitespace, at least 16 bytes.

Shape, not vendor pattern. §30.3 keeps this configuration surface provider-agnostic, so a
check that recognised one vendor's prefix would be a rename waiting to happen and would
reject a valid key the day the provider changes its format. What this catches is the
failure that actually happens: a variable that picked up a trailing newline from a secret
store, or a placeholder somebody never replaced.
"""


TRANSPORT_TIMEOUT_MARGIN_SECONDS: Final = 30.0
"""How far the SDK's per-request timeout sits above the outer bound (`transport_timeout`)."""


class InferenceError(RuntimeError):
    """Anything that stopped a model call from producing an answer."""

    retried_attempts: int = 0
    """Earlier attempts of the same call that a `5xx` ended and that were sent again (§32.110).

    Each may be on the provider's invoice, so a caller that records this call records them too
    (`failed_embedding_calls`)."""


class InferenceNotConfiguredError(InferenceError):
    """A model call was attempted with no provider configured (§32.44).

    Reachable only in `local` and `test`; production narrows the provider key to required
    and exits during settings construction (§30.3). Callers check `capability()` and
    refuse honestly before reaching this — "configuration is not availability" read in
    the other direction.
    """

    def __init__(self) -> None:
        super().__init__(
            "The inference provider is not configured, so there is no endpoint to "
            "reach. Set INFERENCE_BASE_URL, INFERENCE_API_KEY and INFERENCE_MODEL, or "
            "run only the paths that do not need one."
        )


class CredentialError(InferenceError):
    """A credential reference did not resolve to a well-formed key (§9.3, §21.1).

    **Names the entry point and never the key.** The message carries the variable that
    failed, because that is what an operator needs and what a log may safely keep
    forever (§4.6 retains everything). The value is not interpolated anywhere, not even
    partially — a prefix is still a disclosure, and `observability/redaction.py` scrubs
    configured secrets from free text precisely because nothing should rely on call
    sites getting this right.
    """

    def __init__(self, entry_point: str, reason: str) -> None:
        self.entry_point = entry_point
        super().__init__(f"{entry_point} {reason}.")


class ProviderRefusal(StrEnum):
    """Why the provider refused a request, in stable machine terms (§20.5).

    **The split is operational, not academic.** A refusal that carries only "status N" loses
    the only thing an operator can act on: a credential to fix, an account to top up, a
    request to shrink, or a bug in Eulen. That is not hypothetical — the recorded
    production-route run ended on the route's own spending limit, and the fact was
    recoverable from nowhere in Eulen's records (`eval/thinking/REPORT.md` §4a).

    Carried on the exception and in the log, never to a client: §26.3 keeps the student's
    copy authored and typed, and none of these distinctions changes what they are told. Even
    an overflow stays a provider failure — R6 records why: the configured budget is a quarter
    of the served window, so a provider overflow cannot be reached by estimator error and is
    therefore Eulen's own defect to see in a log, not a student's message to shorten.
    """

    AUTH = "auth"
    """401/403 — the credential the entry point names is wrong, expired, or not permitted."""

    QUOTA = "quota"
    """402 — the provider will not spend more on this account.

    Classified by **status**, not by wording: 402 has exactly one meaning in this family of
    routes, and a phrase match would be a guess where the status is a fact. DeepSeek documents
    402 as "Insufficient Balance" and states no body wording for it, so the status is also the
    only part of this that is a stated contract."""

    CONTEXT_WINDOW_EXCEEDED = "context_window_exceeded"
    """The request carried more than the model's window can hold.

    `_refusal_of` reads, in order, what this process measured the request to cost against the
    configured window, an envelope `code`/`type` from `_CONTEXT_WINDOW_CODES`, and only then
    the prose — so the classification does not depend on wording nobody guarantees. DeepSeek
    documents no error-body format (`eval/launch/deepseek_pricing.json`), which is why the
    measured count comes first.

    §8.4's floor is Eulen's own check and fires before any call is made; this is what the
    provider says when the two disagree. An estimator that drifted, or a serving window
    smaller than the configured one — either way a defect on Eulen's side, which is why the
    refusal is logged with this cause and reported to the student as the provider failure it
    is (R6: the window cannot be reached through estimator error, so nothing here is
    something the student could have caused by writing too much)."""

    INVALID_REQUEST = "invalid_request"
    """Every other 4xx — the request was malformed, unsupported, or otherwise refused.

    Retrying it unchanged cannot help, which is why it shares a class with the failures above
    and shares none with a transient one (§20.5)."""


_CONTEXT_WINDOW_CODES: Final[frozenset[str]] = frozenset(
    {"context_length_exceeded", "context_window_exceeded"}
)
"""The `code`/`type` values an OpenAI-compatible envelope uses for this refusal.

The closest thing to a contract the route offers: a value from a vocabulary its clients branch
on, rather than a sentence it writes. Read before any prose, and read from `code`/`type` only —
a code is a statement, and a message that happens to contain the same words is not.
"""

_CONTEXT_WINDOW_MARKERS: Final = (
    "context length",
    "context window",
    "context size",
    "maximum context",
    "max context",
    "too many tokens",
    "input length",
    "prompt is too long",
    "reduce the length",
    "maximum number of tokens",
)
"""Phrasings that mean "this did not fit", matched against the provider's own error envelope.

**The last resort, and deliberately not the rule.** No vendor's message text is contractual, and
DeepSeek documents no error-body format at all. So a phrase match can refine a cause and never
establish the refusal — a miss still classifies as `INVALID_REQUEST`, still logs the status and the
body's own code, and is still refused without a retry. The two signals read before it are facts
rather than phrasing: what this process measured the request to cost against the configured window,
and what the provider declared in `code`/`type` (`_CONTEXT_WINDOW_CODES`)."""

REQUEST_ID_HEADERS: Final = ("x-request-id", "x-amzn-requestid", "request-id")
"""Where a provider puts the identifier this backend logs next to a failure (§20.5).

Read from the response rather than from the SDK's own `request_id`, which is the first of
these and `None` for a gateway that names its identifier differently. A support question
about one failed turn is answerable on the provider's side only if their id survived, and
none of them is ever disclosed to a client (§21.2)."""


def _envelope_fields(body: object) -> Mapping[str, str]:
    """The provider's own facts about a failure, folded, from its error envelope.

    OpenAI-compatible routes nest them under `error` with `code`, `type` and `message`; some
    put them at the top level. Both are read, one level deep: enough for the matches above, and
    deliberately not a recursive walk of whatever shape a provider returns.
    """
    envelope = body
    if isinstance(body, Mapping):
        inner = body.get("error")
        if isinstance(inner, Mapping):
            envelope = inner
    if not isinstance(envelope, Mapping):
        return {}
    fields: dict[str, str] = {}
    for key in ("code", "type", "message", "detail"):
        value = envelope.get(key)
        if isinstance(value, str):
            fields[key] = value.casefold()
    return fields


def _refusal_of(
    status: int,
    body: object,
    *,
    prompt_tokens: int | None = None,
    window_tokens: int | None = None,
) -> ProviderRefusal:
    """Classify one 4xx the provider returned (§20.5).

    **Three signals in order, because they are three different kinds of fact.** First what
    *this process measured*: a request whose own count exceeds the served window did not fit,
    whatever the provider says about it — the only signal that is Eulen's own, and the reason
    the cause no longer rests on a third party's phrasing. Second what the provider *declared
    in a field*. Third what it *said in prose*, which can refine a cause and never establish
    one.
    """
    if status == 402:
        return ProviderRefusal.QUOTA
    if status not in (400, 413):
        return ProviderRefusal.INVALID_REQUEST
    if prompt_tokens is not None and window_tokens is not None and prompt_tokens > window_tokens:
        return ProviderRefusal.CONTEXT_WINDOW_EXCEEDED
    fields = _envelope_fields(body)
    if {fields.get("code", ""), fields.get("type", "")} & _CONTEXT_WINDOW_CODES:
        return ProviderRefusal.CONTEXT_WINDOW_EXCEEDED
    said = " ".join(fields.values())
    if any(marker in said for marker in _CONTEXT_WINDOW_MARKERS):
        return ProviderRefusal.CONTEXT_WINDOW_EXCEEDED
    return ProviderRefusal.INVALID_REQUEST


def _count_prompt(body: Mapping[str, Any]) -> int:
    """What a request's own prompt costs, in the tokenizer the budget uses (§8.7).

    Counted **only on a failure** — it is a classification's evidence, not a number any
    successful call needs — and counted from exactly the serialised messages that were sent, so
    what is measured is what the provider received rather than what Eulen meant to send.
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return 0
    tools = body.get("tools")
    effort = body.get("extra_body", {}).get("reasoning_effort", "")
    return count_prompt(messages, tools if isinstance(tools, list) else (), effort=str(effort))


def _prompt_tokens(error: Exception, body: Mapping[str, Any]) -> int | None:
    """The prompt's measured size, but only where a refusal could need it.

    A timeout or a connection failure never reaches the classification's 4xx branch, so
    counting for one would be a tokenizer pass over a large prompt to answer a question nobody
    asked. Restricting it to a status refusal is what makes the count free on every path that
    does not classify.
    """
    return _count_prompt(body) if isinstance(error, openai.APIStatusError) else None


def _request_id_of(error: openai.APIStatusError) -> str | None:
    """The provider's identifier for one refused call, where its response carries one."""
    for name in REQUEST_ID_HEADERS:
        value: str | None = error.response.headers.get(name)
        if value:
            return value
    return None


def _retry_after_seconds(error: openai.APIStatusError) -> float | None:
    """The provider's own `Retry-After` in seconds, where it sent one in the delta form.

    **Recorded, never obeyed.** The SDK already honours it for its own retries and §20.2's
    admission queue is what absorbs a burst; what this buys is that one incident's log says
    whether the provider asked for a pause, and how long. An HTTP-date value is not
    converted — no provider observed on this route sends one, and converting it would put a
    clock into a classifier.
    """
    raw = error.response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


class ProviderRejectedRequestError(InferenceError):
    """The provider refused the request itself — a 4xx that retrying cannot fix.

    Deliberately **not** a `ProviderError`: a malformed request, an unsupported
    parameter or a rejected credential is Eulen's fault or its configuration's, and
    counting it toward §20.5's circuit breaker would trip the whole admission layer into
    a queued posture over a bug that queuing cannot resolve.

    **It carries the facts it was refused with** — the classified `refusal`, the HTTP
    `status_code`, the provider's own request id and any `retry_after_seconds` — because a
    refusal that reaches only a class name is a refusal nobody can act on (`_fail` in
    `chat/turn.py` logs these; none of them reaches a client, §21.2).
    """

    def __init__(
        self,
        status_code: int | None,
        message: str,
        *,
        refusal: ProviderRefusal | None = None,
        provider_request_id: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        self.status_code = status_code
        self.refusal = refusal
        self.provider_request_id = provider_request_id
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message)


class ProviderError(InferenceError):
    """A transient provider failure or timeout (§20.5).

    The turn fails honestly with a retryable state, **the credit reservation is
    released** — a student is never charged for a failure — and the occurrence counts
    toward the circuit breaker, which shifts admission into a queued posture rather than
    failing every request individually.
    """


class ProviderTimeoutError(ProviderError):
    """The provider did not answer inside the configured timeout."""


class ProviderConnectionLostError(ProviderError):
    """The connection ended after the request had left (§32.108).

    **The provider may have generated and billed this call**, exactly as with a timeout: the
    request was delivered and nobody saw how it ended. So it is never retried, and it is
    recorded at its bound rather than at nothing. A connection that could not be opened at
    all is the plain `ProviderError`: that request was never sent.
    """


class ProviderServerError(ProviderError):
    """The provider answered `5xx`, or the SDK failed the call with no status to read.

    Named so that §25.3 can tell a provider that is up and failing to serve from a request
    Eulen built wrongly — the two arrived as the same `ProviderError` before, so an outage
    and a malformed parameter were one reading.
    """


class ProviderBusyError(ProviderError):
    """The provider refused the call as busy — a `429` (§20.2).

    Still a transient failure for the caller: the turn fails honestly, the hold is released.
    But **not an outage**, so it does not count toward §20.5's breaker: DeepSeek documents
    `429` both above its account concurrency limit and for "sending requests too quickly", and
    a breaker that read five of those as a dead provider closed all admission for its whole
    cooldown — the capacity simulation saw throughput fall to a
    fifteenth of capacity that way (`eval/launch/capacity_sim/REPORT.md`, hardening).

    Carries the provider's own request id and any `Retry-After` it sent, for the log: a
    burst that exhausted the SDK's retries is one incident, and it is only diagnosable from
    the provider's side if their identifier survived (§20.5).
    """

    def __init__(
        self,
        message: str,
        *,
        provider_request_id: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        self.provider_request_id = provider_request_id
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message)


class WireContractViolationError(ProviderError):
    """The provider's response broke a rule §9.3 requires it to keep.

    Treated as a transient provider failure rather than as a bug in Eulen, because that
    is what it is: the request was well-formed and the response was not. It counts toward
    the breaker for the same reason a 5xx does — a provider that has stopped returning
    `usage` has stopped being usable, and every turn against it is a turn whose cost
    cannot be settled.
    """


def _declared_levels(model: Any) -> tuple[str, ...] | None:
    """The reasoning levels a catalogue entry declares (`effort.supported_levels`), or
    `None` where it declares none — a metadata field the provider may omit."""
    extra = getattr(model, "model_extra", None)
    effort = extra.get("effort") if isinstance(extra, dict) else None
    levels = effort.get("supported_levels") if isinstance(effort, dict) else None
    if not isinstance(levels, list) or not all(isinstance(level, str) for level in levels):
        return None
    return tuple(levels)


class HoldExhaustedError(InferenceError):
    """A stepped action's next step could not be held: the source it draws cannot afford
    that step's bound (§18.5). The action ends its steps there — never mid-call."""


class CostCeilingReachedError(HoldExhaustedError):
    """A call was not made: its worst case does not fit the student's 31-day ceiling (§32.108).

    A `HoldExhaustedError` so that a stepped action ends its steps the way it does when a
    window runs out, and writes its report from what it has.
    """


class FreeAllowanceSpentError(CostCeilingReachedError):
    """As `CostCeilingReachedError`, for Idle: the ceiling is its dollar cap (§32.110)."""


class ReasoningLevelsNotServedError(InferenceError):
    """The configured reasoning levels name one the served model does not declare (§9.5)."""

    def __init__(self, model: str, unsupported: Sequence[str], declared: Sequence[str]) -> None:
        self.unsupported = tuple(unsupported)
        self.declared = tuple(declared)
        super().__init__(
            f"The served model declares reasoning levels {list(declared)}, not "
            f"{list(unsupported)}; set INFERENCE_REASONING_LEVELS to what it supports."
        )


class ModelNotServedError(InferenceError):
    """The configured model is not in the provider's catalogue (§9.1, §25.5).

    **Configuration is not availability, read the other way.** A well-formed credential and a
    reachable endpoint still cannot serve an identifier the provider does not offer, so the
    readiness probe reports this as a failing dependency rather than as a healthy one — the
    deployment cannot answer anything until the identifier is corrected, and queueing, retrying
    or waiting will not change that (§20.5).

    Its own type rather than a `ProviderRejectedRequestError`: nothing was refused, no request
    named a model — the catalogue was read and the identifier is simply absent.
    """

    def __init__(self, model: str) -> None:
        self.model = model
        super().__init__(
            "The configured model is not in the provider's catalogue, so this deployment has "
            "nothing to call (§9.1)."
        )


class CapabilityState(StrEnum):
    """§32.44's vocabulary, applied to the provider itself.

    Two of the five states are reachable here. `absent` means no configuration exists;
    `ok` means configuration exists — and, per §10.11's standing rule, that is a claim
    about configuration and not about availability. Whether the endpoint actually answers
    is `/health/ready`'s question, and it reports `not_checked` until it has asked.
    """

    OK = "ok"
    ABSENT = "absent"


@dataclass(frozen=True, slots=True)
class CredentialReference:
    """A credential named rather than held (§9.3, §21.1).

    `read` is a callable over the settings surface rather than a captured string, so this
    object can be built once per process and still resolve the *current* value on every
    request. That is what makes "resolved per request from a reference" true rather than
    decorative.
    """

    entry_point: str
    """The configuration variable this credential comes from — the only thing an error
    is allowed to name."""

    read: Callable[[], str | None]

    def resolve(self) -> str:
        """The current credential, format-checked (§9.3)."""
        value = self.read()
        if value is None:
            raise CredentialError(self.entry_point, "is not set")
        if _CREDENTIAL_SHAPE.fullmatch(value) is None:
            raise CredentialError(
                self.entry_point,
                "is not a well-formed credential — it must be at least 16 printable "
                "characters with no whitespace",
            )
        return value


@dataclass(frozen=True, slots=True)
class Usage:
    """One call's token counts, as §9.3's `usage` block reports them.

    `input_tokens` is the **uncached remainder**. The provider reports cached input
    inside the prompt total, so carrying the total here would bill the cached portion
    twice at §25.2's rates — and would flatten the cached-versus-uncached ratio §25.3
    watches for prefix-cache regressions into a number that never moves.
    """

    input_tokens: int
    cached_input_tokens: int
    output_tokens: int

    reasoning_tokens: int | None = None
    """How much of `output_tokens` the model spent thinking, or `None` where unreported.

    **A breakdown, never an addition.** The route reports reasoning inside
    `completion_tokens`, so `output_tokens` already contains it and the ledger's arithmetic
    is unaffected by this field existing — adding it to a cost would bill the same tokens
    twice. What it buys is the one quantity that says whether a reasoning-effort setting is
    doing anything: `generations.reasoning_effort` records what Eulen asked for, and nothing
    recorded what that request actually consumed.

    **`None` and `0` are different facts and the type keeps them apart.** The route omits
    `completion_tokens_details` on roughly a third of responses, on the streamed and
    non-streamed paths alike and with no visible pattern
    (`eval/thinking/route_contract.json` records the measurement). `0` is a real answer —
    it is what `reasoning_effort: none` returns — so collapsing an unreported breakdown
    into `0` would put "the model did not think" and "the route did not say" in the same
    bucket, and an average over the two would understate every turn the route was quiet
    about.
    """

    model_served: str | None = None
    """The model the provider reports having run (`response.model`), which is what the call
    is priced by (`eulen.accounts.pricing.meter`). `None` where the response did not say."""

    def as_model_call(
        self,
        purpose: CallPurpose,
        *,
        model_requested: str,
        occurred_at: datetime,
        provider_request_id: str | None = None,
        reasoning_level: str | None = None,
    ) -> ModelCall:
        """This call's contribution to the ledger (§25.2), priced at `occurred_at`."""
        return ModelCall(
            purpose=purpose,
            model_requested=model_requested,
            model_served=self.model_served,
            occurred_at=occurred_at,
            provider_request_id=provider_request_id,
            reasoning_level=reasoning_level,
            input_tokens=self.input_tokens,
            cached_input_tokens=self.cached_input_tokens,
            output_tokens=self.output_tokens,
        )


class EmptyResponseError(ProviderError):
    """The provider completed the call and returned no answer text and no tool call (§9.3).

    **A `ProviderError` because the response is unusable, not because the request was
    wrong.** The call keeps the whole of §9.3's contract — the `usage` block included —
    and still carries nothing to answer with, so the turn fails with `empty_response`
    rather than being stored as a completion. A well-formed response that says nothing is
    exactly what `WireContractViolationError` covers one level down, and it counts toward
    §20.5's breaker for the same reason: a route that has begun returning nothing has
    stopped being usable.

    **It carries the `usage` block**, because the provider billed this call and the layer
    that has to record it is the one that catches this. That is the difference from every
    other failure here: a timeout can only be filed as an estimate, and this can be filed
    at exactly what the provider reported — an empty answer still costs real tokens,
    because reasoning runs before the answer does.

    Raised before either entry point's events are emitted, so a caller that files it never
    also files the same call as abandoned. `answer_of` raises it too, after the call has
    returned and been filed: there the call is already on the ledger, and what fails is the
    step that wanted answer text and got none.
    """

    def __init__(
        self, usage: Usage, *, provider_request_id: str | None, finish_reason: str | None
    ) -> None:
        self.usage = usage
        self.provider_request_id = provider_request_id
        self.finish_reason = finish_reason
        super().__init__(
            "The provider completed the call and returned no answer text and no tool call."
        )


@dataclass(frozen=True, slots=True)
class InferenceRequest:
    """One model call, before serialization.

    `purpose` is required and has no default. §9.4 makes it a closed enum every call
    declares, and a default would mean the one call somebody forgot to classify is
    silently filed as whichever purpose seemed most ordinary — which is exactly the
    condition §25.2 exists to prevent.
    """

    messages: tuple[Message, ...]
    purpose: Purpose
    effort: str
    """The reasoning level the call is sent at, already decided by `reasoning.effort_for`.

    The level is the literal `reasoning_effort` value: the served model's own vocabulary,
    which is also the student's (`accounts.reasoning`), so nothing between the choice and the
    wire can map it onto something else.
    """

    tools: tuple[ToolDefinition, ...] = ()

    response_format: Mapping[str, Any] | None = None
    """The provider's `response_format`, set only by `structured.py`.

    Present here rather than as a keyword on `complete` because it is part of what the
    request *is*: a structured call (§9.6) differs from any other in this field and in one
    appended message.
    """

    end_user: str | None = None
    """The student the call is made for, as `provider_user_id` names them, or `None`.

    Sent as the route's `user_id`, which keeps each student's content-safety handling, KV cache
    and scheduling apart from every other student's (`eval/launch/deepseek_api_contract.json`,
    `rate_limit_and_isolation`). Set by the metered layer, which is what knows whose call it is.
    """

    max_output_tokens: int | None = None
    """A tighter output bound than the level's cap, or `None` for the level's cap.

    For a purpose whose answer is known to be short: the router, whose rung's cap is sized for
    the memory judge and titling as well (founder decision, 2026-10-22). It only ever tightens.
    `InferenceClient.output_bound` takes the smaller of the two, and the payload and metering
    both read that one number, so a call's cost bound and the bound it is sent with cannot
    differ.
    """

    def tool_payloads(self) -> tuple[dict[str, Any], ...]:
        """The `tools` array exactly as `payload` sends it (§9.3).

        A method rather than a repeated comprehension so that what metering counts and what
        the request carries are one expression: an estimate built from a second rendering of
        the tool declarations would drift from the wire the first time either changed.
        """
        return tuple(tool.as_wire() for tool in self.tools)


@dataclass(frozen=True, slots=True)
class Completion:
    """A finished, non-streamed call."""

    message: Message
    """The assistant turn, with `content` guaranteed to be a string (§9.3)."""

    usage: Usage
    finish_reason: str | None
    provider_request_id: str | None
    """The provider's own identifier for this call.

    Carried so a support question about one turn can be traced on both sides, and so
    §4.2's `generations.provider_request_id` has something to store when Phase 6 adds it.
    """


@dataclass(frozen=True, slots=True)
class Embedding:
    """One embedding call's vectors, and what it consumed."""

    vectors: tuple[list[float], ...]
    usage: Usage
    model_requested: str
    retried_attempts: int = 0
    """Attempts a `5xx` ended before this one answered (§32.110)."""

    def as_model_call(
        self, purpose: ComputePurpose, *, occurred_at: datetime, step_key: str | None = None
    ) -> ModelCall:
        """This call's ledger contribution: input tokens only, priced at `occurred_at`."""
        call = self.usage.as_model_call(
            purpose, model_requested=self.model_requested, occurred_at=occurred_at
        )
        return call if step_key is None else replace(call, step_key=step_key)

    def as_model_calls(
        self, purpose: ComputePurpose, *, occurred_at: datetime
    ) -> tuple[ModelCall, ...]:
        """This call's line, and an estimated line for each attempt a `5xx` ended before it.

        A retried attempt sent the same input, so the answered attempt's count is its estimate.
        """
        call = self.as_model_call(purpose, occurred_at=occurred_at)
        retried = tuple(
            replace(
                call,
                estimated=True,
                model_served=None,
                provider_request_id=None,
                step_key=uuid.uuid4().hex,
            )
            for _ in range(self.retried_attempts)
        )
        return (call, *retried)


def may_have_been_billed(error: BaseException) -> bool:
    """Whether a failed call may still be on the provider's invoice (§32.110).

    It reached the provider and ended without a usage report: a `5xx`, a timeout, a connection
    lost after the request left, an answer that broke the contract, or a cancellation, which says
    nothing about what the provider went on to do. A refusal (`4xx`, `429`) and a request that
    never left ran nothing.
    """
    return isinstance(
        error,
        (
            ProviderServerError,
            ProviderTimeoutError,
            ProviderConnectionLostError,
            WireContractViolationError,
            asyncio.CancelledError,
        ),
    )


def _after(failure: InferenceError, retried: int) -> InferenceError:
    """`failure`, carrying the attempts a `5xx` ended before it (§32.110)."""
    failure.retried_attempts = retried
    return failure


def failed_embedding_calls(
    error: BaseException,
    *,
    model: str,
    estimated_input_tokens: int,
    purpose: ComputePurpose,
    occurred_at: datetime,
) -> tuple[ModelCall, ...]:
    """What a failed embedding may have cost, at its upper bound and flagged `estimated`.

    One line for the failure if it may have been billed, and one for each earlier attempt a
    `5xx` ended (§32.110). Nothing for a refusal.
    """
    count = getattr(error, "retried_attempts", 0) + (1 if may_have_been_billed(error) else 0)
    return tuple(
        ModelCall(
            purpose=purpose,
            model_requested=model,
            occurred_at=occurred_at,
            input_tokens=input_bound(estimated_input_tokens),
            estimated=True,
        )
        for _ in range(count)
    )


@dataclass(frozen=True, slots=True)
class ContentDelta:
    """A fragment of the answer."""

    text: str


@dataclass(frozen=True, slots=True)
class ReasoningDelta:
    """A fragment of the reasoning trace (§9.3's `reasoning_content`)."""

    text: str


@dataclass(frozen=True, slots=True)
class UsageReported:
    """The call's token counts, always emitted **before** `Finished` (§9.3)."""

    usage: Usage


@dataclass(frozen=True, slots=True)
class Finished:
    """The assembled assistant turn, emitted last."""

    message: Message
    finish_reason: str | None
    provider_request_id: str | None


StreamEvent = ContentDelta | ReasoningDelta | UsageReported | Finished
"""What a streamed call emits, in the order §9.3 requires."""


TRUNCATION_REASON: Final = "length"
"""The `finish_reason` that means the model stopped at its output bound (§18.5).

Named once, because three places decide the same thing about it and they must agree: the chat
turn (keeps the answer the student already read, settles it, and records the generation
`truncated` — founder, 2026-10-17), §10.12's corrective regeneration (declines it) and
`answer_of` (raises it). The route's own vocabulary is a string, so the constant is where a
change to it would land."""


FILTERED_REASON: Final = "content_filter"
"""The `finish_reason` that means the provider's content filter withheld the answer.

What the route returns then is not an answer: the reply is emptied, and text already streamed
before the review finished is text the provider has taken back
(`eval/launch/deepseek_api_contract.json`, `finish_reasons`). So the call is the provider
completing and answering nothing — `EmptyResponseError` — whatever reached the stream first."""

INTERRUPTED_REASONS: Final = frozenset({"insufficient_system_resource", "aborted"})
"""The `finish_reason`s that mean the provider stopped the generation itself, mid-answer.

The route documents both (`eval/launch/deepseek_api_contract.json`, `finish_reasons`): the first
for a request "interrupted due to insufficient resource of the inference system", the second for a
generation that "was interrupted". Neither is the model choosing to stop, nor the output bound
§18.5 sizes and the student's dial chose, so what arrived is not the whole answer and the turn is
the provider's failure (`InterruptedResponseError`)."""


class InterruptedResponseError(EmptyResponseError):
    """The provider stopped the generation itself, so the answer is not the whole answer.

    **An `EmptyResponseError` because it is handled as one, and for the same reasons**: the
    provider billed the call and reported its usage, so it is filed at exactly those counts as
    Eulen's absorbed cost, and the turn fails with nothing charged to the student — the
    interruption was not theirs (§20.5). Raised from the same place, before either entry point's
    usage is reported, so the call is filed once.

    **Unlike an empty response, it is an outage rather than a reply worth asking again for**:
    `failure_of` reports it as the provider failing to serve (`provider_unavailable`, `server`),
    which is what the provider said happened.
    """

    def __init__(
        self, usage: Usage, *, provider_request_id: str | None, finish_reason: str | None
    ) -> None:
        super().__init__(
            usage, provider_request_id=provider_request_id, finish_reason=finish_reason
        )
        self.args = (
            f"The provider interrupted the generation ({finish_reason}), so the answer is "
            "incomplete.",
        )


def _unusable(
    message: Message, usage: Usage, *, provider_request_id: str | None, finish_reason: str | None
) -> EmptyResponseError | None:
    """The failure a finished call is, where it carries no usable answer (§9.3).

    One rule for both entry points: no answer text and no tool call, an answer the content
    filter withheld, or a generation the provider interrupted. `None` for a usable one.
    """
    if finish_reason in INTERRUPTED_REASONS:
        return InterruptedResponseError(
            usage, provider_request_id=provider_request_id, finish_reason=finish_reason
        )
    if finish_reason == FILTERED_REASON or not (answered(message) or message.tool_calls):
        return EmptyResponseError(
            usage, provider_request_id=provider_request_id, finish_reason=finish_reason
        )
    return None


BETA_PATH: Final = "/beta/"
"""Where the route serves Prefix Completion: a request whose last message is an assistant prefix
is sent to the route's origin under this path
(api-docs.deepseek.com/guides/chat_prefix_completion.md)."""


PROVIDER_USER_ID_DOMAIN: Final = b"eulen/inference/user_id/v1:"
"""Separates this hash from any other Eulen might take of a user id."""


def provider_user_id(user_id: uuid.UUID) -> str:
    """The pseudonym a student's calls carry to the provider (`InferenceRequest.end_user`).

    The route asks for an id that holds no personal information, in ASCII letters and digits,
    of at most 512 bytes. A SHA-256 of Eulen's random user id meets all three: the same student
    always maps to the same 64 hex digits — which is what isolation needs — and the provider
    cannot turn them back into an account. Domain-separated, so the value matches no other
    digest of the same id.
    """
    return hashlib.sha256(PROVIDER_USER_ID_DOMAIN + user_id.bytes).hexdigest()


class TruncatedCompletionError(WireContractViolationError):
    """The provider stopped at the output bound, so the answer is not the whole answer.

    Its own type rather than the empty one: the text that arrived is real, and the streaming
    chat path *keeps* it — a student has already read it — and records the turn `truncated`.
    A non-streamed consumer that would store the text as a finished deliverable cannot
    (`answer_of`): a report that stops mid-sentence is not a report, and nobody has read it yet
    (founder, 2026-10-17).
    """

    def __init__(self, *, output_tokens: int = 0) -> None:
        self.output_tokens = output_tokens
        super().__init__(
            f"The provider stopped this completion at the output bound after "
            f"{output_tokens} tokens, so the answer is incomplete (§18.5)."
        )


def answered(message: Message) -> bool:
    """Whether an assistant turn carries answer text (§9.3).

    Whitespace-only counts as nothing: a provider that returned `"\\n\\n"` answered nothing,
    and a check written `if message.content:` would file it as an answer.

    **Reasoning is deliberately not answer content.** The route streams it on its own
    channel and Eulen surfaces it as a thinking view, so a turn that thought without
    answering has given the student somewhere to look and nothing to read. Treating the
    trace as an answer would mean a completion whose `answer` is `""` while its `trace` is
    three characters, which is the shape the measured case actually had.

    Both entry points refuse a response with neither answer text nor a tool call
    (`EmptyResponseError`); `answer_of` asks this alone, because where the text *is* the
    answer a tool call is not one.
    """
    return bool(message.content.strip())


def truncated(finish_reason: str | None) -> bool:
    """Whether a completion ended at the output bound rather than of its own accord (§18.5).

    Read at the provider boundary so that every consumer asks the same question of the same
    field, instead of each deciding for itself what "cut off" means.
    """
    return finish_reason == TRUNCATION_REASON


def answer_of(completion: Completion) -> str:
    """A completion's answer, refusing one the provider did not finish (§9.3, §26.3).

    For the call sites where `.message.content` *is* the answer rather than a step in a
    loop: Council's takes, reviews and synthesis, Deep Research's report and its own
    corrective pass, the monitoring digest, the tool loop's final answer and §10.12's
    corrective regeneration. Each would otherwise store an empty or cut-off string as a
    finished answer. An empty one is the same `EmptyResponseError` the entry points raise —
    one failure, one code (`failure_of`); a cut-off one fails the step, and the founder's
    2026-10-17 decision is that it does, because nobody has read it yet.
    """
    if not answered(completion.message):
        raise EmptyResponseError(
            completion.usage,
            provider_request_id=completion.provider_request_id,
            finish_reason=completion.finish_reason,
        )
    if truncated(completion.finish_reason):
        raise TruncatedCompletionError(output_tokens=completion.usage.output_tokens)
    return completion.message.content


@dataclass(slots=True)
class _ToolCallAccumulator:
    """One tool call being assembled from its deltas.

    The provider streams a tool call's name and arguments in fragments addressed by
    index, so an accumulator per index is the only way to rebuild them. Written out
    rather than skipped because a stream path that silently dropped tool calls would
    work perfectly until the first tool is registered in Phase 7 — the "discovered
    through production incidents" failure §9.2 exists to avoid.
    """

    id: str = ""
    name: str = ""
    arguments: str = ""

    def as_tool_call(self) -> ToolCall:
        return ToolCall(id=self.id, name=self.name, arguments=self.arguments)


def usage_from(usage: CompletionUsage | None, *, model_served: str | None = None) -> Usage | None:
    """Read §9.3's `usage` block, splitting cached input out of the prompt total.

    **The cached count is read from `prompt_cache_hit_tokens` where the response carries it.**
    The served route declares that field required, and `prompt_tokens_details.cached_tokens`
    optional and equal to it (`eval/launch/deepseek_api_contract.json`), so a response without
    the details object would otherwise price every cached token at the uncached rate and read as a
    cache that never hits. `cached_tokens` stays the fallback, for a route that sends only the
    OpenAI-shaped field.

    The reasoning breakdown is read the same defensive way: the details objects are optional on
    this route, and both are absent on some real responses. A token count is not: one that is no
    number raises, as any part missing from an answer does (`_FAILURES`). `model_served` is the
    response's own `model`, carried so the call is priced by what ran.
    """
    if usage is None:
        return None
    hit = (usage.model_extra or {}).get("prompt_cache_hit_tokens")
    if isinstance(hit, int) and not isinstance(hit, bool) and hit >= 0:
        cached = hit
    else:
        details = usage.prompt_tokens_details
        cached = details.cached_tokens if details is not None and details.cached_tokens else 0
    completion = usage.completion_tokens_details
    reasoning = completion.reasoning_tokens if completion is not None else None
    return Usage(
        input_tokens=max(usage.prompt_tokens - cached, 0),
        cached_input_tokens=cached,
        output_tokens=max(usage.completion_tokens, 0),
        reasoning_tokens=reasoning,
        model_served=model_served or None,
    )


def _reasoning_of(payload: Any) -> str | None:
    """Read `reasoning_content`, which is a provider extension the SDK does not model.

    The SDK's response models allow extra fields, so the value arrives intact in
    `model_extra` — reading it there rather than re-parsing the raw body keeps this
    module thin, which is the whole point of the layer (§9.2).
    """
    extra = getattr(payload, "model_extra", None)
    if not isinstance(extra, dict):
        return None
    value = extra.get("reasoning_content")
    return value if isinstance(value, str) else None


_NEVER_SENT: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
"""The transport failures that happen before a request exists on the wire."""

_RETRY_BASE_SECONDS: Final = 0.5
_RETRY_CEILING_SECONDS: Final = 8.0
_RETRY_AFTER_CEILING_SECONDS: Final = 60.0
"""The SDK's own schedule (`openai._constants`): the retries that used to be left to it."""


GATEWAY_DATA_POLICY: Final[Mapping[str, str]] = MappingProxyType({"data_collection": "deny"})
"""Sent as `provider` on every model-gateway call that carries a student's content (§32.109).

The gateway's default admits providers that store inputs or train on them. Measured on each route
(`eval/reservations/probe/42825727336/`): the field is validated, and all three embedding and
reranking models still answer with it set. If one stops qualifying its calls are refused, which
every caller already degrades on, rather than the content going somewhere it should not."""

attempt_failed: Final[ContextVar[Callable[[], None] | None]] = ContextVar(
    "attempt_failed", default=None
)
"""Told each time a call is sent again after a `5xx`, by whoever keeps that call's ledger (§32.109).

A context variable because the retry happens below every caller's view of the call, and each of
them, the structured path included, reaches it through `InferenceClient.attempts`."""


def may_retry(error: BaseException) -> bool:
    """Whether a failed attempt can be sent again without a second bill for a full answer (§32.108).

    **A retry is only safe when the first attempt can have produced nothing to pay for.** A `429`
    or a connection that could not be opened ran nothing. A `5xx` ended without a completion, and
    what the provider bills is the usage it returns, so it is free as far as anyone can show; the
    one thing not ruled out is a charge for its input, which `attempt_failed` puts on the ledger
    (§32.109). A connection lost after the request left is different: the provider may have
    generated the answer and billed it, and a second copy would be a second bill the ledger could
    never name. The SDK's own retry could not tell the two apart, which is why this replaced it.
    """
    if isinstance(error, openai.APITimeoutError):
        return False
    if isinstance(error, openai.APIConnectionError):
        return isinstance(error.__cause__, _NEVER_SENT)
    if isinstance(error, openai.APIStatusError):
        return error.status_code in (408, 409, 429) or error.status_code >= 500
    return False


def _answered_server_error(error: BaseException) -> bool:
    return isinstance(error, openai.APIStatusError) and error.status_code >= 500


def _retry_delay(attempt: int, error: BaseException) -> float:
    if isinstance(error, openai.APIStatusError):
        after = _retry_after_seconds(error)
        if after is not None and 0 < after <= _RETRY_AFTER_CEILING_SECONDS:
            return float(after)
    # `random` is right here: this spreads retries out, and decides nothing about security.
    jitter = 1 - 0.25 * random.random()
    return float(min(_RETRY_BASE_SECONDS * 2**attempt, _RETRY_CEILING_SECONDS) * jitter)


_FAILURES: Final = (openai.OpenAIError, httpx.HTTPError, ValueError, TypeError, AttributeError)
"""What making a call raises, and reading its answer (`translate`)."""


def translate(
    error: Exception,
    *,
    prompt_tokens: int | None = None,
    window_tokens: int | None = None,
) -> InferenceError:
    """Classify a provider failure into Eulen's taxonomy (§20.5).

    The split that matters is transient versus not. A timeout, a connection failure, a
    rate limit and a 5xx are all "the provider did not answer", which §20.5 absorbs by
    queueing; a 4xx is "the provider understood and refused", which queueing cannot fix
    and which must not trip the breaker.

    **The four are still told apart**, and the split above is about what a *caller* should
    do rather than about what the record should say: `failure_of` reads this taxonomy to
    answer that second question, and a 5xx that reached the same `ProviderError` a broken
    connection did was one reading where there were two.

    A rejected credential is deliberately in the second group and deliberately reworded:
    the provider's own message for a bad key sometimes echoes part of it back, so what
    propagates from here names the entry point instead.

    The `httpx` errors are here because the SDK's own wrappers do not cover the whole
    call. It wraps a failure to *make* the request, but a connection that dies while the
    response body is being read raises from the byte stream instead, and a caller that saw
    that raw would be seeing a transport's vocabulary where §20.5 promises a retryable
    provider failure — a shape the measured corpus caught (`RemoteProtocolError` ending a
    streamed turn) rather than one reasoned about.

    So are plain Python errors, because the SDK does not check a `200`: a body that is not JSON
    fails inside it, and one with a part missing where that part is read. The provider did answer,
    so the call may have been billed. A text with no UTF-8 form fails earlier, while the request is
    being written, so that one was never sent.

    **`prompt_tokens` and `window_tokens` are optional because they are the caller's facts,
    not the failure's.** The client passes what it measured the request to cost and the window
    it configured, which is what makes an overflow classification independent of the
    provider's wording; a caller with neither (an embedding call, a test of this function)
    still gets the structured-code and phrase signals, and every other branch is unaffected.
    """
    if isinstance(error, openai.APIConnectionError) and isinstance(error.__cause__, _NEVER_SENT):
        # Before the timeout, which the SDK also raises for a connection that took too long to open.
        return ProviderError("The provider endpoint could not be reached.")
    if isinstance(error, openai.APITimeoutError):
        return ProviderTimeoutError("The provider did not answer within the request timeout.")
    if isinstance(error, openai.APIConnectionError):
        return ProviderConnectionLostError("The connection ended before the provider answered.")
    if isinstance(error, openai.APIStatusError):
        status = error.status_code
        request_id = _request_id_of(error)
        retry_after = _retry_after_seconds(error)
        if status in (401, 403):
            return ProviderRejectedRequestError(
                status,
                "The provider rejected the credential resolved from INFERENCE_API_KEY.",
                refusal=ProviderRefusal.AUTH,
                provider_request_id=request_id,
                retry_after_seconds=retry_after,
            )
        if status == 429:
            return ProviderBusyError(
                f"The provider returned status {status}.",
                provider_request_id=request_id,
                retry_after_seconds=retry_after,
            )
        if status == 408:
            # The provider gave up waiting for the request body, so nothing ran: a transport
            # failure, retried by `may_retry` like one, and not a refusal that retrying cannot
            # fix — reporting it as one would file a slow connection as Eulen's own bad request.
            return ProviderError("The provider timed out receiving the request (status 408).")
        if 400 <= status < 500:
            refusal = _refusal_of(
                status,
                error.body,
                prompt_tokens=prompt_tokens,
                window_tokens=window_tokens,
            )
            return ProviderRejectedRequestError(
                status,
                f"The provider refused the request with status {status} ({refusal.value}).",
                refusal=refusal,
                provider_request_id=request_id,
                retry_after_seconds=retry_after,
            )
        return ProviderServerError(f"The provider returned status {status}.")
    if isinstance(error, openai.APIError):
        return ProviderServerError("The provider call failed before it answered.")
    if isinstance(error, httpx.TimeoutException):
        return ProviderTimeoutError("The provider did not answer within the request timeout.")
    if isinstance(error, httpx.HTTPError):
        return ProviderConnectionLostError(
            "The provider connection failed before the response was complete."
        )
    if isinstance(error, UnicodeEncodeError):
        return ProviderRejectedRequestError(
            None,
            "The request holds text with no UTF-8 form, so it was not sent.",
            refusal=ProviderRefusal.INVALID_REQUEST,
        )
    if isinstance(error, ValueError | TypeError | AttributeError):
        return WireContractViolationError("The provider's answer could not be read.")
    return ProviderServerError("The provider call failed.")


def failure_of(failure: InferenceError) -> tuple[ErrorCode, FailureCause]:
    """A provider failure as §26.3's client code and §25.3's diagnostic cause.

    **One function, because both are written from it and a mapping written twice is a
    mapping that will one day disagree with itself.** Every failed turn writes the code
    twice already — to `generations.error_code`, which a client could one day read, and to
    the terminal event that reaches one now — and §25.3's absorbed-cost register needs the
    cause beside both. Before this, every failure wrote `provider_unavailable` and nothing
    classified it, so a `402` spend limit and a lost Redis connection were indistinguishable
    in `eval/thinking/runs/*.jsonl` and the difference had to be recovered from a prose
    report.

    Total: what the taxonomy below does not name is `unknown`, which is a member rather
    than an omission, so a failure added later cannot file itself under a plausible
    neighbour — it files under a name that says it was not classified.

    **Only Eulen's own classes are read.** The provider's message, status and body are
    deliberately not consulted: §21.1 keeps them out of durable storage and §4.6 would then
    retain them forever, and `ProviderRejectedRequestError` already carries the one fact
    worth keeping — that the provider refused rather than failed.
    """
    kinds: Final = (
        # Ordered most specific first: these are all mutually exclusive, so the order is
        # for a reader rather than for the result.
        (InferenceNotConfiguredError, ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.NOT_CONFIGURED),
        (CredentialError, ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.CREDENTIAL),
        # Before its parent, which it would otherwise match: the provider stopped serving.
        (InterruptedResponseError, ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.SERVER),
        (EmptyResponseError, ErrorCode.EMPTY_RESPONSE, FailureCause.EMPTY_RESPONSE),
        (FreeAllowanceSpentError, ErrorCode.FREE_ALLOWANCE_EXHAUSTED, FailureCause.COST_CEILING),
        (CostCeilingReachedError, ErrorCode.COST_CEILING_REACHED, FailureCause.COST_CEILING),
        (ProviderTimeoutError, ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.TIMEOUT),
        (ProviderBusyError, ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.BUSY),
        (ProviderRejectedRequestError, ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.REJECTED),
        (WireContractViolationError, ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.WIRE_CONTRACT),
        (ProviderServerError, ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.SERVER),
    )
    for kind, code, cause in kinds:
        if isinstance(failure, kind):
            return code, cause
    if isinstance(failure, ProviderError):
        # What remains is the connection family: the endpoint unreachable, or the response
        # cut short. `translate` no longer builds a bare one for anything else.
        return ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.CONNECTION
    return ErrorCode.PROVIDER_UNAVAILABLE, FailureCause.UNKNOWN


def failure_facts(failure: InferenceError) -> dict[str, Any]:
    """What a provider failure is known by, as log fields (§20.5, §21.2).

    **The facts that were being thrown away.** A turn's failure used to log the exception's
    class name and nothing else, so the recorded production run's `402`s — the provider
    declining to spend more on Eulen's account — were indistinguishable from a malformed
    request, and the incident's own request ids were gone with the response.

    Returned as a mapping so a log call spreads it without importing the taxonomy, and
    deliberately shaped for `logger`'s `extra` rather than for a response: §26.3 keeps every
    one of these out of anything a student can read.
    """
    facts: dict[str, Any] = {}
    if isinstance(failure, ProviderRejectedRequestError):
        if failure.status_code is not None:
            facts["provider_status"] = failure.status_code
        if failure.refusal is not None:
            facts["provider_refusal"] = failure.refusal.value
    if (
        isinstance(failure, ProviderRejectedRequestError | ProviderBusyError | EmptyResponseError)
        and failure.provider_request_id is not None
    ):
        facts["provider_request_id"] = failure.provider_request_id
    if (
        isinstance(failure, ProviderRejectedRequestError | ProviderBusyError)
        and failure.retry_after_seconds is not None
    ):
        facts["provider_retry_after_seconds"] = failure.retry_after_seconds
    if isinstance(failure, TruncatedCompletionError):
        facts["output_tokens"] = failure.output_tokens
    return facts


class InferenceClient:
    """Everything this backend does with the inference provider, and nothing more.

    One instance per process. The underlying SDK client owns a connection pool, so
    rebuilding it per request would open a new pool per request; the credential is
    nonetheless resolved per request, which is the property §9.3 actually asks for.
    """

    def __init__(
        self,
        *,
        base_url: str | None,
        model: str | None,
        credential: CredentialReference,
        timeout_seconds: float,
        stream_deadline_seconds: float | None = None,
        stream_deadlines: Mapping[str, float] | None = None,
        max_retries: int,
        attachment_byte_budget: int,
        max_output_tokens: Mapping[str, int],
        context_window_tokens: int,
        http_client: httpx.AsyncClient | None = None,
        levels: ReasoningLevels | None = None,
        data_policy: Mapping[str, str] | None = None,
    ) -> None:
        """`http_client` is the seam §29.3's recorded fixtures reach this client through.

        §29.3 exercises the inference provider against recorded fixtures in CI and against
        a live sandbox in staging, and the only honest way to record a fixture for a
        serialization layer is at the transport: a stub one layer up would verify the stub
        rather than the bytes. Left unset, the SDK builds and owns its own pool, which is
        what every deployment does.

        `stream_deadlines` is `{level: seconds}` for the levels with a deadline of their
        own; `stream_deadline_seconds` is the fallback for every other, and for a client built
        with neither a stream simply has no total bound (`stream_deadline`).

        `levels` are the reasoning levels this client may send (`accounts.reasoning`). Every
        one needs an output cap, and `probe` compares them with the levels the provider declares
        for the model; a client that sends no reasoning effort at all — the gateway's embedding
        client — passes none.

        `data_policy` is the gateway's `GATEWAY_DATA_POLICY`, sent with each embedding.
        """
        self._base_url = base_url
        self._max_retries = max_retries
        self._data_policy = data_policy
        self._model = model
        self._credential = credential
        self._timeout = timeout_seconds
        self._attachment_byte_budget = attachment_byte_budget
        self._stream_deadline = stream_deadline_seconds
        self._stream_deadlines = dict(stream_deadlines or {})
        self._levels = levels
        missing = set(levels.levels if levels is not None else ()) - set(max_output_tokens)
        if missing:
            raise ValueError(f"No output cap for reasoning levels {sorted(missing)}.")
        self._max_output_tokens = dict(max_output_tokens)
        self._context_window = context_window_tokens
        """The served window, for classifying an oversized refusal (§20.5).

        Held rather than read per failure so the classification compares one configured number
        against one measured one — see `_refusal_of`. Nothing else about a request is bounded
        by it: §8.4's budget is Eulen's own and far below it.
        """
        self._client: AsyncOpenAI | None = None
        self._beta: AsyncOpenAI | None = None
        if base_url is not None and model is not None:
            self._client = AsyncOpenAI(
                base_url=base_url,
                # The SDK resolves this on every request (§9.3). Handing it the same
                # reference the explicit check below uses means one credential path, not
                # two that can disagree -- and means the key is never a value this object
                # holds.
                api_key=self._resolve_async,
                timeout=timeout_seconds,
                # Retried by `attempts`, which can tell a call that cost nothing from one
                # that may have been billed.
                max_retries=0,
                http_client=http_client,
            )

    async def _resolve_async(self) -> str:
        """The SDK's per-request credential hook, over the same reference."""
        return self._credential.resolve()

    @property
    def sdk(self) -> AsyncOpenAI:
        """The underlying SDK client, which every call this client makes is sent through."""
        if self._client is None:
            raise InferenceNotConfiguredError
        return self._client

    def sdk_for(self, request: InferenceRequest) -> AsyncOpenAI:
        """The SDK client `request` is sent through: the route's beta path for a request that
        continues an answer from its prefix (`wire.Message.continuation`), which the provider
        serves only there (`BETA_PATH`), and the configured route for every other."""
        sdk = self.sdk
        if not (request.messages and request.messages[-1].prefix):
            return sdk
        if self._beta is None:
            self._beta = sdk.with_options(base_url=str(sdk.base_url.copy_with(path=BETA_PATH)))
        return self._beta

    @property
    def levels(self) -> ReasoningLevels:
        """The reasoning levels this client sends, for the request builders that choose one
        (`inference.reasoning.effort_for`). Only the chat client has them."""
        if self._levels is None:
            raise InferenceNotConfiguredError
        return self._levels

    @property
    def transport_timeout(self) -> float:
        """The SDK's own per-request timeout on a non-streamed call: just above the client's own
        bound on the call (`timeout_seconds`), so the outer bound always fires first.

        **A timed-out request is never retried.** The SDK retries a timeout like any other
        transient failure, and a non-streamed request the client gave up on may still be
        generating on the provider's side, counted against its concurrency limit: retrying it
        put a second copy beside the first, past the limit Eulen's admission had granted, and
        every request arriving at the edge was then refused as over the limit
        (`eval/launch/capacity_sim/REPORT.md`, hardening). Bounded from outside instead, a
        timeout ends the call; a `429`, a `5xx` and a failed connection are still retried.
        """
        return self._timeout + TRANSPORT_TIMEOUT_MARGIN_SECONDS

    @property
    def model(self) -> str:
        """The configured model identifier. Never disclosed through the API (§26.3)."""
        if self._model is None:
            raise InferenceNotConfiguredError
        return self._model

    def capability(self) -> CapabilityState:
        """Whether a provider is configured at all (§32.44). Costs no I/O."""
        return CapabilityState.OK if self._client is not None else CapabilityState.ABSENT

    @property
    def is_configured(self) -> bool:
        """Readiness's configuration predicate (§25.5)."""
        return self.capability() is CapabilityState.OK

    def request_headers(self, purpose: Purpose) -> dict[str, str]:
        """§9.3's per-request transport header."""
        return {PURPOSE_HEADER: purpose.value}

    def payload(self, request: InferenceRequest) -> dict[str, Any]:
        """The request body, with every §9.3 rule applied.

        Built only after the capability check and the credential resolution, in that
        order: assembling a payload — which means reading every attachment in the thread
        — for a request that cannot be sent is the wasted work §9.3's ordering rule
        exists to prevent.
        """
        body: dict[str, Any] = {
            "model": self.model,
            "messages": serialise(
                request.messages, attachment_byte_budget=self._attachment_byte_budget
            ),
            # The parameter goes through `extra_body` because the SDK types it as its
            # own literal, which is not the served model's vocabulary.
            # The wire vocabulary is this backend's responsibility, not the SDK's (§9.2).
            "extra_body": {"reasoning_effort": request.effort}
            | ({} if request.end_user is None else {"user_id": request.end_user}),
            "extra_headers": self.request_headers(request.purpose),
            # The hard output bound every call carries (§18.5): what makes every call's cost,
            # and every hold, a number known before the call is made. Reasoning tokens count
            # against it, because the route reports them inside `completion_tokens`.
            "max_tokens": self.output_bound(request),
        }
        if request.tools:
            body["tools"] = list(request.tool_payloads())
        if request.response_format is not None:
            body["response_format"] = dict(request.response_format)
        return body

    def max_output_tokens(self, effort: str) -> int:
        """The `max_tokens` a call at reasoning level `effort` carries
        (`eulen.accounts.pricing.bounds`)."""
        try:
            return self._max_output_tokens[effort]
        except KeyError:
            raise ValueError(
                f"No output cap is configured for reasoning level {effort!r}."
            ) from None

    def output_bound(self, request: InferenceRequest) -> int:
        """The `max_tokens` `request` is sent with: its effort's cap, or the request's own
        tighter bound (`InferenceRequest.max_output_tokens`), whichever is smaller."""
        cap = self.max_output_tokens(request.effort)
        if request.max_output_tokens is None:
            return cap
        return min(cap, request.max_output_tokens)

    def stream_deadline(self, request: InferenceRequest) -> float | None:
        """How long `request` may stream for: its rung's deadline, else the fallback.

        A rung with no entry of its own takes `stream_deadline_seconds`, and a client built
        with neither has no total bound at all. The resolution lives here rather than at
        each call site so that every streamed call is bounded by one rule (§20.5), and so
        that the deadline a call carries is the one its own output cap was sized against
        (`config.base.inference_stream_deadline_seconds_by_level`).
        """
        return self._stream_deadlines.get(request.effort, self._stream_deadline)

    def prepare(self, request: InferenceRequest) -> dict[str, Any]:
        """§9.3's ordering: capability, then credential, then payload."""
        if self._client is None:
            raise InferenceNotConfiguredError
        self._credential.resolve()
        return self.payload(request)

    async def attempts[T](self, send: Callable[[], Awaitable[T]]) -> T:
        """Make one provider call, sending it again only where `may_retry` says that is free."""
        attempt = 0
        while True:
            try:
                return await send()
            except openai.OpenAIError as error:
                if attempt >= self._max_retries or not may_retry(error):
                    raise
                if _answered_server_error(error) and (file := attempt_failed.get()) is not None:
                    file()
                await asyncio.sleep(_retry_delay(attempt, error))
                attempt += 1

    async def complete(self, request: InferenceRequest) -> Completion:
        """One non-streamed call.

        Used by every auxiliary and structured call — the router, the memory-lifecycle
        judge, titling, compaction — where there is no student watching tokens arrive and
        a stream would be machinery for nobody. The student-visible generation streams.
        """
        body = self.prepare(request)
        try:
            async with asyncio.timeout(self._timeout):
                response: object = await self.attempts(
                    lambda: self.sdk_for(request).chat.completions.create(
                        stream=False, timeout=self.transport_timeout, **body
                    )
                )
            return self._completion(response)
        except TimeoutError as expired:
            raise ProviderTimeoutError(
                "The provider did not answer within the request timeout."
            ) from expired
        except _FAILURES as error:
            raise translate(
                error,
                prompt_tokens=_prompt_tokens(error, body),
                window_tokens=self._context_window,
            ) from error

    @staticmethod
    def _completion(response: object) -> Completion:
        """A whole answer as Eulen reads it, or the failure it is."""
        if not isinstance(response, ChatCompletion):
            # The SDK hands back a `200` that is not JSON as its bare text.
            raise WireContractViolationError("The provider's answer was not a completion.")
        usage = usage_from(response.usage, model_served=response.model)
        if usage is None:
            raise WireContractViolationError(
                "The provider returned no usage block, so this call cannot be settled "
                "against real token counts (§9.3, §18.6)."
            )
        if not response.choices:
            raise WireContractViolationError("The provider returned no choices.")

        choice = response.choices[0]
        tool_calls = tuple(
            ToolCall(id=call.id, name=call.function.name, arguments=call.function.arguments)
            for call in (choice.message.tool_calls or ())
            if call.type == "function"
        )
        message = Message.assistant_from_provider(
            choice.message.content,
            reasoning_content=_reasoning_of(choice.message),
            tool_calls=tool_calls,
        )
        failure = _unusable(
            message, usage, provider_request_id=response.id, finish_reason=choice.finish_reason
        )
        if failure is not None:
            raise failure
        return Completion(
            message=message,
            usage=usage,
            finish_reason=choice.finish_reason,
            provider_request_id=response.id,
        )

    async def stream(self, request: InferenceRequest) -> AsyncGenerator[StreamEvent]:
        """One streamed call, emitting `usage` before completion (§9.3).

        `stream_options.include_usage` is **always on** and is set here rather than by a
        caller, because a caller that could omit it is a caller that will: a stream
        without usage settles against nothing, and §18.6 and §25.2 both depend on it.

        **The deadline bounds the provider's reads, and nothing else** (`stream_deadline`),
        because the transport timeout is a between-bytes gap and bounds nothing here. The
        bound is the request's own rung's (`stream_deadline(request)`), so a `max` turn is
        allowed the time its 128,000-token cap needs rather than the fallback's; see
        `config.base.inference_stream_deadline_seconds` for the derivation.

        **It is an absolute instant held by this stream, not a context around the whole
        iteration.** An `asyncio.timeout` spanning the `yield`s belongs to whichever task is
        iterating: the deadline firing while a consumer was doing its own work cancelled
        *the consumer* — a pump task or an SSE writer received a `CancelledError` where
        §20.5 promised a `ProviderTimeoutError`, and a downstream task could be torn down by
        a clock it never started. Here each provider read is bounded by the remaining time
        and the deadline is disarmed before every `yield`, so a timeout is only ever
        observed at a read, is raised as the provider failure it is, and a consumer's own
        cancellation still propagates untouched.
        """
        body = self.prepare(request)
        content: list[str] = []
        reasoning: list[str] = []
        accumulated: dict[int, _ToolCallAccumulator] = {}
        reported: CompletionUsage | None = None
        finish_reason: str | None = None
        provider_request_id: str | None = None
        served: str | None = None
        seconds = self.stream_deadline(request)
        deadline = None if seconds is None else asyncio.get_running_loop().time() + seconds
        chunks: AsyncStream[ChatCompletionChunk] | None = None

        try:
            # §20.5's honest failure needs a bound the transport does not give it. `httpx`
            # reads the configured timeout as the gap *between* bytes, so a generation that
            # keeps emitting runs forever; one measured turn streamed for 26 minutes without
            # tripping anything. The deadline covers every read of the iteration, so a stream
            # that never ends fails as a timeout rather than never failing at all.
            try:
                async with asyncio.timeout_at(deadline):
                    opened: AsyncStream[ChatCompletionChunk] = await self.attempts(
                        lambda: self.sdk_for(request).chat.completions.create(
                            stream=True, stream_options={"include_usage": True}, **body
                        )
                    )
                chunks = opened
            except TimeoutError as expired:
                raise ProviderTimeoutError(
                    "The provider did not answer within the configured deadline."
                ) from expired

            while True:
                try:
                    async with asyncio.timeout_at(deadline):
                        chunk = await chunks.__anext__()
                except StopAsyncIteration:
                    break
                except TimeoutError as expired:
                    # **A stream that has already reported its usage has finished.** The
                    # usage block is the last one the provider sends, so what is left is the
                    # connection closing; treating that wait as a failure would throw away
                    # the exact counts and the answer that are already in hand. Only a
                    # deadline that lands before the report is the unknown §20.5 bounds.
                    if reported is not None:
                        break
                    raise ProviderTimeoutError(
                        "The provider did not finish streaming within the configured deadline."
                    ) from expired

                provider_request_id = provider_request_id or chunk.id
                served = chunk.model or served
                reported = chunk.usage or reported
                for event in self._consume(chunk, content, reasoning, accumulated):
                    yield event
                if chunk.choices and chunk.choices[0].finish_reason is not None:
                    finish_reason = chunk.choices[0].finish_reason

            usage = usage_from(reported, model_served=served)
            message = Message.assistant_from_provider(
                "".join(content),
                reasoning_content="".join(reasoning) if reasoning else None,
                tool_calls=tuple(
                    accumulated[index].as_tool_call() for index in sorted(accumulated)
                ),
            )
        except _FAILURES as error:
            raise translate(
                error,
                prompt_tokens=_prompt_tokens(error, body),
                window_tokens=self._context_window,
            ) from error
        finally:
            # Closing here is what releases the connection when the consumer stops early or
            # the deadline fires — otherwise the socket stays open until the response is
            # garbage-collected, and the provider keeps a call running against its own limit.
            # Its own failure is contained: this runs while the call's real outcome is on its
            # way out, and a cleanup error must not replace it (the same rule `admission`'s
            # release follows). `AsyncStream.close` is idempotent, and the SDK closes the
            # response itself when the body was read to its end.
            if chunks is not None:
                try:
                    await chunks.close()
                except Exception:
                    logger.warning("The provider stream could not be closed", exc_info=True)

        if usage is None:
            raise WireContractViolationError(
                "The stream ended without a usage block, so this call cannot be settled "
                "against real token counts (§9.3, §18.6)."
            )

        # The rule, operationally: nothing downstream learns the call is finished before
        # the token counts are in hand.
        failure = _unusable(
            message, usage, provider_request_id=provider_request_id, finish_reason=finish_reason
        )
        if failure is not None:
            # **Before either event is emitted, and that ordering is load-bearing.**
            # `UsageReported` is what the metered layer records the call from, so raising
            # after it would file the same call twice — once at the provider's real counts
            # and once as the abandoned estimate its error handler adds. Nothing has been
            # announced yet, so the caller's own handler files this one exactly once.
            raise failure
        yield UsageReported(usage=usage)
        yield Finished(
            message=message,
            finish_reason=finish_reason,
            provider_request_id=provider_request_id,
        )

    @staticmethod
    def _consume(
        chunk: ChatCompletionChunk,
        content: list[str],
        reasoning: list[str],
        accumulated: dict[int, _ToolCallAccumulator],
    ) -> Sequence[StreamEvent]:
        """Fold one chunk into the assembled turn, returning what it emits."""
        if not chunk.choices:
            return ()
        delta = chunk.choices[0].delta
        events: list[StreamEvent] = []

        trace = _reasoning_of(delta)
        if trace:
            reasoning.append(trace)
            events.append(ReasoningDelta(text=trace))
        if delta.content:
            content.append(delta.content)
            events.append(ContentDelta(text=delta.content))

        for call in delta.tool_calls or ():
            state = accumulated.setdefault(call.index, _ToolCallAccumulator())
            if call.id:
                state.id = call.id
            if call.function is not None:
                if call.function.name:
                    state.name = call.function.name
                if call.function.arguments:
                    state.arguments += call.function.arguments
        return events

    async def embed(
        self, texts: Sequence[str], *, model: str, dimensions: int | None = None
    ) -> Embedding:
        """Embed one or more strings (§11.2's secondary ranking arm, §32.14).

        On this client rather than in the memory layer, because everything §9.3 requires
        of a provider call is required of this one too: the capability check precedes the
        credential, the credential resolves per request from the reference, and the model
        identifier is configuration. A second client for embeddings would be a second
        place those rules have to hold.

        `model` is passed per call rather than held on the client: the generation model
        and the embedding model are two separate configuration values (§30.3), and a
        client that carried one would invite the other to be hardcoded beside it.

        `dimensions`, where given, is requested from the provider — the stored column's width,
        for a model whose output size is selectable. What comes back is not checked here: every
        caller checks each vector against its column before storing it
        (`knowledge.corpus.storable_embedding`) and still charges the call, which a raise here
        would lose.

        **The `usage` block is required, exactly as a chat call's is.** An embedding is a
        billed call like any other — the gateway prices it per input token — and it is charged
        to whatever caused it: the turn whose query it embeds, the upload whose chunks it
        embeds, the fact a turn remembered (§18.9). Without the provider's count it could not
        be charged, so a response without one is a contract violation, which every embedding
        caller already degrades on (§11.6).
        """
        if self._client is None:
            raise InferenceNotConfiguredError
        self._credential.resolve()
        options: dict[str, Any] = {} if dimensions is None else {"dimensions": dimensions}
        if self._data_policy is not None:
            options["extra_body"] = {"provider": dict(self._data_policy)}
        retried = 0

        def count_retry() -> None:
            nonlocal retried
            retried += 1

        token = attempt_failed.set(count_retry)
        try:
            response = await self.attempts(
                lambda: self.sdk.embeddings.create(model=model, input=list(texts), **options)
            )
            if response.usage is None:
                raise _after(
                    WireContractViolationError(
                        "The provider returned no usage block for an embedding, so it cannot be "
                        "charged (§18.9)."
                    ),
                    retried,
                )
            return Embedding(
                vectors=tuple(item.embedding for item in response.data),
                usage=Usage(
                    input_tokens=max(response.usage.prompt_tokens, 0),
                    cached_input_tokens=0,
                    output_tokens=0,
                    model_served=response.model or None,
                ),
                model_requested=model,
                retried_attempts=retried,
            )
        except _FAILURES as error:
            raise _after(translate(error), retried) from error
        finally:
            attempt_failed.reset(token)

    async def probe(self) -> None:
        """Readiness's provider probe (§25.5, §18.9).

        **Reads the provider's model catalogue** — `GET /models`, which DeepSeek answers with
        every model it serves and its declared `context_window`, `max_output_tokens` and
        `effort` — with the real credential and no tokens, and confirms the *configured model*
        rather than only that the host answers. A model that is not in the catalogue raises
        `ModelNotServedError`: a reachable endpoint and a well-formed credential still cannot
        serve an identifier the provider does not offer.

        **And the configured reasoning levels against the model's own.** Where the catalogue
        declares `effort.supported_levels`, every level this client may send must be one of them,
        `none` excepted — it switches thinking off rather than naming an effort, and the provider
        lists it apart (`accounts.reasoning.NONE`). A level the model does not declare is one it
        would silently treat as another, which is the aliasing the provider-driven set exists to
        rule out, so readiness reports it as failing (`ReasoningLevelsNotServedError`).
        """
        if self._client is None:
            raise InferenceNotConfiguredError
        page = await self.sdk.models.list()
        served = next((model for model in page.data if model.id == self.model), None)
        if served is None:
            raise ModelNotServedError(self.model)
        declared = _declared_levels(served)
        if declared is not None and self._levels is not None:
            unsupported = [
                level for level in self._levels.levels if level != NONE and level not in declared
            ]
            if unsupported:
                raise ReasoningLevelsNotServedError(self.model, unsupported, declared)

    async def aclose(self) -> None:
        """Release the SDK's connection pool at shutdown."""
        if self._client is not None:
            await self._client.close()


__all__ = [
    "PURPOSE_HEADER",
    "REQUEST_ID_HEADERS",
    "TRUNCATION_REASON",
    "CapabilityState",
    "Completion",
    "ContentDelta",
    "CredentialError",
    "CredentialReference",
    "Embedding",
    "EmptyResponseError",
    "Finished",
    "InferenceClient",
    "InferenceError",
    "InferenceNotConfiguredError",
    "InferenceRequest",
    "InterruptedResponseError",
    "ModelNotServedError",
    "ProviderBusyError",
    "ProviderError",
    "ProviderRefusal",
    "ProviderRejectedRequestError",
    "ProviderServerError",
    "ProviderTimeoutError",
    "ReasoningDelta",
    "ReasoningLevelsNotServedError",
    "StreamEvent",
    "TruncatedCompletionError",
    "Usage",
    "UsageReported",
    "WireContractViolationError",
    "answer_of",
    "answered",
    "failure_facts",
    "failure_of",
    "provider_user_id",
    "translate",
    "truncated",
    "usage_from",
]
