"""§16.5's membership rules below the routes: the participant resolver, and the invite
lifecycle against a clock the test controls.

`chat.service.thread_for_participant` is the mechanism §16.5 names for reaching a shared
thread — its creator always, and an active member at or above a role. No route shares a
thread into a group yet (recorded as an open item in `EULEN_BACKEND_IMPLEMENTATION_PLAN.md`
§15), so its rules are pinned here directly, against real rows, where the first route that
uses it will inherit them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.agent import study_groups
from eulen.agent.models import GroupRole, StudyGroup, StudyGroupMember
from eulen.chat import service as chat_service
from eulen.chat.models import Thread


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
