"""§16.5's membership rules below the routes: the participant resolver, the invite
lifecycle against a clock the test controls, and what two people acting on one group, or on
one thread, at the same moment may do to each other.

`chat.service.thread_for_participant` is the mechanism every route resolves a shared
thread through — its creator always, and a group member at or above a role. Its rules
are pinned here directly, against real rows; `test_group_routes.py` and
`test_shared_threads.py` exercise them over the wire.

**The races are staged, not hoped for.** Each holds one transaction open at the lock the
fix introduced, starts the competing one, and waits for Postgres to report it blocked
(`tests.conftest.until_waiting_on_a_lock`) before letting the first commit — so a test
that passes is a test in which the interleaving actually happened.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.errors import ApiError, ErrorCode
from eulen.accounts.ledger import Purpose
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.agent import study_groups
from eulen.agent.models import (
    GroupRole,
    StudyGroup,
    StudyGroupEvent,
    StudyGroupEventKind,
    StudyGroupInvite,
    StudyGroupMember,
)
from eulen.chat import attachment_context, conductor
from eulen.chat import service as chat_service
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Message,
    MessageCitation,
    MessageRole,
    Thread,
    TurnRequest,
    TurnRequestKind,
    TurnRequestMode,
    TurnRequestStatus,
)
from eulen.data.engine import Database
from eulen.knowledge import corpus
from eulen.knowledge.models import DocumentKind
from eulen.services import skills as skill_library
from tests.conftest import until_waiting_on_a_lock


async def _user(session: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user


def _plan(user: User, tier: Tier) -> Subscription:
    return Subscription(user_id=user.id, tier=tier, status=SubscriptionStatus.ACTIVE)


async def _shared(session: AsyncSession) -> tuple[User, Thread, uuid.UUID]:
    """A Max owner, their group, and a thread of theirs shared into it."""
    owner = await _user(session)
    group = await study_groups.create_group(
        session, owner=owner, subscription=_plan(owner, Tier.MAX), name="Anatomy", max_owned=10
    )
    thread = Thread(user_id=owner.id, shared_thread_id=group.id)
    session.add(thread)
    await session.flush()
    return owner, thread, group.id


async def _member(session: AsyncSession, group_id: uuid.UUID, role: GroupRole) -> User:
    user = await _user(session)
    session.add(StudyGroupMember(group_id=group_id, user_id=user.id, role=role))
    await session.flush()
    return user


async def test_the_creator_always_reaches_their_own_thread(session: AsyncSession) -> None:
    owner, thread, _ = await _shared(session)

    for role in ("reader", "contributor", "owner"):
        assert (
            await chat_service.thread_for_participant(session, thread.id, owner.id, min_role=role)
            is not None
        )


@pytest.mark.parametrize(
    ("role", "admitted_at"),
    [
        (GroupRole.READER, {"reader"}),
        (GroupRole.CONTRIBUTOR, {"reader", "contributor"}),
    ],
)
async def test_a_member_reaches_a_shared_thread_at_their_role_and_below(
    session: AsyncSession, role: GroupRole, admitted_at: set[str]
) -> None:
    """§16.5's permissions are ordered: a contributor may read, a reader may not post."""
    _, thread, group_id = await _shared(session)
    member = await _member(session, group_id, role)

    for required in ("reader", "contributor", "owner"):
        found = await chat_service.thread_for_participant(
            session, thread.id, member.id, min_role=required
        )
        assert (found is not None) is (required in admitted_at)


async def test_nobody_outside_the_group_reaches_a_shared_thread(session: AsyncSession) -> None:
    _, thread, _ = await _shared(session)
    _, _, elsewhere = await _shared(session)
    other_groups_member = await _member(session, elsewhere, GroupRole.CONTRIBUTOR)
    stranger = await _user(session)

    for outsider in (other_groups_member, stranger):
        assert await chat_service.thread_for_participant(session, thread.id, outsider.id) is None


async def test_a_private_thread_is_its_creators_alone(session: AsyncSession) -> None:
    owner, _, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    private = Thread(user_id=owner.id)
    session.add(private)
    await session.flush()

    assert await chat_service.thread_for_participant(session, private.id, member.id) is None
    assert await chat_service.thread_for_participant(session, private.id, owner.id) is not None


async def test_a_message_is_reachable_exactly_where_its_thread_is(session: AsyncSession) -> None:
    owner, thread, group_id = await _shared(session)
    reader = await _member(session, group_id, GroupRole.READER)
    stranger = await _user(session)
    message = await chat_service.append(
        session, thread, role=MessageRole.USER, content="hello", parent=None, author=owner.id
    )

    assert await chat_service.message_for_participant(session, message.id, reader.id) is not None
    assert (
        await chat_service.message_for_participant(
            session, message.id, reader.id, min_role="contributor"
        )
        is None
    )
    assert await chat_service.message_for_participant(session, message.id, stranger.id) is None


@pytest.mark.parametrize(
    ("role", "entitled", "expected"),
    [
        (GroupRole.CONTRIBUTOR, True, None),
        (GroupRole.READER, True, ErrorCode.READ_ONLY),
        (GroupRole.CONTRIBUTOR, False, ErrorCode.NOT_ENTITLED),
    ],
)
async def test_posting_is_refused_with_the_truth_about_why(
    session: AsyncSession, role: GroupRole, entitled: bool, expected: ErrorCode | None
) -> None:
    """A reader is told their role; a suspended member is told their plan (§16.5)."""
    _, thread, group_id = await _shared(session)
    member = await _member(session, group_id, role)

    if expected is None:
        found = await chat_service.postable(session, thread.id, member.id, entitled=entitled)
        assert found.id == thread.id
        return
    with pytest.raises(ApiError) as refused:
        await chat_service.postable(session, thread.id, member.id, entitled=entitled)
    assert refused.value.code is expected


async def test_a_creator_reads_their_own_shared_thread_whatever_their_plan(
    session: AsyncSession,
) -> None:
    """Nothing a student wrote becomes unreadable to them — but posting where a group reads
    is group participation, and a suspended creator waits for it like anyone else."""
    owner, thread, _ = await _shared(session)

    assert (await chat_service.readable(session, thread.id, owner.id, entitled=False)).id == (
        thread.id
    )
    with pytest.raises(ApiError) as refused:
        await chat_service.postable(session, thread.id, owner.id, entitled=False)
    assert refused.value.code is ErrorCode.NOT_ENTITLED


