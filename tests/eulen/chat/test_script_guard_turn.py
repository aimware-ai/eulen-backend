"""A turn whose model slips into Chinese, against the real application (§32.154).

The real database, the real Redis-backed stream and the real `TurnRunner`, with only the provider
answered in-process (this package's `conftest`): what the student is streamed, what is stored,
and what the rewriting call is sent. The unit rules are held in `test_script_guard.py`.

These tests need Postgres and Redis; the suite skips cleanly without them, as every route-level
test here does (§29.3).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import Attribution, LedgerLine
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.chat import script_guard
from eulen.chat.models import Message, MessageRole
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime
from eulen.chat.streaming import EventKind
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import NO_RETRIEVAL, frames, install
from tests.eulen.inference.conftest import (
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)

TOKEN = "script-guard-student"

THINKING = ("The student asks about evidence. ", "研究者 found none. ", "So I say that.")
ANSWER = ("لا يوجد دليل على ذلك ", "إطلاقًا،所以她 لا يمكنني تأكيده. ", "هذه جملة سليمة.")
"""A thinking trace and an answer with one Chinese word each, as the served model has written
them (`eval/thinking/runs/primary.jsonl`)."""

pytestmark = pytest.mark.usefixtures("answering_api")


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    identity.issue(TOKEN)
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


def slipping(
    rewrites: Sequence[str | None],
    asked: list[dict[str, Any]],
    *,
    thinking: Sequence[str] = THINKING,
    answer: Sequence[str] = ANSWER,
) -> Callable[[httpx2.Request], httpx2.Response]:
    """A provider that streams `thinking` then `answer`, and answers each rewriting call with
    the next of `rewrites` (`None` fails it), keeping the body of each in `asked`. Every other
    call a turn makes is answered as this package's `answering` answers it."""
    remaining = list(rewrites)

    def respond(request: httpx2.Request) -> httpx2.Response:
        body: dict[str, Any] = json.loads(request.content)
        if body.get("stream"):
            payload = [chunk_payload(delta={"reasoning_content": text}) for text in thinking]
            payload += [chunk_payload(delta={"content": text}) for text in answer]
            payload.append(chunk_payload(delta={}, finish_reason="stop"))
            payload.append(
                chunk_payload(usage=usage_payload(prompt_tokens=120, completion_tokens=40))
            )
            return stream_response(payload)
        if body.get("response_format") is not None:
            return httpx2.Response(
                200, json=completion_payload(content=NO_RETRIEVAL.model_dump_json())
            )
        if body["messages"][0]["content"] != script_guard.REWRITE_INSTRUCTION:
            return httpx2.Response(200, json=completion_payload())
        asked.append(body)
        rewrite = remaining.pop(0)
        if rewrite is None:
            return httpx2.Response(500, json={"error": {"message": "unavailable"}})
        return httpx2.Response(200, json=completion_payload(content=rewrite))

    return respond


async def _thread(api: httpx2.AsyncClient) -> str:
    created = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert created.status_code == status.HTTP_201_CREATED
    identifier: str = created.json()["id"]
    return identifier


async def _turn(
    api: httpx2.AsyncClient, content: str, *, thread: str | None = None
) -> tuple[str, str]:
    """Ask `content` in `thread`, or in a new one: the thinking and the answer as they were
    streamed."""
    answered = await api.post(
        f"/v1/threads/{thread or await _thread(api)}/messages",
        headers=bearer(TOKEN),
        json={"content": content},
    )
    assert answered.status_code == status.HTTP_200_OK, answered.text
    events = frames(answered.text)
    assert EventKind.DONE.value in [kind for kind, _ in events]
    return (
        "".join(data["text"] for kind, data in events if kind == EventKind.REASONING.value),
        "".join(data["text"] for kind, data in events if kind == EventKind.DELTA.value),
    )


def _runtime(app: FastAPI) -> ChatRuntime:
    runtime = getattr(app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, ChatRuntime)
    return runtime


async def _stored(app: FastAPI) -> Message:
    async with _runtime(app).database.session() as session:
        return (
            (await session.execute(select(Message).where(Message.role == MessageRole.ASSISTANT)))
            .scalars()
            .one()
        )


