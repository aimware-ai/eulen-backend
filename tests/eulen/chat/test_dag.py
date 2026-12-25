"""§7's message DAG: forking, the active path, branch counts and soft delete.

Two of §29.2's non-optional tests land here in their Phase 6 form:

- **Fork semantics** — a fork inherits no scheduled work and shares rather than copies
  attachment objects. The scheduled-work half is asserted again in Phase 10 when tasks
  exist; what is assertable now is the half that is already true, that a fork copies
  *nothing* and leaves both subtrees standing.
- **Retention semantics** — message soft-delete behaves exactly as §4.6 specifies: hidden
  from the view **and** from context assembly, retained in storage, with no endpoint
  returning it.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.chat import service
from eulen.chat.models import Message, MessageRole, Thread
from eulen.chat.service import wire_history
from eulen.data.engine import Database
from eulen.services import pagination
from tests.conftest import until_waiting_on_a_lock

pytestmark = pytest.mark.usefixtures("database")


@pytest.fixture
async def student(database: Database) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        return user.id


async def _thread(database: Database, student: uuid.UUID) -> Thread:
    async with database.session() as session:
        thread = await service.create_thread(session, student)
        session.expunge(thread)
        return thread


async def _exchange(database: Database, thread: Thread, *pairs: tuple[str, str]) -> list[Message]:
    """Append alternating user and assistant turns down one path."""
    created: list[Message] = []
    async with database.session() as session:
        parent: Message | None = None
        for question, answer in pairs:
            parent = await service.append(
                session,
                thread,
                role=MessageRole.USER,
                content=question,
                parent=parent,
                author=thread.user_id,
            )
            created.append(parent)
            parent = await service.append(
                session,
                thread,
                role=MessageRole.ASSISTANT,
                content=answer,
                parent=parent,
                author=thread.user_id,
            )
            created.append(parent)
        session.expunge_all()
    return created


async def _beside(
    session: AsyncSession, thread: Thread, original: Message, *, content: str
) -> Message:
    """§7.3's edit, resend and alternative, as the routes perform it: a new message under
    the *same* parent as `original` (`chat/turn.py::prepare`, given that parent)."""
    parent = (
        await session.get(Message, original.parent_message_id)
        if original.parent_message_id is not None
        else None
    )
    return await service.append(
        session,
        thread,
        role=original.role,
        content=content,
        parent=parent,
        author=thread.user_id,
    )


# ------------------------------------------------------------------- the active path ---


async def test_a_thread_reads_back_as_one_root_to_leaf_path(
    database: Database, student: uuid.UUID
) -> None:
    """§7.1: a thread's current view is one path through the DAG."""
    thread = await _thread(database, student)
    await _exchange(database, thread, ("first", "answer one"), ("second", "answer two"))

    async with database.session() as session:
        path = await service.active_path(session, thread.id)

    assert [message.content for message in path] == [
        "first",
        "answer one",
        "second",
        "answer two",
    ]


async def test_sequence_is_depth_so_siblings_share_it(
    database: Database, student: uuid.UUID
) -> None:
    """Two alternatives are at the same depth, which is what makes them alternatives."""
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("first", "answer"))

    async with database.session() as session:
        forked = await _beside(session, thread, messages[0], content="first, reworded")
        session.expunge_all()

    assert forked.sequence == messages[0].sequence


# ------------------------------------------------------------- forking (§7.3, §29.2) ---


async def test_an_edit_forks_rather_than_overwriting(
    database: Database, student: uuid.UUID
) -> None:
    """§7.3: nothing is overwritten and nothing is truncated.

    Both subtrees survive. That single property is what makes an edit non-destructive and
    what the client's "2 / 3" indicator counts.
    """
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("original question", "original answer"))

    async with database.session() as session:
        await _beside(session, thread, messages[0], content="edited question")

    async with database.session() as session:
        stored = (
            (await session.execute(select(Message).where(Message.thread_id == thread.id)))
            .scalars()
            .all()
        )

    contents = {message.content for message in stored}
    assert "original question" in contents, "the original survives the edit"
    assert "edited question" in contents
    assert "original answer" in contents, "the original subtree is not truncated"


async def test_the_newest_sibling_becomes_the_active_path(
    database: Database, student: uuid.UUID
) -> None:
    """§7.3: "the new subtree becomes the active path", with no stored branch pointer."""
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("original question", "original answer"))

    async with database.session() as session:
        await _beside(session, thread, messages[0], content="edited question")

    async with database.session() as session:
        path = await service.active_path(session, thread.id)

    assert path[0].content == "edited question"


