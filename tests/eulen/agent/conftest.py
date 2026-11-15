"""Phase 10's application-level fixtures: the real application, answered in-process.

**What is swapped is exactly what reaches a third party, and nothing else.** The provider is
answered at its transport by recorded fixtures (§29.3), as `tests/eulen/chat/conftest.py`
does for a turn; the database, Redis, admission, metering, streams and the notifier are the
ones `create_app` assembled.

**Every outbound retrieval vendor is disabled** through the deployment's own
`disabled_retrieval_providers` setting (§32.44's availability fact), so a Deep Research
search walks the database-backed rungs and nothing leaves the process. The external rungs
are exercised against recorded fixtures in `tests/eulen/knowledge/external`; here they
would only turn a deterministic test into one that depends on OpenAlex being up.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import Any

import httpx
import httpx2
import pytest
from fastapi import FastAPI, status

from config.base import AppSettings
from eulen.accounts.ledger import Purpose
from eulen.agent.runtime import STATE_ATTRIBUTE, AgentRuntime
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key
from eulen.inference.client import PURPOSE_HEADER, CredentialReference, InferenceClient
from eulen.inference.structured import StructuredOutput
from eulen.knowledge.external.pacing import KNOWN_VENDORS, SEGMENT
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import InlineQueue
from tests.eulen.inference.conftest import (
    API_KEY,
    CONTEXT_WINDOW,
    LEVELS,
    MODEL,
    OUTPUT_CAPS,
    completion_payload,
)


@pytest.fixture
def api_settings(api_settings: AppSettings) -> AppSettings:
    """The suite's settings, with every outbound retrieval vendor switched off."""
    return api_settings.model_copy(
        update={
            "disabled_retrieval_providers": tuple(sorted(KNOWN_VENDORS)),
        }
    )


# ------------------------------------------------------------------------ the provider ---


@dataclass(slots=True)
class Provider:
    """A provider answered per `X-Eulen-Purpose`, recording every request it received.

    Keyed by purpose because that is what distinguishes Phase 10's calls on the wire: a
    Deep Research plan, a batch of searching, a synthesis, a Council take and review are all
    non-streamed completions and differ only in what they are for. Each purpose holds a queue
    of answers; the last one repeats, so a loop that asks more often than a test scripted
    still gets a coherent answer rather than an index error.

    **An unscripted skill selection selects nothing** (`NO_SKILLS`): a run whose student left a
    skill category free makes one selection call (§15.6), and a test about something else should
    see that call answered the way an ordinary request is — with no skill — rather than with
    prose its structured parse would reject and retry at Eulen's cost.
    """

    answers: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    failing: set[str] = field(default_factory=set)
    hooks: dict[str, Callable[[], Awaitable[None]]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def say(self, purpose: str, *payloads: dict[str, Any]) -> None:
        self.answers.setdefault(purpose, []).extend(payloads)

    def fail(self, purpose: str) -> None:
        """Every call for `purpose` fails, as an unavailable provider answers."""
        self.failing.add(purpose)

    def before(self, purpose: str, hook: Callable[[], Awaitable[None]]) -> None:
        """Run `hook` once, just before answering the next call for `purpose`.

        What lets a test act *during* a run — a student cancelling while the plan is being
        written — at the one moment the run is provably mid-flight, rather than sleeping and
        hoping it is.
        """
        self.hooks[purpose] = hook

    async def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        purpose = request.headers.get(PURPOSE_HEADER, "")
        hook = self.hooks.pop(purpose, None)
        if hook is not None:
            await hook()
        if purpose in self.failing:
            return httpx.Response(503, json={"error": "unavailable"})
        queue = self.answers.get(purpose)
        if not queue:
            if purpose == SKILL_SELECTION:
                return httpx.Response(200, json=completion_payload(content=NO_SKILLS))
            return httpx.Response(200, json=completion_payload(content=f"{purpose} answer"))
        payload = queue.pop(0) if len(queue) > 1 else queue[0]
        if UNAVAILABLE in payload:
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(200, json=payload)

    def bodies(self, purpose: str) -> list[dict[str, Any]]:
        """Every request body sent for `purpose`, in order."""
        return [
            json.loads(request.content)
            for request in self.requests
            if request.headers.get(PURPOSE_HEADER) == purpose
        ]


SKILL_SELECTION = Purpose.SKILL_SELECTION.value

NO_SKILLS = json.dumps({"skills": []})
"""What an unscripted selection call answers: a valid selection naming no skill."""

UNAVAILABLE = "__unavailable__"
"""A scripted answer that is a `503` rather than a completion — one failed call in a queue."""


def answer(content: str, **fields: Any) -> dict[str, Any]:
    """One completion, in the provider's own shape."""
    return completion_payload(content=content, **fields)


def unavailable() -> dict[str, Any]:
    return {UNAVAILABLE: True}


def tool_call(query: str, *, call_id: str = "call-1") -> dict[str, Any]:
    """A completion asking for one `search`, in the provider's own tool-call shape."""
    return completion_payload(
        content="",
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {"name": "search", "arguments": json.dumps({"query": query})},
            }
        ],
        finish_reason="tool_calls",
    )


