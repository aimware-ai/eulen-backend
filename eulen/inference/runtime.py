"""Assembling the inference layer once per process, and registering it with readiness
(§9.1, §20.2, §25.5).

**One place that knows the whole shape.** The client, the structured-output stack, the
admission controller and the metered path are separate because they answer separate
questions; nothing outside this module builds one of them, so a route or a job receives
`MeteredInference` and cannot reach past it to an unmetered client.

**Everything is built here rather than per request**, for the same reasons the accounts
runtime is: the SDK client owns a connection pool, the admission controller registers four
Lua scripts, and `instructor` patches a client. Rebuilding any of them per request would
put a connection or a `SCRIPT LOAD` on the hot path of every model call.

**Configuration is not availability** (§32.44, §25.5). An unconfigured provider produces
a client whose `capability()` is `absent`, and readiness reports `not_configured` rather
than `failing` — a development machine with no provider key is not a fault. A configured
one reports `ok` only after a probe has actually answered; §25.5's standing rule is that
nothing claims availability on the strength of configuration alone.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

import httpx

from config.base import AppSettings
from eulen.accounts.credits import CreditService
from eulen.accounts.pricing.bounds import output_cap
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.inference.admission import DEFAULT_NAMESPACE, AdmissionController
from eulen.inference.client import GATEWAY_DATA_POLICY, CredentialReference, InferenceClient
from eulen.inference.metered import MeteredInference
from eulen.inference.reasoning import reasoning_levels
from eulen.inference.structured import StructuredOutput
from eulen.inference.tools import ToolRegistry
from eulen.observability.health import Dependency, DependencyRegistry
from eulen.observability.health import registry as health_registry

INFERENCE: Final = "inference"
"""Readiness name for the provider.

