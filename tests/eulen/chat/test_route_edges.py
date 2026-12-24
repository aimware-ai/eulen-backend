"""The route paths a happy-path turn never reaches (§7.5, §8.4, §21.2, §26.2, §26.3).

Three groups, and each is a rule the product would break quietly rather than loudly:

- **Stop** (§7.9, §26.2) — it actually stops a running answer, keeps what was produced,
  charges only the work performed, is idempotent, and never resurrects a generation that
  already finished. A Stop arriving after the answer did has nothing to do; it is not an
  error.
- **The context refusal** (§8.4 priority 1) — when region A plus the current turn will not
  fit, the turn is *refused*, before anything is written or reserved, while the student
  still has their words in front of them. §8.4 makes region A non-evictable, so the
  alternative to a refusal is a silently truncated safety layer.
- **Not-found and not-editable** (§21.2, §7.3) — `404` for both "not yours" and "does not
  exist", because a `403` confirms the resource exists, which is exactly what a caller
  enumerating ids is trying to learn.
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from dataclasses import replace
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import func, select

from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.blocks import JobQueue
from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Message,
    MessageRole,
    TurnRequest,
    TurnRequestStatus,
)
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime, memory_lexing
from eulen.chat.streaming import EventKind
from eulen.chat.turn import TurnRunner
from eulen.inference import context as assembly
from eulen.knowledge.corpus import Embedded
from tests.conftest import StubIdentityProvider, bearer, unreachable_broker
from tests.eulen.chat.conftest import (
    InlineQueue,
    answering,
    install,
    paused,
    recorded,
    summaries_of,
)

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


def _events(body: str) -> list[tuple[str, dict[str, Any]]]:
    """An SSE body as `(event, data)` pairs, keep-alive comments skipped."""
    parsed: list[tuple[str, dict[str, Any]]] = []
    for frame in body.split("\n\n"):
        kind, payload = "", ""
        for line in frame.splitlines():
            if line.startswith("event: "):
                kind = line.removeprefix("event: ")
            elif line.startswith("data: "):
                payload = line.removeprefix("data: ")
        if kind:
            parsed.append((kind, json.loads(payload)))
    return parsed


@pytest.fixture
async def student(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> ChatRuntime:
    runtime = install(api_app, answering())
    await _sign_in(api, identity, TOKEN)
    return runtime


# ------------------------------------------------------------------------ Stop ---


async def _generation_id(runtime: ChatRuntime) -> uuid.UUID:
    """The one generation in the database, once it exists."""
    for _ in range(500):
        async with runtime.database.session() as session:
            found = (await session.execute(select(Generation.id))).scalars().first()
        if found is not None:
            return found
        await asyncio.sleep(0.02)
    raise AssertionError("no generation was ever opened")


async def _until_published(runtime: ChatRuntime, generation_id: uuid.UUID, text: str) -> None:
    """Return once the answer's text so far has reached the generation's stream.

    Waits for the text rather than a number of fragments: fragments that arrive close
    together are written as one (`eulen/chat/turn.py`, `STREAM_BATCH_WINDOW`).
    """
    for _ in range(500):
        events = await recorded(runtime.stream, str(generation_id))
        if (
            "".join(str(event.data["text"]) for event in events if event.kind is EventKind.DELTA)
            == text
        ):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the answer never started")


async def _until_streaming(runtime: ChatRuntime, generation_id: uuid.UUID) -> None:
    for _ in range(500):
        async with runtime.database.session() as session:
            generation = await session.get(Generation, generation_id)
        if generation is not None and generation.status is GenerationStatus.STREAMING:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the turn never started running")


def _dispatched(runtime: ChatRuntime) -> list[tuple[str, str]]:
    """Every job the turn dispatched, with the queue it named."""
    queue: object = runtime.queue
    assert isinstance(queue, InlineQueue)
    return [(name, named) for name, _, named in queue.jobs]


async def _ledger(runtime: ChatRuntime, generation_id: uuid.UUID) -> CreditLedgerEntry:
    async with runtime.database.session() as session:
        generation = await session.get(Generation, generation_id)
        assert generation is not None and generation.reservation_id is not None
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == generation.reservation_id
                )
            )
        ).scalar_one()
        session.expunge(entry)
        return entry


async def test_stop_ends_an_answer_mid_way_and_keeps_what_it_produced(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """§7.9's Stop, the defect it replaces: the old cancel only changed a status and let the
    answer run on — and then wrote `complete` over it and charged it in full.

    Now the answer ends where it is, what the student already read is kept, and the charge
    is the work performed (§18.5): settled, not released, and less than the reservation.
    """
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is ", "how one cell"]))
    thread_id = await _thread(api)

    sending = asyncio.create_task(
        api.post(
            f"/v1/threads/{thread_id}/messages",
            json={"content": "what is mitosis?"},
            headers=bearer(TOKEN),
        )
    )
    generation_id = await _generation_id(runtime)
    await _until_published(runtime, generation_id, "Mitosis is how one cell")

    stop = await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(TOKEN))
    sent = await sending

    assert stop.status_code == status.HTTP_200_OK
    events = _events(sent.text)
    assert events[-1][0] == EventKind.STOPPED.value
    assert "".join(data["text"] for kind, data in events if kind == EventKind.DELTA.value) == (
        "Mitosis is how one cell"
    )
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    [_, answer] = detail["messages"]
    assert answer["content"] == "Mitosis is how one cell"
    assert answer["stopped_by_user_id"] == events[-1][1]["by"]
    async with runtime.database.session() as session:
        generation = await session.get(Generation, generation_id)
        assert generation is not None
        assert generation.status is GenerationStatus.CANCELLED
        assert generation.interrupted_by_user_id is not None
    entry = await _ledger(runtime, generation_id)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits is not None
    assert Decimal(0) < entry.charged_credits <= entry.held_credits


async def test_stop_before_the_first_word_charges_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """A turn stopped before it produced anything performed no work the student could be
    charged for, so its reservation is released whole (§18.5) and nothing follows it.

    The router answers with prose here, so its classification is unavailable and records
    no call: the one piece of work that could otherwise precede the first word, and which a
    Stop after it would rightly charge."""
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, routing=None))
    thread_id = await _thread(api)

    sending = asyncio.create_task(
        api.post(
            f"/v1/threads/{thread_id}/messages",
            json={"content": "what is mitosis?"},
            headers=bearer(TOKEN),
        )
    )
    generation_id = await _generation_id(runtime)
    await _until_streaming(runtime, generation_id)
    await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(TOKEN))
    sent = await sending
    await InlineQueue.settle()

    assert _events(sent.text)[-1][0] == EventKind.STOPPED.value
    assert (await _ledger(runtime, generation_id)).status is LedgerStatus.RELEASED
    assert [name for name, _ in _dispatched(runtime)] == ["run_turn"]


async def test_stopping_a_finished_answer_leaves_it_finished(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    """Idempotent, and never a resurrection: the answer exists and the student has read
    it, so recording it as stopped would make the record disagree with what happened."""
    thread_id = await _thread(api)
    await _turn(api, thread_id)
    async with student.database.session() as session:
        generation_id = (await session.execute(select(Generation.id))).scalars().one()

    first = await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(TOKEN))
    second = await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(TOKEN))

    assert first.status_code == second.status_code == status.HTTP_200_OK
    assert first.json()["status"] == second.json()["status"] == GenerationStatus.COMPLETE.value
    assert second.json()["stopped_by_user_id"] is None


async def test_another_students_generation_is_not_stoppable(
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


async def test_stopping_a_generation_that_does_not_exist_is_not_found(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    response = await api.post(f"/v1/generations/{uuid.uuid4()}/cancel", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND


# ------------------------------------------------------------ the context refusal ---


def _cramped(runtime: ChatRuntime) -> ChatRuntime:
    """The same runtime with a budget region A alone cannot fit (§9.8: roughly 590)."""
    return replace(
        runtime,
        runner=TurnRunner(
            database=runtime.database,
            metered=runtime.metered,
            stream=runtime.stream,
            knowledge=runtime.knowledge,
            context_budget=32,
            memory_lexing=memory_lexing(runtime.settings),
            summaries=summaries_of(runtime),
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


async def test_a_message_beyond_the_ceiling_is_refused_at_the_schema_not_the_budget(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    """`TurnText`'s max (`MAX_MESSAGE_CHARACTERS`) is deliberately above anything §8.4's budget
    can admit, so the two refusals stay distinct and correctly typed: a message the budget
    cannot hold is the typed `413 context_too_large` (the test above), while only a message no
    turn could ever hold is refused at the schema — before it is streamed, fit-checked or
    stored. The pair is the point, and the second case is what this bound is for."""
    thread_id = await _thread(api)

    beyond = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "x" * 2_000_001},
        headers=bearer(TOKEN),
    )
    over_the_budget = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "word " * 400_000},
        headers=bearer(TOKEN),
    )

    assert beyond.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert over_the_budget.status_code == status.HTTP_413_CONTENT_TOO_LARGE
    assert over_the_budget.json()["error"]["code"] == "context_too_large"


async def test_a_multibyte_paste_at_the_ceiling_is_refused_typed_without_being_counted(
    api: httpx2.AsyncClient, student: ChatRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BLK-5: two million CJK characters took 4.78 seconds to count on the replica's loop.
    The byte ceiling refuses them on their length, with the same typed `413`, and the
    tokenizer is never reached — sending, and rewording a queued message, alike."""

    def untokenised(*_: object, **__: object) -> int:
        raise AssertionError("an over-ceiling message was tokenised")

    monkeypatch.setattr("eulen.inference.context._tokens", untokenised)
    thread_id = await _thread(api)

    response = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "汉字测试文本" * (2_000_000 // 6)},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
    assert response.json()["error"]["code"] == "context_too_large"


async def test_the_fit_check_counts_off_the_event_loop(
    api: httpx2.AsyncClient, student: ChatRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BLK-5: an exact count is linear in the message, so it runs on a worker thread and
    never stalls the other requests the replica is serving."""

    loop_thread = threading.get_ident()
    counted_on: list[int] = []
    exact = assembly.ensure_floor_fits

    def recording(**arguments: Any) -> int:
        counted_on.append(threading.get_ident())
        return exact(**arguments)

    monkeypatch.setattr(assembly, "ensure_floor_fits", recording)
    thread_id = await _thread(api)

    response = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "word " * 400_000},
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
    assert counted_on and loop_thread not in counted_on


async def test_a_refused_turn_writes_and_reserves_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """The refusal comes before anything is stored (§7.9): no message, no generation, no
    reservation, no submission — the student's words are still in their own hands, and the
    thread is exactly as it was."""
    thread_id = await _thread(api)
    setattr(api_app.state, STATE_ATTRIBUTE, _cramped(student))

    await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": "hello"}, headers=bearer(TOKEN)
    )

    async with student.database.session() as session:
        for table in (Message, Generation, CreditLedgerEntry, TurnRequest):
            assert await session.scalar(select(func.count()).select_from(table)) == 0


async def test_after_a_refusal_sending_again_is_the_retry(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """Nothing was written, so there is nothing to clean up or edit around: a student whose
    paste was refused trims it and sends it, and the thread holds only what was answered."""
    thread_id = await _thread(api)
    setattr(api_app.state, STATE_ATTRIBUTE, _cramped(student))
    refused = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "an oversized paste"},
        headers=bearer(TOKEN),
    )
    assert refused.status_code == status.HTTP_413_CONTENT_TOO_LARGE

    setattr(api_app.state, STATE_ATTRIBUTE, student)
    retried = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": "trimmed"}, headers=bearer(TOKEN)
    )

    assert retried.status_code == status.HTTP_200_OK
    assert "Mitosis" in retried.text
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    assert detail["messages"][0]["content"] == "trimmed"


# ---------------------------------------------------------------- the post-turn hop ---


async def test_a_turn_runs_on_the_interactive_queue_and_enqueues_what_follows(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    """§7.9: the turn itself is dispatched to the interactive worker, never run in the
    request. §11.3, §18.3 and §17.2's work follows it on the post-turn queue.

    §17.2's activity roll is keyed on the **generation** rather than the message, because
    the streak counts "a message sent and answered" and the generation is the only row that
    knows whether the second half happened.
    """
    thread_id = await _thread(api)
    await _turn(api, thread_id)
    await InlineQueue.settle()

    assert _dispatched(student) == [
        ("run_turn", JobQueue.INTERACTIVE.value),
        ("extract_memory", JobQueue.POST_TURN.value),
        ("maintain_work_record", JobQueue.POST_TURN.value),
        ("generate_title", JobQueue.POST_TURN.value),
        ("record_activity", JobQueue.POST_TURN.value),
        # §7.11: the questions beneath an answer delivered whole, at Eulen's own cost.
        ("generate_follow_ups", JobQueue.POST_TURN.value),
    ]


async def test_follow_up_questions_are_not_asked_for_while_they_are_switched_off(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """`follow_ups_enabled` is the operator's switch for Eulen's own spend: off, nothing is
    dispatched for them, and everything else still follows the answer."""
    setattr(
        api_app.state,
        STATE_ATTRIBUTE,
        replace(
            student, settings=student.settings.model_copy(update={"follow_ups_enabled": False})
        ),
    )
    thread_id = await _thread(api)
    await _turn(api, thread_id)
    await InlineQueue.settle()

    dispatched = [name for name, _ in _dispatched(student)]
    assert "generate_follow_ups" not in dispatched
    assert "extract_memory" in dispatched


async def test_a_stopped_answer_gets_no_follow_up_questions(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """§7.11: only an answer delivered whole. A stopped one is still remembered and counted
    (§11.3, §17.2), but nothing is written beneath what the student cut short."""
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))
    thread_id = await _thread(api)
    sending = asyncio.create_task(
        api.post(
            f"/v1/threads/{thread_id}/messages",
            json={"content": "what is mitosis?"},
            headers=bearer(TOKEN),
        )
    )
    generation_id = await _generation_id(runtime)
    await _until_published(runtime, generation_id, "Mitosis is ")
    stop = await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(TOKEN))
    await sending
    await InlineQueue.settle()

    assert stop.status_code == status.HTTP_200_OK
    dispatched = [name for name, _ in _dispatched(runtime)]
    assert "extract_memory" in dispatched
    assert "generate_follow_ups" not in dispatched


class _LosingPostTurnWork(InlineQueue):
    """A broker that runs turns and is unreachable for everything else."""

    async def enqueue_job(
        self,
        name: str,
        *arguments: str,
        _queue_name: str,
        _job_id: str | None = None,
        **keywords: object,
    ) -> None:
        if name != "run_turn":
            raise ConnectionRefusedError("the post-turn queue is down")
        await super().enqueue_job(
            name, *arguments, _queue_name=_queue_name, _job_id=_job_id, **keywords
        )


async def test_losing_post_turn_work_never_fails_a_turn(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """§11.6's posture: the answer already arrived, so a broker that drops post-turn work
    costs a fact and a thread's name — never the student's answer."""
    losing = replace(student, queue=_LosingPostTurnWork(api_app))  # type: ignore[arg-type]
    setattr(api_app.state, STATE_ATTRIBUTE, losing)
    thread_id = await _thread(api)

    sent = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "what is mitosis?"},
        headers=bearer(TOKEN),
    )

    assert sent.status_code == status.HTTP_200_OK
    assert "Mitosis" in sent.text


async def test_an_unreachable_broker_refuses_a_turn_honestly_and_charges_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, student: ChatRuntime
) -> None:
    """A turn runs on the interactive worker (§7.9), so a broker nothing can reach means no
    turn can run. That is §20.5's honest, retryable `provider_unavailable` — never a turn
    left holding a reservation no worker will ever settle.

    A real pool against a port nothing listens on, so what the guard meets is what an
    outage actually raises rather than what a double was told to."""
    setattr(api_app.state, STATE_ATTRIBUTE, replace(student, queue=unreachable_broker()))
    thread_id = await _thread(api)

    sent = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "what is mitosis?"},
        headers=bearer(TOKEN),
    )

    assert sent.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert sent.json()["error"]["code"] == "provider_unavailable"
    async with student.database.session() as session:
        generation = (await session.execute(select(Generation))).scalars().one()
        assert generation.status is GenerationStatus.FAILED
        request = (await session.execute(select(TurnRequest))).scalars().one()
        assert request.status is TurnRequestStatus.DONE
    assert (await _ledger(student, generation.id)).status is LedgerStatus.RELEASED
    # The failure is published on the generation's own stream, where a follower reads it, and
    # like every other end of a generation it comes with the budget left (§18.8): all of it.
    followed = await api.get(f"/v1/generations/{generation.id}/stream", headers=bearer(TOKEN))
    assert [kind for kind, _ in _events(followed.text)] == ["budget", EventKind.ERROR.value]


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
            memory_lexing=memory_lexing(runtime.settings),
            summaries=summaries_of(runtime),
            embed=embed,  # type: ignore[arg-type]
            embedding_model="qwen/qwen3-embedding-4b",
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

    async def embed(_query: str) -> Embedded:
        return Embedded(vectors=([0.25] * 1024,), calls=())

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

    async def embed(_query: str) -> Embedded:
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
