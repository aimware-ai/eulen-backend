"""What reaches a member after they left a shared thread (§16.5.1): the answer they had asked for,
whole and once, and a report they paid for, in a conversation that is theirs alone.

`tests/eulen/agent/test_study_groups.py` pins what a copy holds when it is made. These hold what
comes to it afterwards, where the work and the departure can each finish first.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import httpx2
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.agent import study_groups
from eulen.agent.models import GroupRole
from eulen.chat import service
from eulen.chat.models import Message, Thread
from eulen.chat.streaming import EventKind
from eulen.data.engine import Database
from tests.conftest import until_waiting_on_a_lock
from tests.eulen.agent.test_study_groups import _cite, _Conversation, _in_flight, _member, _shared
from tests.eulen.chat.conftest import ANSWER, install, paused
from tests.eulen.chat.test_turn_queue import ALPHA, _answering, _kinds, _send, _thread, student

__all__ = ["student"]  # the fixture this module requests


async def _left_mid_answer(
    session: AsyncSession, *, cited: bool = False
) -> tuple[Message, Thread, Thread]:
    """An answer still being written when the member who asked for it left, the thread it is in
    and their copy of that thread."""
    _, thread, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    talk = _Conversation(session, thread)
    answer = await talk.answer(member, "", to=await talk.say(member, ALPHA, parent=None))
    await _in_flight(session, answer, member)
    if cited:
        await _cite(session, answer)
    return answer, thread, await service.snapshot(session, thread, member.id, datetime.now(UTC))


async def _shown(session: AsyncSession, thread_id: uuid.UUID) -> list[str]:
    return [message.content for message in await service.active_path(session, thread_id)]


async def test_an_answer_ending_while_its_author_leaves_is_whole_in_their_copy(
    api: httpx2.AsyncClient, api_app: FastAPI, student: str
) -> None:
    """The turn waits for a copy that is being made of its thread. Finished before it, the answer
    would have found no copy to complete, and the copy would keep an empty one for good."""
    gate = asyncio.Event()
    runtime = install(api_app, paused(gate, [ANSWER]))
    thread_id = uuid.UUID(await _thread(api))
    sending = _send(api, str(thread_id), ALPHA)
    await _answering(runtime, ALPHA)

    async with runtime.database.session() as leaving:
        await service.hold(leaving, thread_id)
        thread = await leaving.get(Thread, thread_id)
        assert thread is not None
        copy = await service.snapshot(leaving, thread, uuid.UUID(student), datetime.now(UTC))
        copy_id = copy.id
        gate.set()
        await until_waiting_on_a_lock(runtime.database)

    assert _kinds(await sending)[-1] == EventKind.DONE.value
    async with runtime.database.session() as session:
        assert await _shown(session, copy_id) == [ALPHA, ANSWER]


async def test_sources_recorded_before_the_copy_was_made_are_in_it_once(
    session: AsyncSession,
) -> None:
    """A turn records an answer's sources before its words, so a copy made in between finds them
    beneath an answer that is still empty."""
    answer, _, copy = await _left_mid_answer(session, cited=True)

    answer.content = ANSWER
    await service.complete_copies(session, answer)

    [_, completed] = await service.active_path(session, copy.id)
    [sources] = (await service.citations_for(session, [completed.id])).values()
    assert len(sources) == 1


async def test_an_answer_the_group_hid_is_still_its_authors_in_their_copy(
    session: AsyncSession,
) -> None:
    """Moderation decides what the group sees (§16.5). The turn was the departed member's, and its
    answer came."""
    answer, thread, copy = await _left_mid_answer(session)

    answer.content = ANSWER
    await service.soft_delete(session, answer, datetime.now(UTC))
    await service.complete_copies(session, answer)

    assert await _shown(session, thread.id) == [ALPHA]
    assert await _shown(session, copy.id) == [ALPHA, ANSWER]


async def test_an_answer_that_never_came_is_hidden_in_the_thread_and_in_the_copy(
    session: AsyncSession,
) -> None:
    answer, thread, copy = await _left_mid_answer(session)

    await service.hide_unanswered(session, answer.id, datetime.now(UTC))

    assert await _shown(session, thread.id) == [ALPHA]
    assert await _shown(session, copy.id) == [ALPHA]


async def test_a_report_finishing_while_its_payer_leaves_goes_with_them(
    database: Database,
) -> None:
    """Where it goes is decided once the departure is over. Decided before, it would be written in
    front of a group its payer had just left."""
    async with database.session() as session:
        _, shared, group_id = await _shared(session)
        payer = await _member(session, group_id, GroupRole.CONTRIBUTOR)
        thread_id, payer_id = shared.id, payer.id

    async def finishing() -> uuid.UUID:
        async with database.session() as session:
            report = await service.deliver(
                session, thread_id, author=payer_id, content="The report", title="Mitosis"
            )
            return report.thread_id

    async with database.session() as leaving:
        await service.hold(leaving, thread_id)
        thread = await leaving.get(Thread, thread_id)
        membership = await study_groups.membership(leaving, group_id, payer_id)
        assert thread is not None and membership is not None
        copy = await service.snapshot(leaving, thread, payer_id, datetime.now(UTC))
        copy_id = copy.id
        await leaving.delete(membership)
        racing = asyncio.create_task(finishing())
        await until_waiting_on_a_lock(database)

    assert await racing == copy_id


async def test_a_report_does_not_land_in_a_copy_its_payer_has_shared_since(
    session: AsyncSession,
) -> None:
    """The copy was theirs to share with another group. The report is still theirs alone."""
    _, thread, group_id = await _shared(session)
    payer = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    copy = await service.snapshot(session, thread, payer.id, datetime.now(UTC))
    _, _, copy.shared_thread_id = await _shared(session)
    membership = await study_groups.membership(session, group_id, payer.id)
    assert membership is not None
    await session.delete(membership)
    await session.flush()

    report = await service.deliver(
        session, thread.id, author=payer.id, content="The report", title="Mitosis"
    )

    landed = await session.get(Thread, report.thread_id)
    assert landed is not None and landed.id not in (thread.id, copy.id)
    assert (landed.user_id, landed.shared_thread_id) == (payer.id, None)
