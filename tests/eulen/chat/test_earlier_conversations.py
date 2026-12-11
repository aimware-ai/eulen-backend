"""Which earlier conversations a new one may read back, and how much of each
(`chat.service.earlier_conversations`, `chat.recall.across`)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from eulen.accounts.models import User
from eulen.chat import service
from eulen.chat.models import Message, MessageRole, Thread
from eulen.data.engine import Database
from tests.eulen.chat.test_dag import _beside, _exchange, _thread, student

pytestmark = pytest.mark.usefixtures("database")

__all__ = ["student"]
"""The fixture, re-exported so pytest finds it in this module."""


async def _read(
    database: Database,
    student: uuid.UUID,
    *,
    excluding: uuid.UUID | None = None,
    threads: int = 8,
    messages: int = 30,
) -> list[service.Earlier]:
    async with database.session() as session:
        found = await service.earlier_conversations(
            session,
            student,
            excluding=excluding or uuid.uuid4(),
            threads=threads,
            messages=messages,
        )
        session.expunge_all()
    return found


async def _set(database: Database, thread: Thread, **values: object) -> None:
    async with database.session() as session:
        row = await session.get(Thread, thread.id)
        assert row is not None
        for name, value in values.items():
            setattr(row, name, value)


async def test_the_students_other_conversations_come_back_newest_first(
    database: Database, student: uuid.UUID
) -> None:
    older = await _thread(database, student)
    await _exchange(database, older, ("statics problem 4", "use the method of joints"))
    newer = await _thread(database, student)
    await _exchange(database, newer, ("thesis on soil erosion", "start from the 2019 survey"))
    current = await _thread(database, student)

    found = await _read(database, student, excluding=current.id)

    assert [earlier.thread.id for earlier in found] == [newer.id, older.id]
    assert [row.content for row in found[0].path] == [
        "thesis on soil erosion",
        "start from the 2019 survey",
    ]


async def test_the_conversation_being_written_is_never_its_own_earlier_one(
    database: Database, student: uuid.UUID
) -> None:
    current = await _thread(database, student)
    await _exchange(database, current, ("soil erosion", "noted"))

    assert await _read(database, student, excluding=current.id) == []


@pytest.mark.parametrize(
    "values",
    [
        {"shared_thread_id": uuid.uuid4()},
        {"snapshot_of_thread_id": uuid.uuid4(), "snapshot_at": datetime(2026, 11, 1, tzinfo=UTC)},
        {"archived_at": datetime(2026, 11, 1, tzinfo=UTC)},
    ],
    ids=["shared", "snapshot", "archived"],
)
async def test_a_shared_snapshot_or_archived_conversation_is_never_read(
    database: Database, student: uuid.UUID, values: dict[str, object]
) -> None:
    thread = await _thread(database, student)
    await _exchange(database, thread, ("soil erosion", "noted"))
    await _set(database, thread, **values)

    assert await _read(database, student) == []


async def test_a_conversation_holding_someone_elses_words_is_never_read(
    database: Database, student: uuid.UUID
) -> None:
    """A thread once shared and made private again keeps its members' messages (§16.5.1)."""
    async with database.session() as session:
        member = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(member)
        await session.flush()
        member_id = member.id
    thread = await _thread(database, student)
    [_, answer] = await _exchange(database, thread, ("soil erosion", "noted"))
    async with database.session() as session:
        await service.append(
            session,
            thread,
            role=MessageRole.USER,
            content="the member's own question",
            parent=answer,
            author=member_id,
        )

    assert await _read(database, student) == []


async def test_another_students_conversations_are_never_read(
    database: Database, student: uuid.UUID
) -> None:
    async with database.session() as session:
        other = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(other)
        await session.flush()
        other_id = other.id
    theirs = await _thread(database, other_id)
    await _exchange(database, theirs, ("soil erosion", "noted"))

    assert await _read(database, student) == []


async def test_the_read_is_bounded_in_conversations_and_in_messages(
    database: Database, student: uuid.UUID
) -> None:
    for number in range(3):
        thread = await _thread(database, student)
        await _exchange(
            database,
            thread,
            *((f"question {number}.{turn}", f"answer {number}.{turn}") for turn in range(4)),
        )

    found = await _read(database, student, threads=2, messages=3)

    assert len(found) == 2
    assert [row.content for row in found[0].path] == ["answer 2.2", "question 2.3", "answer 2.3"]


async def test_the_path_read_is_the_present_one(database: Database, student: uuid.UUID) -> None:
    """An edit makes its branch the present (§7.3); the branch it replaced is not read."""
    thread = await _thread(database, student)
    [question, _] = await _exchange(database, thread, ("the first wording", "the first answer"))
    async with database.session() as session:
        await _beside(session, thread, question, content="the edited wording")

    [earlier] = await _read(database, student)

    assert [row.content for row in earlier.path] == ["the edited wording"]


async def test_a_hidden_message_is_never_read(database: Database, student: uuid.UUID) -> None:
    thread = await _thread(database, student)
    [question, answer] = await _exchange(database, thread, ("soil erosion", "the hidden answer"))
    async with database.session() as session:
        row = await session.get(Message, answer.id)
        assert row is not None
        await service.soft_delete(session, row, datetime.now(UTC))

    [earlier] = await _read(database, student)

    assert [row.id for row in earlier.path] == [question.id]
