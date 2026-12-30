"""The work record's job and its readers, driven the way the worker drives them (§8.6.1, §32.123).

The rules the record keeps are held without a database in `test_work.py`. These hold what only a
real thread can: that the job is asked only when a record is due, that a retry makes no second
call, that the call is charged to the turn that caused it, and that what it records reaches the
next turn of the thread and every agent run started from it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import func, select

from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import CreditLedgerEntry, LedgerLine
from eulen.accounts.models import User
from eulen.agent import context as agent_context
from eulen.chat import jobs, work
from eulen.chat import service as chat_service
from eulen.chat.models import Generation, Message, MessageRole, WorkRecordRow
from eulen.inference import structured
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import install
from tests.eulen.chat.test_jobs import TOKEN, _ctx, _on_plus, _sign_in
from tests.eulen.inference.conftest import (
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)

pytestmark = pytest.mark.usefixtures("api_app")

GOAL = "I need to write a 2,000 word literature review on sleep and memory"
QUESTIONS = (
    f"{GOAL}, due next Friday.",
    "Which studies should it start from?",
    "Now write the introduction section please.",
)
ANSWERED = "Here is the introduction section, about 300 words, framing sleep and memory."

UPDATE = {
    "objective": {
        "text": "A 2,000-word literature review on sleep and memory",
        "message": 1,
        "quote": GOAL,
    },
    "add_criteria": [
        {
            "text": "About 2,000 words",
            "origin": "student",
            "message": 1,
            "quote": "2,000 word literature review",
        },
        {"text": "Due next Friday", "origin": "student", "message": 1, "quote": "due next Friday"},
    ],
    "add_milestones": ["Introduction", "Body", "Conclusion"],
    "milestone_status": [
        {"key": 3, "status": "done", "message": 6, "quote": "Here is the introduction section"},
        {"key": 3, "status": "done", "message": 5, "quote": "write the introduction section"},
    ],
    "next_step": "Draft the body from the studies chosen",
}
"""The evaluator's answer: the objective and two requirements from the student's words, three
stages, and the first stage claimed done twice — once on the answer that wrote it, once on the
student's request for it, which the code refuses."""


def _provider(
    update: dict[str, Any] | None, *, status_code: int = 200
) -> tuple[Callable[[httpx2.Request], httpx2.Response], list[dict[str, Any]]]:
    """Answers each turn with `ANSWERED` and the work-record call with `update`; everything else
    gets plain prose. Returns the bodies sent, by purpose, so a test can read what went out."""
    sent: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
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
        if purpose == Purpose.WORK_RECORD.value:
            if status_code != 200:
                return httpx2.Response(status_code, json={"error": "unavailable"})
            return httpx2.Response(200, json=completion_payload(content=json.dumps(update)))
        return httpx2.Response(200, json=completion_payload(content="a short note"))

    return respond, sent


