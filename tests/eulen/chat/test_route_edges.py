"""The route paths a happy-path turn never reaches (§7.5, §8.4, §21.2, §26.2, §26.3).

Three groups, and each is a rule the product would break quietly rather than loudly:

- **Cancellation** (§26.2) — idempotent, and it never resurrects a generation that already
  finished. A cancel arriving after the answer did has nothing to do; it is not an error.
- **The context refusal** (§8.4 priority 1) — when region A plus the current turn will not
  fit, the turn is *refused*. §8.4 makes region A non-evictable, so the alternative to a
  refusal is a silently truncated safety layer, which is the one outcome the priority
  order exists to prevent. Nothing is charged: assembly runs before admission.
- **Not-found and not-editable** (§21.2, §7.3) — `404` for both "not yours" and "does not
  exist", because a `403` confirms the resource exists, which is exactly what a caller
  enumerating ids is trying to learn.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any, cast

import httpx2
import pytest
from arq import ArqRedis
from fastapi import FastAPI, status
from sqlalchemy import func, select

from eulen.accounts.metering import CreditLedgerEntry
from eulen.chat.models import Generation, GenerationStatus, MessageRole
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime
from eulen.chat.turn import TurnRunner
from eulen.worker import JobQueue
from tests.conftest import StubIdentityProvider, bearer, unreachable_broker
from tests.eulen.chat.conftest import answering, install

TOKEN = "edges-student"

pytestmark = pytest.mark.usefixtures("api_app")


async def _sign_in(api: httpx2.AsyncClient, identity: StubIdentityProvider, token: str) -> None:
    identity.issue(token)
    assert (await api.get("/v1/me", headers=bearer(token))).status_code == status.HTTP_200_OK


async def _thread(api: httpx2.AsyncClient) -> str:
    opened = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert opened.status_code == status.HTTP_201_CREATED
    return str(opened.json()["id"])


async def _turn(api: httpx2.AsyncClient, thread_id: str, content: str = "what is mitosis?") -> None:
    sent = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": content}, headers=bearer(TOKEN)
    )
    assert sent.status_code == status.HTTP_200_OK, sent.text


@pytest.fixture
async def student(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> ChatRuntime:
    runtime = install(api_app, answering())
    await _sign_in(api, identity, TOKEN)
    return runtime


# -------------------------------------------------------------------- cancellation ---


async def test_a_generation_can_be_cancelled(api: httpx2.AsyncClient, student: ChatRuntime) -> None:
    """§26.2's cancel, over a generation that has already completed here.

    The status is left alone rather than moved to `cancelled`: the answer exists and the
    student has read it, so recording it as cancelled would make the record disagree with
    what happened.
    """
    thread_id = await _thread(api)
    await _turn(api, thread_id)

    async with student.database.session() as session:
        generation_id = (await session.execute(select(Generation.id))).scalars().one()

    response = await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["status"] == GenerationStatus.COMPLETE.value


async def test_cancelling_a_generation_in_flight_records_it(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    """A generation still queued moves to `cancelled` — the case the route exists for."""
    thread_id = await _thread(api)
    await _turn(api, thread_id)

    async with student.database.session() as session:
        generation = (await session.execute(select(Generation))).scalars().one()
        generation.status = GenerationStatus.QUEUED
        await session.flush()
        generation_id = generation.id

    response = await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["status"] == GenerationStatus.CANCELLED.value


async def test_cancelling_twice_is_the_same_request_not_a_second_decision(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    """Idempotent, on the same reasoning archiving a thread is: a retry over a dropped
    connection is the same request, and a second `409` would make a client guess."""
    thread_id = await _thread(api)
    await _turn(api, thread_id)

    async with student.database.session() as session:
        generation = (await session.execute(select(Generation))).scalars().one()
        generation.status = GenerationStatus.QUEUED
        await session.flush()
        generation_id = generation.id

    first = await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(TOKEN))
    second = await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(TOKEN))

    assert (first.status_code, second.status_code) == (status.HTTP_200_OK, status.HTTP_200_OK)
    assert second.json()["status"] == GenerationStatus.CANCELLED.value


async def test_another_students_generation_is_not_cancellable(
    api: httpx2.AsyncClient, student: ChatRuntime, identity: StubIdentityProvider
) -> None:
    """§21.2: `404`, not `403`. Confirming it exists is the disclosure."""
    thread_id = await _thread(api)
    await _turn(api, thread_id)
    async with student.database.session() as session:
        generation_id = (await session.execute(select(Generation.id))).scalars().one()

    await _sign_in(api, identity, "cancel-intruder")
    response = await api.post(
        f"/v1/generations/{generation_id}/cancel", headers=bearer("cancel-intruder")
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


# ------------------------------------------------------------ the context refusal ---


def _cramped(runtime: ChatRuntime) -> ChatRuntime:
    """The same runtime with a budget region A alone cannot fit (§9.8: roughly 420)."""
    return replace(
        runtime,
        runner=TurnRunner(
            database=runtime.database,
            metered=runtime.metered,
            stream=runtime.stream,
            knowledge=runtime.knowledge,
            context_budget=32,
            attachment_byte_budget=65_536,
            embed=None,
        ),
    )


async def test_a_turn_that_cannot_fit_is_refused_rather_than_truncated(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """§8.4 priority 1, and the reason it is priority 1.

    Region A is never evictable, so a budget too small to hold it has no truncation that
    would still be safe — the standing instructions include §21.3's trust-separation
    clause, and dropping them to make room is the failure this refusal prevents. `413`
    rather than `400`: the request is well-formed and its size is the problem.
    """
    thread_id = await _thread(api)
    setattr(api_app.state, STATE_ATTRIBUTE, _cramped(student))

    response = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": "hello"}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
    assert response.json()["error"]["code"] == "context_too_large"


async def test_a_refused_turn_reserves_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """Assembly runs before admission (§20.2), so the refusal costs the student nothing.

    The `generations` row *does* exist — §7.2 persists the turn before any expensive work,
    and assembly is not the expensive work. What must be absent is the reservation: no
    credit was taken, so there is none to release and nothing to refund.
    """
    thread_id = await _thread(api)
    setattr(api_app.state, STATE_ATTRIBUTE, _cramped(student))

    await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": "hello"}, headers=bearer(TOKEN)
    )

    async with student.database.session() as session:
        generation = (await session.execute(select(Generation))).scalars().one()
        assert generation.reservation_id is None
        assert await session.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 0


async def test_a_refused_turn_ends_in_a_terminal_state(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """A refusal is recorded as a failure, never left `queued`.

    A generation stuck in `queued` is one a client can reattach to and wait on forever —
    a spinner with no end, which `EULEN_COMPETITIVE_LANDSCAPE.md` records as the sharpest
    complaint in this category and §6 of `CLAUDE.md` makes a standing rule against.
    """
    thread_id = await _thread(api)
    setattr(api_app.state, STATE_ATTRIBUTE, _cramped(student))

    await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": "hello"}, headers=bearer(TOKEN)
    )

    async with student.database.session() as session:
        generation = (await session.execute(select(Generation))).scalars().one()
        assert generation.status is GenerationStatus.FAILED
        assert generation.error_code == "context_too_large"


async def test_a_refused_turn_leaves_no_empty_answer_in_the_thread(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """§7.2's ordering creates the assistant message before assembly can refuse, so the
    refusal has to withdraw it — an answer that rendered blank would be a turn that looks
    answered and is not."""
    thread_id = await _thread(api)
    setattr(api_app.state, STATE_ATTRIBUTE, _cramped(student))

    await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": "hello"}, headers=bearer(TOKEN)
    )

    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()

    assert [message["role"] for message in detail["messages"]] == [MessageRole.USER.value]


async def test_a_refused_turn_keeps_the_students_own_words(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """The retry, and the reason the student's message is the one row kept.

    §7.3's edit forks the thread and answers again, so a student whose paste was refused
    trims that message in place rather than pasting it a second time. The recovery is a
    mechanic the product already has — no new surface, and nothing of theirs discarded.
    """
    thread_id = await _thread(api)
    setattr(api_app.state, STATE_ATTRIBUTE, _cramped(student))
    await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "an oversized paste"},
        headers=bearer(TOKEN),
    )

    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    assert detail["messages"][0]["content"] == "an oversized paste"

    # Restored to a workable budget, the edit answers — which is the retry.
    setattr(api_app.state, STATE_ATTRIBUTE, student)
    edited = await api.patch(
        f"/v1/messages/{detail['messages'][0]['id']}",
        json={"content": "trimmed"},
        headers=bearer(TOKEN),
    )

    assert edited.status_code == status.HTTP_200_OK
    assert "Mitosis" in edited.text


# ---------------------------------------------------------------- the post-turn hop ---


async def test_a_completed_turn_enqueues_its_memory_its_title_and_its_activity_roll(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """§11.3, §18.3 and §17.2's work, dispatched after the stream closes rather than inside
    it.

    §17.2's activity roll joins the two Phase 6 jobs and is keyed on the **generation**
    rather than the message, because the streak counts "a message sent and answered" and
    the generation is the only row that knows whether the second half happened.
    """
    enqueued: list[tuple[str, str]] = []

    class _Queue:
        async def enqueue_job(self, name: str, *args: str, _queue_name: str) -> None:
            enqueued.append((name, _queue_name))

    setattr(api_app.state, STATE_ATTRIBUTE, replace(student, queue=cast("ArqRedis", _Queue())))
    thread_id = await _thread(api)
    await _turn(api, thread_id)

    assert [name for name, _ in enqueued] == ["extract_memory", "generate_title", "record_activity"]
    # Named rather than left to ARQ's own default, which is `arq:queue` — a list no Eulen
    # worker consumes, so an unnamed dispatch is work nothing will ever run (§24.2).
    assert {queue for _, queue in enqueued} == {JobQueue.POST_TURN.value}


async def test_an_unreachable_broker_never_fails_a_turn(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """§11.6's posture: the answer already streamed, so a broker that is down costs a
    fact and a thread's name — never the student's answer.

    A real pool against a port nothing listens on, so what the guard meets is what an
    outage actually raises rather than what a double was told to."""
    setattr(api_app.state, STATE_ATTRIBUTE, replace(student, queue=unreachable_broker()))
    thread_id = await _thread(api)

    sent = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "what is mitosis?"},
        headers=bearer(TOKEN),
    )

    assert sent.status_code == status.HTTP_200_OK
    assert "Mitosis" in sent.text


# ------------------------------------------------------- not found and not editable ---


async def test_a_thread_that_does_not_exist_cannot_be_renamed(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    response = await api.patch(
        f"/v1/threads/{uuid.uuid4()}", json={"title": "nothing"}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_a_thread_that_does_not_exist_cannot_be_archived(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    response = await api.delete(f"/v1/threads/{uuid.uuid4()}", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_archiving_twice_is_idempotent(api: httpx2.AsyncClient, student: ChatRuntime) -> None:
    """A retry is the same request, not a second decision — and `archived_at` keeps the
    instant of the first one rather than being pushed forward by every retry."""
    thread_id = await _thread(api)

    first = await api.delete(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    second = await api.delete(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))

    assert first.status_code == second.status_code == status.HTTP_204_NO_CONTENT


async def test_a_turn_cannot_be_sent_to_a_thread_that_does_not_exist(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    response = await api.post(
        f"/v1/threads/{uuid.uuid4()}/messages", json={"content": "hello"}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_a_message_that_does_not_exist_cannot_be_edited(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    response = await api.patch(
        f"/v1/messages/{uuid.uuid4()}", json={"content": "hello"}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_a_message_that_does_not_exist_cannot_be_regenerated(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    response = await api.post(f"/v1/messages/{uuid.uuid4()}/regenerate", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_an_assistant_message_cannot_be_regenerated_from(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    """§7.3: regeneration asks the *student's* turn again. Aiming it at an answer would
    ask the model to reply to itself, which is not another attempt at anything."""
    thread_id = await _thread(api)
    await _turn(api, thread_id)
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    assistant_id = next(
        message["id"]
        for message in detail["messages"]
        if message["role"] == MessageRole.ASSISTANT.value
    )

    response = await api.post(f"/v1/messages/{assistant_id}/regenerate", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["error"]["code"] == "not_editable"


async def test_a_message_that_does_not_exist_cannot_be_deleted(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    response = await api.delete(f"/v1/messages/{uuid.uuid4()}", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_a_memory_that_does_not_exist_cannot_be_edited(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    response = await api.patch(
        f"/v1/memories/{uuid.uuid4()}", json={"content": "nothing"}, headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


# ------------------------------------------------------------------- degradation ---


def _embedding(runtime: ChatRuntime, embed: object) -> ChatRuntime:
    """The same runtime, with a query embedder in place of none."""
    return replace(
        runtime,
        runner=TurnRunner(
            database=runtime.database,
            metered=runtime.metered,
            stream=runtime.stream,
            knowledge=runtime.knowledge,
            context_budget=262_144,
            attachment_byte_budget=65_536,
            embed=embed,  # type: ignore[arg-type]
        ),
    )


async def _answered(runtime: ChatRuntime) -> bool:
    async with runtime.database.session() as session:
        generation = (await session.execute(select(Generation))).scalars().one()
    return generation.status is GenerationStatus.COMPLETE


async def test_the_query_vector_reaches_memory_ranking(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: ChatRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§11.5: the turn's one query vector is what memory ranking's vector arm reads."""
    from eulen.memory import service as memory_service

    seen: list[object] = []
    real_retrieve = memory_service.retrieve

    async def spying(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["embedding"])
        return await real_retrieve(*args, **kwargs)

    async def embed(_query: str) -> list[float]:
        return [0.25] * 1024

    monkeypatch.setattr(memory_service, "retrieve", spying)
    thread_id = await _thread(api)
    setattr(api_app.state, STATE_ATTRIBUTE, _embedding(student, embed))

    await _turn(api, thread_id)

    assert seen == [tuple([0.25] * 1024)]
    assert await _answered(student)