async def test_a_suspended_member_cannot_read_and_a_stranger_is_not_told_it_exists(
    session: AsyncSession,
) -> None:
    _, thread, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.READER)
    stranger = await _user(session)

    with pytest.raises(ApiError) as suspended:
        await chat_service.readable(session, thread.id, member.id, entitled=False)
    with pytest.raises(ApiError) as outside:
        await chat_service.readable(session, thread.id, stranger.id, entitled=True)

    assert suspended.value.code is ErrorCode.NOT_ENTITLED
    assert outside.value.code is ErrorCode.NOT_FOUND


async def test_an_invite_expires_at_the_instant_it_says(session: AsyncSession) -> None:
    owner, _, group_id = await _shared(session)
    joiner = await _user(session)
    issued = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    group = await session.get(StudyGroup, group_id)
    assert group is not None
    token, expires_at = await study_groups.create_invite(
        session,
        group,
        requesting_user_id=owner.id,
        subscription=_plan(owner, Tier.MAX),
        role=GroupRole.READER,
        ttl_hours=48,
        max_members=50,
        now=issued,
    )
    assert expires_at == issued + timedelta(hours=48)

    with pytest.raises(study_groups.InviteInvalidError):
        await study_groups.redeem_invite(
            session,
            token=token,
            user=joiner,
            subscription=_plan(joiner, Tier.PLUS),
            now=expires_at,
        )
    member = await study_groups.redeem_invite(
        session,
        token=token,
        user=joiner,
        subscription=_plan(joiner, Tier.PLUS),
        now=expires_at - timedelta(seconds=1),
    )
    assert member.role is GroupRole.READER


# ------------------------------------------------------------------------- races ---


async def test_two_participants_sending_at_once_extend_the_thread_rather_than_fork_it(
    database: Database,
) -> None:
    """The race a shared thread introduces: both read the same tip and both append beneath
    it, hiding one turn on a branch nobody asked for. Under the thread's lock the second
    reads the tip *after* the first has written, and the conversation stays one line."""
    async with database.session() as session:
        owner, thread, group_id = await _shared(session)
        member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
        owner_id, member_id = owner.id, member.id
        session.expunge_all()

    async def second_participant() -> Message:
        async with database.session() as session:
            return await chat_service.extend(
                session, thread, role=MessageRole.USER, content="second", author=member_id
            )

    async with database.session() as first:
        await chat_service.hold(first, thread.id)
        racing = asyncio.create_task(second_participant())
        await until_waiting_on_a_lock(database)
        written = await chat_service.append(
            first, thread, role=MessageRole.USER, content="first", parent=None, author=owner_id
        )
    second = await racing

    assert second.parent_message_id == written.id
    async with database.session() as session:
        path = await chat_service.active_path(session, thread.id)
    assert [message.content for message in path] == ["first", "second"]


async def test_a_share_that_waited_on_a_removal_is_refused_rather_than_landing_after_it(
    database: Database,
) -> None:
    """Without the group's lock, a member's share could commit just after the removal that
    unshares their threads, leaving them posting to the group they were removed from."""
    async with database.session() as session:
        owner, _, group_id = await _shared(session)
        member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
        theirs = Thread(user_id=member.id)
        session.add(theirs)
        await session.flush()
        owner_id, member_id, thread_id = owner.id, member.id, theirs.id

    async def share_while_being_removed() -> ApiError | None:
        async with database.session() as session:
            group = await session.get(StudyGroup, group_id)
            thread = await session.get(Thread, thread_id)
            assert group is not None and thread is not None
            try:
                await study_groups.share_thread(session, group, thread, user_id=member_id)
            except ApiError as refused:
                return refused
            return None

    async with database.session() as first:
        group = await first.get(StudyGroup, group_id)
        assert group is not None
        await study_groups.remove_member(
            first, group, requesting_user_id=owner_id, target_user_id=member_id
        )
        racing = asyncio.create_task(share_while_being_removed())
        await until_waiting_on_a_lock(database)
    refused = await racing

    assert refused is not None and refused.code is ErrorCode.NOT_FOUND
    async with database.session() as session:
        stored = await session.get(Thread, thread_id)
        assert stored is not None and stored.shared_thread_id is None


async def _recorded(session: AsyncSession, thread_id: uuid.UUID, kind: StudyGroupEventKind) -> int:
    found = await session.execute(
        select(func.count())
        .select_from(StudyGroupEvent)
        .where(StudyGroupEvent.thread_id == thread_id, StudyGroupEvent.kind == kind)
    )
    return found.scalar_one()


async def test_two_unshares_at_once_leave_everyone_one_copy(database: Database) -> None:
    """A second request to take a thread out of its group waits for the first, reads the thread
    again, and finds nothing left to unshare."""
    async with database.session() as session:
        owner, thread, group_id = await _shared(session)
        member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
        await chat_service.append(
            session, thread, role=MessageRole.USER, content="Mine", parent=None, author=member.id
        )
        owner_id, thread_id = owner.id, thread.id

    async def unshare(session: AsyncSession) -> None:
        group = await session.get(StudyGroup, group_id)
        thread = await session.get(Thread, thread_id)
        assert group is not None and thread is not None
        await study_groups.unshare_thread(session, group, thread, user_id=owner_id)

    async def unshare_again() -> ApiError | None:
        async with database.session() as session:
            try:
                await unshare(session)
            except ApiError as refused:
                return refused
            return None

    async with database.session() as first:
        await unshare(first)
        racing = asyncio.create_task(unshare_again())
        await until_waiting_on_a_lock(database)
    refused = await racing

    assert refused is not None and refused.code is ErrorCode.NOT_FOUND
    async with database.session() as session:
        copies = await session.scalar(
            select(func.count())
            .select_from(Thread)
            .where(Thread.snapshot_of_thread_id == thread_id)
        )
        assert copies == 1
        assert await _recorded(session, thread_id, StudyGroupEventKind.THREAD_UNSHARED) == 1