# ------------------------------------------------------------------------- the broker ---


class RecordingQueue:
    """The ARQ pool's one method, recording what was dispatched and onto which queue.

    A double for the *broker*, not for the route — the same one `tests/eulen/chat/
    test_attachments.py` uses. Broker failure is exercised against a real pool pointed at
    nothing (`tests.conftest.unreachable_broker`), never against a double told what to raise.
    """

    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[str, ...]]] = []
        self.queues: list[str] = []
        self.ids: list[str | None] = []

    async def enqueue_job(
        self, name: str, *arguments: str, _queue_name: str, _job_id: str | None = None
    ) -> None:
        self.jobs.append((name, arguments))
        self.queues.append(_queue_name)
        self.ids.append(_job_id)


# ------------------------------------------------------------------------ the wiring ---


def runtime_of(app: FastAPI) -> AgentRuntime:
    runtime = getattr(app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, AgentRuntime)
    return runtime


def install(
    app: FastAPI,
    provider: Provider,
    *,
    queue: object | None = None,
    **overrides: Any,
) -> AgentRuntime:
    """Point the running application's agent runtime at `provider` (and `queue`).

    Rebuilds only the client and the structured-output wrapper that holds it; every other
    collaborator is the instance the lifespan assembled.
    """
    runtime = runtime_of(app)
    client = InferenceClient(
        base_url="https://inference.test/v1",
        model=MODEL,
        credential=CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: API_KEY),
        timeout_seconds=10.0,
        max_retries=0,
        attachment_byte_budget=65_536,
        max_output_tokens=OUTPUT_CAPS,
        context_window_tokens=CONTEXT_WINDOW,
        levels=LEVELS,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider.respond)),
    )
    swapped = replace(
        runtime,
        client=client,
        structured=StructuredOutput(client),
        queue=queue,  # type: ignore[arg-type]
        **overrides,
    )
    setattr(app.state, STATE_ATTRIBUTE, swapped)
    return swapped


@pytest.fixture
def provider() -> Provider:
    return Provider()


@pytest.fixture
def queue() -> RecordingQueue:
    return RecordingQueue()


@pytest.fixture
async def fresh_pacing(api_settings: AppSettings) -> None:
    """Every vendor's §32.73 pacing state dropped, so no test inherits another's tokens.

    The runtime's pacer is the real one on the real broker, and its state is one key per
    vendor for the whole fleet — which, in a test run, is the whole suite. A monitoring check
    is background work and may only spend a Firecrawl token while two remain (the burst of
    five less the interactive reserve, refilled at one every twelve seconds, the Free plan's ten
    a minute), so a test that checks twice passed or failed according to how many tokens the
    tests before it had spent and how long the broker's round trips took to give them back:
    green against a remote broker, red on a fast CI runner. Each test now starts from the state a
    quiet fleet would be in, which is `test_pacing.py`'s own `fresh()` applied to every vendor.
    """
    connection = RedisConnection(api_settings)
    try:
        for vendor in sorted(KNOWN_VENDORS):
            await connection.client.delete(namespaced_key(KeyRole.CACHE, SEGMENT, vendor))
    finally:
        await connection.close()


@pytest.fixture
async def api_app(api_app: FastAPI) -> AsyncIterator[FastAPI]:
    """The application, which no chat turn a test here started outlives —
    `tests/eulen/chat/conftest.py`'s override of the same fixture, for the shared-thread
    tests that drive turns."""
    yield api_app
    await InlineQueue.settle()


@pytest.fixture
def agent(
    api_app: FastAPI, provider: Provider, queue: RecordingQueue, fresh_pacing: None
) -> Iterator[AgentRuntime]:
    """The application's agent runtime, answered by `provider`, dispatching onto `queue`."""
    yield install(api_app, provider, queue=queue)


# --------------------------------------------------------------------------- accounts ---


async def signed_in(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, token: str
) -> uuid.UUID:
    """Sign an account in through the stub provider and return its id."""
    identity.issue(token, email=f"{token}@example.edu.jo")
    response = await api.get("/v1/me", headers=bearer(token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return uuid.UUID(response.json()["id"])


async def signed_in_fresh(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, token: str
) -> uuid.UUID:
    """Sign in a student who exists for this test alone, and return their id.

    `signed_in` makes the token the identity's subject, so the same persona token names the
    same principal in every test. The database forgets that principal between tests; §6.4's
    per-principal limiter does not — it counts in a fixed one-minute window in Redis — so a
    module whose tests each send dozens of requests as one persona pours them all into one
    window and is refused `rate_limited` partway through the run. A subject of the test's
    own keeps the readable token and makes each test's students the new accounts they are.
    """
    identity.issue(token, email=f"{token}@example.edu.jo", subject=f"{token}-{uuid.uuid4().hex}")
    response = await api.get("/v1/me", headers=bearer(token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return uuid.UUID(response.json()["id"])


async def open_thread(api: httpx2.AsyncClient, token: str) -> uuid.UUID:
    created = await api.post("/v1/threads", headers=bearer(token))
    assert created.status_code == status.HTTP_201_CREATED, created.text
    return uuid.UUID(created.json()["id"])
