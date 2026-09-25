"""Study groups: creation, single-use invites, membership, and moderation (§16.5,
§32.55).

**Escape creates; Mach and Escape join by invite; Idle is excluded** (§32.55,
founder decision). **No stored membership status** (§32.58) — whether a member may
currently act is computed live from their own subscription at the point of use,
exactly as every other dormant capability in this backend is, so a downgrade or
re-upgrade never requires a write here.

**Usage attribution has no pooling** (§16.5): a participant's turns already draw
against their own windows and their own entitlements, because `chat/turn.py` meters
every request against the *acting* principal's own subscription regardless of whose
thread it is — this module adds no metering of its own, it only decides who may reach
the thread at all (`eulen/chat/service.py::thread_for_participant`).

**Invites are single-use, expiring, and signed by hash — never an open link** (§16.5).
The same `hashlib.sha256`-of-token pattern §19.6's activation keys use: a leaked
database row must not be a leaked invite, and a token is bound to the group and the
role it admits at the moment it is redeemed, not before.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription
from eulen.agent.models import GroupRole, StudyGroup, StudyGroupInvite, StudyGroupMember

TOKEN_BYTES: int = 32
"""Entropy of a raw invite token, before hashing — matching §19.6's activation-key
sizing, the same class of single-use secret."""


class NotGroupOwnerError(ValueError):
    """Only the creating Escape student may manage a group (§16.5) — "owner (manage,
    remove, delete)" is the whole of that permission, and it never transfers."""


class InviteInvalidError(ValueError):
    """One code for expired, already-redeemed, unknown, and the wrong tier — a prober
    learns nothing from which one they got (§21.2)."""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def create_group(
    session: AsyncSession, *, owner: User, subscription: Subscription, name: str
) -> StudyGroup:
    """An Escape student creates a group (§16.5). "Who can create one: only an Escape
    student" is founder-decided and carries no dormancy exception — a paused Escape
    subscriber cannot open a new one until they resume, exactly as any other
    Escape-only capability behaves."""
    if entitlements_for(subscription).study_groups is False:
        raise errors.not_entitled()
    group = StudyGroup(owner_user_id=owner.id, name=name)
    session.add(group)
    await session.flush()
    session.add(StudyGroupMember(group_id=group.id, user_id=owner.id, role=GroupRole.OWNER))
    await session.flush()
    return group


async def create_invite(
    session: AsyncSession,
    group: StudyGroup,
    *,
    requesting_user_id: uuid.UUID,
    role: GroupRole,
    ttl_hours: int,
    now: datetime | None = None,
) -> tuple[str, datetime]:
    """A single-use, expiring invite token — returned once, stored only as a hash
    (§16.5, §19.6's pattern). Returns `(token, expires_at)`.

    Never `owner`: ownership has no succession mechanism (`StudyGroup`'s own
    docstring), so an invite can only ever admit a contributor or a reader.
    """
    if group.owner_user_id != requesting_user_id:
        raise NotGroupOwnerError
    if role is GroupRole.OWNER:
        raise InviteInvalidError("An invite cannot grant ownership.")

    moment = now if now is not None else datetime.now(UTC)
    expires_at = moment + timedelta(hours=ttl_hours)
    token = secrets.token_urlsafe(TOKEN_BYTES)
    session.add(
        StudyGroupInvite(
            group_id=group.id,
            token_hash=_hash(token),
            role=role,
            created_by=requesting_user_id,
            expires_at=expires_at,
        )
    )
    await session.flush()
    return token, expires_at


async def redeem_invite(
    session: AsyncSession,
    *,
    token: str,
    user: User,
    subscription: Subscription,
    now: datetime | None = None,
) -> StudyGroupMember:
    """Join a group by invite (§16.5). Mach and Escape only — an Idle student holding
    an invite is refused with the entitlement error naming the requirement, never a
    silent redemption.

    Gated on `study_group_membership`, not on `study_groups`: the latter is the *create*
    gate, Escape only, and reading it here refused every Mach student the founder
    decision admits (§32.55)."""
    moment = now if now is not None else datetime.now(UTC)
    if not entitlements_for(subscription).study_group_membership:
        raise errors.not_entitled()

    found = await session.execute(
        select(StudyGroupInvite).where(StudyGroupInvite.token_hash == _hash(token))
    )
    invite = found.scalars().first()
    if invite is None or invite.redeemed_at is not None or invite.expires_at <= moment:
        raise InviteInvalidError("This invite is not valid.")

    existing = await session.execute(
        select(StudyGroupMember).where(
            StudyGroupMember.group_id == invite.group_id, StudyGroupMember.user_id == user.id
        )
    )
    if existing.scalars().first() is not None:
        raise InviteInvalidError("Already a member of this group.")

    invite.redeemed_at = moment
    invite.redeemed_by = user.id
    member = StudyGroupMember(group_id=invite.group_id, user_id=user.id, role=invite.role)
    session.add(member)
    await session.flush()
    return member


async def remove_member(
    session: AsyncSession,
    group: StudyGroup,
    *,
    requesting_user_id: uuid.UUID,
    target_user_id: uuid.UUID,
) -> None:
    """Report-and-remove moderation (§16.5): only the owner may remove a member."""
    if group.owner_user_id != requesting_user_id:
        raise NotGroupOwnerError
    found = await session.execute(
        select(StudyGroupMember).where(
            StudyGroupMember.group_id == group.id, StudyGroupMember.user_id == target_user_id
        )
    )
    member = found.scalars().first()
    if member is not None:
        await session.delete(member)
        await session.flush()


async def members_of(session: AsyncSession, group_id: uuid.UUID) -> list[StudyGroupMember]:
    found = await session.execute(
        select(StudyGroupMember).where(StudyGroupMember.group_id == group_id)
    )
    return list(found.scalars().all())


__all__ = [
    "InviteInvalidError",
    "NotGroupOwnerError",
    "create_group",
    "create_invite",
    "members_of",
    "redeem_invite",
    "remove_member",
]
