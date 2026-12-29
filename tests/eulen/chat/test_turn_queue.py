"""§7.9's turn queue in one student's own thread: Queue, Steer, edit and withdraw, and the
worker-side guarantees beneath them.

**Queue is "do this next, after you finish"; Steer is "stop and handle this now".** A
message sent while an answer is being written waits — invisible to the model, editable and
withdrawable by its author — and runs, in order, once the answer ends. A steer interrupts
the running answer, keeps what it had produced, and runs ahead of everything waiting.

**A turn runs on the interactive worker, never in the request** (§7.9). The worker is what
these tests drive through `InlineQueue`; the ones about a worker that never came, or came
twice, park the dispatch instead (`_Parked`) and play the worker's part by hand, exactly as
the real one would run the job.

The provider is paused mid-answer by `paused`, so every "while an answer is being written"
below is provably that, rather than a race a slow runner might lose.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from arq.constants import job_key_prefix
from fastapi import FastAPI, status
from sqlalchemy import func, select, update

from eulen.accounts import credits as credit_service
from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.blocks import seeders
from eulen.chat import conductor, jobs
from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Message,
    MessageRole,
    TurnRequest,
    TurnRequestStatus,
)
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime
from eulen.chat.streaming import EventKind, ThreadActivity
from eulen.data.scheduling import DueWork
from eulen.inference import context as assembly
from eulen.registry import MANIFESTS
from eulen.services import skills as skill_library
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat import windows
from tests.eulen.chat.conftest import (
    ANSWER,
    InlineQueue,
    answering,
    failing,
    install,
    paused,
    recorded,
)

Subscribe = Callable[..., Awaitable[Subscription]]

TOKEN = "queue-student"
STRANGER = "queue-stranger"

ALPHA = "Explain QUEUED-ALPHA"
BRAVO = "Explain QUEUED-BRAVO"
CHARLIE = "Explain QUEUED-CHARLIE"
"""Words no system prompt contains, so whether the model was shown one is a string test."""

pytestmark = pytest.mark.usefixtures("api_app")


# ------------------------------------------------------------------------ helpers ---


async def _signed_in(api: httpx2.AsyncClient, identity: StubIdentityProvider, token: str) -> str:
    identity.issue(token, subject=f"{token}-{uuid.uuid4().hex}")
    me = await api.get("/v1/me", headers=bearer(token))
    assert me.status_code == status.HTTP_200_OK, me.text
    return str(me.json()["id"])


@pytest.fixture
async def student(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> str:
    """A Plus student, so a test's several turns never meet the window."""
    user_id = await _signed_in(api, identity, TOKEN)
    await subscribe(uuid.UUID(user_id), Tier.PLUS)
    return user_id


async def _thread(api: httpx2.AsyncClient) -> str:
    opened = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert opened.status_code == status.HTTP_201_CREATED
    return str(opened.json()["id"])


def _send(
    api: httpx2.AsyncClient,
    thread_id: str,
    content: str,
    *,
    mode: str = "queue",
    key: str | None = None,
    skills: list[str] | None = None,
) -> asyncio.Task[httpx2.Response]:
    """Send, as a task: a queued message's response is its stream, which ends only once it
    has been answered."""
    headers = bearer(TOKEN) | ({"Idempotency-Key": key} if key else {})
    body: dict[str, Any] = {"content": content, "mode": mode}
    if skills is not None:
        body["skills"] = skills
    return asyncio.create_task(
        api.post(f"/v1/threads/{thread_id}/messages", json=body, headers=headers)
    )


def _events(body: str) -> list[tuple[str, dict[str, Any]]]:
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


def _kinds(response: httpx2.Response) -> list[str]:
    return [kind for kind, _ in _events(response.text)]


async def _until[T](probe: Callable[[], Awaitable[T | None]], what: str) -> T:
    """Poll `probe` until it answers — the state a test waits on, never a sleep."""
    for _ in range(500):
        found = await probe()
        if found is not None:
            return found
        await asyncio.sleep(0.02)
    raise AssertionError(f"never happened: {what}")


async def _answering(runtime: ChatRuntime, content: str) -> uuid.UUID:
    """The generation answering `content`, once it has streamed its first words."""

    async def probe() -> uuid.UUID | None:
        async with runtime.database.session() as session:
            found = (
                await session.execute(
                    select(TurnRequest.generation_id).where(
                        TurnRequest.content == content,
                        TurnRequest.status == TurnRequestStatus.RUNNING,
                    )
                )
            ).scalar_one_or_none()
        if found is None:
            return None
        events = await recorded(runtime.stream, str(found))
        return found if any(event.kind is EventKind.DELTA for event in events) else None

    return await _until(probe, f"an answer to {content!r} began")


async def _waiting(runtime: ChatRuntime, count: int) -> list[TurnRequest]:
    async def probe() -> list[TurnRequest] | None:
        async with runtime.database.session() as session:
            found = list(
                (
                    await session.execute(
                        select(TurnRequest)
                        .where(TurnRequest.status == TurnRequestStatus.PENDING)
                        .order_by(TurnRequest.created_at)
                    )
                )
                .scalars()
                .all()
            )
            session.expunge_all()
        return found if len(found) == count else None

    return await _until(probe, f"{count} messages waiting")


async def _generation(runtime: ChatRuntime, generation_id: uuid.UUID) -> Generation:
    async with runtime.database.session() as session:
        found = await session.get(Generation, generation_id)
        assert found is not None
        session.expunge(found)
        return found


