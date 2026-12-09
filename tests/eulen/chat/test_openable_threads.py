"""`service.openable_threads`: where a pointer to a message may lead the participant holding it.

A notification about a task's result names the message the result was posted as, and the
client opens the thread it is in. Which threads that may be is `readable`'s rule — the thread's
creator, or a member of the group it is shared into whose plan admits them — plus one more: the
message must still be shown, because a thread opened onto a result the student deleted is a
pointer to nothing. An archived thread still opens; archiving only hides it from the list.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from eulen.accounts.models import User
from eulen.agent.models import GroupRole, StudyGroup, StudyGroupMember
from eulen.chat import service
from eulen.chat.models import Message, MessageRole, Thread
from eulen.data.engine import Database

pytestmark = pytest.mark.usefixtures("database")


async def _account(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def _result(database: Database, thread: Thread) -> uuid.UUID:
    """A task's result, posted into `thread` the way `chat.service.deliver` posts one."""
    async with database.session() as session:
        message = await service.append(
            session,
            thread,
            role=MessageRole.ASSISTANT,
            content="What changed on the page",
            parent=None,
            author=thread.user_id,
        )
        return message.id


async def _thread(database: Database, owner: uuid.UUID, **fields: object) -> Thread:
    async with database.session() as session:
        thread = Thread(user_id=owner, **fields)
        session.add(thread)
        await session.flush()
        session.expunge(thread)
        return thread


async def _openable(
    database: Database, message_ids: set[uuid.UUID], reader: uuid.UUID, *, entitled: bool = False
) -> dict[uuid.UUID, uuid.UUID]:
    async with database.session() as session:
        return await service.openable_threads(session, message_ids, reader, entitled=entitled)


async def test_a_result_in_the_readers_own_thread_leads_to_that_thread(database: Database) -> None:
    student = await _account(database)
    thread = await _thread(database, student)
    message_id = await _result(database, thread)

    assert await _openable(database, {message_id}, student) == {message_id: thread.id}


async def test_one_query_answers_for_many_and_says_nothing_of_what_it_cannot_open(
    database: Database,
) -> None:
    """Absence, not refusal: an id that is nobody's message, or someone else's, is left out."""
    student = await _account(database)
    stranger = await _account(database)
    mine = await _thread(database, student)
    theirs = await _thread(database, stranger)
    own_result = await _result(database, mine)
    their_result = await _result(database, theirs)
    nothing = uuid.uuid4()

    found = await _openable(database, {own_result, their_result, nothing}, student)

    assert found == {own_result: mine.id}


async def test_a_deleted_result_leads_nowhere_and_a_restored_one_leads_back(
    database: Database,
) -> None:
    student = await _account(database)
    thread = await _thread(database, student)
    message_id = await _result(database, thread)
    async with database.session() as session:
        message = await session.get(Message, message_id)
        assert message is not None
        await service.soft_delete(session, message, datetime.now(UTC))

    assert await _openable(database, {message_id}, student) == {}

    async with database.session() as session:
        message = await session.get(Message, message_id)
        assert message is not None
        message.deleted_at = None

    assert await _openable(database, {message_id}, student) == {message_id: thread.id}


async def test_an_archived_thread_still_opens(database: Database) -> None:
    """Archiving hides a thread from the list and keeps it readable by id."""
    student = await _account(database)
    thread = await _thread(database, student, archived_at=datetime.now(UTC))
    message_id = await _result(database, thread)

    assert await _openable(database, {message_id}, student) == {message_id: thread.id}


async def test_a_shared_thread_opens_to_a_member_only_while_their_plan_admits_them(
    database: Database,
) -> None:
    """§16.5: a member who has dropped to a plan without groups is suspended from them, and
    a member who has left reaches nothing — the same answers `readable` gives."""
    owner = await _account(database)
    member = await _account(database)
    outsider = await _account(database)
    async with database.session() as session:
        group = StudyGroup(owner_user_id=owner, name="Organic chemistry")
        session.add(group)
        await session.flush()
        session.add(StudyGroupMember(group_id=group.id, user_id=member, role=GroupRole.READER))
        group_id = group.id
    thread = await _thread(database, owner, shared_thread_id=group_id)
    message_id = await _result(database, thread)

    assert await _openable(database, {message_id}, member, entitled=True) == {message_id: thread.id}
    assert await _openable(database, {message_id}, member, entitled=False) == {}
    assert await _openable(database, {message_id}, outsider, entitled=True) == {}
    # The creator reads their own thread whatever their plan.
    assert await _openable(database, {message_id}, owner, entitled=False) == {message_id: thread.id}


async def test_nothing_asked_is_nothing_answered(database: Database) -> None:
    assert await _openable(database, set(), await _account(database)) == {}
