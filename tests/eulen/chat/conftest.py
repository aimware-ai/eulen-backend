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
import io
import json
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping, Sequence
from dataclasses import replace
from typing import Any, ClassVar, Final

import httpx2
import pytest
from fastapi import FastAPI

from config.base import AppSettings
from eulen.chat import jobs
from eulen.chat.compaction import SummaryCache
from eulen.chat.conductor import RUN_TURN
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime, memory_lexing
from eulen.chat.streaming import Event, GenerationStream, NotificationStream, _parse
from eulen.chat.turn import TurnRunner
from eulen.data.objects import ObjectStorage
from eulen.data.redis import Cache
from eulen.inference.client import CredentialReference, InferenceClient
from eulen.inference.metered import MeteredInference
from eulen.inference.structured import StructuredOutput
from eulen.knowledge.external.pacing import KNOWN_VENDORS
from eulen.knowledge.routing import RoutingDecision
from eulen.worker import queue_of
from eulen.workspace.chat_reads import ChatReads
from tests.eulen.inference.conftest import (
    API_KEY,
    CONTEXT_WINDOW,
    LEVELS,
    MODEL,
    OUTPUT_CAPS,
    Recorder,
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)

ANSWER = "Mitosis is how one cell becomes two."
"""What the stubbed provider says, split across chunks so streaming is real."""


async def recorded(stream: GenerationStream | NotificationStream, identifier: str) -> list[Event]:
    """What `stream` holds for a generation or a student: everything a job or a turn published,
    without following it."""
    entries = await stream._connection.client.xrange(stream.key(identifier))
    return [event for key, fields in entries if (event := _parse(str(key), fields))]


def frames(body: str) -> list[tuple[str, dict[str, Any]]]:
    """One SSE response body as `(event, data)` pairs, in order.

    Here rather than in one test module because more than one test now reads a turn's events
    rather than only its stored rows — and what a student was told is the stream.
    """
    parsed: list[tuple[str, dict[str, Any]]] = []
    for block in body.split("\n\n"):
        if not block.strip():
            continue
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        parsed.append((lines["event"], json.loads(lines["data"])))
    return parsed


@pytest.fixture
def api_settings(api_settings: AppSettings) -> AppSettings:
    """The suite's settings, with every outbound retrieval vendor switched off.

    A turn whose classification is unavailable retrieves (§10.2's fallback), and a descent
    that reached OpenAlex or a web-search vendor would make a route test depend on the
    network and take up to the descent's whole budget before its answer began. The
    database-backed rungs are what these tests exercise; the external ones have recorded
    fixtures of their own in `tests/eulen/knowledge/external` — the reasoning
    `tests/eulen/agent/conftest.py` records for the same override.
    """
    return api_settings.model_copy(
        update={
            "disabled_retrieval_providers": tuple(sorted(KNOWN_VENDORS)),
        }
    )


def answering(
    chunks: Sequence[str] = (),
    *,
    reasoning: Sequence[str] = (),
    reasoning_tokens: int | None = None,
    recorder: Recorder | None = None,
    pace: float | None = None,
    prompt_tokens: int = 120,
) -> Callable[[httpx2.Request], httpx2.Response]:
    """A transport that streams `chunks` and reports usage, in the provider's own shape.

    `reasoning_tokens` is the `completion_tokens_details` breakdown, absent by default
    because the real route omits it on about a third of responses — see `usage_payload`.

    `prompt_tokens` is the input the streamed answer reports, for a test whose turn has to
    cost more than its author's window has left.

    `pace` is the wait between chunks. Without it the whole answer is already in the
    response, so §7.5's `STREAM_BATCH_WINDOW` delivers it as **one** delta: still a real
    stream, but one no test can reattach to mid-answer. A test that needs the client to see
    several deltas spaces them wider than that window.
    """
    pieces = list(chunks) if chunks else [ANSWER]

    def respond(request: httpx2.Request) -> httpx2.Response:
        if recorder is not None:
            recorder.requests.append(request)
        body: dict[str, Any] = json.loads(request.content)
        if not body.get("stream"):
            return httpx2.Response(200, json=completion_payload(content="".join(pieces)))
        payload = [chunk_payload(delta={"reasoning_content": text}) for text in reasoning]
        payload += [chunk_payload(delta={"content": text}) for text in pieces]
        payload.append(chunk_payload(delta={}, finish_reason="stop"))
        payload.append(
            chunk_payload(
                usage=usage_payload(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=9,
                    reasoning_tokens=reasoning_tokens,
                )
            )
        )
        if pace is None:
            return stream_response(payload)

        async def content() -> AsyncIterator[bytes]:
            for position, chunk in enumerate(payload):
                if position:
                    await asyncio.sleep(pace)
                yield sse_frame(chunk)

        return httpx2.Response(
            200, content=content(), headers={"content-type": "text/event-stream"}
        )

    return respond


Transport = (
    Callable[[httpx2.Request], httpx2.Response]
    | Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]]
)
"""What `install` answers the provider with: a response, or a coroutine producing one."""


NO_RETRIEVAL: Final = RoutingDecision(needs_retrieval=False)
"""A classification that sends a turn straight to its answer (§10.2)."""


