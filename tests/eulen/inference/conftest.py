"""Recorded provider fixtures, and the client built over them (§29.3).

§29.3 exercises the inference provider **against recorded fixtures in CI and against a
live sandbox in staging**. The fixtures are recorded at the transport, not one layer up:
this phase's deliverable is a serialization layer, and a stub that intercepted above the
bytes would verify the stub rather than the contract.

`httpx` here is the SDK's own client library, not the `httpx2` every other outbound call
in this backend uses. The provider SDK owns its transport, so a fixture for it has to be
written against the transport it actually has.

Nothing here reaches a real endpoint. `tests/eulen/inference/test_live_provider.py` is the
one module that does, and it skips unless a provider is configured in the ambient
environment.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from config import Environment, load_settings
from eulen.inference.client import CredentialReference, InferenceClient
from eulen.inference.reasoning import reasoning_levels
from eulen.inference.runtime import output_caps

BASE_URL = "https://inference.test/v1"
MODEL = "deepseek-flash"
"""The catalogued chat model: a client names the model a deployment configures, and a
deployment can configure only a model the catalog prices (`eulen.accounts.pricing.readiness`)."""
API_KEY = "test-credential-0123456789abcdef"
"""A well-formed credential for the suite. Reaches nothing: every request in these tests
is answered by a `MockTransport` in this process."""

ATTACHMENT_BYTE_BUDGET = 4_096


@dataclass(slots=True)
class Recorder:
    """Every request the client made, as the provider would have received it.

    Requests are recorded as parsed bodies plus headers, because what these tests assert
    is the *contract* — `stream_options.include_usage` set, the purpose header present,
    `reasoning_effort` on the wire — and each of those is a fact about the bytes.
    """

    requests: list[httpx.Request] = field(default_factory=list)

    @property
    def last(self) -> httpx.Request:
        return self.requests[-1]

    def body(self, index: int = -1) -> dict[str, Any]:
        parsed: dict[str, Any] = json.loads(self.requests[index].content)
        return parsed

    def header(self, name: str, index: int = -1) -> str | None:
        value = self.requests[index].headers.get(name)
        return None if value is None else str(value)


def completion_payload(
    *,
    content: str | None = "answer",
    reasoning_content: str | None = None,
    tool_calls: Sequence[dict[str, Any]] = (),
    prompt_tokens: int = 800,
    cached_tokens: int = 0,
    completion_tokens: int = 700,
    finish_reason: str = "stop",
    include_usage: bool = True,
) -> dict[str, Any]:
    """One non-streamed completion, in the provider's own shape."""
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning_content is not None:
        message["reasoning_content"] = reasoning_content
    if tool_calls:
        message["tool_calls"] = list(tool_calls)

    payload: dict[str, Any] = {
        "id": "cmpl-recorded",
        "object": "chat.completion",
        "created": 1,
        "model": MODEL,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }
    if include_usage:
        payload["usage"] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "prompt_tokens_details": {"cached_tokens": cached_tokens},
        }
    return payload


def chunk_payload(
    *,
    delta: dict[str, Any] | None = None,
    finish_reason: str | None = None,
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One streamed chunk, in the provider's own shape."""
    payload: dict[str, Any] = {
        "id": "cmpl-recorded",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": MODEL,
        "choices": (
            []
            if delta is None and finish_reason is None
            else [{"index": 0, "delta": delta or {}, "finish_reason": finish_reason}]
        ),
    }
    if usage is not None:
        payload["usage"] = usage
    return payload


def usage_payload(
    *,
    prompt_tokens: int = 800,
    cached_tokens: int = 0,
    completion_tokens: int = 700,
    reasoning_tokens: int | None = None,
) -> dict[str, Any]:
    """The provider's `usage` block.

    `completion_tokens_details` is **omitted unless `reasoning_tokens` is given**, because
    that is what the real route does on roughly a third of its responses
    (`eval/thinking/route_contract.json`). The default therefore exercises the
    unreported path, which is the one a fixture would otherwise never reach.
    """
    payload: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {"cached_tokens": cached_tokens},
    }
    if reasoning_tokens is not None:
        payload["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    return payload


def sse(chunks: Sequence[dict[str, Any]]) -> bytes:
    """The provider's `text/event-stream` body for a sequence of chunks.

    Terminated by `[DONE]`, as the protocol requires — and deliberately with the usage
    chunk placed **after** the one carrying `finish_reason`, which is where the provider
    actually puts it. That ordering is the reason §9.3's rule needs implementing at all:
    the client is what makes usage reach a consumer first.
    """
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def stream_response(chunks: Sequence[dict[str, Any]]) -> httpx.Response:
    return httpx.Response(200, content=sse(chunks), headers={"content-type": "text/event-stream"})


Handler = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]
"""What answers for the provider; an asynchronous one can hold a call in flight."""


OUTPUT_CAPS = output_caps(load_settings(Environment.TEST))
LEVELS = reasoning_levels(load_settings(Environment.TEST))
"""The configured reasoning levels every chat client in the suite is built with."""
"""The `test` profile's `max_tokens` per wire effort — what every client the suite builds
carries, as a deployment's does."""

CONTEXT_WINDOW = load_settings(Environment.TEST).inference_context_window_tokens
"""The `test` profile's served window, for the same reason: a client built without one would
be a client whose overflow classification could not be exercised (`client._refusal_of`)."""


def build_client(
    handler: Handler | None = None,
    *,
    recorder: Recorder | None = None,
    base_url: str | None = BASE_URL,
    model: str | None = MODEL,
    api_key: str | None = API_KEY,
    reader: Callable[[], str | None] | None = None,
    attachment_byte_budget: int = ATTACHMENT_BYTE_BUDGET,
    max_retries: int = 0,
    stream_deadline_seconds: float | None = None,
    stream_deadlines: Mapping[str, float] | None = None,
    context_window_tokens: int = CONTEXT_WINDOW,
) -> InferenceClient:
    """An `InferenceClient` answered by `handler`, recording what it sent.

    `max_retries=0` by default: a fixture that answered a 500 would otherwise be retried
    by the SDK, and a test asserting on failure classification would be asserting on the
    third attempt. `context_window_tokens` is overridable for the same kind of reason: an
    overflow classification is a comparison against it, and a test of that comparison needs a
    window small enough to exceed with a readable prompt. `stream_deadline_seconds` and
    `stream_deadlines` are the fallback and the per-level overrides, exactly as
    `build_inference_client` passes them.
    """

    async def respond(request: httpx.Request) -> httpx.Response:
        if recorder is not None:
            recorder.requests.append(request)
        if handler is None:
            return httpx.Response(200, json=completion_payload())
        answer = handler(request)
        return answer if isinstance(answer, httpx.Response) else await answer

    return InferenceClient(
        base_url=base_url,
        model=model,
        credential=CredentialReference(
            entry_point="INFERENCE_API_KEY",
            read=reader if reader is not None else (lambda: api_key),
        ),
        timeout_seconds=5.0,
        stream_deadline_seconds=stream_deadline_seconds,
        stream_deadlines=stream_deadlines,
        max_retries=max_retries,
        attachment_byte_budget=attachment_byte_budget,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=context_window_tokens,
        levels=LEVELS,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