async def test_an_embedder_that_fails_degrades_ranking_rather_than_the_turn(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """§11.6: without the vector, memory keeps its keyword and recency arms and retrieval
    its lexical one — degradation, not a failed turn."""

    async def embed(_query: str) -> list[float]:
        raise ConnectionError("the embedding route went away")

    thread_id = await _thread(api)
    setattr(api_app.state, STATE_ATTRIBUTE, _embedding(student, embed))

    await _turn(api, thread_id)

    assert await _answered(student)


async def test_a_memory_store_that_fails_answers_without_memory(
    api: httpx2.AsyncClient, student: ChatRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§11.6 is explicit: a memory-store failure degrades the turn to "answer without
    injected memory", never fails it."""
    from eulen.memory import service as memory_service

    async def unavailable(*_args: object, **_kwargs: object) -> object:
        raise TimeoutError("memory store timed out")

    monkeypatch.setattr(memory_service, "retrieve", unavailable)
    thread_id = await _thread(api)

    await _turn(api, thread_id)

    assert await _answered(student)


async def test_cancelling_a_generation_that_does_not_exist_is_a_no_op(
    student: ChatRuntime,
) -> None:
    await student.runner.cancel(uuid.uuid4())

    async with student.database.session() as session:
        assert await session.scalar(select(func.count()).select_from(Generation)) == 0