async def _conversation(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Any,
    questions: tuple[str, ...],
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """One thread, one turn per question, through the API: `(thread_id, answer ids)`. The
    student is on Plus, because a piece of work takes more turns than Idle's one session."""
    await _sign_in(api, identity)
    await _on_plus(api, subscribe)
    opened = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert opened.status_code == status.HTTP_201_CREATED
    thread_id = uuid.UUID(opened.json()["id"])
    for question in questions:
        sent = await api.post(
            f"/v1/threads/{thread_id}/messages", json={"content": question}, headers=bearer(TOKEN)
        )
        assert sent.status_code == status.HTTP_200_OK, sent.text
    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    answers = [
        uuid.UUID(message["id"])
        for message in read.json()["messages"]
        if message["role"] == MessageRole.ASSISTANT.value
    ]
    return thread_id, answers


def _calls(sent: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [body for body in sent if body["purpose"] == Purpose.WORK_RECORD.value]


async def test_a_due_record_is_written_from_what_the_messages_prove(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider, subscribe: Any
) -> None:
    respond, sent = _provider(UPDATE)
    runtime = install(api_app, respond)
    thread_id, answers = await _conversation(api, identity, subscribe, QUESTIONS)

    outcome = await jobs.maintain_work_record(_ctx(runtime), str(answers[-1]))

    assert outcome == "recorded"
    [call] = _calls(sent)
    [message, schema] = call["messages"]
    assert schema["content"].startswith(structured.SCHEMA_INSTRUCTION.split("{schema}")[0])
    assert message["content"].startswith(work.MAINTENANCE_INSTRUCTION)
    assert "Message 6, your answer:" in message["content"]
    async with runtime.database.session() as session:
        path = await chat_service.active_path(session, thread_id)
        latest = await work.latest_on(session, thread_id, [row.id for row in path])
    assert latest is not None
    assert latest.through_message_id == answers[-1]
    record = latest.record
    assert record.objective is not None
    assert record.objective.quote == GOAL
    assert [c.text for c in record.criteria] == ["About 2,000 words", "Due next Friday"]
    [introduction, body, conclusion] = record.milestones
    assert introduction.status is work.MilestoneStatus.DONE
    assert introduction.evidence is not None
    assert introduction.evidence.message_id == answers[-1]
    assert body.status is conclusion.status is work.MilestoneStatus.PENDING
    assert record.next_step == "Draft the body from the studies chosen"


async def test_a_short_conversation_is_not_asked_about_and_costs_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider, subscribe: Any
) -> None:
    respond, sent = _provider(UPDATE)
    runtime = install(api_app, respond)
    _, answers = await _conversation(api, identity, subscribe, QUESTIONS[:2])

    assert await jobs.maintain_work_record(_ctx(runtime), str(answers[-1])) == "not_due"
    assert _calls(sent) == []


async def test_a_retried_job_makes_no_second_call(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider, subscribe: Any
) -> None:
    """§24.3's at-least-once delivery: the version is claimed before anything is spent."""
    respond, sent = _provider(UPDATE)
    runtime = install(api_app, respond)
    thread_id, answers = await _conversation(api, identity, subscribe, QUESTIONS)

    first = await jobs.maintain_work_record(_ctx(runtime), str(answers[-1]))
    second = await jobs.maintain_work_record(_ctx(runtime), str(answers[-1]))

    assert first == "recorded"
    assert second in {"already_claimed", "not_due"}
    assert len(_calls(sent)) == 1
    async with runtime.database.session() as session:
        rows = await session.scalar(
            select(func.count())
            .select_from(WorkRecordRow)
            .where(WorkRecordRow.thread_id == thread_id)
        )
    assert rows == 1


async def test_the_call_is_charged_to_the_turn_that_caused_it(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider, subscribe: Any
) -> None:
    """§18.6's post-turn work: one line on the answering turn's own action, never a second
    action."""
    respond, _ = _provider(UPDATE)
    runtime = install(api_app, respond)
    _, answers = await _conversation(api, identity, subscribe, QUESTIONS)
    async with runtime.database.session() as session:
        actions_before = await session.scalar(select(func.count()).select_from(CreditLedgerEntry))

    await jobs.maintain_work_record(_ctx(runtime), str(answers[-1]))

    async with runtime.database.session() as session:
        owed = await session.scalar(
            select(Generation.reservation_id).where(Generation.message_id == answers[-1])
        )
        [line] = (
            (
                await session.execute(
                    select(LedgerLine).where(LedgerLine.purpose == Purpose.WORK_RECORD.value)
                )
            )
            .scalars()
            .all()
        )
        actions_after = await session.scalar(select(func.count()).select_from(CreditLedgerEntry))
    assert owed is not None
    assert line.reservation_id == owed
    assert line.post_turn is True
    assert actions_after == actions_before


async def test_a_failed_call_leaves_the_record_as_it_was_and_is_asked_again(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider, subscribe: Any
) -> None:
    """The version a failed call claimed stays empty. Read as the thread's newest record, it would
    take the objective from every turn after it, and from the next call."""
    runtime = install(api_app, _provider(UPDATE, status_code=503)[0])
    thread_id, answers = await _conversation(
        api, identity, subscribe, (*QUESTIONS, "Carry on with the body.", "And the conclusion.")
    )
    async with runtime.database.session() as session:
        first = await session.get(Message, answers[0])
        assert first is not None and first.parent_message_id is not None
        objective = work.Objective(
            text="A literature review", quote=GOAL, message_id=first.parent_message_id
        )
        claimed = await work.claim(session, thread_id=thread_id, through=first)
        assert claimed is not None
        await work.store(session, claimed, work.Record(objective=objective))

    assert await jobs.maintain_work_record(_ctx(runtime), str(answers[3])) == "failed"

    async with runtime.database.session() as session:
        path = await chat_service.active_path(session, thread_id)
        latest = await work.latest_on(session, thread_id, [row.id for row in path])
    assert latest is not None
    assert latest.through_message_id == answers[0]
    assert latest.record.objective == objective

    respond, sent = _provider({"next_step": "Draft the body"})
    runtime = install(api_app, respond)
    assert await jobs.maintain_work_record(_ctx(runtime), str(answers[4])) == "recorded"
    [call] = _calls(sent)
    assert "objective: A literature review" in call["messages"][0]["content"]


async def test_the_record_reaches_the_next_turn_and_every_run_started_from_the_thread(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider, subscribe: Any
) -> None:
    """The handoff: the next turn of the thread reads the record behind its history, and Deep
    Research and Council, which carry the conversation they were started from, read it last."""
    respond, sent = _provider(UPDATE)
    runtime = install(api_app, respond)
    thread_id, answers = await _conversation(api, identity, subscribe, QUESTIONS)
    await jobs.maintain_work_record(_ctx(runtime), str(answers[-1]))

    continued = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "carry on with the body"},
        headers=bearer(TOKEN),
    )
    assert continued.status_code == status.HTTP_200_OK, continued.text
    turn = [body for body in sent if body.get("stream")][-1]
    contents = [message.get("content") for message in turn["messages"]]
    [block] = [c for c in contents if isinstance(c, str) and c.startswith(work.RECORD_OPEN)]
    assert work.TURN_GUIDANCE in block
    assert "Objective: A 2,000-word literature review on sleep and memory" in block
    assert "- [done] Introduction" in block
    assert contents.index(block) < contents.index("carry on with the body")

    async with runtime.database.session() as session:
        owner = (await session.execute(select(User))).scalars().one()
        carried = await agent_context.conversation(session, thread_id, user=owner, limit=20)
    assert carried[-1].content is not None
    assert carried[-1].content.startswith(work.RECORD_OPEN)
    assert work.AGENT_GUIDANCE in carried[-1].content