async def test_a_fork_copies_nothing_from_the_message_it_stands_beside(
    database: Database, student: uuid.UUID
) -> None:
    """§29.2's fork-semantics test, in the form Phase 6 can assert.

    A fork is a *new row sharing a parent* — it inherits no identity, no children and no
    attached state. §32.26's rule that a fork inherits no scheduled work is the same
    property one layer up, and Phase 10 asserts that half once tasks exist; §4.3's rule
    that a fork shares rather than copies attachment objects is Phase 9's, and rests on
    the same thing: forking creates a message, never a copy of anything a message points
    at.
    """
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("original", "answer"))
    original = messages[0]

    async with database.session() as session:
        forked = await _beside(session, thread, original, content="edited")
        session.expunge_all()

    assert forked.id != original.id
    assert forked.parent_message_id == original.parent_message_id
    assert forked.branch_root_id != original.branch_root_id

    async with database.session() as session:
        children = (
            (await session.execute(select(Message).where(Message.parent_message_id == forked.id)))
            .scalars()
            .all()
        )
    assert children == [], "a fork inherits none of the original's children"


async def test_the_branch_indicator_counts_siblings(database: Database, student: uuid.UUID) -> None:
    """§7.3: the client's "2 / 3" renders from sibling counts the API returns."""
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("original", "answer"))

    async with database.session() as session:
        second = await _beside(session, thread, messages[0], content="second try")
        session.expunge_all()
    async with database.session() as session:
        third = await _beside(session, thread, messages[0], content="third try")
        session.expunge_all()
    async with database.session() as session:
        tree = await service.tree_of(session, thread.id)
        first_branch = tree.branch(messages[0])
        second_branch = tree.branch(second)
        third_branch = tree.branch(third)

    assert first_branch == service.Branch(position=1, total=3, previous_id=None, next_id=second.id)
    assert second_branch == service.Branch(
        position=2, total=3, previous_id=messages[0].id, next_id=third.id
    )
    assert third_branch == service.Branch(position=3, total=3, previous_id=second.id, next_id=None)


# --------------------------------------------- soft delete: §7.4, §4.6, §29.2 ---


async def _forked(database: Database, thread: Thread) -> tuple[list[Message], Message, Message]:
    """`q → a → q2 → a2`, then an edit of `q` answered by `a'` — the edit is the present."""
    messages = await _exchange(database, thread, ("q", "a"), ("q2", "a2"))
    async with database.session() as session:
        edited = await _beside(session, thread, messages[0], content="q, edited")
        session.expunge_all()
    async with database.session() as session:
        answered = await service.append(
            session,
            thread,
            role=MessageRole.ASSISTANT,
            content="a, again",
            parent=edited,
            author=thread.user_id,
        )
        session.expunge_all()
    return messages, edited, answered


async def test_a_reader_can_read_an_older_branch_without_changing_the_present(
    database: Database, student: uuid.UUID
) -> None:
    """§7.3: the arrows switch what one reader reads. Root → the chosen sibling → its newest
    descendants; the thread's present is what it was."""
    thread = await _thread(database, student)
    messages, edited, _ = await _forked(database, thread)

    async with database.session() as session:
        tree = await service.tree_of(session, thread.id)
        older = tree.through(messages[0].id)
        present = tree.active()

    assert older is not None
    assert [message.content for message in older] == ["q", "a", "q2", "a2"]
    assert [message.content for message in present] == ["q, edited", "a, again"]
    assert tree.branch(edited).previous_id == messages[0].id
    assert tree.branch(messages[0]).next_id == edited.id
    # A message in the middle of a branch names that branch just as its first message does.
    middle = tree.through(messages[2].id)
    assert middle is not None
    assert [message.content for message in middle] == ["q", "a", "q2", "a2"]


async def test_a_reply_on_an_older_branch_makes_it_the_present(
    database: Database, student: uuid.UUID
) -> None:
    """The newest message decides the present (§7.3): continuing the original branch after an
    edit brings it back, which is what every forked chat does — and the newer branch is still
    one arrow away."""
    thread = await _thread(database, student)
    messages, edited, _ = await _forked(database, thread)

    async with database.session() as session:
        tip = await service.branch_tip(session, thread.id, messages[0].id)
        assert tip is not None
        assert tip.id == messages[3].id
        await service.append(
            session, thread, role=MessageRole.USER, content="q3", parent=tip, author=student
        )

    async with database.session() as session:
        tree = await service.tree_of(session, thread.id)
        path = tree.active()

    assert [message.content for message in path] == ["q", "a", "q2", "a2", "q3"]
    assert tree.branch(path[0]).next_id == edited.id