async def _ledger(runtime: ChatRuntime, generation_id: uuid.UUID) -> LedgerStatus:
    generation = await _generation(runtime, generation_id)
    async with runtime.database.session() as session:
        found: LedgerStatus = (
            await session.execute(
                select(CreditLedgerEntry.status).where(
                    CreditLedgerEntry.reservation_id == generation.reservation_id
                )
            )
        ).scalar_one()
        return found


async def _asked(api: httpx2.AsyncClient, thread_id: str) -> list[str]:
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    return [
        message["content"]
        for message in detail["messages"]
        if message["role"] == MessageRole.USER.value
    ]


def _streamed(bodies: list[dict[str, Any]]) -> list[str]:
    """Every answer the model was asked for, as the text it was shown."""
    return [json.dumps(body, ensure_ascii=False) for body in bodies if body.get("stream")]


class _Parked(InlineQueue):
    """A broker whose interactive worker has not picked anything up: every dispatch is
    recorded and nothing runs until a test runs the job itself."""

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


def _parked(api_app: FastAPI, runtime: ChatRuntime, **settings: Any) -> ChatRuntime:
    swapped = replace(
        runtime,
        queue=_Parked(api_app),  # type: ignore[arg-type]
        settings=runtime.settings.model_copy(update=settings),
    )
    setattr(api_app.state, STATE_ATTRIBUTE, swapped)
    return swapped


def _worker(runtime: ChatRuntime) -> dict[str, Any]:
    return {jobs.STATE_KEY: runtime}


# ------------------------------------------------------------------------- Queue ---