async def test_a_thread_shared_with_two_groups_at_once_reaches_only_the_first(
    database: Database,
) -> None:
    """Each share holds a different group, so only the thread's own lock makes the second one
    see what the first decided."""
    async with database.session() as session:
        _, _, first_group = await _shared(session)
        _, _, second_group = await _shared(session)
        student = await _member(session, first_group, GroupRole.CONTRIBUTOR)
        session.add(
            StudyGroupMember(group_id=second_group, user_id=student.id, role=GroupRole.CONTRIBUTOR)
        )
        theirs = Thread(user_id=student.id)
        session.add(theirs)
        await session.flush()
        student_id, thread_id = student.id, theirs.id

    async def share(session: AsyncSession, group_id: uuid.UUID) -> None:
        group = await session.get(StudyGroup, group_id)
        thread = await session.get(Thread, thread_id)
        assert group is not None and thread is not None
        await study_groups.share_thread(session, group, thread, user_id=student_id)

    async def share_elsewhere() -> bool:
        async with database.session() as session:
            try:
                await share(session, second_group)
            except study_groups.GroupConflictError:
                return False
            return True

    async with database.session() as first:
        await share(first, first_group)
        racing = asyncio.create_task(share_elsewhere())
        await until_waiting_on_a_lock(database)

    assert await racing is False
    async with database.session() as session:
        stored = await session.get(Thread, thread_id)
        assert stored is not None and stored.shared_thread_id == first_group
        assert await _recorded(session, thread_id, StudyGroupEventKind.THREAD_SHARED) == 1


# --------------------------------------------------------------------- departures ---


class _Conversation:
    """A shared thread written one message at a time, each a second after the last.

    Explicit instants rather than the database's: every row here is written in one
    transaction, where `now()` is one value, and §7.3's active path is "the newest child"
    — two siblings with one timestamp would make it a coin toss.
    """

    def __init__(self, session: AsyncSession, thread: Thread) -> None:
        self._session = session
        self._thread = thread
        self._clock = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)

    async def say(
        self,
        author: User,
        content: str,
        *,
        parent: Message | None,
        role: MessageRole = MessageRole.USER,
        reasoning: str | None = None,
    ) -> Message:
        message = await chat_service.append(
            self._session,
            self._thread,
            role=role,
            content=content,
            parent=parent,
            author=author.id,
            reasoning_content=reasoning,
        )
        self._clock += timedelta(seconds=1)
        message.created_at = self._clock
        await self._session.flush()
        return message

    async def answer(
        self, author: User, content: str, *, to: Message, reasoning: str | None = None
    ) -> Message:
        return await self.say(
            author, content, parent=to, role=MessageRole.ASSISTANT, reasoning=reasoning
        )


async def _in_flight(session: AsyncSession, message: Message, user: User) -> Generation:
    generation = await chat_service.open_generation(
        session,
        user_id=user.id,
        message=message,
        purpose=Purpose.CHAT.value,
        reasoning_effort="medium",
        idempotency_key=None,
    )
    generation.status = GenerationStatus.STREAMING
    await session.flush()
    return generation


async def _cite(session: AsyncSession, message: Message) -> MessageCitation:
    document = await corpus.add_document(
        session,
        kind=DocumentKind.BOOK,
        title="Cell Biology",
        language="en",
        licence_cleared_at=datetime.now(UTC),
    )
    chunk = await corpus.add_chunk(
        session,
        document,
        body="Mitosis separates chromosomes into two nuclei.",
        order_index=0,
        english_configuration="english",
        arabic_configuration="arabic",
    )
    citation = MessageCitation(
        message_id=message.id,
        chunk_id=chunk.id,
        quote="Mitosis separates chromosomes",
        char_start=0,
        char_end=29,
        verified=True,
    )
    session.add(citation)
    await session.flush()
    return citation


async def _rows(session: AsyncSession, thread_id: uuid.UUID) -> list[Message]:
    found = await session.execute(select(Message).where(Message.thread_id == thread_id))
    return list(found.scalars().all())


def _as_seen_by(
    member: User, rows: list[Message]
) -> list[tuple[MessageRole, uuid.UUID | None, str, str | None]]:
    """A path as `member` reads it: a trace only on their own answers (§16.5.1)."""
    return [
        (
            row.role,
            row.author_user_id,
            row.content,
            row.reasoning_content if row.author_user_id == member.id else None,
        )
        for row in rows
    ]


async def test_a_departing_member_keeps_an_exact_copy_of_what_they_could_see(
    session: AsyncSession,
) -> None:
    """§16.5.1's snapshot: the conversation as it stood — same path, same branches, same
    authors, same sources — and nothing they could not see. A hidden message keeps its place
    and loses its words; another participant's answer still being written is hidden as of
    the departure; a reasoning trace survives only on the member's own answers."""
    owner, thread, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    talk = _Conversation(session, thread)
    asked = await talk.say(owner, "What is mitosis?", parent=None)
    first = await talk.answer(owner, "Cell division.", to=asked, reasoning="the owner's trace")
    await _cite(session, first)
    edited_away = await talk.say(member, "And meiosis?", parent=first)
    await talk.answer(member, "Gametes.", to=edited_away)
    rewritten = await talk.say(member, "And meiosis, briefly?", parent=first)
    theirs = await talk.answer(member, "Four cells.", to=rewritten, reasoning="the member's trace")
    hidden = await talk.say(owner, "Something the owner took back", parent=theirs)
    await chat_service.soft_delete(session, hidden, datetime.now(UTC))
    kept = await talk.answer(owner, "An answer under it.", to=hidden)
    pending = await talk.say(owner, "Still being answered?", parent=kept)
    unfinished = await talk.answer(owner, "", to=pending)
    await _in_flight(session, unfinished, owner)
    at = datetime.now(UTC)

    copy = await chat_service.snapshot(session, thread, member.id, at)

    assert (copy.user_id, copy.snapshot_of_thread_id, copy.snapshot_at) == (
        member.id,
        thread.id,
        at,
    )
    assert copy.shared_thread_id is None
    original = [
        row for row in await chat_service.active_path(session, thread.id) if row.id != unfinished.id
    ]
    copied = await chat_service.active_path(session, copy.id)
    assert [
        (row.role, row.author_user_id, row.content, row.reasoning_content) for row in copied
    ] == _as_seen_by(member, original)
    assert [row.copied_from_message_id for row in copied] == [row.id for row in original]
    copied_tree = await chat_service.tree_of(session, copy.id)
    original_tree = await chat_service.tree_of(session, thread.id)
    for mine, source in zip(copied, original, strict=True):
        copied_branch = copied_tree.branch(mine)
        original_branch = original_tree.branch(source)
        assert (copied_branch.position, copied_branch.total) == (
            original_branch.position,
            original_branch.total,
        )
        assert mine.created_at == source.created_at
    placeholders = {
        row.copied_from_message_id: row
        for row in await _rows(session, copy.id)
        if row.deleted_at is not None
    }
    assert set(placeholders) == {hidden.id, unfinished.id}
    assert all(row.content == "" and row.reasoning_content is None for row in placeholders.values())
    assert placeholders[unfinished.id].deleted_at == at
    cited = await chat_service.citations_for(session, [row.id for row in copied])
    [(message_id, [passage])] = cited.items()
    assert message_id == copied[1].id
    assert passage.quote == "Mitosis separates chromosomes"