async def test_a_conversation_with_no_work_records_nothing_and_shows_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider, subscribe: Any
) -> None:
    respond, _ = _provider({})
    runtime = install(api_app, respond)
    thread_id, answers = await _conversation(api, identity, subscribe, QUESTIONS)

    assert await jobs.maintain_work_record(_ctx(runtime), str(answers[-1])) == "no_work"
    async with runtime.database.session() as session:
        path = await chat_service.active_path(session, thread_id)
        assert await work.for_turn(session, thread_id, path) is None
        owner = (await session.execute(select(User))).scalars().one()
        carried = await agent_context.conversation(session, thread_id, user=owner, limit=20)
    assert all(not (message.content or "").startswith(work.RECORD_OPEN) for message in carried)


async def test_an_answer_deleted_before_its_job_ran_writes_no_record(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider, subscribe: Any
) -> None:
    """§7.4: what a student deleted is neither read nor paid for."""
    respond, sent = _provider(UPDATE)
    runtime = install(api_app, respond)
    _, answers = await _conversation(api, identity, subscribe, QUESTIONS)
    deleted = await api.delete(f"/v1/messages/{answers[-1]}", headers=bearer(TOKEN))
    assert deleted.status_code == status.HTTP_204_NO_CONTENT

    assert await jobs.maintain_work_record(_ctx(runtime), str(answers[-1])) == "not_a_candidate"
    assert _calls(sent) == []


async def test_an_answer_that_is_not_one_is_declined(api_app: FastAPI) -> None:
    runtime = install(api_app, _provider(UPDATE)[0])

    assert await jobs.maintain_work_record(_ctx(runtime), str(uuid.uuid4())) == "not_a_candidate"