async def test_a_hidden_message_is_never_a_branch_and_what_it_held_takes_its_place(
    database: Database, student: uuid.UUID
) -> None:
    """§7.4 hides a message from the view, so it is never offered as an alternative: the
    arrows never lead to a branch whose first message is missing. Nothing visible is lost —
    the answer beneath the hidden question stands at its fork in its place, one arrow away
    (founder decision, 2026-12-05)."""
    thread = await _thread(database, student)
    messages, edited, _ = await _forked(database, thread)
    async with database.session() as session:
        stored = await session.get(Message, messages[0].id)
        assert stored is not None
        await service.soft_delete(session, stored, datetime.now(UTC))

    async with database.session() as session:
        tree = await service.tree_of(session, thread.id)
        with pytest.raises(LookupError):
            await service.branch_tip(session, thread.id, messages[0].id)

    assert tree.through(messages[0].id) is None
    assert tree.through(uuid.uuid4()) is None
    assert tree.branch(edited) == service.Branch(
        position=2, total=2, previous_id=messages[1].id, next_id=None
    )
    kept = tree.through(messages[1].id)
    assert kept is not None
    assert [message.content for message in kept] == ["a", "q2", "a2"]


async def test_a_hidden_newest_sibling_is_passed_over_and_the_older_branch_keeps_its_arrows(
    database: Database, student: uuid.UUID
) -> None:
    """The fork case the founders decided (2026-12-05): a student who hides the edit they made
    — question and answer — gets the original branch back as the present, with no arrow to
    what they hid. Before, the present stayed on the hidden branch and the original had no
    arrow anywhere on it, so it could not be reached."""
    thread = await _thread(database, student)
    messages, edited, answered = await _forked(database, thread)
    async with database.session() as session:
        for identifier in (edited.id, answered.id):
            stored = await session.get(Message, identifier)
            assert stored is not None
            await service.soft_delete(session, stored, datetime.now(UTC))

    async with database.session() as session:
        tree = await service.tree_of(session, thread.id)

    assert [message.content for message in tree.active()] == ["q", "a", "q2", "a2"]
    assert tree.branch(messages[0]) == service.Branch(
        position=1, total=1, previous_id=None, next_id=None
    )


async def test_hiding_only_the_newest_question_keeps_its_answer_and_offers_the_original(
    database: Database, student: uuid.UUID
) -> None:
    """Hiding a message hides that message and nothing else (§7.4): its answer stays where it
    was, now standing at the fork itself, and the original branch beside it is an arrow
    away rather than unreachable."""
    thread = await _thread(database, student)
    messages, edited, answered = await _forked(database, thread)
    async with database.session() as session:
        stored = await session.get(Message, edited.id)
        assert stored is not None
        await service.soft_delete(session, stored, datetime.now(UTC))

    async with database.session() as session:
        tree = await service.tree_of(session, thread.id)

    assert [message.content for message in tree.active()] == ["a, again"]
    assert tree.branch(answered) == service.Branch(
        position=2, total=2, previous_id=messages[0].id, next_id=None
    )
    original = tree.through(messages[0].id)
    assert original is not None
    assert [message.content for message in original] == ["q", "a", "q2", "a2"]


async def test_a_deleted_message_is_retained_but_hidden(
    database: Database, student: uuid.UUID
) -> None:
    """§4.6: soft — hidden from the UI, retained in storage for audit.

    There is no purge job anywhere in this backend, so "retained" means the row is still
    there and still readable by anything that queries for it directly.
    """
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("first", "answer one"), ("second", "answer two"))

    async with database.session() as session:
        stored = await session.get(Message, messages[0].id)
        assert stored is not None
        await service.soft_delete(session, stored, datetime.now(UTC))

    async with database.session() as session:
        path = await service.active_path(session, thread.id)
        retained = await session.get(Message, messages[0].id)

    assert "first" not in [message.content for message in path], "hidden from the view"
    assert retained is not None, "retained in storage"
    assert retained.deleted_at is not None


async def test_a_deleted_message_never_reaches_context_assembly(
    database: Database, student: uuid.UUID
) -> None:
    """§7.4's other half, and the plan's named verification.

    "A deleted message must not keep influencing answers." The exclusion is in
    `active_path`, which is the one function every reader goes through — so a caller
    cannot forget it.
    """
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("secret", "answer one"), ("kept", "answer two"))

    async with database.session() as session:
        stored = await session.get(Message, messages[0].id)
        assert stored is not None
        await service.soft_delete(session, stored, datetime.now(UTC))

    async with database.session() as session:
        path = await service.active_path(session, thread.id)

    assembled = wire_history(path)
    assert all("secret" not in message.content for message in assembled)
    assert any("kept" in message.content for message in assembled)


