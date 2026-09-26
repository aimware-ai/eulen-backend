"""A running application whose provider is answered in-process (§29.3).

The route tests exercise the real application — the real authorization dependency, the
real database, the real Redis-backed stream — against a provider answered by a
`MockTransport`, exactly as `tests/eulen/inference/conftest.py` does one layer down.
§29.3 exercises the inference provider against recorded fixtures in CI, and a turn is the
one surface where that fixture has to reach through the whole stack.

What is swapped is the *client*, not the turn runner: admission, metering, assembly,
streaming and persistence are the real code, so what these tests prove is the wiring
rather than a rebuilt copy of it.

**The broker is answered in-process too** (`InlineQueue`). A turn is dispatched to the
interactive worker (§7.9); here that dispatch runs the worker's own `run_turn` job on this
event loop, exactly as the worker would, and the route follows the turn's stream as it
does in production. Every other dispatch — the post-turn jobs — is recorded, not run: those
are exercised directly, the way the worker drives them, in `test_jobs.py`.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from dataclasses import replace
from typing import Any, ClassVar

import httpx
import pytest
from fastapi import FastAPI

from eulen.chat import jobs
from eulen.chat.conductor import RUN_TURN
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime
from eulen.chat.turn import TurnRunner
from eulen.inference.client import CredentialReference, InferenceClient
from eulen.inference.metered import MeteredInference
from eulen.inference.structured import StructuredOutput
from eulen.worker import queue_of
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


Transport = (
    Callable[[httpx.Request], httpx.Response]
    | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]
)
"""What `install` answers the provider with: a response, or a coroutine producing one."""


def paused(
    gate: asyncio.Event,
    chunks: Sequence[str] = (),
    *,
    bodies: list[dict[str, Any]] | None = None,
) -> Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]:
    """A provider whose **first** streamed answer stops mid-way until `gate` is set (§7.9).

    It sends `chunks`, then waits — so a test can act while a turn is provably mid-answer
    (or, with no chunks, provably before its first word) rather than sleeping and hoping.
    A Stop or a Steer abandons the wait, which is how the provider connection is dropped in
    production too. Every later streamed answer, and every non-streamed call, answers at
    once with `ANSWER`. Each request body is kept in `bodies`, where given.
    """
    streamed = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal streamed
        body: dict[str, Any] = json.loads(request.content)
        if bodies is not None:
            bodies.append(body)
        if not body.get("stream"):
            return httpx.Response(200, json=completion_payload(content=ANSWER))
        streamed += 1
        first = streamed == 1

        async def content() -> AsyncIterator[bytes]:
            pieces = list(chunks) if first else [ANSWER]
            for text in pieces:
                yield sse_frame(chunk_payload(delta={"content": text}))
            if first:
                await gate.wait()
            yield sse_frame(chunk_payload(delta={}, finish_reason="stop"))
            yield sse_frame(
                chunk_payload(usage=usage_payload(prompt_tokens=120, completion_tokens=9))
            )
            yield b"data: [DONE]\n\n"

        return httpx.Response(200, content=content(), headers={"content-type": "text/event-stream"})

    return respond


def sse_frame(chunk: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(chunk)}\n\n".encode()


def failing(status: int = 503) -> Callable[[httpx.Request], httpx.Response]:
    """A transport that refuses, for §20.5's honest failure path."""

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": "unavailable"})

    return respond


class InlineQueue:
    """The ARQ pool's one method, answered in-process (§7.9).

    A double for the *broker*, as `tests/eulen/agent/conftest.py`'s `RecordingQueue` is:
    a `run_turn` dispatch runs the real job — `eulen.chat.jobs.run_turn`, with the context
    shape the worker gives it — as a task on this loop, reading the runtime the application
    holds at that moment. Every dispatch is recorded with the queue it named.
    """

    running: ClassVar[set[asyncio.Task[Any]]] = set()
    """Every turn any test in this process started, so none outlives its test."""

    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self.jobs: list[tuple[str, tuple[str, ...], str]] = []

    async def enqueue_job(
        self, name: str, *arguments: str, _queue_name: str, _job_id: str | None = None
    ) -> None:
        self.jobs.append((name, arguments, _queue_name))
        if name == RUN_TURN:
            runtime = getattr(self._app.state, STATE_ATTRIBUTE)
            task = asyncio.create_task(jobs.run_turn({jobs.STATE_KEY: runtime}, arguments[0]))
            InlineQueue.running.add(task)
            task.add_done_callback(InlineQueue.running.discard)

    @classmethod
    async def settle(cls) -> None:
        """Wait for every started turn to reach its end — including what it starts next."""
        while cls.running:
            await asyncio.gather(*tuple(cls.running), return_exceptions=True)


def install(app: FastAPI, handler: Transport) -> ChatRuntime:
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
            embed=None,
        ),
        # Turns run in-process; a turn's post-turn jobs are recorded and exercised
        # directly in `test_jobs`-shaped tests.
        queue=InlineQueue(app),  # type: ignore[arg-type]
        queue_of=queue_of,
    )
    setattr(app.state, STATE_ATTRIBUTE, swapped)
    return swapped


@pytest.fixture
async def answering_api(api_app: FastAPI) -> AsyncIterator[FastAPI]:
    """The application, with a provider that answers."""
    install(api_app, answering())
    yield api_app


@pytest.fixture(autouse=True)
async def turns_settle(request: pytest.FixtureRequest) -> AsyncIterator[None]:
    """No turn outlives its test (§7.9).

    A route returns once the answer's final event is published, and the turn's worker-side
    close — its submission marked done, the next queued turn started — can still be running.
    The application is requested here rather than depended on, so that it is torn down
    *after* this has waited: a turn still writing into a closed database would fail the
    next test for this one's reason.
    """
    if "api_app" in request.fixturenames:
        request.getfixturevalue("api_app")
    yield
    await InlineQueue.settle()
