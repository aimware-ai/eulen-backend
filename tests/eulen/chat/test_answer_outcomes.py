"""The provider's finish reason, and the outcome it decides (§9.3, §18.5, §20.5).

Two completions that used to be complete turns: one that carried no answer at all, and one
the provider stopped at the output bound. Both were stored, streamed as `done` and settled,
so the ledger charged for an answer nobody received. The measured case is real — one of the
982 recorded complete generations in `eval/thinking/runs/*.jsonl` carries no answer text and
`output_tokens: 2`, with a settled charge against it (`eval/thinking/REPORT.md`, F1) — and
the second is the provider saying, in its own field, that the answer is not finished.

What the student is told is the *stream*, so these read the frames rather than only the rows:
`done` must not appear on either turn, and each ending must carry the code that tells them
what happened — `provider_unavailable` for a provider that answered nothing, and
`answer_truncated` for one whose answer ran out of room. Both release the hold, which the
ledger says.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import httpx2
from fastapi import FastAPI, status
from sqlalchemy import select

from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.chat.models import Generation, GenerationStatus, MessageRole
from eulen.chat.models import Message as MessageRow
from tests.conftest import bearer
from tests.eulen.chat.conftest import frames, install
from tests.eulen.inference.conftest import (
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)

TOKEN = "answer-outcomes"

PARTIAL = "Mitosis is how one cell"
"""Half an answer: what a student has read when the provider stops at its bound."""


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
    assert events[-1][1]["code"] == "provider_unavailable"
    assert "done" not in kinds

    generation, code, answer, ledger = await _stored(runtime)
    assert generation == GenerationStatus.FAILED
    assert code == "provider_unavailable"
    assert answer == ""  # nothing to read, so nothing is stored as an answer
    assert ledger == [LedgerStatus.RELEASED]  # and nothing was charged


async def test_an_answer_that_stopped_at_the_bound_keeps_its_text_and_says_so(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """The student has already read the partial answer, so the record keeps it — and the
    turn is reported as incomplete rather than as a finished one."""
    identity.issue(TOKEN, email="truncated-answer@example.edu.jo")
    runtime = install(api_app, stopping(PARTIAL, finish_reason="length", completion_tokens=32_000))
    thread_id = await _thread(api, TOKEN)

    events = await _answered(api, TOKEN, thread_id)

    kinds = [kind for kind, _ in events]
    streamed = "".join(data.get("text", "") for kind, data in events if kind == "delta")
    assert PARTIAL in streamed  # what they read reaches them before the turn ends
    assert kinds[-1] == "error"
    assert events[-1][1]["code"] == "answer_truncated"
    assert "done" not in kinds

    generation, code, answer, ledger = await _stored(runtime)
    assert generation == GenerationStatus.FAILED
    assert code == "answer_truncated"
    assert answer == PARTIAL  # kept, because it is what they were shown
    assert ledger == [LedgerStatus.RELEASED]  # and not charged for
