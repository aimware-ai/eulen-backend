"""§26.2's conversation routes, against the real application (§7, §26.3).

A complete turn end to end: persisted before the work (§7.2), streamed with every chunk
mirrored (§7.5), settled against real usage (§18.6), and readable afterwards as a thread.

**The stubbed provider is a transport, not a stub of the turn.** Admission, metering,
assembly, streaming and persistence are the real code — see this package's `conftest`.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select, update

from eulen.accounts.copy import MEMORY_FULL
from eulen.accounts.models import University, User
from eulen.accounts.reference import normalise
from eulen.accounts.subscriptions import Tier
from eulen.chat.models import Generation, GenerationStatus, Message, MessageRole
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime
from eulen.chat.streaming import EventKind, GenerationStream
from eulen.data.redis import RedisConnection
from eulen.memory import service as memory_service
from eulen.memory.models import MAX_FACT_LENGTH, MemoryStatus, UserMemory
from eulen.memory.runtime import MemoryRuntime
from tests.conftest import StubIdentityProvider, bearer, picked_studies, until_waiting_on_a_lock
from tests.eulen.chat.conftest import ANSWER, answering, failing, install

TOKEN = "chat-student"

UNVERIFIED_TOKEN = "chat-student-unverified"
"""A principal §6.2 permits to sign in and see the shell, and forbids from spending a credit."""

BUDGET = "budget"
"""The event §18.8's first obligation is met by on a turn's stream: its name on the wire, which
is what a client reads, rather than a symbol a rename could move."""

pytestmark = pytest.mark.usefixtures("answering_api")


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    # A subject of the test's own: §6.4's per-principal limiter counts in a one-minute Redis
    # window that outlives the test's database, so a module whose tests each send dozens of
    # requests as one persona pours them into a single window (`signed_in_fresh`).
    identity.issue(TOKEN, subject=f"{TOKEN}-{uuid.uuid4().hex}")
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


@pytest.fixture
async def unverified_student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    """An account that has signed in but not confirmed its address (§6.2)."""
    identity.issue(
        UNVERIFIED_TOKEN,
        subject=f"{UNVERIFIED_TOKEN}-{uuid.uuid4().hex}",
        email_verified=False,
    )
    response = await api.get("/v1/me", headers=bearer(UNVERIFIED_TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


async def _thread(api: httpx2.AsyncClient) -> str:
    response = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_201_CREATED
    thread_id: str = response.json()["id"]
    return thread_id


def _frames(body: str) -> list[tuple[str, str | None, dict[str, Any]]]:
    """An SSE body as `(event, id, data)` triples — `id` is `None` where none was sent."""
    import json

    frames: list[tuple[str, str | None, dict[str, Any]]] = []
    for block in body.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in fields:
            frames.append((fields["event"], fields.get("id"), json.loads(fields["data"])))
    return frames


def _events(body: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse an SSE body into (event, data) pairs."""
    return [(kind, payload) for kind, _, payload in _frames(body)]


async def _send(api: httpx2.AsyncClient, thread_id: str, content: str, **headers: str) -> str:
    response = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": content},
        headers={**bearer(TOKEN), **headers},
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.text


# ------------------------------------------------------------------------- a turn ---


async def test_a_turn_streams_an_answer(api: httpx2.AsyncClient, student: uuid.UUID) -> None:
    """The whole path: assembled, admitted, streamed, persisted."""
    thread_id = await _thread(api)

    events = _events(await _send(api, thread_id, "what is mitosis?"))
    kinds = [kind for kind, _ in events]

    assert EventKind.DELTA.value in kinds
    assert kinds[-1] == EventKind.DONE.value
    assert (
        "".join(payload["text"] for kind, payload in events if kind == EventKind.DELTA.value)
        == ANSWER
    )


