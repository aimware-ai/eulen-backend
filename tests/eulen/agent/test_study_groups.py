"""§16.5's membership rules below the routes: the participant resolver, the invite
lifecycle against a clock the test controls, and the two races a shared thread creates.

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
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.errors import ApiError, ErrorCode
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.agent import study_groups
from eulen.agent.models import GroupRole, StudyGroup, StudyGroupMember
from eulen.chat import service as chat_service
from eulen.chat.models import Message, MessageRole, Thread
from eulen.data.engine import Database
from tests.conftest import until_waiting_on_a_lock


async def _user(session: AsyncSession) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
    session.add(user)
    await session.flush()
    return user


def _plan(user: User, tier: Tier) -> Subscription:
    return Subscription(user_id=user.id, tier=tier, status=SubscriptionStatus.ACTIVE)


async def _shared(session: AsyncSession) -> tuple[User, Thread, uuid.UUID]:
    """An Escape owner, their group, and a thread of theirs shared into it."""
    owner = await _user(session)
    group = await study_groups.create_group(
        session, owner=owner, subscription=_plan(owner, Tier.ESCAPE), name="Anatomy"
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
        subscription=_plan(owner, Tier.ESCAPE),
        role=GroupRole.READER,
        ttl_hours=48,
        now=issued,
    )
    assert expires_at == issued + timedelta(hours=48)

    with pytest.raises(study_groups.InviteInvalidError):
        await study_groups.redeem_invite(
            session,
            token=token,
            user=joiner,
            subscription=_plan(joiner, Tier.MACH),
            now=expires_at,
        )
    member = await study_groups.redeem_invite(
        session,
        token=token,
        user=joiner,
        subscription=_plan(joiner, Tier.MACH),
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