async def test_a_message_sent_during_an_answer_waits_and_runs_in_order(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Two messages sent while the first is answered wait in the order they were sent, are
    shown to the student as waiting, and each is answered after the one before it.

    Invisible to the model until its turn: the second answer is written knowing the first
    exchange and its own question — and nothing of the third, still waiting behind it.
    """
    gate = asyncio.Event()
    bodies: list[dict[str, Any]] = []
    runtime = install(api_app, paused(gate, ["Mitosis is "], bodies=bodies))
    thread_id = await _thread(api)
    first = _send(api, thread_id, ALPHA)
    await _answering(runtime, ALPHA)

    second = _send(api, thread_id, BRAVO)
    await _waiting(runtime, 1)
    third = _send(api, thread_id, CHARLIE)
    await _waiting(runtime, 2)
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    gate.set()
    answered = await asyncio.gather(first, second, third)

    assert detail["turns"]["running"]["content"] == ALPHA
    assert [(item["content"], item["position"]) for item in detail["turns"]["queue"]] == [
        (BRAVO, 1),
        (CHARLIE, 2),
    ]
    for response in answered:
        assert response.status_code == status.HTTP_200_OK, response.text
        assert _kinds(response)[0] == EventKind.ACCEPTED.value
        assert _kinds(response)[-1] == EventKind.DONE.value
    assert EventKind.WAITING.value in _kinds(answered[1])
    assert await _asked(api, thread_id) == [ALPHA, BRAVO, CHARLIE]
    shown = _streamed(bodies)
    assert len(shown) == 3
    assert ALPHA in shown[1] and BRAVO in shown[1] and CHARLIE not in shown[1]
    assert BRAVO not in shown[0] and CHARLIE not in shown[0]


async def test_a_repeated_submission_is_the_same_submission(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """§26.3 while waiting: a retry with the same key follows the one submission rather
    than queueing a second copy of the question."""
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))
    thread_id = await _thread(api)
    first = _send(api, thread_id, ALPHA)
    await _answering(runtime, ALPHA)

    key = uuid.uuid4().hex
    queued = _send(api, thread_id, BRAVO, key=key)
    await _waiting(runtime, 1)
    retried = _send(api, thread_id, BRAVO, key=key)
    gate.set()
    responses = await asyncio.gather(first, queued, retried)

    accepted = [_events(response.text)[0][1]["request"]["id"] for response in responses[1:]]
    assert accepted[0] == accepted[1]
    async with runtime.database.session() as session:
        assert await session.scalar(select(func.count()).select_from(TurnRequest)) == 2
    assert await _asked(api, thread_id) == [ALPHA, BRAVO]


async def test_a_waiting_message_can_be_reworded_until_it_starts(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str, identity: StubIdentityProvider
) -> None:
    """Its author's alone, and only while it waits: the reworded message is what is asked,
    and once a message has started it is no longer theirs to change."""
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))
    thread_id = await _thread(api)
    first = _send(api, thread_id, ALPHA)
    await _answering(runtime, ALPHA)
    queued = _send(api, thread_id, BRAVO)
    [waiting] = await _waiting(runtime, 1)
    await _signed_in(api, identity, STRANGER)

    by_stranger = await api.patch(
        f"/v1/turn-requests/{waiting.id}", json={"content": CHARLIE}, headers=bearer(STRANGER)
    )
    reworded = await api.patch(
        f"/v1/turn-requests/{waiting.id}", json={"content": CHARLIE}, headers=bearer(TOKEN)
    )
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    running_id = detail["turns"]["running"]["id"]
    started = await api.patch(
        f"/v1/turn-requests/{running_id}", json={"content": CHARLIE}, headers=bearer(TOKEN)
    )
    gate.set()
    await asyncio.gather(first, queued)

    assert by_stranger.status_code == status.HTTP_404_NOT_FOUND
    assert reworded.status_code == status.HTTP_200_OK
    assert reworded.json()["content"] == CHARLIE
    assert reworded.json()["position"] == 1
    assert started.status_code == status.HTTP_409_CONFLICT
    assert started.json()["error"]["code"] == "turn_already_started"
    assert await _asked(api, thread_id) == [ALPHA, CHARLIE]


async def test_a_waiting_message_whose_skill_was_retired_is_answered_without_it(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """§15.6: a waiting message keeps the identifiers it was sent with, and the library can
    lose one before its turn comes — a release that retires a skill. The message is still
    rewordable and still answered, as the student wrote it, following the skills that remain;
    it is never refused for a choice that was valid when they made it."""
    gate = asyncio.Event()
    bodies: list[dict[str, Any]] = []
    runtime = install(api_app, paused(gate, ["Mitosis is "], bodies=bodies))
    thread_id = await _thread(api)
    first = _send(api, thread_id, ALPHA)
    await _answering(runtime, ALPHA)
    queued = _send(api, thread_id, BRAVO, skills=["apa"])
    [waiting] = await _waiting(runtime, 1)
    assert waiting.skills == ["apa"]
    async with runtime.database.session() as session:
        await session.execute(
            update(TurnRequest)
            .where(TurnRequest.id == waiting.id)
            .values(skills=["retired-style", "ieee"])
        )

    reworded = await api.patch(
        f"/v1/turn-requests/{waiting.id}", json={"content": CHARLIE}, headers=bearer(TOKEN)
    )
    gate.set()
    _, answered = await asyncio.gather(first, queued)

    assert reworded.status_code == status.HTTP_200_OK, reworded.text
    assert answered.status_code == status.HTTP_200_OK, answered.text
    assert _kinds(answered)[-1] == EventKind.DONE.value
    assert ("skills", {"skills": ["ieee"]}) in _events(answered.text)
    asked = json.loads(_streamed(bodies)[1])["messages"][-1]["content"]
    assert asked == f"{skill_library.get('ieee').body}\n\n{CHARLIE}"
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    assert [message["skills"] for message in detail["messages"][2:]] == [["ieee"], ["ieee"]]


async def test_a_withdrawn_message_is_never_asked_and_never_charged(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str, identity: StubIdentityProvider
) -> None:
    """Pulled back before its turn: its stream says so, nothing was reserved for it, and a
    second withdrawal has nothing left to withdraw."""
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))
    thread_id = await _thread(api)
    first = _send(api, thread_id, ALPHA)
    await _answering(runtime, ALPHA)
    queued = _send(api, thread_id, BRAVO)
    [waiting] = await _waiting(runtime, 1)
    await _signed_in(api, identity, STRANGER)

    by_stranger = await api.delete(f"/v1/turn-requests/{waiting.id}", headers=bearer(STRANGER))
    withdrawn = await api.delete(f"/v1/turn-requests/{waiting.id}", headers=bearer(TOKEN))
    again = await api.delete(f"/v1/turn-requests/{waiting.id}", headers=bearer(TOKEN))
    gate.set()
    await first
    followed = await queued
    read = await api.get(f"/v1/turn-requests/{waiting.id}", headers=bearer(TOKEN))

    assert by_stranger.status_code == status.HTTP_404_NOT_FOUND
    assert withdrawn.status_code == status.HTTP_204_NO_CONTENT
    assert again.status_code == status.HTTP_409_CONFLICT
    assert _events(followed.text)[-1] == (
        EventKind.WITHDRAWN.value,
        {"code": conductor.WITHDRAWN_BY_AUTHOR},
    )
    assert read.json()["status"] == TurnRequestStatus.WITHDRAWN.value
    assert read.json()["refusal"]["code"] == conductor.WITHDRAWN_BY_AUTHOR
    assert await _asked(api, thread_id) == [ALPHA]
    async with runtime.database.session() as session:
        assert await session.scalar(select(func.count()).select_from(CreditLedgerEntry)) == 1


async def test_a_turn_that_cannot_be_opened_closes_its_action(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admission is durable before the turn exists, so a failure to open it must close it.

    `credits.reserve` commits the admission in a transaction of its own (§18.5), so it would
    otherwise outlive the work it was for and count as running until the sweeper's lease
    expired. Nothing was asked of the provider here: the turn could not be written down, so
    there is nothing to charge, and the action is released at once.
    """
    runtime = install(api_app, answering())

    async def cannot_open(*_: object, **__: object) -> None:
        raise RuntimeError("the turn could not be written down")

    monkeypatch.setattr(runtime.runner, "open_turn", cannot_open)
    thread_id = await _thread(api)

    with pytest.raises(RuntimeError, match="could not be written down"):
        await api.post(
            f"/v1/threads/{thread_id}/messages",
            json={"content": ALPHA, "mode": "queue"},
            headers=bearer(TOKEN),
        )

    async with runtime.database.session() as session:
        entries = list(
            (
                await session.execute(
                    select(CreditLedgerEntry).where(CreditLedgerEntry.user_id == uuid.UUID(student))
                )
            )
            .scalars()
            .all()
        )
    assert [entry.status for entry in entries] == [LedgerStatus.RELEASED]
    assert entries[0].charged_credits == 0


async def test_a_full_queue_refuses_the_next_message_and_stores_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The per-author bound (§7.9): refused with the typed reason while the student still
    has their words, rather than accepted into a queue that can never drain in time."""
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))
    runtime = replace(
        runtime,
        settings=runtime.settings.model_copy(update={"turn_queue_max_pending_per_author": 1}),
    )
    setattr(api_app.state, STATE_ATTRIBUTE, runtime)
    thread_id = await _thread(api)
    first = _send(api, thread_id, ALPHA)
    await _answering(runtime, ALPHA)
    queued = _send(api, thread_id, BRAVO)
    await _waiting(runtime, 1)

    refused = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": CHARLIE}, headers=bearer(TOKEN)
    )
    gate.set()
    await asyncio.gather(first, queued)

    assert refused.status_code == status.HTTP_409_CONFLICT
    assert refused.json()["error"]["code"] == "queue_full"
    async with runtime.database.session() as session:
        stored = (await session.execute(select(TurnRequest.content))).scalars().all()
    assert sorted(stored) == [ALPHA, BRAVO]


async def test_a_submission_is_read_by_those_who_can_read_its_thread(
    api: httpx2.AsyncClient, student: str, identity: StubIdentityProvider, api_app: FastAPI
) -> None:
    """§21.2: to anyone else, a submission does not exist."""
    runtime = install(api_app, paused(asyncio.Event(), ["Mitosis is "]))
    thread_id = await _thread(api)
    first = _send(api, thread_id, ALPHA)
    await _answering(runtime, ALPHA)
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    request_id = detail["turns"]["running"]["id"]
    await _signed_in(api, identity, STRANGER)

    own = await api.get(f"/v1/turn-requests/{request_id}", headers=bearer(TOKEN))
    other = await api.get(f"/v1/turn-requests/{request_id}", headers=bearer(STRANGER))
    await api.post(f"/v1/generations/{own.json()['generation_id']}/cancel", headers=bearer(TOKEN))
    await first

    assert own.status_code == status.HTTP_200_OK
    assert own.json()["status"] == TurnRequestStatus.RUNNING.value
    assert own.json()["content"] == ALPHA
    assert other.status_code == status.HTTP_404_NOT_FOUND


# ------------------------------------------------------------- a turn's messages ---


Exchange = tuple[str | None, str | None]


def _exchange(described: dict[str, Any]) -> Exchange:
    return described["question_message_id"], described["answer_message_id"]


def _accepted(response: httpx2.Response) -> list[dict[str, Any]]:
    assert response.status_code == status.HTTP_200_OK, response.text
    return [
        payload["request"]
        for kind, payload in _events(response.text)
        if kind == EventKind.ACCEPTED.value
    ]


async def _shown(api: httpx2.AsyncClient, thread_id: str) -> list[dict[str, Any]]:
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    messages: list[dict[str, Any]] = detail["messages"]
    return messages


async def _described(api: httpx2.AsyncClient, request_id: str) -> dict[str, Any]:
    read = await api.get(f"/v1/turn-requests/{request_id}", headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_200_OK, read.text
    described: dict[str, Any] = read.json()
    return described


async def test_a_turn_names_the_messages_it_wrote_whatever_its_kind(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """A send, an edit and a regeneration each write a student message of their own, and
    that one is the turn's question: a regeneration's repeats the words of the message it asks
    again, beside it, and is not it."""
    install(api_app, answering())
    thread_id = await _thread(api)
    sent = await _send(api, thread_id, ALPHA)
    first = await _shown(api, thread_id)
    asked = first[0]["id"]
    edited = await api.patch(
        f"/v1/messages/{asked}", json={"content": BRAVO}, headers=bearer(TOKEN)
    )
    second = await _shown(api, thread_id)
    again = await api.post(f"/v1/messages/{asked}/regenerate", headers=bearer(TOKEN))
    third = await _shown(api, thread_id)

    questions = []
    for response, shown, words in (
        (sent, first, ALPHA),
        (edited, second, BRAVO),
        (again, third, ALPHA),
    ):
        # Started at once, so its one `accepted` already names them.
        [accepted] = _accepted(response)
        question, answer = shown
        assert _exchange(accepted) == (question["id"], answer["id"])
        assert (question["content"], answer["content"]) == (words, ANSWER)
        assert answer["parent_message_id"] == question["id"]
        assert _events(response.text)[-1] == (EventKind.DONE.value, {"message_id": answer["id"]})
        assert _exchange(await _described(api, accepted["id"])) == _exchange(accepted)
        questions.append(question["id"])
    assert len(set(questions)) == 3


async def test_a_waiting_turn_names_its_messages_once_it_starts(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The same words sent twice are two turns with their own messages. The second names none
    while it waits, wherever it is described; once it starts, its own stream names them before
    any of its answer, and everyone watching the thread is told too."""
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))
    thread_id = await _thread(api)
    first = _send(api, thread_id, ALPHA)
    await _answering(runtime, ALPHA)
    second = _send(api, thread_id, ALPHA)
    [waiting] = await _waiting(runtime, 1)

    before = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    reworded = await api.patch(
        f"/v1/turn-requests/{waiting.id}", json={"content": ALPHA}, headers=bearer(TOKEN)
    )
    read = await _described(api, str(waiting.id))
    gate.set()
    answered = await asyncio.gather(first, second)
    await InlineQueue.settle()

    messages = [message["id"] for message in await _shown(api, thread_id)]
    of_first, of_second = (messages[0], messages[1]), (messages[2], messages[3])
    assert [message["id"] for message in before["messages"]] == messages[:2]
    assert _exchange(before["turns"]["running"]) == of_first
    [queued] = before["turns"]["queue"]
    for described in (queued, reworded.json(), read):
        assert _exchange(described) == (None, None)

    [only] = _accepted(answered[0])
    assert _exchange(only) == of_first
    at_first, started = _accepted(answered[1])
    assert (at_first["id"], at_first["status"]) == (str(waiting.id), "pending")
    assert _exchange(at_first) == (None, None)
    assert started["id"] == str(waiting.id)
    assert started["generation_id"] is not None and started["position"] is None
    assert _exchange(started) == of_second
    kinds = _kinds(answered[1])
    assert kinds[:3] == ["accepted", "waiting", "accepted"]
    assert kinds.index("delta") > 2

    entries = await runtime.redis.client.xrange(ThreadActivity.key(thread_id))
    snapshots = [json.loads(fields["event"])["data"] for _, fields in entries]
    told = {
        described["id"]: _exchange(described)
        for snapshot in snapshots
        if (described := snapshot["running"]) is not None
    }
    assert told == {only["id"]: of_first, str(waiting.id): of_second}
    for request_id, exchange in told.items():
        ended = await _described(api, request_id)
        assert (ended["status"], _exchange(ended)) == (TurnRequestStatus.DONE.value, exchange)