async def test_a_slip_is_written_again_before_it_is_streamed_or_stored(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    asked: list[dict[str, Any]] = []
    install(api_app, slipping(["Researchers found none.", "لذلك لا يمكنني تأكيده."], asked))

    thinking, answer = await _turn(api, "هل يوجد دليل على ذلك؟")

    assert thinking == "The student asks about evidence. Researchers found none. So I say that."
    assert answer == "لا يوجد دليل على ذلك إطلاقًا، لذلك لا يمكنني تأكيده. هذه جملة سليمة."
    stored = await _stored(api_app)
    assert (stored.reasoning_content, stored.content) == (thinking, answer)
    assert not script_guard.HAN.search(thinking + answer)

    # One call for each stream's passage, each given the question, the text before and the
    # passage, and none of the conversation.
    assert len(asked) == 2
    for body, passage in zip(
        asked, ("研究者 found none.", "所以她 لا يمكنني تأكيده."), strict=True
    ):
        system, user = body["messages"]
        assert system["content"] == script_guard.REWRITE_INSTRUCTION
        assert "[[QUESTION]]\nهل يوجد دليل على ذلك؟\n[[END QUESTION]]" in user["content"]
        assert f"[[PASSAGE]]\n{passage}\n[[END PASSAGE]]" in user["content"]
        assert body["max_tokens"] == script_guard.REWRITE_OUTPUT_TOKENS


async def test_the_rewriting_calls_are_the_turns_own_cost(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§18.9's governing rule: a call made to answer the student's message is theirs. The
    answer and its two rewrites are three `chat` lines, none of them Eulen's."""
    install(api_app, slipping(["Researchers found none.", "لذلك لا يمكنني تأكيده."], []))

    await _turn(api, "هل يوجد دليل على ذلك؟")

    async with _runtime(api_app).database.session() as session:
        lines = (
            (
                await session.execute(
                    select(LedgerLine).where(LedgerLine.purpose == Purpose.CHAT.value)
                )
            )
            .scalars()
            .all()
        )
    assert len(lines) == 3
    assert {line.attribution for line in lines} == {Attribution.STUDENT}


async def test_a_rewrite_that_fails_leaves_the_answer_as_the_model_wrote_it(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """Nothing is deleted and the turn does not fail: the answer is complete, with its word."""
    install(api_app, slipping([None], [], thinking=()))

    _, answer = await _turn(api, "هل يوجد دليل على ذلك؟")

    assert answer == "".join(ANSWER)
    assert (await _stored(api_app)).content == answer


async def test_chinese_the_person_wrote_is_theirs_and_no_call_is_made(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """A message that holds Chinese characters is not screened: its answer streams as written."""
    asked: list[dict[str, Any]] = []
    quoting = ("The term 回潮 means ", "rehumidification.")
    install(api_app, slipping([], asked, thinking=(), answer=quoting))

    _, answer = await _turn(api, "What does 回潮 mean in tea processing?")

    assert answer == "".join(quoting)
    assert asked == []


async def test_a_follow_up_in_a_conversation_written_in_chinese_is_not_screened(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    subscribe: Callable[..., Awaitable[Subscription]],
) -> None:
    """The person writes the script, whichever of their messages shows it: "continue" after a
    question in Chinese is answered as that conversation is, and no call is made."""
    await subscribe(student, Tier.PLUS)  # the free session is one message
    asked: list[dict[str, Any]] = []
    chinese = ("熵是系统无序程度的量度。", "它在孤立系统中不会减少。")
    install(api_app, slipping([], asked, thinking=(), answer=chinese))
    thread = await _thread(api)

    await _turn(api, "请解释熵", thread=thread)
    _, answer = await _turn(api, "continue", thread=thread)

    assert answer == "".join(chinese)
    assert asked == []


async def test_a_person_who_asks_for_chinese_gets_it_as_written(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """A translation asked for in English holds no Chinese in the request. Naming the
    language is asking for it, so neither the thinking nor the answer is held or sent to be
    written again."""
    asked: list[dict[str, Any]] = []
    considered = ("Water is 水 ", "and fire is 火. ")
    translated = ("In Mandarin, water is 水 ", "and fire is 火.")
    install(api_app, slipping([], asked, thinking=considered, answer=translated))

    thinking, answer = await _turn(api, "How do I say water and fire in Mandarin?")

    assert (thinking, answer) == ("".join(considered), "".join(translated))
    assert asked == []


async def test_a_reply_that_is_not_a_repair_leaves_the_answer_as_the_model_wrote_it(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """The rewriting call answered with a comment of its own: nothing of it reaches the
    answer, which is shown and stored complete, with its word."""
    install(api_app, slipping(["I cannot help with that request."], [], thinking=()))

    _, answer = await _turn(api, "هل يوجد دليل على ذلك؟")

    assert answer == "".join(ANSWER)
    assert (await _stored(api_app)).content == answer