async def _attachment(session: AsyncSession, owner: User) -> uuid.UUID:
    digest = uuid.uuid4().hex * 2
    attachment = Attachment(
        owner_user_id=owner.id,
        filename="notes.pdf",
        storage_key=f"att/{digest}",
        mime="application/pdf",
        bytes=10,
        sha256=digest,
        ingest_status=IngestStatus.READY,
    )
    session.add(attachment)
    await session.flush()
    return attachment.id


async def test_a_copy_keeps_the_departing_members_own_files_on_their_own_messages(
    session: AsyncSession,
) -> None:
    """A member's files are theirs (§16.5.1): their copy's messages still carry them —
    referenced, never copied (§4.3) — so the copy is answered with them and an edit there keeps
    them. Another participant's file stays theirs: it is not attached to anything in the copy."""
    owner, thread, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    talk = _Conversation(session, thread)
    theirs = await talk.say(owner, "The owner's file", parent=None)
    owner_file = await _attachment(session, owner)
    await attachment_context.attach(session, theirs.id, [owner_file])
    answered = await talk.answer(owner, "Read.", to=theirs)
    mine = await talk.say(member, "My file", parent=answered)
    member_file = await _attachment(session, member)
    await attachment_context.attach(session, mine.id, [member_file])

    copy = await chat_service.snapshot(session, thread, member.id, datetime.now(UTC))

    [copied_theirs, _, copied_mine] = await chat_service.active_path(session, copy.id)
    assert await attachment_context.attached_ids(session, copied_mine.id) == [member_file]
    assert await attachment_context.attached_ids(session, copied_theirs.id) == []


async def _citations_of(session: AsyncSession, message_id: uuid.UUID) -> list[MessageCitation]:
    """A message's citations in the answer's own order, as the thread read returns them."""
    found = await session.execute(
        select(MessageCitation)
        .where(MessageCitation.message_id == message_id)
        .order_by(MessageCitation.ordinal)
    )
    return list(found.scalars().all())


async def test_a_copy_keeps_its_sources_in_the_order_the_original_stated(
    session: AsyncSession,
) -> None:
    """A copy is of the *same answer*, so it shows the same sources in the same order.

    `ordinal` is the answer's own sequence, and a copy that renumbered its citations — or
    dropped the numbers and fell back to `created_at`, which every row of one answer shares
    — would hand the member an order the owner never saw.
    """
    owner, thread, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    talk = _Conversation(session, thread)
    asked = await talk.say(owner, "What is mitosis?", parent=None)
    answer = await talk.answer(owner, "Cell division.", to=asked)
    first_written = await _cite(session, answer)
    second_written = await _cite(session, answer)
    # Numbered against the order they were written in, so only a copy that carries the
    # ordinals reproduces the answer's own sequence.
    first_written.ordinal, second_written.ordinal = 1, 0
    await session.flush()

    copy = await chat_service.snapshot(session, thread, member.id, datetime.now(UTC))

    [copied_answer] = [
        row
        for row in await chat_service.active_path(session, copy.id)
        if row.copied_from_message_id == answer.id
    ]
    original = await _citations_of(session, answer.id)
    copied = await _citations_of(session, copied_answer.id)

    assert [(citation.chunk_id, citation.ordinal) for citation in copied] == [
        (citation.chunk_id, citation.ordinal) for citation in original
    ]
    assert [citation.ordinal for citation in copied] == [0, 1]


async def test_the_members_own_answer_in_flight_completes_into_their_copy(
    session: AsyncSession,
) -> None:
    """Their turn is their paid work: copied empty, then filled — words, trace and sources —
    as the original finishes. Another participant's copy of it never is."""
    owner, thread, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    talk = _Conversation(session, thread)
    asked = await talk.say(member, "Explain anaphase", parent=None)
    answer = await talk.answer(member, "", to=asked)
    await _in_flight(session, answer, member)
    copy = await chat_service.snapshot(session, thread, member.id, datetime.now(UTC))
    owners_copy = await chat_service.snapshot(session, thread, owner.id, datetime.now(UTC))

    answer.content = "Sister chromatids separate."
    answer.reasoning_content = "the member's trace"
    await session.flush()
    await _cite(session, answer)
    await chat_service.complete_copies(session, answer)

    [_, completed] = await chat_service.active_path(session, copy.id)
    assert (completed.content, completed.reasoning_content) == (
        "Sister chromatids separate.",
        "the member's trace",
    )
    assert list(await chat_service.citations_for(session, [completed.id])) == [completed.id]
    owners_view = await chat_service.active_path(session, owners_copy.id)
    assert [row.content for row in owners_view] == ["Explain anaphase"]


async def test_an_answer_that_never_came_is_hidden_in_the_copy_as_in_the_original(
    session: AsyncSession,
) -> None:
    _, thread, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    talk = _Conversation(session, thread)
    answer = await talk.answer(
        member, "", to=await talk.say(member, "Explain anaphase", parent=None)
    )
    await _in_flight(session, answer, member)
    copy = await chat_service.snapshot(session, thread, member.id, datetime.now(UTC))

    await chat_service.soft_delete(session, answer, datetime.now(UTC))
    await chat_service.complete_copies(session, answer)

    assert [row.content for row in await chat_service.active_path(session, copy.id)] == [
        "Explain anaphase"
    ]


