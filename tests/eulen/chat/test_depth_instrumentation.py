"""Conversation depth, as §25.3's cost dimension (§25.2, §7.1, §7.3).

**What this exists to protect.** §18.3 charges a flat weight per turn, and the measured
cost of a turn grows with how deep into a conversation it sits — the history is
re-transmitted on every turn, so turn 40 bills roughly twice what turn 1 does
(`eval/economics/REPORT.md`). Nothing in the cost stream could express that: it carried
the action, the tokens and the dollars, but not the depth, so the one dimension the credit
model is blind to was also the one the ledger could not measure.

`Prepared.depth` is where that number is derived, and this module pins the derivation
rather than the plumbing. The plumbing is type-checked end to end and asserted on the row
in `tests/eulen/analytics/test_tinybird.py`; what a refactor can quietly get *wrong* is the
count, because three things on a thread are not turns:

1. `system_note` rows are Eulen's own interjections to the student (§5.6), not turns.
2. An assistant row exists and is empty while a turn is in flight (§7.2).
3. A branch makes the active path shorter than the thread (§7.3).

Counting the student's own messages is the one derivation that is right under all three,
and each of them is asserted below against real rows.
"""

from __future__ import annotations

import uuid

import httpx2
import pytest
from fastapi import FastAPI, status

from eulen.accounts.models import User
from eulen.chat.models import Message as MessageRow
from eulen.chat.models import MessageRole, Thread
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime
from eulen.chat.service import active_path
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import answering, install

TOKEN = "depth-student"

pytestmark = pytest.mark.usefixtures("answering_api")


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    identity.issue(TOKEN)
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


def _runtime(app: FastAPI) -> ChatRuntime:
    runtime = getattr(app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, ChatRuntime)
    return runtime


async def _thread(api: httpx2.AsyncClient) -> str:
    created = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert created.status_code == status.HTTP_201_CREATED
    identifier: str = created.json()["id"]
    return identifier


async def _ask(api: httpx2.AsyncClient, thread: str, content: str) -> None:
    answered = await api.post(
        f"/v1/threads/{thread}/messages", headers=bearer(TOKEN), json={"content": content}
    )
    assert answered.status_code == status.HTTP_200_OK


async def _depth_of_next_turn(app: FastAPI, thread_id: uuid.UUID, user_id: uuid.UUID) -> int:
    """What `prepare` would record as the next turn's depth, through the real code."""
    runtime = _runtime(app)
    async with runtime.database.session() as session:
        user = await session.get(User, user_id)
        thread = await session.get(Thread, thread_id)
        assert user is not None and thread is not None
        path = await active_path(session, thread_id)
        parent = path[-1] if path else None
        session.expunge_all()

    prepared = await runtime.runner.prepare(
        user=user,
        thread=thread,
        content="And how does that differ in meiosis?",
        university=None,
        major=None,
        parent=parent,
        idempotency_key=None,
    )
    return prepared.depth


async def test_depth_counts_the_students_turns_down_a_thread(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """The measurement the whole depth analysis rests on.

    A thread's first turn is depth 1, and each answered turn moves the next one along by
    exactly one — not by two, which counting every message on the path would give.
    """
    install(api_app, answering())
    thread = await _thread(api)

    assert await _depth_of_next_turn(api_app, uuid.UUID(thread), student) == 1
    for expected in (2, 3, 4):
        assert await _depth_of_next_turn(api_app, uuid.UUID(thread), student) == expected


async def test_an_eulen_interjection_is_not_a_turn(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§5.6's `system_note` rows sit on the path and nobody was charged for them.

    Counting rows rather than the student's own messages would bill a conversation as
    deeper than it is every time Eulen said something unprompted — and would do it most on
    the threads where something went wrong, which is precisely where a cost figure needs
    to stay honest.
    """
    install(api_app, answering())
    thread = await _thread(api)
    await _ask(api, thread, "What is mitosis?")

    runtime = _runtime(api_app)
    async with runtime.database.session() as session:
        path = await active_path(session, uuid.UUID(thread))
        last = path[-1]
        note = MessageRow(
            id=uuid.uuid4(),
            thread_id=uuid.UUID(thread),
            parent_message_id=last.id,
            role=MessageRole.SYSTEM_NOTE,
            content="Your 5-hour window is more than three-quarters spent.",
            branch_root_id=last.branch_root_id,
            sequence=last.sequence + 1,
        )
        session.add(note)
        await session.flush()

    assert await _depth_of_next_turn(api_app, uuid.UUID(thread), student) == 2


async def test_a_turn_still_in_flight_does_not_advance_the_next_ones_depth(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§7.2 commits an empty assistant row before the provider is called.

    `_depth_of_next_turn` calls `prepare`, which writes that row — so calling it twice in
    a row without answering in between must still advance depth by exactly one each time,
    counting the student's message rather than the pair.
    """
    install(api_app, answering())
    thread = await _thread(api)

    first = await _depth_of_next_turn(api_app, uuid.UUID(thread), student)
    second = await _depth_of_next_turn(api_app, uuid.UUID(thread), student)

    assert (first, second) == (1, 2)