async def test_deleting_a_message_leaves_the_rest_of_the_thread(
    database: Database, student: uuid.UUID
) -> None:
    """§7.4 hides the message, not everything after it."""
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("first", "answer one"), ("second", "answer two"))

    async with database.session() as session:
        stored = await session.get(Message, messages[0].id)
        assert stored is not None
        await service.soft_delete(session, stored, datetime.now(UTC))

    async with database.session() as session:
        path = await service.active_path(session, thread.id)

    assert [message.content for message in path] == ["answer one", "second", "answer two"]


async def test_soft_delete_is_idempotent(database: Database, student: uuid.UUID) -> None:
    """A retry is the same request, not a second decision — so it does not move the instant."""
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("first", "answer"))

    async with database.session() as session:
        stored = await session.get(Message, messages[0].id)
        assert stored is not None
        await service.soft_delete(session, stored, datetime.now(UTC))
        first_instant = stored.deleted_at

    async with database.session() as session:
        stored = await session.get(Message, messages[0].id)
        assert stored is not None
        await service.soft_delete(session, stored, datetime.now(UTC))
        assert stored.deleted_at == first_instant


# ---------------------------------------------------------------------- ownership ---


async def test_a_thread_is_only_readable_by_its_owner(
    database: Database, student: uuid.UUID
) -> None:
    """§32.21: the tenant filter is in the query, not in a check somebody remembers."""
    thread = await _thread(database, student)

    async with database.session() as session:
        assert await service.thread_for(session, thread.id, student) is not None
        assert await service.thread_for(session, thread.id, uuid.uuid4()) is None


async def test_a_private_message_is_only_reachable_through_its_owner(
    database: Database, student: uuid.UUID
) -> None:
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("first", "answer"))

    async with database.session() as session:
        found = await service.message_for_participant(session, messages[0].id, student)
        assert found is not None
        assert found[1].id == thread.id
        assert await service.message_for_participant(session, messages[0].id, uuid.uuid4()) is None


async def test_threads_paginate_by_cursor_most_recently_active_first(
    database: Database, student: uuid.UUID
) -> None:
    """§26.3: cursor-based, because offset pagination over a head-growing list skips rows."""
    for _ in range(5):
        await _thread(database, student)

    async with database.session() as session:
        first_page = await service.threads_for(session, student, limit=2)
        second_page = await service.threads_for(
            session,
            student,
            limit=2,
            after=pagination.Cursor(at=first_page[-1].last_activity_at, id=first_page[-1].id),
        )

    assert len(first_page) == 2
    assert len(second_page) == 2
    assert {thread.id for thread in first_page}.isdisjoint({thread.id for thread in second_page})


# ------------------------------------------------------------- titles and counting ---


async def test_a_reply_beside_an_existing_one_starts_its_own_branch(
    database: Database, student: uuid.UUID
) -> None:
    """Appending under a parent that already has a child is a new branch, not a continuation."""
    thread = await _thread(database, student)
    question, answer = await _exchange(database, thread, ("q", "a"))
    async with database.session() as session:
        second = await service.append(
            session,
            thread,
            role=MessageRole.ASSISTANT,
            content="another answer",
            parent=question,
            author=student,
        )
        assert second.branch_root_id == second.id != answer.branch_root_id


async def test_a_generated_title_never_replaces_one_already_generated(
    database: Database, student: uuid.UUID
) -> None:
    thread = await _thread(database, student)
    await _exchange(database, thread, ("q1", "a1"), ("q2", "a2"))
    async with database.session() as session:
        stored = await session.get(Thread, thread.id)
        assert stored is not None
        await service.record_generated_title(session, stored, "Mitosis")
        await service.record_generated_title(session, stored, "Something else")
        assert (stored.title, stored.title_generated) == ("Mitosis", True)


async def test_a_name_given_while_a_title_is_being_written_stands(
    database: Database, student: uuid.UUID
) -> None:
    """The title call takes seconds, and a student may name the thread in any of them."""
    thread = await _thread(database, student)

    async def titling() -> None:
        async with database.session() as session:
            stored = await session.get(Thread, thread.id)
            assert stored is not None
            await service.record_generated_title(session, stored, "Mitosis")

    async with database.session() as naming:
        stored = await naming.get(Thread, thread.id)
        assert stored is not None
        await service.rename(naming, stored, "My revision")
        racing = asyncio.create_task(titling())
        await until_waiting_on_a_lock(database)
    await racing

    async with database.session() as session:
        stored = await session.get(Thread, thread.id)
        assert stored is not None and stored.title == "My revision"


