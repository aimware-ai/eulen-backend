"""The inference layer.

§1 area 3 — §8, §9, §20. Established in Phase 5; context assembly in Phase 6.

The Eulen-owned serialization layer over the managed provider, reasoning temperature,
admission control, context assembly (§8) and the metered path that composes them.

Four structural rules govern this package and each is enforced by test rather than by
review:

- **Reasoning is decoupled from tools** (§9.5, §32.33). `select_tools` does not receive
  the reasoning parameter, `tools.py` does not import `reasoning.py`, and a test holds
  both against the source tree as well as against behaviour.
- **Auxiliary calls append, never prepend** (§9.4, §32.32). Prepending invalidates the
  provider's prefix cache before the shared content, which is the single largest
  identified input-token lever in the product — which is why `structured.py` writes its
  own JSON-object retry rather than using the library's, whose mode mutates the system
  message.
- **Nothing calls the provider except through `MeteredInference`** (§0.3 of the
  implementation plan). Metering precedes inference so that no model call is ever made on
  an unmetered path.
- **Saturation queues, it never fails** (§20.1), and a queued turn carries no ETA and no
  position (§20.3) — the numbers are not produced, so no future client can render one.

`wire.py`, `tools.py` and `structured.py` contribute model-visible content and each
carries a `## Model Experience` block, lint-enforced (§9.8, §32.36).
"""

from __future__ import annotations

from eulen.inference.admission import (
    QUEUED_EVENT,
    AdmissionController,
    BreakerState,
    Lease,
    QueuedCallback,
)
from eulen.inference.client import (
    PURPOSE_HEADER,
    CapabilityState,
    Completion,
    ContentDelta,
    ContextWindowExceededError,
    CredentialError,
    CredentialReference,
    EmptyCompletionError,
    Finished,
    InferenceClient,
    InferenceError,
    InferenceNotConfiguredError,
    InferenceRequest,
    ProviderError,
    ProviderRefusal,
    ProviderRejectedRequestError,
    ProviderTimeoutError,
    ReasoningDelta,
    StreamEvent,
    Usage,
    UsageReported,
    WireContractViolationError,
)
from eulen.inference.metered import MeteredInference, Turn
from eulen.inference.reasoning import (
    INTERNAL_EFFORT,
    LADDER,
    UNREASONED_PURPOSES,
    WIRE_EFFORT,
    MissingReasoningTemperatureError,
    ReasoningEffort,
    ReasoningRung,
    effort_for,
)
from eulen.inference.runtime import (
    INFERENCE,
    STATE_ATTRIBUTE,
    InferenceRuntime,
    build_inference_runtime,
    register_inference_dependency,
)
from eulen.inference.structured import StructuredOutput, StructuredOutputError, StructuredResult
from eulen.inference.tools import DuplicateToolError, ToolDefinition, ToolRegistry, select_tools
from eulen.inference.wire import (
    Attachment,
    Message,
    ToolCall,
    WireContractError,
    WireRole,
    serialise,
)

__all__ = [
    "INFERENCE",
    "INTERNAL_EFFORT",
    "LADDER",
    "PURPOSE_HEADER",
    "QUEUED_EVENT",
    "STATE_ATTRIBUTE",
    "UNREASONED_PURPOSES",
    "WIRE_EFFORT",
    "AdmissionController",
    "Attachment",
    "BreakerState",
    "CapabilityState",
    "Completion",
    "ContentDelta",
    "ContextWindowExceededError",
    "CredentialError",
    "CredentialReference",
    "DuplicateToolError",
    "EmptyCompletionError",
    "Finished",
    "InferenceClient",
    "InferenceError",
    "InferenceNotConfiguredError",
    "InferenceRequest",
    "InferenceRuntime",
    "Lease",
    "Message",
    "MeteredInference",
    "MissingReasoningTemperatureError",
    "ProviderError",
    "ProviderRefusal",
    "ProviderRejectedRequestError",
    "ProviderTimeoutError",
    "QueuedCallback",
    "ReasoningDelta",
    "ReasoningEffort",
    "ReasoningRung",
    "StreamEvent",
    "StructuredOutput",
    "StructuredOutputError",
    "StructuredResult",
    "ToolCall",
    "ToolDefinition",
    "ToolRegistry",
    "Turn",
    "Usage",
    "UsageReported",
    "WireContractError",
    "WireContractViolationError",
    "WireRole",
    "build_inference_runtime",
    "effort_for",
    "register_inference_dependency",
    "select_tools",
    "serialise",
]
