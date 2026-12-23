"""The follow-up questions' job, driven the way the worker drives it (§7.11, §32.124).

What the call is sent and what is kept of its answer are held without a database in
`test_follow_ups.py`. These hold what only a real thread can: that the questions are stored on the
answer and read back with it, that the call is Eulen's cost and never the student's, that only an
answer delivered whole gets them, that a retry makes no second call, that a failure leaves the
answer as it was, and that watchers of the thread are told.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx
import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import func, select, update

from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import CreditLedgerEntry, LedgerLine
from eulen.accounts.models import Role
from eulen.chat import follow_ups, jobs
from eulen.chat import service as chat_service
from eulen.chat.models import Generation, GenerationStatus, Message, MessageRole, Thread
from eulen.chat.runtime import ChatRuntime
from eulen.chat.streaming import Event, EventKind
from eulen.inference import structured
from tests.conftest import StubIdentityProvider, bearer, become
from tests.eulen.chat.conftest import install
from tests.eulen.chat.test_jobs import TOKEN, _cost_events, _ctx, _sign_in
from tests.eulen.inference.conftest import (
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)

pytestmark = pytest.mark.usefixtures("api_app")

QUESTION = "What is entropy?"
ANSWERED = "Entropy measures how many ways a system can be arranged."
PROPOSED = ["1. How is entropy measured?", "What is entropy", "Why does entropy always increase?"]


def _provider(
    proposed: list[str] | None = None, *, status_code: int = 200
) -> tuple[Callable[[httpx.Request], httpx.Response], list[dict[str, Any]]]:
    """Answers each turn with `ANSWERED` and the follow-up call with `proposed`; everything else
    gets plain prose. Returns the bodies sent, with their purpose."""
    sent: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = json.loads(request.content)
        purpose = request.headers.get("X-Eulen-Purpose", "")
        sent.append({"purpose": purpose, **body})
        if body.get("stream"):
            return stream_response(
                [
                    chunk_payload(delta={"content": ANSWERED}),
                    chunk_payload(delta={}, finish_reason="stop"),
                    chunk_payload(usage=usage_payload(prompt_tokens=200, completion_tokens=20)),
                ]
            )
        if purpose == Purpose.FOLLOW_UPS.value:
            if status_code != 200:
                return httpx.Response(status_code, json={"error": "unavailable"})
            content = json.dumps({"questions": PROPOSED if proposed is None else proposed})
            return httpx.Response(200, json=completion_payload(content=content))
        return httpx.Response(200, json=completion_payload(content="a short note"))

    return respond, sent


def _calls(sent: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [body for body in sent if body["purpose"] == Purpose.FOLLOW_UPS.value]


async def _answered(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """One answered turn through the API: `(thread_id, question_id, answer_id)`."""
    await _sign_in(api, identity)
    opened = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert opened.status_code == status.HTTP_201_CREATED
    thread_id = uuid.UUID(opened.json()["id"])
    sent = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": QUESTION}, headers=bearer(TOKEN)
    )
    assert sent.status_code == status.HTTP_200_OK, sent.text
    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    [question, answer] = read.json()["messages"]
    return thread_id, uuid.UUID(question["id"]), uuid.UUID(answer["id"])


def _announced(monkeypatch: pytest.MonkeyPatch, runtime: ChatRuntime) -> list[tuple[str, Event]]:
    """Keep what is published on thread activity streams."""
    published: list[tuple[str, Event]] = []

    async def publish(thread_id: str, event: Event) -> Event:
        published.append((thread_id, event))
        return event

    monkeypatch.setattr(runtime.activity, "publish", publish)
    return published


async def test_the_questions_are_written_beneath_the_answer_and_read_with_it(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    respond, sent = _provider()
    runtime = install(api_app, respond)
    thread_id, _, answer_id = await _answered(api, identity)
    announced = _announced(monkeypatch, runtime)

    assert await jobs.generate_follow_ups(_ctx(runtime), str(answer_id)) == "written"

    # The list marker gone, and the question just asked dropped.
    expected = ["How is entropy measured?", "Why does entropy always increase?"]
    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    [question, answer] = read.json()["messages"]
    assert answer["follow_ups"] == expected
    assert question["follow_ups"] == []
    [(thread, event)] = announced
    assert thread == str(thread_id)
    assert event.kind is EventKind.FOLLOW_UPS
    assert event.data == {"message_id": str(answer_id), "questions": expected}

    # The call reads the question and the answer, and nothing else.
    [call] = _calls(sent)
    [system, user, schema] = call["messages"]
    assert schema["content"].startswith(structured.SCHEMA_INSTRUCTION.split("{schema}")[0])
    assert system["content"] == follow_ups.FOLLOW_UPS_INSTRUCTION
    assert QUESTION in user["content"]
    assert ANSWERED in user["content"]


async def test_the_questions_are_asked_for_in_the_words_of_what_the_person_does(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """A lecturer's next question is not a student's (§8.3.1), in their own conversation."""
    respond, sent = _provider()
    runtime = install(api_app, respond)
    thread_id, _, answer_id = await _answered(api, identity)
    async with runtime.database.session() as session:
        thread = await session.get(Thread, thread_id)
        assert thread is not None
        owner = thread.user_id
    await become(runtime.database, owner, Role.LECTURER)

    assert await jobs.generate_follow_ups(_ctx(runtime), str(answer_id)) == "written"

    [call] = _calls(sent)
    instruction = call["messages"][0]["content"]
    assert follow_ups.FOR_ROLE[Role.LECTURER] in instruction
    assert follow_ups.FOR_ROLE[Role.STUDENT] not in instruction


async def test_the_call_is_eulens_cost_and_never_the_students(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§18.9 Group A (founder decision, 2026-12-14): streamed with no student, and no ledger line,
    action or retention of the student's is touched."""
    respond, _ = _provider()
    runtime = install(api_app, respond)
    _, _, answer_id = await _answered(api, identity)
    async with runtime.database.session() as session:
        actions_before = await session.scalar(select(func.count()).select_from(CreditLedgerEntry))
        lines_before = await session.scalar(select(func.count()).select_from(LedgerLine))
    events = _cost_events(monkeypatch, runtime)

    await jobs.generate_follow_ups(_ctx(runtime), str(answer_id))

    [event] = [event for event in events if event.purpose == Purpose.FOLLOW_UPS.value]
    assert event.user_id is None
    assert event.reservation_id is None
    async with runtime.database.session() as session:
        assert (
            await session.scalar(select(func.count()).select_from(CreditLedgerEntry))
            == actions_before
        )
        assert await session.scalar(select(func.count()).select_from(LedgerLine)) == lines_before


