"""Answer feedback through its routes (§7.10, §32.124).

`PUT /v1/messages/{id}/feedback` sets the reader's own rating of an answer, replacing any before;
`DELETE` removes it; `GET /v1/threads/{id}` returns it on the answer as `feedback`. The rules held
here: only an answer, only once it has ended (a stopped answer counts), the body's shape strictly,
and not-found for what the reader cannot see. The group's half — every member rates, each reads
only their own — is in `tests/eulen/agent/test_shared_threads.py`.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select, update

from eulen.chat import feedback
from eulen.chat.models import AnswerFeedback, FeedbackReason, Generation, GenerationStatus
from eulen.chat.runtime import ChatRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import answering, install

pytestmark = pytest.mark.usefixtures("api_app")

TOKEN = "feedback-student"
OTHER = "feedback-stranger"


async def _sign_in(api: httpx2.AsyncClient, identity: StubIdentityProvider, token: str) -> None:
    if token not in identity.identities:
        identity.issue(token, subject=f"{token}-{uuid.uuid4().hex}")
    response = await api.get("/v1/me", headers=bearer(token))
    assert response.status_code == status.HTTP_200_OK


@pytest.fixture
async def student(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> ChatRuntime:
    runtime = install(api_app, answering())
    await _sign_in(api, identity, TOKEN)
    return runtime


async def _exchange(api: httpx2.AsyncClient) -> tuple[str, str, str]:
    """One answered turn: `(thread_id, question_id, answer_id)`."""
    opened = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert opened.status_code == status.HTTP_201_CREATED
    thread_id = str(opened.json()["id"])
    sent = await api.post(
        f"/v1/threads/{thread_id}/messages",
        json={"content": "What is entropy?"},
        headers=bearer(TOKEN),
    )
    assert sent.status_code == status.HTTP_200_OK, sent.text
    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    [question, answer] = read.json()["messages"]
    return thread_id, str(question["id"]), str(answer["id"])


async def _rate(
    api: httpx2.AsyncClient, message_id: str, body: dict[str, Any], token: str = TOKEN
) -> httpx2.Response:
    return await api.put(f"/v1/messages/{message_id}/feedback", json=body, headers=bearer(token))


async def _answer(api: httpx2.AsyncClient, thread_id: str) -> dict[str, Any]:
    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    answer: dict[str, Any] = read.json()["messages"][-1]
    return answer


async def test_a_rating_is_set_replaced_read_back_and_removed(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    thread_id, question_id, answer_id = await _exchange(api)
    assert (await _answer(api, thread_id))["feedback"] is None

    first = await _rate(
        api,
        answer_id,
        {
            "rating": "not_helpful",
            "reasons": ["incorrect", "too_long"],
            "note": "  The second step is wrong.  ",
        },
    )

    assert first.status_code == status.HTTP_200_OK, first.text
    body = first.json()
    assert (body["rating"], body["reasons"], body["note"]) == (
        "not_helpful",
        ["incorrect", "too_long"],
        "The second step is wrong.",
    )
    assert set(body) == {"rating", "reasons", "note", "updated_at"}
    assert (await _answer(api, thread_id))["feedback"] == body

    # Replaced whole: no reasons and no note survive from before.
    second = await _rate(api, answer_id, {"rating": "helpful"})
    assert second.status_code == status.HTTP_200_OK
    assert (second.json()["rating"], second.json()["reasons"], second.json()["note"]) == (
        "helpful",
        [],
        None,
    )
    async with student.database.session() as session:
        rows = (await session.execute(select(AnswerFeedback))).scalars().all()
    assert len(rows) == 1

    removed = await api.delete(f"/v1/messages/{answer_id}/feedback", headers=bearer(TOKEN))
    again = await api.delete(f"/v1/messages/{answer_id}/feedback", headers=bearer(TOKEN))
    assert removed.status_code == again.status_code == status.HTTP_204_NO_CONTENT
    assert (await _answer(api, thread_id))["feedback"] is None
    read = await api.get(f"/v1/threads/{thread_id}", headers=bearer(TOKEN))
    [question, _] = read.json()["messages"]
    assert (question["id"], question["feedback"]) == (question_id, None)


@pytest.mark.parametrize(
    "body",
    [
        {"rating": "helpful", "reasons": ["incorrect"]},
        {"rating": "helpful", "reasons": ["unsafe"]},
        {"rating": "not_helpful", "reasons": ["incorrect", "incorrect"]},
        {"rating": "not_helpful", "reasons": ["not_a_reason"]},
        {"rating": "fine"},
        {"rating": "helpful", "note": "x" * 1001},
        {"rating": "helpful", "comment": "unknown field"},
        {},
    ],
)
async def test_a_body_out_of_shape_is_refused(
    api: httpx2.AsyncClient, student: ChatRuntime, body: dict[str, Any]
) -> None:
    _, _, answer_id = await _exchange(api)

    refused = await _rate(api, answer_id, body)

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_unsafe_is_a_reason_and_every_reason_may_be_given_at_once(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    """`unsafe` (founder decision, 2026-12-14) is kept and read back like the other reasons, and
    a reader who picks every reason there is is not refused for it."""
    thread_id, _, answer_id = await _exchange(api)

    unsafe = await _rate(api, answer_id, {"rating": "not_helpful", "reasons": ["unsafe"]})

    assert unsafe.status_code == status.HTTP_200_OK, unsafe.text
    assert unsafe.json()["reasons"] == ["unsafe"]
    assert (await _answer(api, thread_id))["feedback"] == unsafe.json()
    async with student.database.session() as session:
        stored = (await session.execute(select(AnswerFeedback))).scalar_one()
    assert stored.reasons == ["unsafe"]

    every = [reason.value for reason in reversed(FeedbackReason)]
    all_of_them = await _rate(api, answer_id, {"rating": "not_helpful", "reasons": every})

    assert all_of_them.status_code == status.HTTP_200_OK, all_of_them.text
    assert all_of_them.json()["reasons"] == every


async def test_a_blank_note_is_no_note_and_a_full_one_is_kept(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    _, _, answer_id = await _exchange(api)

    blank = await _rate(api, answer_id, {"rating": "helpful", "note": "   "})
    full = await _rate(api, answer_id, {"rating": "helpful", "note": "y" * 1000})

    assert blank.json()["note"] is None
    assert full.json()["note"] == "y" * 1000


async def test_a_students_message_is_not_an_answer(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    _, question_id, _ = await _exchange(api)

    rated = await _rate(api, question_id, {"rating": "helpful"})
    removed = await api.delete(f"/v1/messages/{question_id}/feedback", headers=bearer(TOKEN))

    assert rated.status_code == removed.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert rated.json()["error"]["code"] == removed.json()["error"]["code"] == "not_an_answer"


async def test_an_answer_still_being_written_is_refused_and_a_stopped_one_is_not(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    _, _, answer_id = await _exchange(api)
    async with student.database.session() as session:
        await session.execute(
            update(Generation)
            .where(Generation.message_id == uuid.UUID(answer_id))
            .values(status=GenerationStatus.STREAMING)
        )

    writing = await _rate(api, answer_id, {"rating": "helpful"})

    assert writing.status_code == status.HTTP_409_CONFLICT
    assert writing.json()["error"]["code"] == "answer_not_finished"

    async with student.database.session() as session:
        await session.execute(
            update(Generation)
            .where(Generation.message_id == uuid.UUID(answer_id))
            .values(status=GenerationStatus.CANCELLED)
        )
    stopped = await _rate(api, answer_id, {"rating": "not_helpful", "reasons": ["incorrect"]})
    assert stopped.status_code == status.HTTP_200_OK


async def test_what_the_reader_cannot_see_does_not_exist(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, student: ChatRuntime
) -> None:
    """Another student's answer, an id that names nothing, and a hidden answer are all one
    `not_found` (§21.2), to rating and to removing alike."""
    _, _, answer_id = await _exchange(api)
    await _sign_in(api, identity, OTHER)

    for message_id, token in (
        (answer_id, OTHER),
        (str(uuid.uuid4()), TOKEN),
    ):
        rated = await _rate(api, message_id, {"rating": "helpful"}, token)
        removed = await api.delete(f"/v1/messages/{message_id}/feedback", headers=bearer(token))
        assert rated.status_code == removed.status_code == status.HTTP_404_NOT_FOUND

    hidden = await api.delete(f"/v1/messages/{answer_id}", headers=bearer(TOKEN))
    assert hidden.status_code == status.HTTP_204_NO_CONTENT
    rated = await _rate(api, answer_id, {"rating": "helpful"})
    assert rated.status_code == status.HTTP_404_NOT_FOUND


async def test_the_readers_own_ratings_are_read_in_one_query(
    api: httpx2.AsyncClient, student: ChatRuntime
) -> None:
    """`feedback.own` batches a thread's read; another account's rating is never among them."""
    _, _, answer_id = await _exchange(api)
    await _rate(api, answer_id, {"rating": "helpful"})
    async with student.database.session() as session:
        stored = (await session.execute(select(AnswerFeedback))).scalar_one()
        mine = await feedback.own(session, stored.user_id, [uuid.UUID(answer_id), uuid.uuid4()])
        theirs = await feedback.own(session, uuid.uuid4(), [uuid.UUID(answer_id)])
        none = await feedback.own(session, stored.user_id, [])

    assert list(mine) == [uuid.UUID(answer_id)]
    assert theirs == {}
    assert none == {}