async def test_a_copy_keeps_the_skills_of_every_message_it_keeps_the_words_of(
    session: AsyncSession,
) -> None:
    """§15.6: a message's skills are what an edit or a regeneration re-asks it with, what the
    next turn's router is told the last answer followed, and what a client shows beside it. A
    copy that dropped them re-asked a copied request with no style and showed none. They travel
    with the words: a message copied without its words — hidden, or another participant's still
    being written — carries none."""
    owner, thread, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    talk = _Conversation(session, thread)
    asked = await talk.say(member, "Cite mitosis in APA", parent=None)
    asked.skills = ["apa"]
    answered = await talk.answer(member, "Cell division (Smith, 2020).", to=asked)
    answered.skills = ["apa"]
    hidden = await talk.say(owner, "Something the owner took back", parent=answered)
    hidden.skills = ["ieee"]
    await chat_service.soft_delete(session, hidden, datetime.now(UTC))
    pending = await talk.say(owner, "And in MLA?", parent=answered)
    pending.skills = ["mla"]
    unfinished = await talk.answer(owner, "", to=pending)
    unfinished.skills = ["mla"]
    await _in_flight(session, unfinished, owner)
    await session.flush()

    copy = await chat_service.snapshot(session, thread, member.id, datetime.now(UTC))

    copied = {row.copied_from_message_id: row for row in await _rows(session, copy.id)}
    assert copied[asked.id].skills == ["apa"]
    assert copied[answered.id].skills == ["apa"]
    assert copied[pending.id].skills == ["mla"]
    assert copied[hidden.id].skills == []
    assert copied[unfinished.id].skills == []
    # What the copy's own edit and regenerate routes re-ask the message with (`chat.router`).
    assert skill_library.identifiers(skill_library.recall(copied[asked.id].skills)) == ["apa"]


async def test_the_members_own_answer_in_flight_completes_with_the_skills_it_followed(
    session: AsyncSession,
) -> None:
    """An answer records its skills as it finishes (`chat.turn`), after the copy was made, so
    the copy is completed with them as it is with the words."""
    _, thread, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    talk = _Conversation(session, thread)
    asked = await talk.say(member, "Explain anaphase, IEEE references", parent=None)
    answer = await talk.answer(member, "", to=asked)
    await _in_flight(session, answer, member)
    copy = await chat_service.snapshot(session, thread, member.id, datetime.now(UTC))

    answer.content = "Sister chromatids separate [1]."
    answer.skills = ["ieee"]
    await session.flush()
    await chat_service.complete_copies(session, answer)

    [_, completed] = await chat_service.active_path(session, copy.id)
    assert (completed.content, completed.skills) == ("Sister chromatids separate [1].", ["ieee"])


async def test_a_departure_copies_for_those_who_took_part_and_withdraws_what_they_queued(
    session: AsyncSession,
) -> None:
    """Reading a thread is not taking part in it: a reader who wrote nothing is handed no
    copy. Someone paying for work still to land in it is taking part. Whatever a departing
    participant had waiting is withdrawn, never charged; everyone else's stays queued."""
    owner, thread, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    reader = await _member(session, group_id, GroupRole.READER)
    payer = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    talk = _Conversation(session, thread)
    await talk.answer(member, "Yes.", to=await talk.say(member, "Is this mitosis?", parent=None))
    for author in (member, owner):
        session.add(
            TurnRequest(
                thread_id=thread.id,
                author_user_id=author.id,
                kind=TurnRequestKind.SEND,
                mode=TurnRequestMode.QUEUE,
                status=TurnRequestStatus.PENDING,
                content=f"waiting from {author.id}",
            )
        )
    await session.flush()

    await conductor.depart(
        session,
        thread,
        departing={member.id, reader.id, payer.id},
        paying={payer.id},
        at=datetime.now(UTC),
    )

    copies = (
        (
            await session.execute(
                select(Thread.user_id).where(Thread.snapshot_of_thread_id == thread.id)
            )
        )
        .scalars()
        .all()
    )
    assert sorted(copies) == sorted([member.id, payer.id])
    requests = {
        request.author_user_id: request
        for request in (await session.execute(select(TurnRequest))).scalars().all()
    }
    for request in requests.values():
        await session.refresh(request)
    assert requests[member.id].status is TurnRequestStatus.WITHDRAWN
    assert requests[member.id].refusal == {"code": conductor.ACCESS_ENDED, "details": None}
    assert requests[owner.id].status is TurnRequestStatus.PENDING


async def test_paid_work_is_delivered_where_its_payer_can_still_read_it(
    session: AsyncSession,
) -> None:
    """A report finished after its payer lost access lands in their copy of the thread —
    or, where their departure raced the run and left no copy, a thread of their own — and
    never in front of a group they are no longer part of."""
    _, thread, group_id = await _shared(session)
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    departed = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    raced = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    copy = await chat_service.snapshot(session, thread, departed.id, datetime.now(UTC))
    for gone in (departed, raced):
        membership = await study_groups.membership(session, group_id, gone.id)
        assert membership is not None
        await session.delete(membership)
    await session.flush()

    in_thread = await chat_service.deliver(
        session, thread.id, author=member.id, content="Report A", title="Mitosis"
    )
    in_copy = await chat_service.deliver(
        session, thread.id, author=departed.id, content="Report B", title="Mitosis"
    )
    in_own = await chat_service.deliver(
        session, thread.id, author=raced.id, content="Report C", title="Mitosis"
    )

    assert in_thread.thread_id == thread.id
    assert in_copy.thread_id == copy.id
    fresh = await session.get(Thread, in_own.thread_id)
    assert fresh is not None
    assert (fresh.user_id, fresh.title, fresh.snapshot_of_thread_id) == (
        raced.id,
        "Mitosis",
        thread.id,
    )
    assert [row.content for row in await chat_service.active_path(session, fresh.id)] == [
        "Report C"
    ]


