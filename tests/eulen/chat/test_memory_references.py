"""An answer names the memory facts it drew on (`EULEN_UX_BLUEPRINT.md` §6.6: "referenced inline
where relevant"; `MessageResponse.memories`).

A whole turn against the real application: the facts are selected and assembled by the real
code, recorded when the answer is finished, and resolved against the panel on every read.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from fastapi import status

from eulen.chat.models import MessageRole
from eulen.chat.turn import referenced_memories
from eulen.memory.models import MemoryCategory
from eulen.memory.service import RankedMemory
from tests.conftest import StubIdentityProvider, bearer

TOKEN = "memory-reference-student"

pytestmark = pytest.mark.usefixtures("answering_api")


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    identity.issue(TOKEN, subject=f"{TOKEN}-{uuid.uuid4().hex}")
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


async def _remember(api: httpx2.AsyncClient, content: str) -> str:
    created = await api.post("/v1/memories", json={"content": content}, headers=bearer(TOKEN))
    assert created.status_code == status.HTTP_201_CREATED, created.text
    memory_id: str = created.json()["id"]
    return memory_id


async def _answered(api: httpx2.AsyncClient, content: str) -> tuple[str, list[dict[str, Any]]]:
    thread = await api.post("/v1/threads", headers=bearer(TOKEN))
    thread_id: str = thread.json()["id"]
    sent = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": content}, headers=bearer(TOKEN)
    )
    assert sent.status_code == status.HTTP_200_OK, sent.text
    assert "event: done" in sent.text
    return thread_id, await _read(api, thread_id)


async def _read(api: httpx2.AsyncClient, thread_id: str) -> list[dict[str, Any]]:
    detail = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    assert detail.status_code == status.HTTP_200_OK
    messages: list[dict[str, Any]] = detail.json()["messages"]
    return messages


async def test_an_answer_names_the_facts_its_question_touched_as_the_panel_holds_them(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    chemistry = await _remember(api, "I am studying organic chemistry this term")
    await _remember(api, "I prefer worked examples")

    thread_id, (question, answer) = await _answered(api, "Explain chemistry reaction rates")

    assert question["memories"] == []
    assert answer["memories"] == [
        {"id": chemistry, "content": "I am studying organic chemistry this term"}
    ]

    edited = await api.patch(
        f"/v1/memories/{chemistry}",
        json={"content": "I am studying organic chemistry, second year"},
        headers=bearer(TOKEN),
    )
    assert edited.status_code == status.HTTP_200_OK
    (_, answer) = await _read(api, thread_id)
    assert [fact["content"] for fact in answer["memories"]] == [
        "I am studying organic chemistry, second year"
    ]

    removed = await api.delete(f"/v1/memories/{chemistry}", headers=bearer(TOKEN))
    assert removed.status_code == status.HTTP_204_NO_CONTENT
    (_, answer) = await _read(api, thread_id)
    assert answer["memories"] == []


async def test_an_answer_whose_question_touched_no_fact_names_none(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    await _remember(api, "I prefer worked examples")

    _, (_, answer) = await _answered(api, "What is mitosis?")

    assert answer["memories"] == []


def test_another_participants_answer_names_none_of_their_memory() -> None:
    """In a shared thread every participant reads every answer; a reader is shown memory only on an
    answer to their own turn, and only the facts they hold (`held` is the reader's own)."""
    from eulen.chat.router import _memories

    asker, reader, fact = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    answer: Any = SimpleNamespace(role=MessageRole.ASSISTANT, memory_ids=[fact])
    question: Any = SimpleNamespace(role=MessageRole.USER, memory_ids=[fact])

    assert _memories(answer, asker, reader, {fact: "theirs"}) == ()
    assert _memories(question, asker, asker, {fact: "theirs"}) == ()
    assert _memories(answer, asker, asker, {}) == ()
    assert [ref.content for ref in _memories(answer, asker, asker, {fact: "mine"})] == ["mine"]


def _ranked(matched: bool) -> RankedMemory:
    return RankedMemory(
        id=uuid.uuid4(),
        content="fact",
        category=MemoryCategory.PREFERENCE,
        score=0.5,
        matched=matched,
    )


def test_only_matched_facts_the_assembler_kept_are_named() -> None:
    """Region B is trimmed from its end (`context._fit_region_b`): a fact trimmed away was never
    in the answer's context, so it is not named even though the question touched it."""
    first, unmatched, third, trimmed = (
        _ranked(True),
        _ranked(False),
        _ranked(True),
        _ranked(True),
    )
    prepared: Any = SimpleNamespace(memory_selection=(first, unmatched, third, trimmed))

    kept = referenced_memories(prepared, SimpleNamespace(dropped_memories=1))  # type: ignore[arg-type]
    never_assembled = referenced_memories(prepared, None)

    assert kept == [first.id, third.id]
    assert never_assembled == []
