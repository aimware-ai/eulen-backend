"""A running application whose provider is answered in-process (§29.3).

The route tests exercise the real application — the real authorization dependency, the
real database, the real Redis-backed stream — against a provider answered by a
`MockTransport`, exactly as `tests/eulen/inference/conftest.py` does one layer down.
§29.3 exercises the inference provider against recorded fixtures in CI, and a turn is the
one surface where that fixture has to reach through the whole stack.

What is swapped is the *client*, not the turn runner: admission, metering, assembly,
streaming and persistence are the real code, so what these tests prove is the wiring
rather than a rebuilt copy of it.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime
from eulen.chat.turn import TurnRunner
from eulen.inference.client import CredentialReference, InferenceClient
from eulen.inference.metered import MeteredInference
from eulen.inference.structured import StructuredOutput
from tests.eulen.inference.conftest import (
    API_KEY,
    MODEL,
    Recorder,
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)

ANSWER = "Mitosis is how one cell becomes two."
"""What the stubbed provider says, split across chunks so streaming is real."""


def answering(
    chunks: Sequence[str] = (),
    *,
    reasoning: Sequence[str] = (),
    reasoning_tokens: int | None = None,
    recorder: Recorder | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """A transport that streams `chunks` and reports usage, in the provider's own shape.

    `reasoning_tokens` is the `completion_tokens_details` breakdown, absent by default
    because the real route omits it on about a third of responses — see `usage_payload`.
    """
    pieces = list(chunks) if chunks else [ANSWER]

    def respond(request: httpx.Request) -> httpx.Response:
        if recorder is not None:
            recorder.requests.append(request)
        body: dict[str, Any] = json.loads(request.content)
        if not body.get("stream"):
            return httpx.Response(200, json=completion_payload(content="".join(pieces)))
        payload = [chunk_payload(delta={"reasoning_content": text}) for text in reasoning]
        payload += [chunk_payload(delta={"content": text}) for text in pieces]
        payload.append(chunk_payload(delta={}, finish_reason="stop"))
        payload.append(
            chunk_payload(
                usage=usage_payload(
                    prompt_tokens=120, completion_tokens=9, reasoning_tokens=reasoning_tokens
                )
            )
        )
        return stream_response(payload)

    return respond


def failing(status: int = 503) -> Callable[[httpx.Request], httpx.Response]:
    """A transport that refuses, for §20.5's honest failure path."""

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": "unavailable"})

    return respond


def install(app: FastAPI, handler: Callable[[httpx.Request], httpx.Response]) -> ChatRuntime:
    """Point the running application's provider at `handler`.

    Rebuilds only the client and the two objects that hold one — the metered path and the
    turn runner — from the runtime the lifespan actually assembled, so every other
    collaborator is the one the application is using.
    """
    runtime = getattr(app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, ChatRuntime)

    client = InferenceClient(
        base_url="https://inference.test/v1",
        model=MODEL,
        credential=CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: API_KEY),
        timeout_seconds=10.0,
        max_retries=0,
        attachment_byte_budget=65_536,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    metered = MeteredInference(
        database=runtime.database,
        metering=runtime.metered.credits,
        admission=runtime.metered.admission,
        client=client,
        structured=StructuredOutput(client),
    )
    swapped = replace(
        runtime,
        metered=metered,
        runner=TurnRunner(
            database=runtime.database,
            metered=metered,
            stream=runtime.stream,
            knowledge=runtime.knowledge,
            context_budget=262_144,
            attachment_byte_budget=65_536,
            embed=None,
        ),
        # A turn's post-turn jobs are exercised directly in `test_jobs`-shaped tests; a
        # route test that enqueued them would be asserting on ARQ rather than on the turn.
        queue=None,
    )
    setattr(app.state, STATE_ATTRIBUTE, swapped)
    return swapped


@pytest.fixture
async def answering_api(api_app: FastAPI) -> AsyncIterator[FastAPI]:
    """The application, with a provider that answers."""
    install(api_app, answering())
    yield api_app
