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
import logging
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

import httpx
import openai
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion, ChatCompletionChunk
from openai.types.completion_usage import CompletionUsage

from eulen.accounts.ledger import CallPurpose, ComputePurpose, ModelCall, Purpose
from eulen.inference.reasoning import ReasoningEffort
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
    """Why the provider refused a request, as `translate` classified it (§20.5).

    **Internal, and deliberately not a client-visible code.** What a client branches on is
    §26.3's `ErrorCode`, and the client-visible answer to "the provider refused this" is
    `provider_unavailable` — or, for the one refusal a student can act on, the context-window
    code. These four are the facts an operator needs to tell apart in the log: a lapsed
    credential, an account at its spending limit, a prompt that outgrew the window, and a
    request the provider simply would not take. Before this existed, all four arrived as one
    class with one message, differing only in an attribute nothing read — which is what made
    the recorded production `402` indistinguishable from a malformed request in every log
    and every recorded run.
    """

    CREDENTIAL = "credential"
    """A `401`/`403`: the key is rejected. Eulen's configuration, or a revoked credential."""

    QUOTA = "quota"
    """A `402`, or a 4xx whose body names an exhausted balance or spend limit.

    The one that actually happened on the production route: `eval/thinking/REPORT.md` §4a
    records the run interrupted at 121 of 504 turns by the account's own user-set spending
    limit, refused with a `402` naming it.
    """

    CONTEXT_WINDOW = "context_window"
    """The prompt does not fit the model's context window. The one a retry cannot fix."""

    REQUEST = "request"
    """Any other 4xx: a malformed or unsupported request. Eulen's bug, not the provider's."""