# ---------------------------------------------------------- invites, seats and limits ---


def _escape(user_id: uuid.UUID) -> Subscription:
    return Subscription(user_id=user_id, tier=Tier.MAX, status=SubscriptionStatus.ACTIVE)


def _plus(user_id: uuid.UUID) -> Subscription:
    return Subscription(user_id=user_id, tier=Tier.PLUS, status=SubscriptionStatus.ACTIVE)


async def _invited(
    database: Database,
    group_id: uuid.UUID,
    owner_id: uuid.UUID,
    *,
    role: GroupRole = GroupRole.CONTRIBUTOR,
) -> str:
    async with database.session() as session:
        group = await session.get(StudyGroup, group_id)
        assert group is not None
        token, _ = await study_groups.create_invite(
            session,
            group,
            requesting_user_id=owner_id,
            subscription=_escape(owner_id),
            role=role,
            ttl_hours=48,
            max_members=50,
        )
        return token


async def _members_of(database: Database, group_id: uuid.UUID) -> set[uuid.UUID]:
    async with database.session() as session:
        found = await session.execute(
            select(StudyGroupMember.user_id).where(StudyGroupMember.group_id == group_id)
        )
        return set(found.scalars().all())


async def test_one_invite_admits_one_student_however_many_redeem_it_at_once(
    database: Database,
) -> None:
    """Single-use is a promise about the invite, not about a request. Both redeemers read
    the invite as unredeemed; under the group's lock the second reads it again after the
    first has committed, and is refused."""
    async with database.session() as session:
        owner, _, group_id = await _shared(session)
        first, second = await _user(session), await _user(session)
        owner_id, first_id, second_id = owner.id, first.id, second.id
    token = await _invited(database, group_id, owner_id)

    async def second_redeemer() -> bool:
        async with database.session() as session:
            user = await session.get(User, second_id)
            assert user is not None
            try:
                await study_groups.redeem_invite(
                    session, token=token, user=user, subscription=_plus(second_id)
                )
            except study_groups.InviteInvalidError:
                return False
            return True

    async with database.session() as holding:
        user = await holding.get(User, first_id)
        assert user is not None
        await study_groups.redeem_invite(
            holding, token=token, user=user, subscription=_plus(first_id)
        )
        racing = asyncio.create_task(second_redeemer())
        await until_waiting_on_a_lock(database)

    assert await racing is False
    assert await _members_of(database, group_id) == {owner_id, first_id}


async def test_one_student_redeeming_two_invites_at_once_joins_once(database: Database) -> None:
    """Two invites for one student, redeemed together, must not reach the unique
    constraint and fail as a server error: the second is told they are already a member, and
    its invite is left unredeemed."""
    async with database.session() as session:
        owner, _, group_id = await _shared(session)
        joiner = await _user(session)
        owner_id, joiner_id = owner.id, joiner.id
    first_token = await _invited(database, group_id, owner_id)
    second_token = await _invited(database, group_id, owner_id)

    async def redeem_again() -> ApiError | None:
        async with database.session() as session:
            user = await session.get(User, joiner_id)
            assert user is not None
            try:
                await study_groups.redeem_invite(
                    session, token=second_token, user=user, subscription=_plus(joiner_id)
                )
            except ApiError as refused:
                return refused
            return None

    async with database.session() as holding:
        user = await holding.get(User, joiner_id)
        assert user is not None
        await study_groups.redeem_invite(
            holding, token=first_token, user=user, subscription=_plus(joiner_id)
        )
        racing = asyncio.create_task(redeem_again())
        await until_waiting_on_a_lock(database)

    refused = await racing
    assert refused is not None and refused.code is ErrorCode.ALREADY_MEMBER
    assert refused.details == {"group_id": str(group_id)}
    assert await _members_of(database, group_id) == {owner_id, joiner_id}
    async with database.session() as session:
        unredeemed = await session.scalar(
            select(func.count())
            .select_from(StudyGroupInvite)
            .where(StudyGroupInvite.group_id == group_id, StudyGroupInvite.redeemed_at.is_(None))
        )
    assert unredeemed == 1


async def test_an_invite_that_expires_while_its_group_is_held_has_expired(
    database: Database,
) -> None:
    async with database.session() as session:
        owner, _, group_id = await _shared(session)
        joiner = await _user(session)
        owner_id, joiner_id = owner.id, joiner.id
    token = await _invited(database, group_id, owner_id)

    async def redeem() -> bool:
        async with database.session() as session:
            user = await session.get(User, joiner_id)
            assert user is not None
            try:
                await study_groups.redeem_invite(
                    session, token=token, user=user, subscription=_plus(joiner_id)
                )
            except study_groups.InviteInvalidError:
                return False
            return True

    async with database.session() as holding:
        await holding.get(StudyGroup, group_id, with_for_update=True)
        racing = asyncio.create_task(redeem())
        await until_waiting_on_a_lock(database)
        await holding.execute(
            update(StudyGroupInvite)
            .where(StudyGroupInvite.group_id == group_id)
            .values(expires_at=datetime.now(UTC))
        )

    assert await racing is False
    assert await _members_of(database, group_id) == {owner_id}


async def test_a_group_holds_no_more_seats_than_it_is_allowed(session: AsyncSession) -> None:
    """A seat is a member or an invite still able to admit one: an invite holds its seat
    until it is redeemed, revoked or lapses, so a redemption never finds the group full."""
    owner, _, group_id = await _shared(session)
    group = await session.get(StudyGroup, group_id)
    assert group is not None
    issued = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)

    async def invite(at: datetime) -> str:
        token, _ = await study_groups.create_invite(
            session,
            group,
            requesting_user_id=owner.id,
            subscription=_plan(owner, Tier.MAX),
            role=GroupRole.CONTRIBUTOR,
            ttl_hours=24,
            max_members=3,
            now=at,
        )
        return token

    first = await invite(issued)  # the owner and one invite: two of three
    await invite(issued)  # three of three
    with pytest.raises(ApiError) as full:
        await invite(issued)
    assert full.value.code is ErrorCode.STUDY_GROUP_FULL

    joiner = await _user(session)
    await study_groups.redeem_invite(
        session, token=first, user=joiner, subscription=_plus(joiner.id), now=issued
    )
    with pytest.raises(ApiError) as still_full:
        await invite(issued)
    assert still_full.value.code is ErrorCode.STUDY_GROUP_FULL

    # The other invite lapses a day later, and the seat it held is free again.
    await invite(issued + timedelta(hours=25))