async def test_usage_reaches_the_client_before_the_answer_is_declared_finished(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§9.3's ordering, surfacing on the client's own stream."""
    thread_id = await _thread(api)

    kinds = [kind for kind, _ in _events(await _send(api, thread_id, "hello"))]

    assert kinds.index(EventKind.USAGE.value) < kinds.index(EventKind.DONE.value)


async def test_a_turn_reports_the_budget_it_leaves_just_before_it_finishes(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Any
) -> None:
    """§18.8's first obligation: remaining budget in both windows is returned on every
    generation response, so the composer can say so before the wall rather than after it.

    In the shape `GET /v1/usage` answers with, and read after the turn has settled, so it
    already counts what this answer cost — the composer needs no second request to know."""
    await subscribe(student, Tier.PLUS)
    thread_id = await _thread(api)

    events = _events(await _send(api, thread_id, "what is mitosis?"))
    usage = (await api.get("/v1/usage", headers=bearer(TOKEN))).json()

    assert [kind for kind, _ in events][-2:] == [BUDGET, EventKind.DONE.value]
    budget = events[-2][1]
    assert budget.keys() == usage.keys()
    general = budget["general"]
    assert general.keys() == usage["general"].keys()
    assert isinstance(general["near"], bool), "the composer's signal updates during a turn"
    assert general["capacity_5h"] == usage["general"]["capacity_5h"]
    assert Decimal(general["remaining_5h"]) < Decimal(general["capacity_5h"]), "this turn counted"
    # Read a moment later, the route has refilled by that moment and spent nothing since.
    assert Decimal(general["remaining_5h"]) <= Decimal(usage["general"]["remaining_5h"])


async def test_a_turn_followed_after_its_buffer_expired_still_reports_the_budget(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    redis: RedisConnection,
    student: uuid.UUID,
    subscribe: Any,
) -> None:
    """A reattachment after the buffer is gone is told the outcome from the row (§7.5), and
    it is still a generation response: the budget comes first, then the end it was told
    live."""
    await subscribe(student, Tier.PLUS)
    thread_id = await _thread(api)
    await _send(api, thread_id, "what is mitosis?")
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        generation_id = (await session.execute(select(Generation.id))).scalar_one()
    await redis.client.delete(GenerationStream.key(str(generation_id)))

    followed = await api.get(f"/v1/generations/{generation_id}/stream", headers=bearer(TOKEN))

    assert [kind for kind, _ in _events(followed.text)] == [BUDGET, EventKind.DONE.value]


async def test_the_turn_is_persisted_before_the_answer_exists(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§7.2's durability ordering, asserted on what survived.

    The student's message and the `generations` row both exist, and the assistant message
    was created empty before the provider was called — which is why `content` is non-null
    rather than absent (§9.3).
    """
    thread_id = await _thread(api)
    await _send(api, thread_id, "what is mitosis?")

    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, ChatRuntime)
    async with runtime.database.session() as session:
        messages = (
            (
                await session.execute(
                    select(Message)
                    .where(Message.thread_id == uuid.UUID(thread_id))
                    .order_by(Message.sequence)
                )
            )
            .scalars()
            .all()
        )
        generations = (await session.execute(select(Generation))).scalars().all()

    assert [message.role for message in messages] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
    ]
    assert messages[0].content == "what is mitosis?"
    assert messages[1].content == ANSWER, "the assembled answer is written on completion"
    assert len(generations) == 1
    assert generations[0].status is GenerationStatus.COMPLETE
    assert generations[0].usage_output_tokens == 9
    assert generations[0].reservation_id is not None, "attributable for post-turn work"
    assert generations[0].estimated_input_tokens is not None, "§8.7's estimate is recorded"
    assert generations[0].context_hash is not None


async def test_a_reasoning_trace_streams_on_its_own_channel_and_is_stored(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """**[DECIDED — founder, 2026-08-26]** the client can render a thinking view."""
    install(api_app, answering(reasoning=["weighing ", "the question"]))
    thread_id = await _thread(api)

    events = _events(await _send(api, thread_id, "what is mitosis?"))

    # Fragments arriving within one write window are joined (`STREAM_BATCH_WINDOW`), so the
    # contract is the channel and its text, not how many pieces it came in.
    traces = [payload["text"] for kind, payload in events if kind == EventKind.REASONING.value]
    answer = [payload["text"] for kind, payload in events if kind == EventKind.DELTA.value]
    assert "".join(traces) == "weighing the question"
    assert "".join(answer) == ANSWER

    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        assistant = (
            (await session.execute(select(Message).where(Message.role == MessageRole.ASSISTANT)))
            .scalars()
            .one()
        )
    assert assistant.reasoning_content == "weighing the question"


async def test_the_thread_reads_back_with_its_branch_counts(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    thread_id = await _thread(api)
    await _send(api, thread_id, "what is mitosis?")

    response = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))

    body = response.json()
    assert [message["role"] for message in body["messages"]] == ["user", "assistant"]
    assert body["messages"][0]["branch_total"] == 1
    assert body["messages"][0]["branch_position"] == 1


# ------------------------------------------------------------------ diagrams (§16.4.1) ---

DIAGRAM_ANSWER = (
    "Here is how it flows.\n\n```mermaid\nflowchart TD\n  A[Prophase] --> B[Metaphase]\n```\n\n"
    "```mermaid\nflowchart TD\n  A --> B\n  click A callback\n```\n\n"
    '```chart\n{"kind": "bar", "categories": ["G1", "S"], '
    '"series": [{"name": "hours", "values": [11, 8]}]}\n```\n'
)