def paused(
    gate: asyncio.Event,
    chunks: Sequence[str] = (),
    *,
    bodies: list[dict[str, Any]] | None = None,
    routing: RoutingDecision | None = NO_RETRIEVAL,
) -> Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]]:
    """A provider whose **first** streamed answer stops mid-way until `gate` is set (§7.9).

    It sends `chunks`, then waits — so a test can act while a turn is provably mid-answer
    (or, with no chunks, provably before its first word) rather than sleeping and hoping.
    A Stop or a Steer abandons the wait, which is how the provider connection is dropped in
    production too. Every later streamed answer, and every other non-streamed call, answers
    at once with `ANSWER`. Each request body is kept in `bodies`, where given.

    The router is answered with `routing` — by default a turn that needs no retrieval, so
    the answer begins at once rather than after a descent through every source. `None`
    answers it with prose instead, which leaves the classification unavailable and the turn
    having performed no work before its answer (§10.2's fallback).
    """
    streamed = 0

    async def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal streamed
        body: dict[str, Any] = json.loads(request.content)
        if bodies is not None:
            bodies.append(body)
        if not body.get("stream"):
            if routing is not None and body.get("response_format") is not None:
                return httpx2.Response(
                    200, json=completion_payload(content=routing.model_dump_json())
                )
            return httpx2.Response(200, json=completion_payload(content=ANSWER))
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

        return httpx2.Response(
            200, content=content(), headers={"content-type": "text/event-stream"}
        )

    return respond


def sse_frame(chunk: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(chunk)}\n\n".encode()


def failing(status: int = 503) -> Callable[[httpx2.Request], httpx2.Response]:
    """A transport that refuses, for §20.5's honest failure path."""

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"error": "unavailable"})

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

    failures: ClassVar[list[BaseException]] = []
    """What a turn raised on the worker. `execute` closes every failure it can foresee
    itself, so anything reaching here is a defect — and the route following that turn would
    otherwise wait for an end it will never be sent."""

    SETTLE_SECONDS: ClassVar[float] = 60.0

    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self.jobs: list[tuple[str, tuple[str, ...], str]] = []
        self.keywords: list[dict[str, object]] = []

    async def enqueue_job(
        self,
        name: str,
        *arguments: str,
        _queue_name: str,
        _job_id: str | None = None,
        **keywords: object,
    ) -> None:
        self.jobs.append((name, arguments, _queue_name))
        self.keywords.append(keywords)
        if name == RUN_TURN:
            runtime = getattr(self._app.state, STATE_ATTRIBUTE)
            task = asyncio.create_task(jobs.run_turn({jobs.STATE_KEY: runtime}, arguments[0]))
            InlineQueue.running.add(task)
            task.add_done_callback(InlineQueue._finished)

    @staticmethod
    def _finished(task: asyncio.Task[Any]) -> None:
        InlineQueue.running.discard(task)
        if not task.cancelled() and (raised := task.exception()) is not None:
            InlineQueue.failures.append(raised)

    @classmethod
    async def settle(cls) -> None:
        """Wait for every turn this event loop started to reach its end — including what it
        starts next — then fail with anything one of them raised.

        Bounded: a turn still running `SETTLE_SECONDS` after its test is itself the defect,
        and the failure names where each one is stuck rather than holding the suite.
        """
        loop = asyncio.get_running_loop()
        # A turn from an earlier test's loop can never finish on this one.
        cls.running.difference_update({task for task in cls.running if task.get_loop() is not loop})
        try:
            async with asyncio.timeout(cls.SETTLE_SECONDS):
                while cls.running:
                    # `wait`, not `gather`: a turn leaves `running` in `_finished`, a done
                    # callback the loop runs one step after the turn ends, and `gather` over
                    # turns that have all ended returns without yielding — so a turn ending in
                    # the step just before this one left it here, and this loop spun without
                    # ever letting that callback (or the timeout above) run. `wait` always
                    # yields, and its own callback is queued behind `_finished`.
                    await asyncio.wait(tuple(cls.running))
        except TimeoutError:
            where = io.StringIO()
            for task in cls.running:
                task.print_stack(file=where)
                task.cancel()
            cls.running.clear()
            raise AssertionError(
                f"Turns outlived their test by {cls.SETTLE_SECONDS}s:\n{where.getvalue()}"
            ) from None
        failures, cls.failures[:] = list(cls.failures), []
        if failures:
            raise AssertionError(f"A turn raised on the worker: {failures[0]!r}") from failures[0]


def summaries_of(runtime: ChatRuntime) -> SummaryCache:
    """A summary cache over the runtime's own Redis connection, for a runner a test rebuilds.

    The same wrapper `build_chat_runtime` gives the runner it makes: a cache is a view of its
    connection and holds no state of its own, so a second one reads what the first wrote.
    """
    return SummaryCache(Cache(runtime.redis))


def install(
    app: FastAPI,
    handler: Transport,
    *,
    output_caps: Mapping[str, int] = OUTPUT_CAPS,
    storage: ObjectStorage | None = None,
) -> ChatRuntime:
    """Point the running application's provider at `handler`.

    Rebuilds only the client and the two objects that hold one — the metered path and the
    turn runner — from the runtime the lifespan actually assembled, so every other
    collaborator is the one the application is using. `output_caps` is the client's
    `max_tokens` per wire effort: the product's, unless a test runs a harness that sends
    efforts of its own (`tools.thinking_effort.arm_caps`). `storage` is where the runner reads
    an image attachment's pixels; without one every attachment goes as its text.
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
        max_output_tokens=output_caps,
        context_window_tokens=CONTEXT_WINDOW,
        levels=LEVELS,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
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
            memory_lexing=memory_lexing(runtime.settings),
            summaries=summaries_of(runtime),
            embed=None,
            storage=storage,
            workspace=ChatReads(),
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


@pytest.fixture
async def api_app(api_app: FastAPI) -> AsyncIterator[FastAPI]:
    """The application, which no turn outlives (§7.9).

    A route returns once the answer's final event is published, and the turn's worker-side
    close — its submission marked done, the next queued turn started — can still be running.
    Overriding the application itself is what orders the wait correctly: this teardown runs
    before the application's own, so every turn has finished before the database it writes
    into is closed, rather than failing the next test for this one's reason.
    """
    yield api_app
    await InlineQueue.settle()