async def test_a_revoked_invite_stops_redeeming_and_gives_its_seat_back(
    session: AsyncSession,
) -> None:
    owner, _, group_id = await _shared(session)
    group = await session.get(StudyGroup, group_id)
    assert group is not None
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)
    joiner = await _user(session)

    async def invite(max_members: int) -> str:
        token, _ = await study_groups.create_invite(
            session,
            group,
            requesting_user_id=owner.id,
            subscription=_plan(owner, Tier.MAX),
            role=GroupRole.READER,
            ttl_hours=24,
            max_members=max_members,
        )
        return token

    token = await invite(3)
    with pytest.raises(ApiError):
        await invite(3)
    [open_one] = await study_groups.open_invites(session, group, requesting_user_id=owner.id)
    assert open_one.role is GroupRole.READER

    with pytest.raises(study_groups.NotGroupOwnerError):
        await study_groups.revoke_invite(session, group, open_one.id, requesting_user_id=member.id)
    await study_groups.revoke_invite(session, group, open_one.id, requesting_user_id=owner.id)
    revoked_at = open_one.revoked_at
    assert revoked_at is not None
    await study_groups.revoke_invite(session, group, open_one.id, requesting_user_id=owner.id)
    assert open_one.revoked_at == revoked_at

    assert await study_groups.open_invites(session, group, requesting_user_id=owner.id) == []
    with pytest.raises(study_groups.InviteInvalidError):
        await study_groups.redeem_invite(
            session, token=token, user=joiner, subscription=_plus(joiner.id)
        )
    redeemable = await invite(3)
    await study_groups.redeem_invite(
        session, token=redeemable, user=joiner, subscription=_plus(joiner.id)
    )
    used = (
        await session.execute(
            select(StudyGroupInvite).where(StudyGroupInvite.redeemed_by == joiner.id)
        )
    ).scalar_one()
    with pytest.raises(study_groups.GroupConflictError):
        await study_groups.revoke_invite(session, group, used.id, requesting_user_id=owner.id)
    with pytest.raises(ApiError) as unknown:
        await study_groups.revoke_invite(session, group, uuid.uuid4(), requesting_user_id=owner.id)
    assert unknown.value.code is ErrorCode.NOT_FOUND


async def test_a_preview_reads_the_invite_at_the_instant_it_is_asked_and_writes_nothing(
    session: AsyncSession,
) -> None:
    """`preview_invite` answers by `_admits`, the rule a redemption decides by, against the
    same clock — so a preview never shows an invite joining would refuse — and counts the
    members a member list shows, which a deleted account is not (§4.6). It takes no lock and
    writes nothing: the session has nothing to flush after it."""
    owner, _, group_id = await _shared(session)
    group = await session.get(StudyGroup, group_id)
    assert group is not None
    await _member(session, group_id, GroupRole.CONTRIBUTOR)
    gone = await _member(session, group_id, GroupRole.READER)
    gone.deleted_at = datetime(2026, 9, 1, tzinfo=UTC)
    holder = await _user(session)
    issued = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    token, expires_at = await study_groups.create_invite(
        session,
        group,
        requesting_user_id=owner.id,
        subscription=_plan(owner, Tier.MAX),
        role=GroupRole.READER,
        ttl_hours=24,
        max_members=50,
        now=issued,
    )
    await session.flush()

    preview = await study_groups.preview_invite(
        session, token=token, user_id=holder.id, now=expires_at - timedelta(microseconds=1)
    )

    assert preview.group.id == group_id
    assert preview.invite.role is GroupRole.READER
    assert preview.invite.expires_at == expires_at
    assert preview.member_count == 2
    assert preview.already_member is False
    assert not session.dirty and not session.new
    with pytest.raises(study_groups.InviteInvalidError):
        await study_groups.preview_invite(session, token=token, user_id=holder.id, now=expires_at)
    for_owner = await study_groups.preview_invite(
        session, token=token, user_id=owner.id, now=expires_at
    )
    assert for_owner.already_member is True


async def test_the_owner_changes_one_setting_and_leaves_the_other(session: AsyncSession) -> None:
    owner, _, group_id = await _shared(session)
    group = await session.get(StudyGroup, group_id)
    assert group is not None
    member = await _member(session, group_id, GroupRole.CONTRIBUTOR)

    await study_groups.update_group(
        session, group, requesting_user_id=owner.id, members_may_steer_others=True
    )
    await study_groups.update_group(session, group, requesting_user_id=owner.id, name="Histology")

    assert (group.name, group.members_may_steer_others) == ("Histology", True)
    with pytest.raises(study_groups.NotGroupOwnerError):
        await study_groups.update_group(
            session, group, requesting_user_id=member.id, name="Taken over"
        )
    assert group.name == "Histology"


async def test_an_account_owns_no_more_live_groups_than_the_limit(session: AsyncSession) -> None:
    owner = await _user(session)
    other = await _user(session)

    async def create(who: User, name: str) -> StudyGroup:
        return await study_groups.create_group(
            session, owner=who, subscription=_plan(who, Tier.MAX), name=name, max_owned=2
        )

    first = await create(owner, "A")
    await create(owner, "B")
    with pytest.raises(ApiError) as over:
        await create(owner, "C")
    assert over.value.code is ErrorCode.STUDY_GROUP_LIMIT

    await create(other, "Somebody else's")
    await study_groups.delete_group(session, first, requesting_user_id=owner.id)
    await create(owner, "C")