async def test_an_answers_diagrams_are_judged_before_it_is_declared_finished(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§16.4.1 for chat: a specification that fails validation is never drawn. The text has
    already streamed, so the judgment arrives on its own event — after the answer, before
    `done` — and the thread returns the same entries to a client that reads it later."""
    install(api_app, answering([DIAGRAM_ANSWER[:40], DIAGRAM_ANSWER[40:]]))
    thread_id = await _thread(api)

    events = _events(await _send(api, thread_id, "show me the cell cycle"))
    kinds = [kind for kind, _ in events]

    assert kinds[-3:] == [EventKind.DIAGRAMS.value, BUDGET, EventKind.DONE.value]
    streamed = events[-3][1]["diagrams"]
    assert [
        (entry["ordinal"], entry["format"], entry["status"], entry["reason"]) for entry in streamed
    ] == [
        (0, "mermaid", "valid", None),
        (1, "mermaid", "invalid", "disallowed_construct"),
        (2, "chart", "valid", None),
    ]
    # Judged, never drawn: a client asks for each valid block's pictures as it shows it.
    assert all(set(entry) == {"ordinal", "format", "status", "reason"} for entry in streamed)

    thread = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    user, assistant = thread["messages"]
    assert assistant["diagrams"] == streamed
    assert user["diagrams"] == []


async def test_an_answer_with_no_diagram_sends_no_diagram_event(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    thread_id = await _thread(api)

    kinds = [kind for kind, _ in _events(await _send(api, thread_id, "what is mitosis?"))]

    assert EventKind.DIAGRAMS.value not in kinds


# ------------------------------------------------------------------- §7.3's actions ---


async def test_editing_a_message_forks_and_answers_again(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Any
) -> None:
    """§7.3: the edit produces a new subtree, and the newest becomes the active path."""
    # A second turn, which Idle's one free session does not include (§32.110).
    await subscribe(student, Tier.PLUS)
    thread_id = await _thread(api)
    await _send(api, thread_id, "original question")

    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    original_id = detail["messages"][0]["id"]

    response = await api.patch(
        f"/v1/messages/{original_id}",
        json={"content": "edited question"},
        headers=bearer(TOKEN),
    )
    assert response.status_code == status.HTTP_200_OK

    after = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    assert after["messages"][0]["content"] == "edited question"
    assert after["messages"][0]["branch_total"] == 2, "both subtrees survive"


async def test_regenerating_asks_again_without_a_user_facing_setting(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Any
) -> None:
    """§7.3's alternative response: sampling varies, and nothing says so on the wire."""
    # A second turn, which Idle's one free session does not include (§32.110).
    await subscribe(student, Tier.PLUS)
    thread_id = await _thread(api)
    await _send(api, thread_id, "what is mitosis?")
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()

    response = await api.post(
        f"/v1/messages/{detail['messages'][0]['id']}/regenerate", headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_200_OK
    assert "temperature" not in response.text


async def test_an_assistant_message_cannot_be_edited(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Editing what Eulen said is not an operation the product has (§7.3)."""
    thread_id = await _thread(api)
    await _send(api, thread_id, "what is mitosis?")
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()

    response = await api.patch(
        f"/v1/messages/{detail['messages'][1]['id']}",
        json={"content": "rewritten"},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["error"]["code"] == "not_editable"


async def test_a_deleted_message_disappears_from_the_thread(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§7.4: hidden from the client view, retained in storage."""
    thread_id = await _thread(api)
    await _send(api, thread_id, "what is mitosis?")
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()

    deleted = await api.delete(f"/v1/messages/{detail['messages'][0]['id']}", headers=bearer(TOKEN))
    assert deleted.status_code == status.HTTP_204_NO_CONTENT

    after = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    assert all(message["content"] != "what is mitosis?" for message in after["messages"])


# ---------------------------------------------------- idempotency and reattachment ---


async def test_a_repeated_idempotency_key_does_not_open_a_second_turn(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§26.3: a retried `POST` reattaches rather than reserving again (§18.5)."""
    thread_id = await _thread(api)
    key = uuid.uuid4().hex

    await _send(api, thread_id, "what is mitosis?", **{"Idempotency-Key": key})
    await _send(api, thread_id, "what is mitosis?", **{"Idempotency-Key": key})

    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        generations = (await session.execute(select(Generation))).scalars().all()

    assert len(generations) == 1, "the retry reattached rather than opening a second turn"


async def test_a_dropped_connection_reattaches_to_the_generation(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§7.5: the stream is replayable by its own id."""
    thread_id = await _thread(api)
    await _send(api, thread_id, "what is mitosis?")

    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        generation = (await session.execute(select(Generation))).scalars().one()
        generation_id = generation.id

    response = await api.get(f"/v1/generations/{generation_id}/stream", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_200_OK
    replayed = _events(response.text)
    assert (
        "".join(payload["text"] for kind, payload in replayed if kind == EventKind.DELTA.value)
        == ANSWER
    )


async def test_a_reattachment_from_a_last_event_id_resumes_without_a_gap_or_a_repeat(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§7.5 across a cut connection: the second stream carries exactly what the first did not.

    Railway ends one SSE response after fifteen minutes of bytes while the turn keeps being
    generated, so a long answer reaches a student over more than one connection. What makes
    that lossless is the pair asserted here end to end over the real route: every frame
    carries the `id:` it was mirrored under, and a resume is *exclusive* of `Last-Event-ID`.
    Re-sending the chunk already seen would repeat a word of the answer; skipping the next
    would lose one — so both are asserted, not just the text.
    """
    chunks = ("Mitosis ", "is how ", "one cell ", "becomes two.")
    install(api_app, answering(chunks=chunks, pace=0.25))
    thread_id = await _thread(api)
    await _send(api, thread_id, "what is mitosis?")

    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        generation = (await session.execute(select(Generation))).scalars().one()
        generation_id = generation.id
    path = f"/v1/generations/{generation_id}/stream"

    whole = await api.get(path, headers=bearer(TOKEN))
    deltas = [
        (event_id, payload["text"])
        for kind, event_id, payload in _frames(whole.text)
        if kind == EventKind.DELTA.value
    ]
    assert [text for _, text in deltas] == list(chunks), "the stub streams one delta per chunk"
    assert all(event_id is not None for event_id, _ in deltas), (
        "a frame without an id cannot be resumed from, so the replay below would prove nothing"
    )
    cursor = deltas[1][0]

    resumed = await api.get(path, headers={**bearer(TOKEN), "Last-Event-ID": str(cursor)})

    assert resumed.status_code == status.HTTP_200_OK
    after = [
        (event_id, payload["text"])
        for kind, event_id, payload in _frames(resumed.text)
        if kind == EventKind.DELTA.value
    ]
    assert [event_id for event_id, _ in after] == [event_id for event_id, _ in deltas[2:]], (
        "the resume replays exactly the chunks this client had not seen"
    )
    assert "".join(text for _, text in deltas[:2]) + "".join(text for _, text in after) == ANSWER


@pytest.mark.parametrize(
    "last_event_id",
    ["abc", "undefined", "-1", "", "1-2-3", " 1-0", "18446744073709551616-0", "1-0x1"],
)
async def test_a_last_event_id_that_is_no_stream_id_is_ignored_and_stalls_nobody(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID, last_event_id: str
) -> None:
    """BLK-2: a header this server never sent is treated as absent — the whole answer — and the
    process's one shared reader survives it, so a follower after it still resumes exactly.

    Before, `abc`, `undefined` and `-1` crashed the reader every stream on the replica shared,
    and an id past 2^64-1 had Redis refuse the shared read forever: one request stalled every
    answer, thread and notification the process was serving."""
    install(api_app, answering(chunks=("Mitosis ", "is how ", "one cell ", "becomes two.")))
    thread_id = await _thread(api)
    await _send(api, thread_id, "what is mitosis?")
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        generation_id = (await session.execute(select(Generation))).scalars().one().id
    path = f"/v1/generations/{generation_id}/stream"

    async with asyncio.timeout(30):
        ignored = await api.get(path, headers={**bearer(TOKEN), "Last-Event-ID": last_event_id})
        whole = await api.get(path, headers=bearer(TOKEN))
        deltas = [
            (event_id, payload["text"])
            for kind, event_id, payload in _frames(whole.text)
            if kind == EventKind.DELTA.value
        ]
        resumed = await api.get(path, headers={**bearer(TOKEN), "Last-Event-ID": str(deltas[0][0])})

    assert ignored.status_code == status.HTTP_200_OK
    assert _frames(ignored.text) == _frames(whole.text), "ignored, exactly as if never sent"
    assert resumed.status_code == status.HTTP_200_OK
    assert [
        payload["text"]
        for kind, _, payload in _frames(resumed.text)
        if kind == EventKind.DELTA.value
    ] == [text for _, text in deltas[1:]], "the shared reader still serves a real resume"


async def test_the_notification_stream_ignores_a_last_event_id_it_never_sent(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """BLK-2 on `GET /v1/events`: a malformed header replays everything queued, as no header
    does, rather than ending the stream or stalling the reader."""
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    from eulen.chat import streaming

    await runtime.notifications.publish(str(student), streaming.done(message_id="task-1"))

    async with asyncio.timeout(30):
        response = await api.get(
            "/v1/events", headers={**bearer(TOKEN), "Last-Event-ID": "undefined"}
        )

    assert response.status_code == status.HTTP_200_OK
    assert [payload["message_id"] for _, payload in _events(response.text)] == ["task-1"]


async def test_another_students_generation_is_not_reattachable(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider, student: uuid.UUID
) -> None:
    """§32.21: the tenant filter is the whole authorization on this route."""
    thread_id = await _thread(api)
    await _send(api, thread_id, "what is mitosis?")
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        generation = (await session.execute(select(Generation))).scalars().one()

    identity.issue("intruder", subject=f"other-{uuid.uuid4().hex}")
    response = await api.get(f"/v1/generations/{generation.id}/stream", headers=bearer("intruder"))

    assert response.status_code == status.HTTP_404_NOT_FOUND


# ------------------------------------------------------------------- failure paths ---


async def test_a_provider_failure_is_reported_and_charges_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§20.5: an honest, typed failure, with the reservation released."""
    install(api_app, failing())
    thread_id = await _thread(api)

    events = _events(await _send(api, thread_id, "what is mitosis?"))

    kinds = [kind for kind, _ in events]
    assert kinds[-1] == EventKind.ERROR.value
    assert events[-1][1]["code"] == "provider_unavailable"
    # A failed turn is still a generation response, and its budget is what it left: all of it.
    assert kinds[-2] == BUDGET
    # Nothing was said, so the thread shows the question and no blank answer beneath it.
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    assert [message["content"] for message in detail["messages"]] == ["what is mitosis?"]

    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        generation = (await session.execute(select(Generation))).scalars().one()
    assert generation.status is GenerationStatus.FAILED
    # §26.3's typed vocabulary, and the same code the client was told two lines above.
    # A Python class name here would disclose an internal wherever the column is ever
    # surfaced (§21.2), and would change meaning under an ordinary rename (§25.3).
    assert generation.error_code == "provider_unavailable"


async def test_a_thread_that_is_not_yours_is_not_found(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, student: uuid.UUID
) -> None:
    """One code for "not yours" and "does not exist" (§21.2)."""
    thread_id = await _thread(api)
    identity.issue("intruder", subject=f"other-{uuid.uuid4().hex}")

    response = await api.get(f"/v1/threads/{thread_id}", headers=bearer("intruder"))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["error"]["code"] == "not_found"


async def test_an_empty_turn_is_refused_before_anything_is_reserved(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Whitespace is a validation error, not a turn that reserves credits and asks nothing."""
    thread_id = await _thread(api)

    response = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": "   "}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# ------------------------------------------------------------------------ threads ---


async def test_a_thread_can_be_renamed_and_archived(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """`DELETE` archives rather than deletes — §4.6 has no purge anywhere."""
    thread_id = await _thread(api)

    renamed = await api.patch(
        f"/v1/threads/{thread_id}", json={"title": "Mitosis revision"}, headers=bearer(TOKEN)
    )
    assert renamed.json()["title"] == "Mitosis revision"

    archived = await api.delete(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    assert archived.status_code == status.HTTP_204_NO_CONTENT

    detail = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    assert detail.json()["thread"]["archived_at"] is not None, "retained, not removed"


async def test_a_renamed_title_is_stored_as_one_line_of_plain_text(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """A student's own title is normalised as a generated one is (`titles.safe`): in a shared
    thread it renders for everybody, so a bidi override typed into a rename would reorder what
    the other participants read. The response returns exactly what was stored."""
    thread_id = await _thread(api)

    renamed = await api.patch(
        f"/v1/threads/{thread_id}",
        json={"title": "Mitosis\u202e revision\nnotes"},
        headers=bearer(TOKEN),
    )

    assert renamed.status_code == status.HTTP_200_OK
    assert renamed.json()["title"] == "Mitosis revision notes"
    detail = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    assert detail.json()["thread"]["title"] == "Mitosis revision notes"


async def test_a_rename_with_nothing_visible_in_it_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Not stored blank: a thread shown untitled while recording that its owner named it."""
    thread_id = await _thread(api)

    refused = await api.patch(
        f"/v1/threads/{thread_id}", json={"title": "\u202e\u200b"}, headers=bearer(TOKEN)
    )

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_the_thread_list_is_cursor_paginated(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    for _ in range(3):
        await _thread(api)

    page = await api.get("/v1/threads?limit=2", headers=bearer(TOKEN))

    body = page.json()
    assert len(body["threads"]) == 2
    assert body["next_cursor"] is not None


async def test_an_archived_thread_leaves_the_list_and_pagination_skips_it(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """`DELETE` hides a thread from the student's list — on every page, not only the first —
    while it stays readable by id, as `test_a_thread_can_be_renamed_and_archived` proves."""
    oldest, older, newer, newest = [await _thread(api) for _ in range(4)]
    archived = await api.delete(f"/v1/threads/{newer}", headers=bearer(TOKEN))
    assert archived.status_code == status.HTTP_204_NO_CONTENT

    first = (await api.get("/v1/threads?limit=2", headers=bearer(TOKEN))).json()
    second = (
        await api.get(
            "/v1/threads",
            params={"limit": 2, "cursor": first["next_cursor"]},
            headers=bearer(TOKEN),
        )
    ).json()

    assert [thread["id"] for thread in first["threads"]] == [newest, older]
    assert [thread["id"] for thread in second["threads"]] == [oldest]
    assert second["next_cursor"] is None
    assert (await api.get(f"/v1/threads/{newer}", headers=bearer(TOKEN))).status_code == (
        status.HTTP_200_OK
    )


# ------------------------------------------------------------- the memory panel ---


async def test_the_memory_panel_is_direct_crud(api: httpx2.AsyncClient, student: uuid.UUID) -> None:
    """§11.4, and §4.6's hard delete for a student's own button."""
    created = await api.post(
        "/v1/memories", json={"content": "I prefer worked examples"}, headers=bearer(TOKEN)
    )
    assert created.status_code == status.HTTP_201_CREATED
    memory_id = created.json()["id"]
    assert created.json()["category"] == "preference"

    listed = await api.get("/v1/memories", headers=bearer(TOKEN))
    assert [row["content"] for row in listed.json()["memories"]] == ["I prefer worked examples"]
    # How many facts the student may hold, so the panel can say it is full before refusing one.
    assert listed.json()["limit"] == memory_service.PER_USER_CEILING

    edited = await api.patch(
        f"/v1/memories/{memory_id}", json={"content": "I prefer diagrams"}, headers=bearer(TOKEN)
    )
    assert edited.json()["content"] == "I prefer diagrams"

    removed = await api.delete(f"/v1/memories/{memory_id}", headers=bearer(TOKEN))
    assert removed.status_code == status.HTTP_204_NO_CONTENT
    assert (await api.get("/v1/memories", headers=bearer(TOKEN))).json()["memories"] == []


@pytest.mark.parametrize("tier", [None, Tier.PLUS], ids=["idle", "plus"])
async def test_an_unverified_account_writes_facts_without_buying_a_vector(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    subscribe: Any,
    unverified_student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    tier: Tier | None,
) -> None:
    """§6.2: the write is free and stays available; the embedding it would otherwise queue is
    a paid operation and is not dispatched. The fact remains rankable on its other two arms
    (§11.6), which is the same degradation `library_router`'s pin applies. Both an Idle
    account and a paying one that has not confirmed its address are held to it."""
    if tier is not None:
        await subscribe(unverified_student, tier)
    dispatched: list[uuid.UUID] = []

    async def record(memory_id: uuid.UUID) -> None:
        dispatched.append(memory_id)

    monkeypatch.setattr(api_app.state, "memory", MemoryRuntime(dispatch_embedding=record))

    created = await api.post(
        "/v1/memories",
        json={"content": "I prefer worked examples"},
        headers=bearer(UNVERIFIED_TOKEN),
    )
    assert created.status_code == status.HTTP_201_CREATED
    edited = await api.patch(
        f"/v1/memories/{created.json()['id']}",
        json={"content": "I prefer diagrams"},
        headers=bearer(UNVERIFIED_TOKEN),
    )

    assert edited.status_code == status.HTTP_200_OK
    assert dispatched == []


async def test_a_verified_account_still_dispatches_the_embedding(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control: the gate is about verification, not about disabling the vector."""
    dispatched: list[uuid.UUID] = []

    async def record(memory_id: uuid.UUID) -> None:
        dispatched.append(memory_id)

    monkeypatch.setattr(api_app.state, "memory", MemoryRuntime(dispatch_embedding=record))

    created = await api.post(
        "/v1/memories", json={"content": "I prefer worked examples"}, headers=bearer(TOKEN)
    )

    assert created.status_code == status.HTTP_201_CREATED
    assert dispatched == [uuid.UUID(created.json()["id"])]


async def test_a_panel_edit_waits_for_the_judge_and_does_not_find_a_fact_it_retired(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """The route reads and locks the fact in the session that changes it, so an edit arriving
    while the judge holds the fact waits and then sees it as the judge left it. Retired, it is on
    no panel and in no answer: the edit is refused as a deleted fact's is, and changes nothing."""
    created = await api.post(
        "/v1/memories", json={"content": "I prefer worked examples"}, headers=bearer(TOKEN)
    )
    memory_id = uuid.UUID(created.json()["id"])
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, ChatRuntime)

    async with runtime.database.session() as session:
        held = await memory_service.locked(session, student, memory_id)
        assert held is not None
        await memory_service.supersede(session, held)
        edit = asyncio.create_task(
            api.patch(
                f"/v1/memories/{memory_id}",
                json={"content": "I prefer diagrams"},
                headers=bearer(TOKEN),
            )
        )
        await until_waiting_on_a_lock(runtime.database)

    assert (await edit).status_code == status.HTTP_404_NOT_FOUND
    async with runtime.database.session() as session:
        stored = await session.get(UserMemory, memory_id)
        assert stored is not None
        assert (stored.content, stored.status) == (
            "I prefer worked examples",
            MemoryStatus.SUPERSEDED,
        )


async def test_a_panel_delete_of_a_fact_already_gone_is_not_found_and_inserts_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    created = await api.post("/v1/memories", json={"content": "private"}, headers=bearer(TOKEN))
    memory_id = created.json()["id"]
    assert (
        await api.delete(f"/v1/memories/{memory_id}", headers=bearer(TOKEN))
    ).status_code == status.HTTP_204_NO_CONTENT

    edited = await api.patch(
        f"/v1/memories/{memory_id}", json={"content": "back again"}, headers=bearer(TOKEN)
    )
    removed = await api.delete(f"/v1/memories/{memory_id}", headers=bearer(TOKEN))

    assert edited.status_code == status.HTTP_404_NOT_FOUND
    assert removed.status_code == status.HTTP_404_NOT_FOUND
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        assert await session.get(UserMemory, uuid.UUID(memory_id)) is None


async def test_a_client_cannot_file_a_memory_as_safety_sensitive(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§8.5: `category` is the precedence field, so a client may not set it."""
    response = await api.post(
        "/v1/memories",
        json={"content": "x", "category": "safety_sensitive"},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_another_students_memory_is_not_reachable(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, student: uuid.UUID
) -> None:
    created = await api.post("/v1/memories", json={"content": "private"}, headers=bearer(TOKEN))
    identity.issue("intruder", subject=f"other-{uuid.uuid4().hex}")

    response = await api.delete(f"/v1/memories/{created.json()['id']}", headers=bearer("intruder"))

    assert response.status_code == status.HTTP_404_NOT_FOUND


# ------------------------------- the memory panel and the context it follows (§11.7) ---


async def _profile(
    api: httpx2.AsyncClient, app: FastAPI, university: str, major: str | None = None
) -> None:
    """Picks the student's university (and major) from the catalogue, as they would."""
    body = await picked_studies(app, university, major)
    response = await api.patch("/v1/me/profile", json=body, headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK, response.text


async def _typed_before_the_catalogue(app: FastAPI, student: uuid.UUID, university: str) -> None:
    """The student's university as a name they typed before the catalogue existed: an uncurated
    row with no Arabic form, which no profile edit can make any more but an older account holds."""
    runtime = getattr(app.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        typed = University(match_key=normalise(university), canonical_name_en=university)
        session.add(typed)
        await session.flush()
        await session.execute(update(User).where(User.id == student).values(university_id=typed.id))


async def _panel(api: httpx2.AsyncClient) -> dict[str, dict[str, Any]]:
    listed = await api.get("/v1/memories", headers=bearer(TOKEN))
    assert listed.status_code == status.HTTP_200_OK
    return {row["content"]: row for row in listed.json()["memories"]}


async def test_a_fact_written_for_the_students_university_is_set_aside_when_they_move(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§11.7 from the student's side: nothing they wrote is lost or rewritten, the panel says
    which facts Eulen is not using and why, and moving back is enough to bring them back."""
    await _profile(api, api_app, "JUST")
    created = await api.post(
        "/v1/memories",
        json={"content": "The library closes at ten", "depends_on": "university"},
        headers=bearer(TOKEN),
    )
    assert created.status_code == status.HTTP_201_CREATED
    assert created.json()["depends_on"] == "university"
    assert created.json()["university"] == "JUST"
    assert created.json()["major"] is None
    assert created.json()["applies_now"] is True

    await _profile(api, api_app, "Yarmouk University")
    moved = (await _panel(api))["The library closes at ten"]
    assert moved["applies_now"] is False, "held, and not applied"
    assert moved["university"] == "JUST", "and it says what it depends on"

    await _profile(api, api_app, "JUST")
    assert (await _panel(api))["The library closes at ten"]["applies_now"] is True


async def test_the_panel_names_the_language_of_the_names_it_holds_and_nothing_else(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """A fact's words are the student's as written; the only text the panel resolves into a
    language is the name of what a fact depends on (`Content-Language`). A name typed before the
    catalogue has no Arabic form, so even an Arabic reader is given, and told, English."""
    plain = await api.post(
        "/v1/memories", json={"content": "I prefer worked examples"}, headers=bearer(TOKEN)
    )
    assert "content-language" not in plain.headers
    listed = await api.get("/v1/memories", headers=bearer(TOKEN))
    assert "content-language" not in listed.headers

    await _typed_before_the_catalogue(api_app, student, "JUST")
    tied = await api.post(
        "/v1/memories",
        json={"content": "The library closes at ten", "depends_on": "university"},
        headers=bearer(TOKEN),
    )
    assert tied.headers["content-language"] == "en"

    await api.patch("/v1/me/preferences", json={"preferred_language": "ar"}, headers=bearer(TOKEN))
    listed = await api.get("/v1/memories", headers=bearer(TOKEN))
    assert {row["university"] for row in listed.json()["memories"]} == {None, "JUST"}
    assert listed.headers["content-language"] == "en"


async def test_a_fact_that_depends_on_nothing_applies_wherever_the_student_is(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    created = await api.post(
        "/v1/memories", json={"content": "I live in Irbid"}, headers=bearer(TOKEN)
    )
    assert created.json()["depends_on"] == "general"

    await _profile(api, api_app, "Yarmouk University", "Physics")

    assert (await _panel(api))["I live in Irbid"]["applies_now"] is True


async def test_a_students_fact_naming_where_they_study_is_tied_there_unless_they_say_otherwise(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """B6 D11: left unstated, a fact whose words name the university the student is at
    depends on it, and retires with it when they move; a stated dependency is final."""
    await _profile(api, api_app, "Yarmouk University")
    unstated = await api.post(
        "/v1/memories",
        json={"content": "The library at Yarmouk University closes at ten"},
        headers=bearer(TOKEN),
    )
    stated = await api.post(
        "/v1/memories",
        json={"content": "I chose Yarmouk University for its scholarship", "depends_on": "general"},
        headers=bearer(TOKEN),
    )
    edited = await api.post(
        "/v1/memories", json={"content": "I am in a robotics club"}, headers=bearer(TOKEN)
    )
    renamed = await api.patch(
        f"/v1/memories/{edited.json()['id']}",
        json={"content": "I am in the robotics club at Yarmouk University"},
        headers=bearer(TOKEN),
    )

    assert unstated.json()["depends_on"] == "university"
    assert stated.json()["depends_on"] == "general"
    assert edited.json()["depends_on"] == "general"
    assert renamed.json()["depends_on"] == "university"

    await _profile(api, api_app, "Hashemite University")
    panel = await _panel(api)
    assert panel["The library at Yarmouk University closes at ten"]["applies_now"] is False
    assert panel["I am in the robotics club at Yarmouk University"]["applies_now"] is False
    assert panel["I chose Yarmouk University for its scholarship"]["applies_now"] is True


async def test_a_fact_cannot_depend_on_a_university_the_profile_does_not_name(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Filed anyway, it would claim to depend on something while depending on nothing, and
    be applied to every answer. Refused with the request-shape error, and nothing stored."""
    response = await api.post(
        "/v1/memories",
        json={"content": "The library closes at ten", "depends_on": "university"},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json()["error"]["code"] == "invalid_scope"
    assert await _panel(api) == {}


async def test_a_fact_can_only_depend_on_a_word_that_exists(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    response = await api.post(
        "/v1/memories",
        json={"content": "x", "depends_on": "campus"},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_a_fact_set_aside_by_a_move_can_be_brought_back_or_re_tied(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """The student's remedy for a fact that is still true of them: say so, from the panel.
    `general` frees it from the context it was learned in; naming the university re-ties it
    to the one they are at now."""
    await _profile(api, api_app, "JUST")
    freed = await api.post(
        "/v1/memories",
        json={"content": "I study best at night", "depends_on": "university"},
        headers=bearer(TOKEN),
    )
    retied = await api.post(
        "/v1/memories",
        json={"content": "Office hours are on Sundays", "depends_on": "university"},
        headers=bearer(TOKEN),
    )
    await _profile(api, api_app, "Yarmouk University")
    assert (await _panel(api))["I study best at night"]["applies_now"] is False

    brought_back = await api.patch(
        f"/v1/memories/{freed.json()['id']}",
        json={"depends_on": "general"},
        headers=bearer(TOKEN),
    )
    moved_with_them = await api.patch(
        f"/v1/memories/{retied.json()['id']}",
        json={"depends_on": "university"},
        headers=bearer(TOKEN),
    )

    assert brought_back.json()["depends_on"] == "general"
    assert brought_back.json()["university"] is None
    assert brought_back.json()["applies_now"] is True
    assert brought_back.json()["content"] == "I study best at night", "the words are untouched"
    assert moved_with_them.json()["university"] == "Yarmouk University"
    assert moved_with_them.json()["applies_now"] is True


async def test_a_fact_set_aside_by_a_move_can_still_be_deleted(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§4.6: a real delete, for a fact that is not being applied as much as for one that is.
    A stored fact the student could not reach would not be theirs."""
    await _profile(api, api_app, "JUST")
    created = await api.post(
        "/v1/memories",
        json={"content": "The library closes at ten", "depends_on": "university"},
        headers=bearer(TOKEN),
    )
    await _profile(api, api_app, "Yarmouk University")

    removed = await api.delete(f"/v1/memories/{created.json()['id']}", headers=bearer(TOKEN))

    assert removed.status_code == status.HTTP_204_NO_CONTENT
    assert await _panel(api) == {}


async def test_an_edit_must_change_something(api: httpx2.AsyncClient, student: uuid.UUID) -> None:
    created = await api.post("/v1/memories", json={"content": "x"}, headers=bearer(TOKEN))

    response = await api.patch(
        f"/v1/memories/{created.json()['id']}", json={}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_re_tying_a_fact_to_a_context_the_profile_lacks_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    created = await api.post("/v1/memories", json={"content": "x"}, headers=bearer(TOKEN))

    response = await api.patch(
        f"/v1/memories/{created.json()['id']}",
        json={"depends_on": "major"},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert (await _panel(api))["x"]["depends_on"] == "general", "and nothing changed"


# --------------------------------------------- the memory ceiling, from the panel ---


async def test_an_entry_past_the_ceiling_is_refused_and_the_student_can_make_room(
    api: httpx2.AsyncClient, student: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§11.5, §32.77: the student asked for this fact, so it is refused rather than paid for
    by quietly giving up another. The refusal carries the numbers and the one remedy they
    control, and deleting a fact is enough to try again — no allowance is carried over."""
    monkeypatch.setattr(memory_service, "PER_USER_CEILING", 2)
    created = {}
    for content in ("first", "second"):
        response = await api.post("/v1/memories", json={"content": content}, headers=bearer(TOKEN))
        assert response.status_code == status.HTTP_201_CREATED
        created[content] = response.json()["id"]

    refused = await api.post("/v1/memories", json={"content": "third"}, headers=bearer(TOKEN))

    assert refused.status_code == status.HTTP_409_CONFLICT
    error = refused.json()["error"]
    assert error["code"] == "memory_full"
    assert error["details"] == {"limit": 2, "stored": 2}
    assert error["message"] == MEMORY_FULL.en
    assert set(await _panel(api)) == {"first", "second"}, "nothing was written or given up"

    removed = await api.delete(f"/v1/memories/{created['first']}", headers=bearer(TOKEN))
    assert removed.status_code == status.HTTP_204_NO_CONTENT
    retried = await api.post("/v1/memories", json={"content": "third"}, headers=bearer(TOKEN))
    assert retried.status_code == status.HTTP_201_CREATED
    assert set(await _panel(api)) == {"second", "third"}


async def test_the_ceiling_refusal_is_in_the_students_language(
    api: httpx2.AsyncClient, student: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§22.1: no English-only error path, including this one."""
    monkeypatch.setattr(memory_service, "PER_USER_CEILING", 1)
    await api.post("/v1/memories", json={"content": "first"}, headers=bearer(TOKEN))
    await api.patch("/v1/me/preferences", json={"preferred_language": "ar"}, headers=bearer(TOKEN))

    refused = await api.post("/v1/memories", json={"content": "second"}, headers=bearer(TOKEN))

    assert refused.status_code == status.HTTP_409_CONFLICT
    assert refused.json()["error"]["message"] == MEMORY_FULL.ar


async def test_editing_a_fact_never_meets_the_ceiling(
    api: httpx2.AsyncClient, student: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit changes a row, it does not add one: a full store is still fully editable."""
    monkeypatch.setattr(memory_service, "PER_USER_CEILING", 1)
    created = await api.post("/v1/memories", json={"content": "first"}, headers=bearer(TOKEN))

    edited = await api.patch(
        f"/v1/memories/{created.json()['id']}",
        json={"content": "first, corrected"},
        headers=bearer(TOKEN),
    )

    assert edited.status_code == status.HTTP_200_OK
    assert edited.json()["content"] == "first, corrected"


async def test_a_fact_longer_than_the_bound_is_refused_before_it_is_stored(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    response = await api.post(
        "/v1/memories", json={"content": "x" * (MAX_FACT_LENGTH + 1)}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert await _panel(api) == {}


# ------------------------------------------------------------------------ events ---


async def test_the_notification_stream_is_authenticated_and_per_student(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§7.5's single `GET /v1/events` channel (§32.27).

    Phase 6 ships the channel; the notifications arrive with the phases that produce
    them. What is assertable now is that it exists, authenticates, and delivers what was
    published for *this* student.
    """
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    from eulen.chat import streaming

    await runtime.notifications.publish(str(student), streaming.done(message_id="task-1"))

    response = await api.get("/v1/events", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_200_OK
    assert response.headers["content-type"].startswith("text/event-stream")
    assert [payload["message_id"] for _, payload in _events(response.text)] == ["task-1"]


async def test_the_notification_stream_follows_live_and_ends_on_a_terminal_event(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The channel is followed, not replayed and closed.

    What the route returned was everything recorded so far, and then it ended — so a student
    learned of a notification raised while their page was open on their client's next reconnect
    rather than when it happened. The
    three facts here are that the response is still open while nothing has ended it, that the
    quiet stretches carry a keep-alive comment through a proxy that would otherwise close the
    connection, and that an event published *after* it opened arrives on it.
    """
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    from eulen.chat import streaming

    monkeypatch.setattr(streaming, "KEEP_ALIVE_SECONDS", 0.05)
    # Waited for rather than slept past: the keep-alive clock starts only once the route has
    # authenticated and is following the channel, which on a loaded runner can take longer
    # than any fixed sleep allowed for (CI run 39810914886).
    original = runtime.hub.follow
    followed = asyncio.Event()

    async def observed(key: str, *, after: str | None) -> AsyncGenerator[Any]:
        followed.set()
        async for event in original(key, after=after):
            yield event

    monkeypatch.setattr(runtime.hub, "follow", observed)
    following = asyncio.create_task(api.get("/v1/events", headers=bearer(TOKEN)))
    await asyncio.wait_for(followed.wait(), timeout=10)
    await asyncio.sleep(streaming.KEEP_ALIVE_SECONDS * 4)
    assert not following.done(), "the stream ended before anything had happened on it"

    await runtime.notifications.publish(
        str(student),
        streaming.notification_event(
            notification_id="notice-1", category="council_ready", payload={}
        ),
    )
    await runtime.notifications.publish(str(student), streaming.done(message_id="task-1"))

    response = await following

    assert response.text.startswith(":")  # at least one keep-alive comment came first
    assert [kind for kind, _ in _events(response.text) if kind] == [
        streaming.EventKind.NOTIFICATION.value,
        streaming.EventKind.DONE.value,
    ]