async def test_a_retried_job_makes_no_second_call(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    respond, sent = _provider()
    runtime = install(api_app, respond)
    _, _, answer_id = await _answered(api, identity)

    assert await jobs.generate_follow_ups(_ctx(runtime), str(answer_id)) == "written"
    assert await jobs.generate_follow_ups(_ctx(runtime), str(answer_id)) == "already_written"
    assert len(_calls(sent)) == 1


async def test_an_answer_none_would_help_gets_none_and_nothing_is_announced(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    respond, _ = _provider([])
    runtime = install(api_app, respond)
    _, _, answer_id = await _answered(api, identity)
    announced = _announced(monkeypatch, runtime)

    assert await jobs.generate_follow_ups(_ctx(runtime), str(answer_id)) == "none"
    assert announced == []
    async with runtime.database.session() as session:
        answer = await session.get(Message, answer_id)
        assert answer is not None
        assert answer.follow_ups == []


async def test_a_failed_call_leaves_the_answer_without_questions(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    respond, _ = _provider(status_code=503)
    runtime = install(api_app, respond)
    _, _, answer_id = await _answered(api, identity)

    assert await jobs.generate_follow_ups(_ctx(runtime), str(answer_id)) == "failed"
    async with runtime.database.session() as session:
        answer = await session.get(Message, answer_id)
        assert answer is not None
        assert answer.follow_ups == []


async def test_nothing_is_asked_while_they_are_switched_off(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    respond, sent = _provider()
    runtime = install(api_app, respond)
    _, _, answer_id = await _answered(api, identity)
    off = replace(
        runtime, settings=runtime.settings.model_copy(update={"follow_ups_enabled": False})
    )

    assert await jobs.generate_follow_ups(_ctx(off), str(answer_id)) == "disabled"
    assert _calls(sent) == []


async def test_only_an_answer_delivered_whole_is_a_candidate(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """A student's message, and an answer that was stopped, get no questions and cost nothing."""
    respond, sent = _provider()
    runtime = install(api_app, respond)
    _, question_id, answer_id = await _answered(api, identity)

    assert await jobs.generate_follow_ups(_ctx(runtime), str(question_id)) == "not_a_candidate"

    async with runtime.database.session() as session:
        await session.execute(
            update(Generation)
            .where(Generation.message_id == answer_id)
            .values(status=GenerationStatus.CANCELLED)
        )
    assert await jobs.generate_follow_ups(_ctx(runtime), str(answer_id)) == "not_a_candidate"
    assert _calls(sent) == []


async def test_a_departed_members_copy_of_the_answer_gets_the_same_questions(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """A departure snapshot's copy of an answer is the same answer (§16.5.1)."""
    respond, _ = _provider()
    runtime = install(api_app, respond)
    thread_id, _, answer_id = await _answered(api, identity)
    async with runtime.database.session() as session:
        original = await session.get(Message, answer_id)
        assert original is not None
        owner = await session.get(Thread, original.thread_id)
        assert owner is not None
        copy_thread = await chat_service.create_thread(session, owner.user_id)
        copy = Message(
            thread_id=copy_thread.id,
            role=MessageRole.ASSISTANT,
            content=original.content,
            branch_root_id=uuid.uuid4(),
            sequence=2,
            copied_from_message_id=answer_id,
        )
        session.add(copy)
        await session.flush()
        copy_id = copy.id
        assert thread_id != copy_thread.id

    assert await jobs.generate_follow_ups(_ctx(runtime), str(answer_id)) == "written"
    async with runtime.database.session() as session:
        stored = await session.get(Message, copy_id)
        assert stored is not None
        assert stored.follow_ups == [
            "How is entropy measured?",
            "Why does entropy always increase?",
        ]