async def test_every_change_to_who_is_in_a_group_is_recorded(session: AsyncSession) -> None:
    """A leaving member's row is deleted, so the history is the only record that they were
    ever there, who invited them, and who took them out."""
    owner, _, group_id = await _shared(session)
    group = await session.get(StudyGroup, group_id)
    assert group is not None
    member, guest = await _user(session), await _user(session)

    async def invite(role: GroupRole = GroupRole.CONTRIBUTOR) -> str:
        token, _ = await study_groups.create_invite(
            session,
            group,
            requesting_user_id=owner.id,
            subscription=_plan(owner, Tier.MAX),
            role=role,
            ttl_hours=24,
            max_members=50,
        )
        return token

    await study_groups.redeem_invite(
        session, token=await invite(), user=member, subscription=_plus(member.id)
    )
    theirs = Thread(user_id=member.id)
    session.add(theirs)
    await session.flush()
    await study_groups.share_thread(session, group, theirs, user_id=member.id)
    await study_groups.share_thread(session, group, theirs, user_id=member.id)  # no change
    await study_groups.unshare_thread(session, group, theirs, user_id=member.id)
    await invite()
    [unused] = await study_groups.open_invites(session, group, requesting_user_id=owner.id)
    await study_groups.revoke_invite(session, group, unused.id, requesting_user_id=owner.id)
    await study_groups.remove_member(
        session, group, requesting_user_id=owner.id, target_user_id=member.id
    )
    await study_groups.redeem_invite(
        session, token=await invite(GroupRole.READER), user=guest, subscription=_plus(guest.id)
    )
    await study_groups.remove_member(
        session, group, requesting_user_id=guest.id, target_user_id=guest.id
    )
    await study_groups.delete_group(session, group, requesting_user_id=owner.id)
    await study_groups.delete_group(session, group, requesting_user_id=owner.id)  # no change
    await session.flush()

    found = (
        (await session.execute(select(StudyGroupEvent).where(StudyGroupEvent.group_id == group_id)))
        .scalars()
        .all()
    )
    kind = StudyGroupEventKind
    assert Counter((row.kind, row.actor_user_id, row.subject_user_id) for row in found) == {
        (kind.CREATED, owner.id, None): 1,
        (kind.INVITED, owner.id, None): 3,
        (kind.INVITE_REVOKED, owner.id, None): 1,
        (kind.JOINED, member.id, member.id): 1,
        (kind.JOINED, guest.id, guest.id): 1,
        (kind.THREAD_SHARED, member.id, None): 1,
        (kind.THREAD_UNSHARED, member.id, None): 1,
        (kind.REMOVED, owner.id, member.id): 1,
        (kind.LEFT, guest.id, guest.id): 1,
        (kind.DELETED, owner.id, None): 1,
    }
    shared = (kind.THREAD_SHARED, kind.THREAD_UNSHARED)
    assert {row.thread_id for row in found if row.kind in shared} == {theirs.id}
    assert {row.role for row in found if row.kind is kind.JOINED} == {
        GroupRole.CONTRIBUTOR,
        GroupRole.READER,
    }


# ----------------------------------------------------------- an account that is deleted ---


async def test_deleting_an_account_leaves_its_groups_and_ends_those_it_owns(
    session: AsyncSession,
) -> None:
    """Ownership has no succession, so a group whose owner deleted their account would be
    one nobody can moderate. It goes as if the owner had deleted it, and everyone who took
    part in it keeps their copy; a member's account leaves as a member does."""
    leaver = await _user(session)
    friend = await _user(session)

    owned = await study_groups.create_group(
        session, owner=leaver, subscription=_plan(leaver, Tier.MAX), name="Mine", max_owned=10
    )
    session.add(StudyGroupMember(group_id=owned.id, user_id=friend.id, role=GroupRole.CONTRIBUTOR))
    mine = Thread(user_id=leaver.id, shared_thread_id=owned.id)
    session.add(mine)
    await session.flush()
    asked = await chat_service.append(
        session, mine, role=MessageRole.USER, content="Question", parent=None, author=friend.id
    )

    joined = await study_groups.create_group(
        session, owner=friend, subscription=_plan(friend, Tier.MAX), name="Theirs", max_owned=10
    )
    session.add(StudyGroupMember(group_id=joined.id, user_id=leaver.id, role=GroupRole.CONTRIBUTOR))
    theirs = Thread(user_id=leaver.id, shared_thread_id=joined.id)
    session.add(theirs)
    await session.flush()

    affected = await study_groups.leave_all(session, leaver.id)

    assert set(affected) == {mine.id, theirs.id}
    assert owned.deleted_at is not None
    assert joined.deleted_at is None
    assert await study_groups.membership(session, joined.id, leaver.id) is None
    await session.refresh(theirs)
    assert theirs.shared_thread_id is None
    copies = (
        (await session.execute(select(Thread).where(Thread.snapshot_of_thread_id == mine.id)))
        .scalars()
        .all()
    )
    [kept] = [copy for copy in copies if copy.user_id == friend.id]
    assert [row.content for row in await chat_service.active_path(session, kept.id)] == [
        asked.content
    ]
    events = (await session.execute(select(StudyGroupEvent))).scalars().all()
    assert {(row.group_id, row.kind, row.actor_user_id) for row in events} >= {
        (owned.id, StudyGroupEventKind.DELETED, leaver.id),
        (joined.id, StudyGroupEventKind.LEFT, leaver.id),
    }
    assert await study_groups.leave_all(session, leaver.id) == []


async def test_two_accounts_in_each_others_groups_may_be_deleted_at_once(
    database: Database,
) -> None:
    """Each owns one group and is in the other's. Both take the two groups in one order, so the
    second waits for the first instead of each holding what the other needs."""
    async with database.session() as session:
        one, _, ones_group = await _shared(session)
        other, _, others_group = await _shared(session)
        for group_id, member in ((ones_group, other), (others_group, one)):
            session.add(
                StudyGroupMember(group_id=group_id, user_id=member.id, role=GroupRole.CONTRIBUTOR)
            )
        (first_group, first_owner), (_, second_owner) = sorted(
            ((ones_group, one.id), (others_group, other.id))
        )

    async def second_deletion() -> None:
        async with database.session() as session:
            await study_groups.leave_all(session, second_owner)

    async with database.session() as first:
        await first.get(StudyGroup, first_group, with_for_update=True)
        racing = asyncio.create_task(second_deletion())
        await until_waiting_on_a_lock(database)
        await study_groups.leave_all(first, first_owner)
    await racing

    async with database.session() as session:
        for group_id in (ones_group, others_group):
            assert await study_groups.live_group(session, group_id) is None