Named for the capability rather than for the vendor, exactly as the configuration surface
is (§30.3): the answer to "can this service generate" must not change wording when the
provider does. It is also what an unauthenticated `/health/ready` response carries, and a
vendor name there would be the internal disclosure §21.2 forbids.
"""

CREDENTIAL_ENTRY_POINT: Final = "INFERENCE_API_KEY"
"""The variable a credential failure is allowed to name (§9.3, §21.1)."""

GATEWAY_CREDENTIAL_ENTRY_POINT: Final = "MODEL_GATEWAY_API_KEY"
"""The variable a gateway credential failure is allowed to name (§9.3, §21.1)."""

STATE_ATTRIBUTE: Final = "inference"
"""Where the runtime lives on `app.state`."""


@dataclass(frozen=True, slots=True)
class InferenceRuntime:
    """The per-process inference collaborators.

    `tools` is here and empty. Phase 7 registers retrieval into it, Phase 8 the source
    stack, Phase 10 the agentic surface — and every one of them registers into the
    registry `select_tools` reads, which is the registry that cannot see the reasoning
    level (§32.33).

    `gateway` is the model gateway's client (`build_gateway_client`), which every text
    embedding is made through; metering is applied by its callers, which hold for and charge
    each embedding exactly as they did when embeddings shared the chat model's account.
    """

    metered: MeteredInference
    admission: AdmissionController
    tools: ToolRegistry
    gateway: InferenceClient


def build_inference_client(
    settings: AppSettings,
    *,
    max_output_tokens: Mapping[str, int] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> InferenceClient:
    """§9's provider client alone, without §20's admission layer or §18's metering.

    `http_client` is the recorded-request seam used by the paid Deep Research
    measurement harness; the ordinary provider client still performs every call.

    Extracted because the `ingest` image needs one and has neither of the others: corpus
    embedding is §18.9 Group C — platform-borne compute with no student, no reservation and no
    bucket — and the run-and-release image has no Redis to queue against. Every rule §9.3
    requires still holds, because they all live on the client: the credential is a reference
    resolved per request rather than a value read out of settings (§21.1), and the model
    identifier is configuration.

    **This is not a way around §0.3's ordering rule.** "Nothing calls the inference provider
    before metering exists" is about *student-attributable* work, which is exactly what has no
    counterpart here — and `metered.py` remains the only route to a completion.
    """
    return InferenceClient(
        base_url=settings.inference_base_url,
        model=settings.inference_model,
        credential=CredentialReference(
            entry_point=CREDENTIAL_ENTRY_POINT,
            read=lambda: settings.inference_api_key,
        ),
        timeout_seconds=settings.inference_request_timeout_seconds,
        stream_deadline_seconds=settings.inference_stream_deadline_seconds,
        stream_deadlines=stream_deadlines(settings),
        max_retries=settings.inference_max_retries,
        attachment_byte_budget=settings.inference_attachment_byte_budget,
        max_output_tokens=(
            max_output_tokens if max_output_tokens is not None else output_caps(settings)
        ),
        context_window_tokens=settings.inference_context_window_tokens,
        http_client=http_client,
        levels=reasoning_levels(settings),
    )


def embedding_attempts(settings: AppSettings) -> int:
    """The most times one embedding may be sent: the gateway client's first try and retries.

    An embedding clears the ceiling for every one of them, because each that a `5xx` ends is
    recorded at its upper bound (§32.110)."""
    return settings.inference_max_retries + 1


def build_gateway_client(
    settings: AppSettings, *, http_client: httpx.AsyncClient | None = None
) -> InferenceClient:
    """The model gateway's client: every model besides the chat model (§9.1).

    The same client type, so every rule §9.3 requires of a provider call — the capability
    check first, the credential resolved per request from a reference, the failure taxonomy —
    holds for an embedding exactly as for a chat call. Built with `embedding_model` as its
    model, so it is unconfigured (`capability()` is `absent`) unless both the gateway and an
    embedding model are set; it is never sent a reasoning level, and never probed for
    readiness, because the gateway's chat catalogue does not list embedding models.
    """
    return InferenceClient(
        base_url=settings.model_gateway_base_url,
        model=settings.embedding_model,
        credential=CredentialReference(
            entry_point=GATEWAY_CREDENTIAL_ENTRY_POINT,
            read=lambda: settings.model_gateway_api_key,
        ),
        timeout_seconds=settings.inference_request_timeout_seconds,
        max_retries=settings.inference_max_retries,
        attachment_byte_budget=settings.inference_attachment_byte_budget,
        max_output_tokens={},
        context_window_tokens=settings.inference_context_window_tokens,
        http_client=http_client,
        data_policy=GATEWAY_DATA_POLICY,
    )


def output_caps(settings: AppSettings) -> dict[str, int]:
    """The `max_tokens` every reasoning level carries, from the settings surface
    (`eulen.accounts.pricing.bounds`) — the one mapping every `InferenceClient` is built with."""
    return {level: output_cap(settings, level) for level in reasoning_levels(settings).levels}


def stream_deadlines(settings: AppSettings) -> dict[str, float]:
    """The total stream deadline each reasoning level has of its own, in seconds.

    Each is sized to its own output cap (`config.base.inference_stream_deadline_seconds_by_level`)
    so that a longer answer cannot run past the clock that bounds it. A level with no entry
    takes `inference_stream_deadline_seconds`, which the client is built with as its fallback.
    """
    return dict(settings.inference_stream_deadline_seconds_by_level)


def build_inference_runtime(
    settings: AppSettings,
    database: Database,
    redis: RedisConnection,
    metering: CreditService,
    *,
    namespace: str = DEFAULT_NAMESPACE,
    max_output_tokens: Mapping[str, int] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> InferenceRuntime:
    """Assemble §9's client and §20's admission layer from the settings surface.

    The credential is passed as a **reference over the settings object**, not as the
    value read out of it: the client resolves it on every request, so a rotated key takes
    effect on the next call rather than the next deploy, and no key is stored on any
    object built here (§9.3, §21.1).

    `namespace` is the slice of §4.4's admission keyspace this deployment contends in. One
    value means one provider bound across every replica, which is the point; a second
    value is what keeps a staging environment — or the suite — from drawing on a bound it
    was not sized for.

    `max_output_tokens` replaces the settings' caps for a measurement harness that pins
    efforts the product never emits (`tools.thinking_effort`); it must still cap every one
    the product does.
    """
    client = build_inference_client(
        settings, max_output_tokens=max_output_tokens, http_client=http_client
    )
    admission = AdmissionController(
        redis,
        capacity=settings.inference_max_concurrency,
        aging=timedelta(seconds=settings.inference_admission_aging_seconds),
        # No lease length is passed: a lease is renewed for as long as its call runs, so
        # it no longer has to be sized to the longest call the client allows.
        namespace=namespace,
    )
    return InferenceRuntime(
        metered=MeteredInference(
            database=database,
            metering=metering,
            admission=admission,
            client=client,
            structured=StructuredOutput(client),
        ),
        admission=admission,
        tools=ToolRegistry(),
        gateway=build_gateway_client(settings, http_client=http_client),
    )


def register_inference_dependency(
    runtime: InferenceRuntime, registry: DependencyRegistry | None = None
) -> None:
    """Register provider reachability with `/health/ready` (§25.5).

    The probe reads the configured model's description rather than generating anything:
    it touches the endpoint with the real credential, confirms the *configured model*
    exists rather than only that the host answers, and consumes no tokens. §18.9's Group A
    carries readiness probing as platform-borne model cost, and on this implementation
    that line sums to nothing — which is a property of the probe, not a reason to drop the
    line.

    **Advisory, not required.** The provider is a third party, and its `/models` endpoint
    answers a question about *its* availability, not this process's: a read that times out
    there says nothing about whether the API can serve a thread, an account, a billing
    event or an answer already written. Registering it as required made a transient probe
    failure — or a probe that took longer than the readiness timeout — return `503` and take
    a healthy replica out of rotation, turning a degraded feature into an outage. Its state
    is still reported truthfully as `failing`, so the diagnosis is unchanged; what changes
    is that the aggregate no longer treats another service's outage as this instance's
    unreadiness (§25.5).
    """
    client = runtime.metered.client
    target = registry if registry is not None else health_registry
    target.register(
        Dependency(
            name=INFERENCE,
            is_configured=lambda: client.is_configured,
            probe=client.probe,
            required=False,
        )
    )
