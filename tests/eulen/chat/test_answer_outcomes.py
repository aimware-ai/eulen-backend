"""A completion that carried no answer is a failed turn, not an empty one (§9.3, §20.5).

It used to be a complete turn: stored, streamed as `done` and settled, so the ledger charged
for an answer nobody received. The measured case is real — one of the 982 recorded complete
generations in `eval/thinking/runs/*.jsonl` carries no answer text and `output_tokens: 2`,
with a settled charge against it (`eval/thinking/REPORT.md`, F1).

What the student is told is the *stream*, so these read the frames rather than only the rows:
`done` must not appear, and the ending must carry `empty_response`, the code that says the
provider answered with nothing (distinct from `provider_unavailable` by decision,
`ErrorCode.EMPTY_RESPONSE`). The hold is released, which the ledger says. An answer of
whitespace alone is nothing to read and ends the same way. The other ending the finish reason
decides — a `length` stop, kept and charged by the founder's 2026-10-17 decision — is
`test_output_bound.py`'s.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

import httpx
import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.chat.models import Generation, GenerationStatus, MessageRole
from eulen.chat.models import Message as MessageRow
from eulen.chat.streaming import Event, EventKind, GenerationStream
from tests.conftest import bearer
from tests.eulen.chat.conftest import frames, install
from tests.eulen.inference.conftest import (
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)

TOKEN = "answer-outcomes"


def stopping(
    *chunks: str, finish_reason: str, completion_tokens: int = 9
) -> Callable[[httpx.Request], httpx.Response]:
    """A provider that streams `chunks` and then says why it stopped.

    The router's own call is answered with prose, which leaves the classification
    unavailable and sends the turn down §10.2's fallback — retrieving nothing here, because
    the suite's settings switch every outbound vendor off (`api_settings` in this package's
    conftest). What these tests need is the *generation's* ending, not a classification.
    """

    def respond(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = json.loads(request.content)
        if not body.get("stream"):
            return httpx.Response(200, json=completion_payload(content="unclassified"))
        payload = [chunk_payload(delta={"content": text}) for text in chunks]
        payload.append(chunk_payload(delta={}, finish_reason=finish_reason))
        payload.append(
            chunk_payload(
                usage=usage_payload(prompt_tokens=120, completion_tokens=completion_tokens)
            )
        )
        return stream_response(payload)

    return respond


async def _thread(api: httpx2.AsyncClient, token: str) -> str:
    created = await api.post("/v1/threads", headers=bearer(token))
    assert created.status_code == status.HTTP_201_CREATED, created.text
    return str(created.json()["id"])


async def _answered(
    api: httpx2.AsyncClient, token: str, thread_id: str
) -> list[tuple[str, dict[str, Any]]]:
    answered = await api.post(
        f"/v1/threads/{thread_id}/messages",
        headers=bearer(token),
        json={"content": "How does mitosis separate chromosomes?"},
    )
    assert answered.status_code == status.HTTP_200_OK, answered.text
    return frames(answered.text)


async def _stored(
    runner: Any,
) -> tuple[GenerationStatus, str | None, str, list[LedgerStatus]]:
    """What the turn left behind: its generation's outcome, the answer, the ledger."""
    async with runner.database.session() as session:
        generation = (await session.execute(select(Generation))).scalars().one()
        assistant = (
            (
                await session.execute(
                    select(MessageRow).where(MessageRow.role == MessageRole.ASSISTANT)
                )
            )
            .scalars()
            .one()
        )
        ledger = list((await session.execute(select(CreditLedgerEntry))).scalars())
    return (
        generation.status,
        generation.error_code,
        assistant.content,
        [entry.status for entry in ledger],
    )


async def test_an_answer_that_carried_nothing_fails_rather_than_completing_empty(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    identity.issue(TOKEN, email="empty-answer@example.edu.jo")
    runtime = install(api_app, stopping(finish_reason="stop"))
    thread_id = await _thread(api, TOKEN)

    events = await _answered(api, TOKEN, thread_id)

    kinds = [kind for kind, _ in events]
    assert kinds[-1] == "error"
    assert events[-1][1]["code"] == "empty_response"
    assert "done" not in kinds

    generation, code, answer, ledger = await _stored(runtime)
    assert generation == GenerationStatus.FAILED
    assert code == "empty_response"
    assert answer == ""  # nothing to read, so nothing is stored as an answer
    assert ledger == [LedgerStatus.RELEASED]  # and nothing was charged


async def test_an_answer_redis_could_not_show_is_kept_whole_and_charged(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream is how an answer is watched and its message is the answer (§4.4). A Redis that
    dropped one piece of it used to end the turn as the provider's failure, free, with the answer
    thrown away."""
    publish_many = GenerationStream.publish_many

    async def dropped(
        self: GenerationStream, generation_id: str, events: Sequence[Event]
    ) -> list[Event]:
        if any(event.kind is EventKind.DELTA for event in events):
            raise ConnectionError("Redis is not answering")
        return await publish_many(self, generation_id, events)

    monkeypatch.setattr(GenerationStream, "publish_many", dropped)
    identity.issue(TOKEN, email="unshown-answer@example.edu.jo")
    runtime = install(api_app, stopping("The spindle ", "pulls them apart.", finish_reason="stop"))
    thread_id = await _thread(api, TOKEN)

    events = await _answered(api, TOKEN, thread_id)

    kinds = [kind for kind, _ in events]
    assert "delta" not in kinds
    assert kinds[-1] == "done"  # so whoever watched goes to the message

    generation, code, answer, ledger = await _stored(runtime)
    assert (generation, code) == (GenerationStatus.COMPLETE, None)
    assert answer == "The spindle pulls them apart."
    assert ledger == [LedgerStatus.SETTLED]


async def test_an_answer_of_whitespace_alone_is_nothing_to_read(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """`"\\n\\n"` is content to a check written `if message.content:`, and nothing to a
    student: it renders as an answer that arrived blank."""
    identity.issue(TOKEN, email="blank-answer@example.edu.jo")
    runtime = install(api_app, stopping("\n", "\n", finish_reason="stop"))
    thread_id = await _thread(api, TOKEN)

    events = await _answered(api, TOKEN, thread_id)

    kinds = [kind for kind, _ in events]
    assert kinds[-1] == "error"
    assert events[-1][1]["code"] == "empty_response"
    assert "done" not in kinds

    generation, code, _, ledger = await _stored(runtime)
    assert generation == GenerationStatus.FAILED
    assert code == "empty_response"
    assert ledger == [LedgerStatus.RELEASED]