class ProviderRejectedRequestError(InferenceError):
    """The provider refused the request itself — a 4xx that retrying cannot fix.

    Deliberately **not** a `ProviderError`: a malformed request, an unsupported
    parameter or a rejected credential is Eulen's fault or its configuration's, and
    counting it toward §20.5's circuit breaker would trip the whole admission layer into
    a queued posture over a bug that queuing cannot resolve.

    **Carries the failure's facts rather than only its status** (`status_code`,
    `refusal`, `provider_request_id`). A refusal is the case where a support question has
    nothing else to go on — there is no completion body and no `response.id` — so the
    provider's own request id is the only handle that ties Eulen's log line to the
    provider's record of the call, and it used to be discarded at this boundary.
    """

    def __init__(
        self,
        status_code: int | None,
        message: str,
        *,
        refusal: ProviderRefusal = ProviderRefusal.REQUEST,
        provider_request_id: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.refusal = refusal
        self.provider_request_id = provider_request_id
        super().__init__(message)


class ContextWindowExceededError(ProviderRejectedRequestError):
    """The provider refused the prompt because it outgrew the model's context window.

    **The one refusal that reaches §26.3's client-visible vocabulary**, because it is the
    one a student can act on: the turn fails with the context-window code, whose authored
    copy asks them to shorten the message or start a new thread, instead of
    `provider_unavailable`, whose copy invites a retry that would fail identically every
    time. Every other refusal — including the `402` spend limit, which is Eulen's
    operational problem rather than the student's — stays internal and reaches the client
    as the retryable provider failure §20.5 promises.

    A `ProviderRejectedRequestError` rather than a sibling, so a caller that branches on
    "the provider understood and refused" (rather than on the specific cause) keeps
    working unchanged.
    """

    def __init__(self, status_code: int | None, provider_request_id: str | None = None) -> None:
        super().__init__(
            status_code,
            "The provider refused the request because the prompt exceeds its context window.",
            refusal=ProviderRefusal.CONTEXT_WINDOW,
            provider_request_id=provider_request_id,
        )


class ProviderError(InferenceError):
    """A transient provider failure or timeout (§20.5).

    The turn fails honestly with a retryable state, **the credit reservation is
    released** — a student is never charged for a failure — and the occurrence counts
    toward the circuit breaker, which shifts admission into a queued posture rather than
    failing every request individually.
    """


class ProviderTimeoutError(ProviderError):
    """The provider did not answer inside the configured timeout."""


class ProviderBusyError(ProviderError):
    """The provider refused the call as busy — a `429` (§20.2).

    Still a transient failure for the caller: the turn fails honestly, the hold is released.
    But **not an outage**, so it does not count toward §20.5's breaker: DeepInfra documents
    `429` both above its 200-request limit and "when a model becomes very busy, even if
    you're under the limit", and a breaker that read five of those as a dead provider closed
    all admission for its whole cooldown — the capacity simulation saw throughput fall to a
    fifteenth of capacity that way (`eval/launch/capacity_sim/REPORT.md`, hardening).
    """


class WireContractViolationError(ProviderError):
    """The provider's response broke a rule §9.3 requires it to keep.

    Treated as a transient provider failure rather than as a bug in Eulen, because that
    is what it is: the request was well-formed and the response was not. It counts toward
    the breaker for the same reason a 5xx does — a provider that has stopped returning
    `usage` has stopped being usable, and every turn against it is a turn whose cost
    cannot be settled.
    """


class EmptyCompletionError(InferenceError):
    """The provider finished a call that carried no answer at all (§9.3, §20.5, §18.5).

    The terminal event said the call was over and the `usage` block says it was billed, but
    there is no visible content and no tool call — so there is nothing to persist, nothing
    to show, and nothing to charge for. Measured on the production route at **1 generation in
    982** of the recorded runs (`eval/thinking/runs/`, `status: complete`,
    `answer_characters: 0`, two output tokens, a settled charge), which is the case this
    type exists to stop being reported as a normal completion.

    **Deliberately not a `ProviderError`.** Nothing about this call is ambiguous: the
    provider answered, and `reported` and `record_abandoned` are both about the cases where
    it might still be generating. Counting it toward §20.5's breaker would shift admission
    into a queued posture over a condition queueing cannot resolve, and treating it as
    abandoned on the *stream* path would file a second, estimated platform line beside the
    real usage line this call already produced (§25.2).

    **Reasoning is not an answer.** A completion whose only output is a thinking trace is
    this failure too: the trace reaches the student on its own channel (§7.5's `REASONING`,
    **[DECIDED — founder, 2026-08-26]**), and a turn that showed them nothing but a trace and
    charged them for it is the outcome the recorded case produced. `deepseek-harness` counts
    reasoning as content and so does not classify that case as empty; Eulen's is stricter,
    deliberately.

    **Carries what the call consumed**, because the provider billed it: §18.9's
    `failed_action` row is where a failure's real cost belongs, and an error that dropped the
    usage would leave the provider's invoice with a hole shaped exactly like this case.
    """

    def __init__(self, usage: Usage, *, provider_request_id: str | None = None) -> None:
        self.usage = usage
        self.provider_request_id = provider_request_id
        super().__init__(
            "The provider finished the call without an answer: it returned no content and "
            "no tool call."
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
    ) -> ModelCall:
        """This call's contribution to the ledger (§25.2), priced at `occurred_at`."""
        return ModelCall(
            purpose=purpose,
            model_requested=model_requested,
            model_served=self.model_served,
            occurred_at=occurred_at,
            provider_request_id=provider_request_id,
            input_tokens=self.input_tokens,
            cached_input_tokens=self.cached_input_tokens,
            output_tokens=self.output_tokens,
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
    effort: ReasoningEffort
    """The wire effort, already mapped from the dial by `reasoning.effort_for`.

    A wire value rather than a dial position, so this type cannot be constructed with a
    student-facing setting the provider has never heard of — and so the asymmetric
    mapping (§32.34) happens exactly once, where it is documented.
    """

    tools: tuple[ToolDefinition, ...] = ()

    temperature: float | None = None
    """Sampling variation for §7.3's alternative responses, or the provider's default.

    **No user-facing setting is involved, and none is required** (§7.3): the backend
    varies sampling itself when a student asks for another answer to the same question.
    It is on the request rather than on the client because it varies per call, and it is
    optional because a first answer takes the provider's own default — a value Eulen does
    not need to have an opinion about.

    Deliberately not exposed through any API body or response. It is not the reasoning
    dial and must never read as one: §9.5's decoupling and `EULEN_VOICE.md` §2.7 both turn
    on the dial meaning exactly one thing, and a second sampling control on the same
    surface would be the coupling they rule out arriving under a different name.
    """

    response_format: Mapping[str, Any] | None = None
    """The provider's `response_format`, set only by `structured.py`.

    Present here rather than as a keyword on `complete` because it is part of what the
    request *is*: the structured-output fallback of §9.6 differs from its primary path in
    this field and in one appended message, and a request object that could not express
    the difference would push the fallback into a second code path.
    """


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

    def as_model_call(
        self, purpose: ComputePurpose, *, occurred_at: datetime, step_key: str | None = None
    ) -> ModelCall:
        """This call's ledger contribution: input tokens only, priced at `occurred_at`."""
        call = self.usage.as_model_call(
            purpose, model_requested=self.model_requested, occurred_at=occurred_at
        )
        return call if step_key is None else replace(call, step_key=step_key)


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

    The reasoning breakdown is read the same defensive way as the cached one: both details
    objects are optional on this route, and both are absent on some real responses.
    `model_served` is the response's own `model`, carried so the call is priced by what ran.
    """
    if usage is None:
        return None
    details = usage.prompt_tokens_details
    cached = details.cached_tokens if details is not None and details.cached_tokens else 0
    completion = usage.completion_tokens_details
    reasoning = completion.reasoning_tokens if completion is not None else None
    return Usage(
        input_tokens=max(usage.prompt_tokens - cached, 0),
        cached_input_tokens=cached,
        output_tokens=usage.completion_tokens,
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


FINISH_LENGTH: Final = "length"
"""The finish reason the route reports when a call ended at its output bound (§18.5).

Every call carries a hard `max_tokens`, so this is not an exotic state: it is what the bound
looks like when it binds. It is also the one finish reason with a consequence for the answer
rather than only for the record — `truncated` below is the whole of what Eulen derives from
it, and `Finished.finish_reason` used to be carried this far and read by nothing.
"""


def truncated(finish_reason: str | None) -> bool:
    """Whether `finish_reason` says the answer was cut off at the output bound (§18.5).

    **One predicate rather than a string comparison at each reader**, so there is a single
    place that decides what "truncated" means and a single place to change if the route's
    vocabulary moves. Reasoning tokens count against the bound, so a call can be truncated
    with almost no visible answer — which is why the caller pairs this with the content it
    actually received rather than treating it as a terminal state on its own.
    """
    return finish_reason == FINISH_LENGTH


def answered(message: Message) -> bool:
    """Whether a provider's assistant turn carries anything that can be shown (§9.3).

    **Content or a tool call, and deliberately not a reasoning trace.** The trace reaches a
    student on its own channel (§7.5's `REASONING`), so a turn whose only output is one is a
    turn that produced no answer — see `EmptyCompletionError` for why Eulen is stricter here
    than the reference implementation it otherwise follows.
    """
    return bool(message.content) or bool(message.tool_calls)


QUOTA_STATUS: Final = 402
"""The status an OpenAI-compatible route uses for an account-level spending limit.

`402 Payment Required` rather than a 4xx meaning "your account cannot pay for this": the
recorded production interruption (`eval/thinking/REPORT.md` §4a) arrived exactly here, and
the distinction that matters operationally is that this one is Eulen's to fix and not the
student's.
"""

CONTEXT_OVERFLOW_MARKERS: Final = (
    "context_length_exceeded",
    "context_length",
    "context window",
    "context length",
    "maximum context",
    "too many tokens",
    "reduce the length",
    "prompt is too long",
    "input is too long",
)
"""Wording that identifies a context-overflow refusal in a 4xx body.

**The only half of this classification that is a heuristic**, and it is here because the
status code alone cannot answer the question: a context overflow arrives as a plain `400`,
which is also what a malformed parameter arrives as. Case-folded substring matching over the
provider's own error envelope, never over a whole message, on a list short enough to read —
and deliberately without anything as loose as `max_tokens`, which appears in messages about
a parameter this backend does get wrong.

The wording is **unverified against the real route** (`dossier/deepseek-harness.md` §3.1,
U1: no `INFERENCE_*` credential and the host's egress refused), so the failure it is written
to avoid is the cheap direction: an overflow that is not recognised keeps falling through to
the generic refusal, which is exactly today's behaviour. Recognising it is what turns a
retry-invitation into the one message that tells a student what to do.
"""

QUOTA_MARKERS: Final = (
    "insufficient_quota",
    "insufficient quota",
    "quota exceeded",
    "spending limit",
    "spend limit",
    "insufficient balance",
    "credit balance",
)
"""Wording that identifies an account-level spending limit on a status other than `402`.

`deepseek-harness` maps a refusal to its quota code on "HTTP 402 **or quota wording**"
(`llm-deepseek/src/transport.ts:32`, `llm/src/error.ts:97`), and the reason to keep both
halves is that a gateway in front of the model may not preserve the status. Applied only
after the credential and overflow checks, so a 401 carrying account prose is still read as a
credential failure — which is the reading an operator can act on.
"""

REQUEST_ID_HEADERS: Final = (
    "x-request-id",
    "request-id",
    "x-deepinfra-request-id",
    "openai-request-id",
    "x-amzn-requestid",
)
"""Where an OpenAI-compatible route puts its own identifier for a request.

Several spellings because the header is not standardised — OpenAI does not send one at all,
DeepInfra and most gateways do — and the first that is set wins. Looked up case-insensitively
(`httpx.Headers.get`), because a header's spelling is not part of any contract here.
"""


def _request_id_of(error: openai.APIStatusError) -> str | None:
    """The provider's own identifier for a refused call, where its response carries one.

    Read from the response headers, because that is where a route with no completion body
    can still be recognised: a refusal produces no `response.id`, so without this there is
    nothing that joins Eulen's log line to the provider's record of the same call.
    """
    headers = getattr(getattr(error, "response", None), "headers", None)
    if headers is None:  # pragma: no cover — every APIStatusError is built from a response
        return None
    for name in REQUEST_ID_HEADERS:
        value = headers.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _refusal_text(error: openai.APIStatusError) -> str:
    """A refusal's own text, flattened for classification and then dropped.

    **Read to answer one question and never propagated.** §21.1 keeps a provider's message
    out of anything durable and §26.3 keeps it out of what a client is told, so this exists
    solely to decide whether the refusal names the context window or an exhausted balance.
    The envelope is walked rather than assumed, because an OpenAI-compatible error body is
    `{"error": {...}}` on one route, `{"detail": "..."}` on the next, and a bare string
    somewhere else.
    """
    parts: list[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, Mapping):
            for item in value.values():
                collect(item)
        elif isinstance(value, list | tuple):
            for item in value:
                collect(item)

    collect(getattr(error, "body", None))
    parts.append(str(getattr(error, "message", "") or ""))
    return " ".join(parts).casefold()


def _refusal_of(status: int, text: str) -> ProviderRefusal:
    """Which refusal `status` and the provider's own text describe (§20.5).

    Ordered, and the order is the precedence: a credential failure is a credential failure
    whatever else the body says, and an overflow outranks a balance because a prompt that
    does not fit is a fact about *this* request while the balance is a fact about the
    account.
    """
    if status in (401, 403):
        return ProviderRefusal.CREDENTIAL
    if status == QUOTA_STATUS:
        return ProviderRefusal.QUOTA
    if any(marker in text for marker in CONTEXT_OVERFLOW_MARKERS):
        return ProviderRefusal.CONTEXT_WINDOW
    if any(marker in text for marker in QUOTA_MARKERS):
        return ProviderRefusal.QUOTA
    return ProviderRefusal.REQUEST


def translate(error: Exception) -> InferenceError:
    """Classify a provider failure into Eulen's taxonomy (§20.5).

    The split that matters is transient versus not. A timeout, a connection failure, a
    rate limit and a 5xx are all "the provider did not answer", which §20.5 absorbs by
    queueing; a 4xx is "the provider understood and refused", which queueing cannot fix
    and which must not trip the breaker.

    **A refusal keeps its causes apart** (`ProviderRefusal`), because one class with one
    message was not enough to act on: a `402` at the account's spending limit, a prompt
    that outgrew the window and a malformed parameter are three different jobs for three
    different people, and they used to be one log line whose only distinguishing fact was
    an unread attribute. The status and the provider's own request id travel with the
    exception, and `cause` in the turn's log line carries the class name as it always did.

    A rejected credential is deliberately in the second group and deliberately reworded:
    the provider's own message for a bad key sometimes echoes part of it back, so what
    propagates from here names the entry point instead.

    The `httpx` errors are here because the SDK's own wrappers do not cover the whole
    call. It wraps a failure to *make* the request, but a connection that dies while the
    response body is being read raises from the byte stream instead, and a caller that saw
    that raw would be seeing a transport's vocabulary where §20.5 promises a retryable
    provider failure — a shape the measured corpus caught (`RemoteProtocolError` ending a
    streamed turn) rather than one reasoned about.
    """
    if isinstance(error, openai.APITimeoutError):
        return ProviderTimeoutError("The provider did not answer within the request timeout.")
    if isinstance(error, openai.APIConnectionError):
        return ProviderError("The provider endpoint could not be reached.")
    if isinstance(error, openai.APIStatusError):
        status = error.status_code
        if status == 429:
            # Checked before anything reads the body: a `429` is the provider's backpressure
            # whatever prose it carries, and `ProviderBusyError` is the type that keeps it
            # out of the breaker (§20.5).
            return ProviderBusyError(f"The provider returned status {status}.")
        request_id = _request_id_of(error)
        refusal = _refusal_of(status, _refusal_text(error))
        if refusal is ProviderRefusal.CREDENTIAL:
            return ProviderRejectedRequestError(
                status,
                "The provider rejected the credential resolved from INFERENCE_API_KEY.",
                refusal=refusal,
                provider_request_id=request_id,
            )
        if refusal is ProviderRefusal.CONTEXT_WINDOW:
            return ContextWindowExceededError(status, request_id)
        if refusal is ProviderRefusal.QUOTA:
            return ProviderRejectedRequestError(
                status,
                f"The provider refused the request because the account has reached its "
                f"spending limit (status {status}).",
                refusal=refusal,
                provider_request_id=request_id,
            )
        if 400 <= status < 500:
            return ProviderRejectedRequestError(
                status,
                f"The provider refused the request with status {status}.",
                refusal=refusal,
                provider_request_id=request_id,
            )
        return ProviderError(f"The provider returned status {status}.")
    if isinstance(error, openai.APIError):
        return ProviderError("The provider call failed.")
    if isinstance(error, httpx.TimeoutException):
        return ProviderTimeoutError("The provider did not answer within the request timeout.")
    if isinstance(error, httpx.HTTPError):
        return ProviderError("The provider connection failed before the response was complete.")
    return ProviderError("The provider call failed.")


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
        max_retries: int,
        attachment_byte_budget: int,
        max_output_tokens: Mapping[str, int],
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """`http_client` is the seam §29.3's recorded fixtures reach this client through.

        §29.3 exercises the inference provider against recorded fixtures in CI and against
        a live sandbox in staging, and the only honest way to record a fixture for a
        serialization layer is at the transport: a stub one layer up would verify the stub
        rather than the bytes. Left unset, the SDK builds and owns its own pool, which is
        what every deployment does.
        """
        self._base_url = base_url
        self._model = model
        self._credential = credential
        self._timeout = timeout_seconds
        self._attachment_byte_budget = attachment_byte_budget
        self._stream_deadline = stream_deadline_seconds
        missing = set(ReasoningEffort) - set(max_output_tokens)
        if missing:
            raise ValueError(f"No output cap for efforts {sorted(missing)}.")
        self._max_output_tokens = dict(max_output_tokens)
        self._client: AsyncOpenAI | None = None
        if base_url is not None and model is not None:
            self._client = AsyncOpenAI(
                base_url=base_url,
                # The SDK resolves this on every request (§9.3). Handing it the same
                # reference the explicit check below uses means one credential path, not
                # two that can disagree -- and means the key is never a value this object
                # holds.
                api_key=self._resolve_async,
                timeout=timeout_seconds,
                max_retries=max_retries,
                http_client=http_client,
            )

    async def _resolve_async(self) -> str:
        """The SDK's per-request credential hook, over the same reference."""
        return self._credential.resolve()

    @property
    def sdk(self) -> AsyncOpenAI:
        """The underlying SDK client, for `structured.py`'s `instructor` wrapper.

        Exposed to exactly one collaborator and deliberately not to callers: §9.6 puts
        `instructor` over this same client so that structured calls carry the same
        endpoint, the same credential reference and the same retry policy as every other
        call. A second client would be a second configuration to keep in step.
        """
        if self._client is None:
            raise InferenceNotConfiguredError
        return self._client

    @property
    def request_timeout(self) -> float:
        """How long one non-streamed call may take, its transient retries included (§20.5)."""
        return self._timeout

    @property
    def transport_timeout(self) -> float:
        """The SDK's own per-request timeout on a non-streamed call: just above
        `request_timeout`, so the outer bound always fires first.

        **A timed-out request is never retried.** The SDK retries a timeout like any other
        transient failure, and a non-streamed request the client gave up on may still be
        generating on the provider's side, counted against its 200-request limit: retrying it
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
            # own literal, which is neither this route's vocabulary nor Eulen's ladder.
            # The wire vocabulary is this backend's responsibility, not the SDK's (§9.2).
            "extra_body": {"reasoning_effort": request.effort.value},
            "extra_headers": self.request_headers(request.purpose),
            # The hard output bound every call carries (§18.5): what makes every call's cost,
            # and every hold, a number known before the call is made. Reasoning tokens count
            # against it, because the route reports them inside `completion_tokens`.
            "max_tokens": self.max_output_tokens(request.effort),
        }
        if request.tools:
            body["tools"] = [tool.as_wire() for tool in request.tools]
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.response_format is not None:
            body["response_format"] = dict(request.response_format)
        return body

    def max_output_tokens(self, effort: str) -> int:
        """The `max_tokens` a call at wire effort `effort` carries
        (`eulen.accounts.pricing.bounds`)."""
        try:
            return self._max_output_tokens[effort]
        except KeyError:
            raise ValueError(f"No output cap is configured for wire effort {effort!r}.") from None

    def prepare(self, request: InferenceRequest) -> dict[str, Any]:
        """§9.3's ordering: capability, then credential, then payload."""
        if self._client is None:
            raise InferenceNotConfiguredError
        self._credential.resolve()
        return self.payload(request)

    async def complete(self, request: InferenceRequest) -> Completion:
        """One non-streamed call.

        Used by every auxiliary and structured call — the router, the memory-lifecycle
        judge, titling, compaction — where there is no student watching tokens arrive and
        a stream would be machinery for nobody. The student-visible generation streams.
        """
        body = self.prepare(request)
        try:
            async with asyncio.timeout(self._timeout):
                response: ChatCompletion = await self.sdk.chat.completions.create(
                    stream=False, timeout=self.transport_timeout, **body
                )
        except TimeoutError as expired:
            raise ProviderTimeoutError(
                "The provider did not answer within the request timeout."
            ) from expired
        except (openai.OpenAIError, httpx.HTTPError) as error:
            raise translate(error) from error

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
        if not answered(message):
            # The usage block is in hand and the call is over, so this is not a wire
            # violation and not an abandoned call: the provider answered with nothing.
            # Raised here, at the boundary, so every consumer of `complete` — Council's
            # takes, Deep Research's report, the router, titling, compaction — meets one
            # typed failure instead of each of them having to notice an empty string.
            raise EmptyCompletionError(usage, provider_request_id=response.id)
        return Completion(
            message=message,
            usage=usage,
            finish_reason=choice.finish_reason,
            provider_request_id=response.id,
        )

    async def stream(self, request: InferenceRequest) -> AsyncIterator[StreamEvent]:
        """One streamed call, emitting `usage` before completion (§9.3).

        `stream_options.include_usage` is **always on** and is set here rather than by a
        caller, because a caller that could omit it is a caller that will: a stream
        without usage settles against nothing, and §18.6 and §25.2 both depend on it.

        **The whole iteration is under a deadline** (`stream_deadline_seconds`), because the
        transport timeout is a between-bytes gap and bounds nothing here. See that setting
        for the measurement that motivated it.
        """
        body = self.prepare(request)
        content: list[str] = []
        reasoning: list[str] = []
        accumulated: dict[int, _ToolCallAccumulator] = {}
        usage: Usage | None = None
        finish_reason: str | None = None
        provider_request_id: str | None = None
        served: str | None = None

        try:
            # §20.5's honest failure needs a bound the transport does not give it. `httpx`
            # reads the configured timeout as the gap *between* bytes, so a generation that
            # keeps emitting runs forever; one measured turn streamed for 26 minutes without
            # tripping anything. The deadline covers the whole iteration, so a stream that
            # never ends fails as a timeout rather than never failing at all.
            async with asyncio.timeout(self._stream_deadline):
                chunks = await self.sdk.chat.completions.create(
                    stream=True, stream_options={"include_usage": True}, **body
                )
                async for chunk in chunks:
                    provider_request_id = provider_request_id or chunk.id
                    served = served or chunk.model or None
                    chunk_usage = usage_from(chunk.usage, model_served=chunk.model or served)
                    if chunk_usage is not None:
                        usage = chunk_usage
                    for event in self._consume(chunk, content, reasoning, accumulated):
                        yield event
                    if chunk.choices and chunk.choices[0].finish_reason is not None:
                        finish_reason = chunk.choices[0].finish_reason
        except TimeoutError as expired:
            # Deliberately the same type a transport timeout translates to: from the
            # student's side, and from §20.5's, "the provider did not answer in time" is one
            # fact however the clock that noticed it was wired.
            raise ProviderTimeoutError(
                "The provider did not finish streaming within the configured deadline."
            ) from expired
        except (openai.OpenAIError, httpx.HTTPError) as error:
            raise translate(error) from error

        if usage is None:
            raise WireContractViolationError(
                "The stream ended without a usage block, so this call cannot be settled "
                "against real token counts (§9.3, §18.6)."
            )

        # The rule, operationally: nothing downstream learns the call is finished before
        # the token counts are in hand.
        message = Message.assistant_from_provider(
            "".join(content),
            reasoning_content="".join(reasoning) if reasoning else None,
            tool_calls=tuple(accumulated[index].as_tool_call() for index in sorted(accumulated)),
        )
        yield UsageReported(usage=usage)
        if not answered(message):
            # **After `UsageReported`, deliberately.** The consumer records the call's real
            # tokens from that event, and this failure's cost is a fact about a call the
            # provider did perform: raised first, the usage line would be lost and §18.9's
            # `failed_action` row would have to guess a bound instead of reporting what was
            # actually billed.
            raise EmptyCompletionError(usage, provider_request_id=provider_request_id)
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

    async def embed(self, texts: Sequence[str], *, model: str) -> Embedding:
        """Embed one or more strings (§11.2's secondary ranking arm, §32.14).

        On this client rather than in the memory layer, because everything §9.3 requires
        of a provider call is required of this one too: the capability check precedes the
        credential, the credential resolves per request from the reference, and the model
        identifier is configuration. A second client for embeddings would be a second
        place those rules have to hold.

        `model` is passed per call rather than held on the client: the generation model
        and the embedding model are two separate configuration values (§30.3), and a
        client that carried one would invite the other to be hardcoded beside it.

        **The `usage` block is required, exactly as a chat call's is.** An embedding is a
        billed call like any other — DeepInfra prices it per input token — and it is charged
        to whatever caused it: the turn whose query it embeds, the upload whose chunks it
        embeds, the fact a turn remembered (§18.9). Without the provider's count it could not
        be charged, so a response without one is a contract violation, which every embedding
        caller already degrades on (§11.6).
        """
        if self._client is None:
            raise InferenceNotConfiguredError
        self._credential.resolve()
        try:
            response = await self.sdk.embeddings.create(model=model, input=list(texts))
        except (openai.OpenAIError, httpx.HTTPError) as error:
            raise translate(error) from error
        if response.usage is None:
            raise WireContractViolationError(
                "The provider returned no usage block for an embedding, so it cannot be "
                "charged (§18.9)."
            )
        return Embedding(
            vectors=tuple(item.embedding for item in response.data),
            usage=Usage(
                input_tokens=response.usage.prompt_tokens,
                cached_input_tokens=0,
                output_tokens=0,
                model_served=response.model or None,
            ),
            model_requested=model,
        )

    async def probe(self) -> None:
        """Readiness's provider probe (§25.5, §18.9).

        Reads the configured model's description rather than generating anything. It
        touches the inference endpoint with the real credential — which is what
        "provider reachability" means — and it confirms the *configured model* exists
        rather than only that the host answers. It consumes **no tokens**, so §18.9's
        Group A entry for readiness probing sums to nothing on this implementation; the
        register keeps the line because a probe that did generate would not.
        """
        if self._client is None:
            raise InferenceNotConfiguredError
        await self.sdk.models.retrieve(self.model)

    async def aclose(self) -> None:
        """Release the SDK's connection pool at shutdown."""
        if self._client is not None:
            await self._client.close()


__all__ = [
    "CONTEXT_OVERFLOW_MARKERS",
    "FINISH_LENGTH",
    "PURPOSE_HEADER",
    "QUOTA_MARKERS",
    "QUOTA_STATUS",
    "REQUEST_ID_HEADERS",
    "CapabilityState",
    "Completion",
    "ContentDelta",
    "ContextWindowExceededError",
    "CredentialError",
    "CredentialReference",
    "Embedding",
    "EmptyCompletionError",
    "Finished",
    "InferenceClient",
    "InferenceError",
    "InferenceNotConfiguredError",
    "InferenceRequest",
    "ProviderBusyError",
    "ProviderError",
    "ProviderRefusal",
    "ProviderRejectedRequestError",
    "ProviderTimeoutError",
    "ReasoningDelta",
    "StreamEvent",
    "Usage",
    "UsageReported",
    "WireContractViolationError",
    "answered",
    "translate",
    "truncated",
    "usage_from",
]