# ------------------------------------------------ authorship, lineage and the tip ---


async def test_every_message_records_who_wrote_it(database: Database, student: uuid.UUID) -> None:
    """§16.5: a shared thread holds more than one student's words, so each row says whose."""
    thread = await _thread(database, student)
    other = uuid.uuid4()
    async with database.session() as session:
        session.add(User(id=other, email=f"{other.hex}@example.edu.jo"))
        await session.flush()
        written = await service.append(
            session, thread, role=MessageRole.USER, content="mine", parent=None, author=other
        )
        assert written.author_user_id == other
        assert service.author_of(written, thread) == other


async def test_a_row_from_before_authorship_is_the_creators(
    database: Database, student: uuid.UUID
) -> None:
    """A null author predates shared threads, when only the creator could write — so null
    reads as the creator, in the one function that reads it."""
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("q", "a"))
    async with database.session() as session:
        stored = await session.get(Message, messages[0].id)
        assert stored is not None
        stored.author_user_id = None
        await session.flush()
        assert service.author_of(stored, thread) == student


async def test_a_messages_lineage_survives_a_fork_above_it(
    database: Database, student: uuid.UUID
) -> None:
    """§11.3 asks about one message's own conversation, and once a fork above it moves the
    active path elsewhere, only its lineage still ends with it."""
    thread = await _thread(database, student)
    first, _answer, second, _second_answer = await _exchange(
        database, thread, ("first", "answer one"), ("second", "answer two")
    )
    async with database.session() as session:
        await _beside(session, thread, first, content="first, rewritten")

    async with database.session() as session:
        path = await service.active_path(session, thread.id)
        chain = await service.lineage(session, second)

    assert [message.content for message in path] == ["first, rewritten"]
    assert [message.content for message in chain] == ["first", "answer one", "second"]


async def test_a_lineage_leaves_out_what_was_deleted(
    database: Database, student: uuid.UUID
) -> None:
    thread = await _thread(database, student)
    first, _answer, second, _second_answer = await _exchange(
        database, thread, ("first", "answer one"), ("second", "answer two")
    )
    async with database.session() as session:
        stored = await session.get(Message, first.id)
        assert stored is not None
        await service.soft_delete(session, stored, datetime.now(UTC))

    async with database.session() as session:
        chain = await service.lineage(session, second)

    assert [message.content for message in chain] == ["answer one", "second"]


async def test_a_continuation_lands_at_the_tip_rather_than_as_a_new_root(
    database: Database, student: uuid.UUID
) -> None:
    """A Deep Research report or a task result is the thread's *next* message. A second root
    would win the active path and hide the whole conversation behind a branch."""
    thread = await _thread(database, student)
    messages = await _exchange(database, thread, ("question", "answer"))

    async with database.session() as session:
        report = await service.extend(
            session, thread, role=MessageRole.ASSISTANT, content="report", author=student
        )
        session.expunge_all()

    async with database.session() as session:
        path = await service.active_path(session, thread.id)

    assert report.parent_message_id == messages[-1].id
    assert [message.content for message in path] == ["question", "answer", "report"]


async def test_a_continuation_starts_an_empty_thread(
    database: Database, student: uuid.UUID
) -> None:
    thread = await _thread(database, student)
    async with database.session() as session:
        first = await service.extend(
            session, thread, role=MessageRole.ASSISTANT, content="report", author=student
        )
    assert first.parent_message_id is None
    assert first.sequence == 0


async def test_a_message_is_a_threads_activity_and_never_moves_it_backwards(
    database: Database, student: uuid.UUID
) -> None:
    """`Thread.last_activity_at` (founder decision, 2026-12-05): a thread is opened active, a
    message written into it moves it to that instant, and a transaction that began earlier and
    commits later cannot sink it again."""
    thread = await _thread(database, student)
    assert thread.last_activity_at == thread.created_at

    await _exchange(database, thread, ("q", "a"))
    async with database.session() as session:
        moved = await session.get(Thread, thread.id)
        assert moved is not None
        assert moved.last_activity_at > thread.created_at
        later = moved.last_activity_at + timedelta(hours=1)
        moved.last_activity_at = later

    await _exchange(database, thread, ("q2", "a2"))
    async with database.session() as session:
        kept = await session.get(Thread, thread.id)
        assert kept is not None
        assert kept.last_activity_at == later