async def test_a_turn_that_failed_still_names_its_messages(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Its empty answer is hidden from the thread, and is still the one it wrote."""
    install(api_app, failing())
    thread_id = await _thread(api)

    sent = await _send(api, thread_id, ALPHA)
    await InlineQueue.settle()

    assert _kinds(sent)[-1] == EventKind.ERROR.value
    [accepted] = _accepted(sent)
    question, answer = _exchange(await _described(api, accepted["id"]))
    assert (question, answer) == _exchange(accepted)
    assert [message["id"] for message in await _shown(api, thread_id)] == [question]
    assert answer is not None


async def test_a_turn_that_never_started_names_no_messages(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))
    thread_id = await _thread(api)
    first = _send(api, thread_id, ALPHA)
    await _answering(runtime, ALPHA)
    second = _send(api, thread_id, BRAVO)
    [waiting] = await _waiting(runtime, 1)

    await api.delete(f"/v1/turn-requests/{waiting.id}", headers=bearer(TOKEN))
    gate.set()
    _, withdrawn = await asyncio.gather(first, second)

    assert [_exchange(described) for described in _accepted(withdrawn)] == [(None, None)]
    ended = await _described(api, str(waiting.id))
    assert (ended["status"], _exchange(ended)) == ("withdrawn", (None, None))


# ------------------------------------------------------------------------- Steer ---


async def test_a_steer_interrupts_the_answer_and_runs_ahead_of_the_queue(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """ "Stop and handle this now": the running answer ends where it is and keeps what it
    wrote, the steer is answered next — ahead of a message queued before it — and the model
    is told the answer above it was cut short, rather than left to read it as finished."""
    gate = asyncio.Event()
    bodies: list[dict[str, Any]] = []
    runtime = install(api_app, paused(gate, ["Mitosis is ", "how one"], bodies=bodies))
    thread_id = await _thread(api)
    first = _send(api, thread_id, ALPHA)
    interrupted = await _answering(runtime, ALPHA)
    queued = _send(api, thread_id, BRAVO)
    await _waiting(runtime, 1)

    steered = _send(api, thread_id, CHARLIE, mode="steer")
    responses = await asyncio.gather(first, queued, steered)

    assert _kinds(responses[0])[-1] == EventKind.STOPPED.value
    assert _events(responses[0].text)[-1][1]["by"] == student
    assert _kinds(responses[2])[-1] == EventKind.DONE.value
    assert await _asked(api, thread_id) == [ALPHA, CHARLIE, BRAVO]
    stopped = await _generation(runtime, interrupted)
    assert stopped.status is GenerationStatus.CANCELLED
    assert str(stopped.interrupted_by_user_id) == student
    assert await _ledger(runtime, interrupted) is LedgerStatus.SETTLED
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    [_, cut_short, *_] = detail["messages"]
    assert cut_short["content"] == "Mitosis is how one"
    assert cut_short["stopped_by_user_id"] == student
    [_, shown_to_steer, shown_after] = _streamed(bodies)
    redirected = assembly.REDIRECTED.format(by="The student")
    assert redirected in shown_to_steer and "Mitosis is how one" in shown_to_steer
    assert BRAVO not in shown_to_steer
    assert redirected not in shown_after


async def test_a_steer_with_nothing_running_is_an_ordinary_turn(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    runtime = install(api_app, answering())
    thread_id = await _thread(api)

    sent = await _send(api, thread_id, ALPHA, mode="steer")

    assert _kinds(sent)[-1] == EventKind.DONE.value
    assert ANSWER in sent.text
    async with runtime.database.session() as session:
        assert (await session.execute(select(Generation.status))).scalar_one() is (
            GenerationStatus.COMPLETE
        )


# ------------------------------------------------------------------- the worker ---


async def test_a_turn_stopped_before_a_worker_picked_it_up_runs_nothing_and_costs_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """A Stop is kept until the worker arrives (`INTERRUPT_TTL`), so a turn stopped while
    waiting for one stops the moment it starts: no provider call, the reservation released
    whole, and nothing that follows an answer."""
    calls: list[dict[str, Any]] = []
    runtime = _parked(api_app, install(api_app, paused(asyncio.Event(), bodies=calls)))
    thread_id = await _thread(api)
    sending = _send(api, thread_id, ALPHA)
    [(_, (generation_id,), _)] = await _until(
        lambda: _dispatches(runtime), "the turn was dispatched"
    )

    stop = await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer(TOKEN))
    outcome = await jobs.run_turn(_worker(runtime), generation_id)
    sent = await sending

    assert stop.json()["status"] == GenerationStatus.QUEUED.value
    assert outcome == "ran"
    assert _kinds(sent)[-1] == EventKind.STOPPED.value
    assert calls == []
    gid = uuid.UUID(generation_id)
    assert (await _generation(runtime, gid)).status is GenerationStatus.CANCELLED
    assert await _ledger(runtime, gid) is LedgerStatus.RELEASED
    assert [name for name, _, _ in await _dispatches(runtime) or []] == [conductor.RUN_TURN]


async def _dispatches(runtime: ChatRuntime) -> list[tuple[str, tuple[str, ...], str]] | None:
    queue: object = runtime.queue
    assert isinstance(queue, InlineQueue)
    return list(queue.jobs) or None


async def test_a_redelivered_turn_is_not_run_twice(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """ARQ may deliver a job again after a worker restart; the generation is claimed
    `queued → streaming` first, so a second delivery finds nothing to run."""
    runtime = install(api_app, answering())
    thread_id = await _thread(api)
    assert (await _send(api, thread_id, ALPHA)).status_code == status.HTTP_200_OK
    await InlineQueue.settle()
    async with runtime.database.session() as session:
        generation_id = (await session.execute(select(Generation.id))).scalar_one()

    again = await jobs.run_turn(_worker(runtime), str(generation_id))

    assert again == "not_queued"
    assert (await _generation(runtime, generation_id)).status is GenerationStatus.COMPLETE


async def test_the_sweeper_closes_a_turn_no_worker_came_for_and_moves_the_queue_on(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """A crashed worker delays a thread; it never stops it. The abandoned turn is closed as
    the platform's failure — free, and told to the student as one (§20.5) — and the message
    waiting behind it starts."""
    runtime = _parked(api_app, install(api_app, answering()), turn_pickup_grace_seconds=0.0)
    thread_id = await _thread(api)
    abandoned = _send(api, thread_id, ALPHA)
    [(_, (first_id,), _)] = await _until(lambda: _dispatches(runtime), "ALPHA was dispatched")
    waiting = _send(api, thread_id, BRAVO)
    await _waiting(runtime, 1)

    repaired = await conductor.sweep(runtime, datetime.now(UTC))
    dispatched = await _dispatches(runtime) or []
    [(name, (second_id,), _)] = dispatched[1:]
    await jobs.run_turn(_worker(runtime), second_id)
    closed, answered = await asyncio.gather(abandoned, waiting)

    assert repaired >= 1
    assert name == conductor.RUN_TURN
    assert _events(closed.text)[-1] == (EventKind.ERROR.value, {"code": "provider_unavailable"})
    assert _kinds(answered)[-1] == EventKind.DONE.value
    first = uuid.UUID(first_id)
    assert (await _generation(runtime, first)).status is GenerationStatus.FAILED
    assert await _ledger(runtime, first) is LedgerStatus.RELEASED
    assert await _asked(api, thread_id) == [ALPHA, BRAVO]
    async with runtime.database.session() as session:
        statuses = (await session.execute(select(TurnRequest.status))).scalars().all()
        blank = (
            (
                await session.execute(
                    select(Message.deleted_at).where(Message.role == MessageRole.ASSISTANT)
                )
            )
            .scalars()
            .all()
        )
    assert set(statuses) == {TurnRequestStatus.DONE}
    assert sum(1 for hidden in blank if hidden is not None) == 1, "the empty answer is hidden"


async def test_the_sweeper_leaves_a_turn_whose_worker_is_alive(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The heartbeat is the whole difference between slow and dead."""
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, ["Mitosis is "]))
    runtime = replace(
        runtime, settings=runtime.settings.model_copy(update={"turn_pickup_grace_seconds": 0.0})
    )
    setattr(api_app.state, STATE_ATTRIBUTE, runtime)
    thread_id = await _thread(api)
    sending = _send(api, thread_id, ALPHA)
    generation_id = await _answering(runtime, ALPHA)

    repaired = await conductor.sweep(runtime, datetime.now(UTC))
    still = await _generation(runtime, generation_id)
    gate.set()
    sent = await sending

    assert repaired == 0
    assert still.status is GenerationStatus.STREAMING
    assert _kinds(sent)[-1] == EventKind.DONE.value


async def test_the_sweeper_leaves_a_turn_still_waiting_for_a_busy_worker(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """After a burst every interactive worker is busy and started turns wait in the broker.
    That is a backlog, not a lost dispatch: closing it would turn a burst into hundreds of
    hard failures (REPORT §4.5's saturation run had 1,335 waiting)."""
    runtime = _parked(api_app, install(api_app, answering()), turn_pickup_grace_seconds=0.0)
    thread_id = await _thread(api)
    sending = _send(api, thread_id, ALPHA)
    [(_, (generation_id,), _)] = await _until(lambda: _dispatches(runtime), "ALPHA was dispatched")
    job = job_key_prefix + f"{conductor.RUN_TURN}:{generation_id}"
    await runtime.redis.client.set(job, "waiting in the broker", ex=60)
    try:
        repaired = await conductor.sweep(runtime, datetime.now(UTC))
        waiting = await _generation(runtime, uuid.UUID(generation_id))
    finally:
        await runtime.redis.client.delete(job)

    assert repaired == 0
    assert waiting.status is GenerationStatus.QUEUED
    await jobs.run_turn(_worker(runtime), generation_id)
    assert _kinds(await sending)[-1] == EventKind.DONE.value


async def test_a_turn_whose_job_is_cancelled_is_closed_and_told(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """A worker shutting down, or ARQ's own ceiling, cancels the job mid-answer. The turn used
    to be left `streaming` with no terminal event, so its student waited for good (REPORT
    §4.3): now it is closed as the platform's failure, free, and the student is told."""
    gate = asyncio.Event()
    runtime = _parked(api_app, install(api_app, paused(gate, ["Mitosis is "])))
    thread_id = await _thread(api)
    sending = _send(api, thread_id, ALPHA)
    [(_, (generation_id,), _)] = await _until(lambda: _dispatches(runtime), "ALPHA was dispatched")
    running = asyncio.create_task(jobs.run_turn(_worker(runtime), generation_id))
    await _answering(runtime, ALPHA)

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    sent = await sending
    gate.set()

    assert _events(sent.text)[-1] == (EventKind.ERROR.value, {"code": "provider_unavailable"})
    gid = uuid.UUID(generation_id)
    assert (await _generation(runtime, gid)).status is GenerationStatus.FAILED
    assert await _ledger(runtime, gid) is LedgerStatus.RELEASED


async def test_a_turn_still_running_when_its_lease_would_lapse_is_closed_free(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No action outlives its lease (`admitted_work_ceiling`): `release_stranded` would close
    it under itself. Run out of time, a turn ends as a provider failure — free, told."""
    gate = asyncio.Event()
    runtime = _parked(api_app, install(api_app, paused(gate, ["Mitosis is "])))
    lease = runtime.settings.metering_concurrency_lease_seconds
    monkeypatch.setattr(credit_service, "SETTLE_MARGIN", timedelta(seconds=lease - 3))
    thread_id = await _thread(api)
    sending = _send(api, thread_id, ALPHA)
    [(_, (generation_id,), _)] = await _until(lambda: _dispatches(runtime), "ALPHA was dispatched")

    outcome = await jobs.run_turn(_worker(runtime), generation_id)
    sent = await sending
    gate.set()

    assert outcome == "out_of_time"
    assert _events(sent.text)[-1] == (EventKind.ERROR.value, {"code": "provider_unavailable"})
    gid = uuid.UUID(generation_id)
    assert (await _generation(runtime, gid)).status is GenerationStatus.FAILED
    assert await _ledger(runtime, gid) is LedgerStatus.RELEASED


# -------------------------------------------------------------- the sweep's schedule ---


async def _sweeps(runtime: ChatRuntime) -> list[DueWork]:
    async with runtime.database.session() as session:
        found = await session.execute(
            select(DueWork).where(DueWork.kind == conductor.SWEEP_STALLED_TURNS)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
    return rows


async def test_the_sweep_is_seeded_due_now_and_once(api_app: FastAPI) -> None:
    """§24.4's bootstrap and self-heal: due immediately, so a restart after an incident
    repairs what it left at once — and two dispatchers seeding at boot insert one row."""
    runtime: ChatRuntime = getattr(api_app.state, STATE_ATTRIBUTE)
    now = datetime.now(UTC)

    await conductor.ensure_chat_schedules(runtime.database, now)
    await conductor.ensure_chat_schedules(runtime.database, now)

    [row] = await _sweeps(runtime)
    assert row.next_run_at <= now


async def test_a_sweep_schedules_the_next_one_before_it_repairs_anything(
    api_app: FastAPI,
) -> None:
    runtime: ChatRuntime = getattr(api_app.state, STATE_ATTRIBUTE)

    repaired = await jobs.sweep_stalled_turns(_worker(runtime))

    assert repaired == 0
    [row] = await _sweeps(runtime)
    assert row.next_run_at > datetime.now(UTC)


def test_the_dispatcher_seeds_the_sweep_at_startup() -> None:
    """The dispatcher runs every enabled block's declared seeders before it polls
    (`eulen/scheduler.py::serve`), so what this schedule needs is to be one of them —
    declared by the block that defines it, rather than named in a list beside it."""
    assert conductor.ensure_chat_schedules in seeders(MANIFESTS)


# ------------------------------------------------------------ auto-resume ---


async def _spend_window(runtime: ChatRuntime, user_id: str) -> Decimal:
    """Charge a Plus student's 5-hour window past its end, as finished work would, so no
    message starts until the refill has covered the deficit — and return what was charged,
    so a test can give it back."""
    return await windows.overdraw(runtime.database, runtime.metered.credits, uuid.UUID(user_id))


async def test_a_message_sent_to_a_spent_window_waits_for_it_and_then_runs(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """Auto-resume, on by default (founder decision 2026-12-13): a message whose author's
    window has nothing left is not refused. It waits in its thread's queue with the instant
    the window has something again, and the stalled-turn sweep starts it once it does: at
    that instant, or sooner where the balance comes back sooner."""
    runtime = install(api_app, answering())
    charged = await _spend_window(runtime, student)
    thread_id = await _thread(api)
    sent = _send(api, thread_id, ALPHA)

    [waiting] = await _waiting(runtime, 1)
    assert waiting.resume_at is not None
    assert waiting.resume_at > datetime.now(UTC)
    assert waiting.generation_id is None
    detail = (await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))).json()
    [queued] = detail["turns"]["queue"]
    assert queued["content"] == ALPHA
    assert datetime.fromisoformat(queued["resume_at"]) == waiting.resume_at

    # While the window is spent, a sweep leaves it waiting.
    await conductor.sweep(runtime, datetime.now(UTC))
    assert (await _waiting(runtime, 1))[0].status is TurnRequestStatus.PENDING

    # The balance comes back before its instant, and the sweep starts it.
    await windows.charge(runtime.database, runtime.metered.credits, uuid.UUID(student), -charged)
    await conductor.sweep(runtime, datetime.now(UTC))
    answered = await sent

    assert answered.status_code == status.HTTP_200_OK, answered.text
    events = _events(answered.text)
    waits = [payload for kind, payload in events if kind == EventKind.WAITING.value]
    assert waits and "resume_at" in waits[0]
    assert events[-1][0] == EventKind.DONE.value
    assert await _asked(api, thread_id) == [ALPHA]

    # The answer's last event goes out before `conclude` closes the submission.
    async def closed() -> TurnRequest | None:
        async with runtime.database.session() as session:
            found = await session.get(TurnRequest, waiting.id)
            return found if found and found.status is TurnRequestStatus.DONE else None

    assert (await _until(closed, "the submission was closed")).resume_at is None


async def test_a_message_started_on_what_is_left_ends_and_the_next_waits_out_the_deficit(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """§32.155, where the student meets it: a message starts while its author's windows have
    anything left, runs to its end however much it costs, and is charged all of it once it has
    finished. The window is then in deficit, and the next message waits until the refill has
    covered it."""
    # One answer that costs about 300 credits: more than twice Plus's whole 5-hour window.
    runtime = install(api_app, answering(prompt_tokens=1_000_000))
    # One credit is left of the 5-hour window, and less than this answer costs of the 5-day one.
    window = await windows.leave(
        runtime.database, runtime.metered.credits, uuid.UUID(student), Decimal(1)
    )
    thread_id = await _thread(api)

    answered = await _send(api, thread_id, ALPHA)

    assert answered.status_code == status.HTTP_200_OK, answered.text
    assert _kinds(answered)[-1] == EventKind.DONE.value
    async with runtime.database.session() as session:
        [entry] = (await session.execute(select(CreditLedgerEntry))).scalars().all()
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits is not None and entry.charged_credits > window

    later = _send(api, thread_id, BRAVO)
    [waiting] = await _waiting(runtime, 1)
    assert waiting.content == BRAVO
    assert waiting.resume_at is not None
    assert waiting.resume_at > datetime.now(UTC)
    later.cancel()
    await asyncio.gather(later, return_exceptions=True)


async def test_a_waiting_message_holds_back_only_its_own_authors_later_ones(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """A message waiting for its author's window keeps its author's order: what they send after
    it waits behind it rather than overtaking it."""
    runtime = install(api_app, answering())
    await _spend_window(runtime, student)
    thread_id = await _thread(api)
    first = _send(api, thread_id, ALPHA)
    await _waiting(runtime, 1)
    second = _send(api, thread_id, BRAVO)
    [earlier, later] = await _waiting(runtime, 2)

    assert earlier.content == ALPHA
    assert earlier.resume_at is not None
    assert later.content == BRAVO
    assert later.resume_at is None
    for task in (first, second):
        task.cancel()
    await asyncio.gather(first, second, return_exceptions=True)


async def test_with_auto_resume_off_a_spent_window_refuses_the_message(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The student's own switch: turned off, a message sent to a spent window is refused at once
    with the typed block and its reset instant, and nothing is left waiting."""
    install(api_app, answering())
    turned = await api.patch(
        "/v1/me/preferences", json={"auto_resume": False}, headers=bearer(TOKEN)
    )
    assert turned.status_code == status.HTTP_200_OK, turned.text
    assert turned.json()["auto_resume"] is False
    assert (await api.get("/v1/me", headers=bearer(TOKEN))).json()["auto_resume"] is False
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    await _spend_window(runtime, student)
    thread_id = await _thread(api)

    refused = await _send(api, thread_id, ALPHA)

    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    error = refused.json()["error"]
    assert error["code"] == "window_exhausted"
    assert error["details"]["reset_at"] is not None
    async with runtime.database.session() as session:
        pending = (
            await session.execute(
                select(func.count())
                .select_from(TurnRequest)
                .where(TurnRequest.status == TurnRequestStatus.PENDING)
            )
        ).scalar_one()
    assert pending == 0


async def test_auto_resume_is_on_until_the_student_turns_it_off(
    api: httpx2.AsyncClient, student: str
) -> None:
    me = (await api.get("/v1/me", headers=bearer(TOKEN))).json()
    assert me["auto_resume"] is True

    off = await api.patch("/v1/me/preferences", json={"auto_resume": False}, headers=bearer(TOKEN))
    on = await api.patch("/v1/me/preferences", json={"auto_resume": True}, headers=bearer(TOKEN))
    untouched = await api.patch("/v1/me/preferences", json={}, headers=bearer(TOKEN))

    assert off.json()["auto_resume"] is False
    assert on.json()["auto_resume"] is True
    assert untouched.json()["auto_resume"] is True
