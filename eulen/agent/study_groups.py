"""Study groups: creation, single-use invites, membership, shared threads, and moderation
(§16.5, §32.55).

**Max creates; Plus, Pro and Max join by invite; Idle is excluded** (§32.55,
founder decision). **No stored membership status** (§32.58) — whether a member may
currently act is computed live from their own subscription at the point of use,
exactly as every other dormant capability in this backend is, so a downgrade or
re-upgrade never requires a write here.

**Usage attribution has no pooling** (§16.5, ratified by A4, §32.55): a participant's
turns already draw against their own windows and their own entitlements, because
`chat/conductor.py` reserves every turn against the *acting* participant's own
subscription regardless of whose thread it is — this module adds no metering of its own,
it only decides who may reach a thread at all
(`eulen/chat/service.py::thread_for_participant`).

**A group is bounded, and its history is kept.** An account owns at most
`study_group_max_owned` live groups, and a group's seats — its members plus the invites
still waiting to be redeemed — never exceed `study_group_max_members`; both are counted
under a lock, so two requests at once cannot both take the last one. Every change to who is
in a group and what is shared into it writes a `StudyGroupEvent` in the same transaction,
because a departing member's row is deleted and the fact that they were ever there must
not go with it.

**Invites are single-use, expiring, and signed by hash — never an open link** (§16.5).
The same `hashlib.sha256`-of-token pattern §19.6's activation keys use: a leaked
database row must not be a leaked invite, and a token is bound to the group and the
role it admits at the moment it is redeemed, not before. Redeeming takes the group's row
lock and re-reads the invite under it, so one invite admits one student however many
requests carry it at once; an owner may withdraw an invite that has not been redeemed.
Whoever holds a token may first see what it is an invite to (`preview_invite`), which reads
and never writes, and a member who redeems one into their own group is told so and taken
to it, with the invite left for whoever it was meant for.

**A shared thread is one of a participant's own threads, shared through a group.** Its
creator — a `contributor` or the `owner` — decides to share it, and may unshare it again;
the owner may unshare any of them. The column is `chat`'s (`threads.shared_thread_id`), so
this module decides and `eulen/chat/service.py` writes (§4.2).

**A shared card set stays its owner's.** Members read its cards and take a copy of their own to
study (§16.5.2): every schedule and answer belongs to whoever's set the card is in, so nobody
studies in another person's. The row naming what is shared is this module's; the sets are
`workspace`'s, reached through the `GroupCardSets` port.

**Whoever loses access to a shared thread keeps what they put into it** (§16.5.1). Every
departure — a member removed or leaving, a thread unshared, a group deleted — goes through
`_depart`, which gives each departing participant who took part in a thread an exact
private copy of it as of that instant, and withdraws whatever they still had queued there.
Paid work in flight follows its payer (`chat.service.deliver`). Removal is never delayed
for any of it: nothing either side does can hold a moderation decision hostage, and
nothing a departure does can hand one student's paid work to another.

**Every write that changes who is in a group, or what is shared into it, holds the group's
row lock** (`_locked`). Sharing checks membership and then writes; removal deletes the
membership and then unshares the member's threads. Interleaved without a lock, a share
could land just after the removal that should have undone it, and a removed member would
keep posting to the group through their own thread.

**Locks are taken in one order: a student's own row, then groups in the order of their ids, then
threads** (`redeem_invite`, `leave_all`). Whoever holds a thread therefore never waits for a group.
A share and an unshare read the thread again under its own lock, because a group's lock says
nothing about the same thread being shared through another group.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy import ColumnElement, Select, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.ledger import lock_account
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription
from eulen.agent.models import (
    CouncilSession,
    CouncilStatus,
    DeepResearchRun,
    DeepResearchStatus,
    GroupRole,
    ReportResolution,
    StudyGroup,
    StudyGroupCardSet,
    StudyGroupEvent,
    StudyGroupEventKind,
    StudyGroupInvite,
    StudyGroupMember,
    StudyGroupReport,
)
from eulen.chat import conductor
from eulen.chat import service as chat_service
from eulen.chat.models import Message, Thread
from eulen.chat.streaming import ThreadActivity
from eulen.data.engine import Database
from eulen.services import pagination

TOKEN_BYTES: int = 32
"""Entropy of a raw invite token, before hashing — matching §19.6's activation-key
sizing, the same class of single-use secret."""


class NotGroupOwnerError(ValueError):
    """Only the creating Max student may manage a group (§16.5) — "owner (manage,
    remove, delete)" is the whole of that permission, and it never transfers."""


class InviteInvalidError(ValueError):
    """One code for expired, already-redeemed, unknown, and the wrong tier — a prober
    learns nothing from which one they got (§21.2)."""


class GroupConflictError(ValueError):
    """A well-formed request this group's state cannot honour — the owner leaving a group
    that has no succession, a thread already shared through another group, a member
    reporting their own words. The message says which, for the client rather than for the
    student (`errors.invalid_scope`'s split)."""


class ReadOnlyMemberError(ValueError):
    """A `reader` asked to do what only a `contributor` or the owner may (§16.5)."""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def _record(
    session: AsyncSession,
    group_id: uuid.UUID,
    kind: StudyGroupEventKind,
    *,
    actor: uuid.UUID,
    subject: uuid.UUID | None = None,
    thread_id: uuid.UUID | None = None,
    card_set_id: uuid.UUID | None = None,
    role: GroupRole | None = None,
) -> None:
    """Add one entry to the group's history, in the transaction that made the change.

    Flushed by the caller with the change itself, so the history and the state can never
    disagree: a change that rolls back takes its entry with it.
    """
    session.add(
        StudyGroupEvent(
            group_id=group_id,
            kind=kind,
            actor_user_id=actor,
            subject_user_id=subject,
            thread_id=thread_id,
            card_set_id=card_set_id,
            role=role,
        )
    )


async def create_group(
    session: AsyncSession,
    *,
    owner: User,
    subscription: Subscription,
    name: str,
    max_owned: int,
) -> StudyGroup:
    """A Max student creates a group (§16.5). "Who can create one: only a Max
    student" is founder-decided and carries no dormancy exception — a paused Max
    subscriber cannot open a new one until they resume, exactly as any other
    Max-only capability behaves.

    An account owns at most `max_owned` live groups. The owner's row is locked while they
    are counted, so two creations at once cannot both take the last place.
    """
    if entitlements_for(subscription).study_groups is False:
        raise errors.not_entitled()
    if not await lock_account(session, owner.id):
        raise errors.account_deleted()
    owned = await session.scalar(
        select(func.count())
        .select_from(StudyGroup)
        .where(StudyGroup.owner_user_id == owner.id, StudyGroup.deleted_at.is_(None))
    )
    if (owned or 0) >= max_owned:
        raise errors.study_group_limit()
    group = StudyGroup(owner_user_id=owner.id, name=name)
    session.add(group)
    await session.flush()
    session.add(StudyGroupMember(group_id=group.id, user_id=owner.id, role=GroupRole.OWNER))
    _record(session, group.id, StudyGroupEventKind.CREATED, actor=owner.id)
    await session.flush()
    return group


async def live_group(session: AsyncSession, group_id: uuid.UUID) -> StudyGroup | None:
    """The group, unless it does not exist or its owner deleted it."""
    group = await session.get(StudyGroup, group_id)
    if group is None or group.deleted_at is not None:
        return None
    return group


async def membership(
    session: AsyncSession, group_id: uuid.UUID, user_id: uuid.UUID
) -> StudyGroupMember | None:
    found = await session.execute(
        select(StudyGroupMember).where(
            StudyGroupMember.group_id == group_id, StudyGroupMember.user_id == user_id
        )
    )
    return found.scalars().first()


@dataclass(frozen=True, slots=True)
class GroupListing:
    """One of a student's groups, as their own group list shows it."""

    group: StudyGroup
    role: GroupRole
    open_reports: int | None
    """Unresolved reports awaiting the owner, or `None` for anyone but the owner — how an
    owner learns a report is waiting without §17.4 gaining a seventh category."""


async def groups_of(session: AsyncSession, user_id: uuid.UUID) -> list[GroupListing]:
    """Every live group this student belongs to, newest first.

    Listed whatever the student's plan is now: a suspended member's groups are paused, not
    gone (§19.5), and seeing them is how they know what re-upgrading restores — and how
    they leave one.
    """
    found = await session.execute(
        select(StudyGroup, StudyGroupMember.role)
        .join(StudyGroupMember, StudyGroupMember.group_id == StudyGroup.id)
        .where(StudyGroupMember.user_id == user_id, StudyGroup.deleted_at.is_(None))
        .order_by(StudyGroup.created_at.desc(), StudyGroup.id)
    )
    rows = found.all()
    owned = [group.id for group, role in rows if role is GroupRole.OWNER]
    open_counts: dict[uuid.UUID, int] = {}
    if owned:
        counted = await session.execute(
            select(StudyGroupReport.group_id, func.count())
            .where(StudyGroupReport.group_id.in_(owned), StudyGroupReport.resolved_at.is_(None))
            .group_by(StudyGroupReport.group_id)
        )
        open_counts = {group_id: int(count) for group_id, count in counted.all()}
    return [
        GroupListing(
            group=group,
            role=role,
            open_reports=open_counts.get(group.id, 0) if role is GroupRole.OWNER else None,
        )
        for group, role in rows
    ]


async def create_invite(
    session: AsyncSession,
    group: StudyGroup,
    *,
    requesting_user_id: uuid.UUID,
    subscription: Subscription,
    role: GroupRole,
    ttl_hours: int,
    max_members: int,
    now: datetime | None = None,
) -> tuple[str, datetime]:
    """A single-use, expiring invite token — returned once, stored only as a hash
    (§16.5, §19.6's pattern). Returns `(token, expires_at)`.

    An invite holds a seat until it is redeemed, revoked or lapses: the group's members
    plus its open invites never exceed `max_members`, counted under the group's lock, so a
    redemption can never find the group full and two invites cannot take one seat.

    Never `owner`: ownership has no succession mechanism (`StudyGroup`'s own
    docstring), so an invite can only ever admit a contributor or a reader.

    Admitting someone new is taking part in the group, so an owner who has dropped to
    Idle — suspended, like any other participant (§16.5) — may moderate the group they
    have but not grow it until they return.
    """
    if group.owner_user_id != requesting_user_id:
        raise NotGroupOwnerError
    if not entitlements_for(subscription).study_group_membership:
        raise errors.not_entitled()
    if role is GroupRole.OWNER:
        raise InviteInvalidError("An invite cannot grant ownership.")

    moment = _now(now)
    await _locked(session, group)
    if await _seats(session, group.id, moment) >= max_members:
        raise errors.study_group_full()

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
    _record(session, group.id, StudyGroupEventKind.INVITED, actor=requesting_user_id, role=role)
    await session.flush()
    return token, expires_at


def _open(moment: datetime) -> tuple[ColumnElement[bool], ...]:
    """What makes an invite still able to admit someone at `moment`."""
    return (
        StudyGroupInvite.redeemed_at.is_(None),
        StudyGroupInvite.revoked_at.is_(None),
        StudyGroupInvite.expires_at > moment,
    )


def _admits(invite: StudyGroupInvite, moment: datetime) -> bool:
    """`_open`, for an invite already read: whether it may still admit someone at `moment`."""
    return invite.redeemed_at is None and invite.revoked_at is None and invite.expires_at > moment


async def _invite_into_live_group(
    session: AsyncSession, token: str
) -> tuple[StudyGroupInvite, StudyGroup]:
    """The invite `token` names and its group — or `InviteInvalidError`, identically for a
    token nobody minted and one whose group its owner has deleted (§21.2). Whether the invite
    can still admit anyone is the caller's question, asked at the instant it acts."""
    found = await session.execute(
        select(StudyGroupInvite).where(StudyGroupInvite.token_hash == _hash(token))
    )
    invite = found.scalars().first()
    if invite is None:
        raise InviteInvalidError("This invite is not valid.")
    group = await live_group(session, invite.group_id)
    if group is None:
        raise InviteInvalidError("This invite is not valid.")
    return invite, group


async def _seats(session: AsyncSession, group_id: uuid.UUID, moment: datetime) -> int:
    """How many seats a group has spoken for: its members and its open invites."""
    members = await session.scalar(
        select(func.count())
        .select_from(StudyGroupMember)
        .where(StudyGroupMember.group_id == group_id)
    )
    invites = await session.scalar(
        select(func.count())
        .select_from(StudyGroupInvite)
        .where(StudyGroupInvite.group_id == group_id, *_open(moment))
    )
    return (members or 0) + (invites or 0)


async def open_invites(
    session: AsyncSession,
    group: StudyGroup,
    *,
    requesting_user_id: uuid.UUID,
    now: datetime | None = None,
) -> list[StudyGroupInvite]:
    """The invites still able to admit someone, newest first — the owner's alone to read.

    The token itself is never here: it was returned once and is stored only as a hash. What
    the owner needs is to see which seats are spoken for and to withdraw one.
    """
    if group.owner_user_id != requesting_user_id:
        raise NotGroupOwnerError
    found = await session.execute(
        select(StudyGroupInvite)
        .where(StudyGroupInvite.group_id == group.id, *_open(_now(now)))
        .order_by(StudyGroupInvite.created_at.desc(), StudyGroupInvite.id)
    )
    return list(found.scalars().all())


async def revoke_invite(
    session: AsyncSession,
    group: StudyGroup,
    invite_id: uuid.UUID,
    *,
    requesting_user_id: uuid.UUID,
    now: datetime | None = None,
) -> None:
    """The owner withdraws an invite that has not been redeemed, so a token sent to the
    wrong person or left in a chat stops working now rather than at its expiry.

    Idempotent: an invite already revoked stays as it is. One already redeemed cannot be
    withdrawn — its student is a member, and removing them is the remedy.
    """
    if group.owner_user_id != requesting_user_id:
        raise NotGroupOwnerError
    await _locked(session, group)
    found = await session.execute(
        select(StudyGroupInvite).where(
            StudyGroupInvite.id == invite_id, StudyGroupInvite.group_id == group.id
        )
    )
    invite = found.scalars().first()
    if invite is None:
        raise errors.not_found()
    if invite.redeemed_at is not None:
        raise GroupConflictError("This invite was already used; remove the member instead.")
    if invite.revoked_at is not None:
        return
    invite.revoked_at = _now(now)
    _record(
        session,
        group.id,
        StudyGroupEventKind.INVITE_REVOKED,
        actor=requesting_user_id,
        role=invite.role,
    )
    await session.flush()


async def redeem_invite(
    session: AsyncSession,
    *,
    token: str,
    user: User,
    subscription: Subscription,
    now: datetime | None = None,
) -> StudyGroupMember:
    """Join a group by invite (§16.5). Plus, Pro and Max only — an Idle student holding
    an invite is refused with the entitlement error naming the requirement, never a
    silent redemption.

    Gated on `study_group_membership`, not on `study_groups`: the latter is the *create*
    gate, Max only, and reading it here refused every Plus student the founder
    decision admits (§32.55).

    An invite into a group its owner has since deleted is as invalid as an expired one, and
    so is one the owner revoked.

    **A member is told they are one, and the invite is left alone.** A student already in
    the group is refused with `already_member`, naming the group, whatever state the invite
    is in — the token they hold is most often the one they joined with — and nothing is
    redeemed: a second invite sent to them is still a seat for whoever it was meant for.
    Every way a token can be wrong is still `InviteInvalidError` to anyone else.

    **Single-use is decided under the group's lock.** The invite is found, the group is
    locked, and the invite is read again: two requests carrying one token both find it
    unredeemed the first time, and only one of them finds it so the second. The same lock
    orders this against a removal, a revocation and a deletion of the group, and against
    the same student redeeming two invites at once. The clock is read under it too: an
    invite that expired during the wait has expired.

    **The student's own row is locked first and read again**, as the deletion of their account
    locks it. A deletion leaves the groups it finds them in (`leave_all`), so a join it did not
    see would keep a seat for an account nobody is shown.
    """
    if not entitlements_for(subscription).study_group_membership:
        raise errors.not_entitled()
    if not await lock_account(session, user.id):
        raise errors.account_deleted()

    invite, group = await _invite_into_live_group(session, token)
    await _locked(session, group)
    moment = _now(now)
    await session.refresh(invite)
    if await membership(session, group.id, user.id) is not None:
        raise errors.already_member(group.id)
    if not _admits(invite, moment):
        raise InviteInvalidError("This invite is not valid.")

    invite.redeemed_at = moment
    invite.redeemed_by = user.id
    member = StudyGroupMember(group_id=group.id, user_id=user.id, role=invite.role)
    session.add(member)
    _record(
        session,
        group.id,
        StudyGroupEventKind.JOINED,
        actor=user.id,
        subject=user.id,
        role=invite.role,
    )
    await session.flush()
    return member


@dataclass(frozen=True, slots=True)
class InvitePreview:
    """What an invite is an invite to, as whoever holds the token sees it before joining."""

    group: StudyGroup
    owner_display_name: str | None
    """The name the owner chose for themselves, or `None` where they set none (§5.4)."""

    invite: StudyGroupInvite
    member_count: int
    """Who is in the group now, the owner included — counted as its member list shows them,
    so a deleted account is not one (§4.6)."""

    already_member: bool


async def preview_invite(
    session: AsyncSession, *, token: str, user_id: uuid.UUID, now: datetime | None = None
) -> InvitePreview:
    """What `token` would admit `user_id` into, without admitting them (§16.5).

    **Reads, and nothing else.** No lock, no write, no event: looking at a token changes
    nothing a redemption decides by, so it needs none of the ordering `redeem_invite` takes
    the group's lock for. What it shows is the invite as of the instant it was asked.

    **Not gated on the plan.** An Idle student holding an invite sees what it is and that
    joining needs a plan — the refusal at `redeem_invite` is the one that names it. Only
    the holder of a valid token learns anything, and a token is `TOKEN_BYTES` of entropy,
    so the answer is no oracle a guess could reach.

    Wrong in any way — unknown, expired, redeemed, revoked, or into a deleted group — it is
    `InviteInvalidError`, exactly as `redeem_invite` refuses it, except to a member of the
    group, who is shown it with `already_member` set: `redeem_invite` tells them the same.
    """
    moment = _now(now)
    invite, group = await _invite_into_live_group(session, token)
    already_member = await membership(session, group.id, user_id) is not None
    if not already_member and not _admits(invite, moment):
        raise InviteInvalidError("This invite is not valid.")
    owner_display_name = await session.scalar(
        select(User.display_name).where(User.id == group.owner_user_id)
    )
    members = await session.scalar(
        select(func.count())
        .select_from(StudyGroupMember)
        .join(User, User.id == StudyGroupMember.user_id)
        .where(StudyGroupMember.group_id == group.id, User.deleted_at.is_(None))
    )
    return InvitePreview(
        group=group,
        owner_display_name=owner_display_name,
        invite=invite,
        member_count=members or 0,
        already_member=already_member,
    )


async def remove_member(
    session: AsyncSession,
    group: StudyGroup,
    *,
    requesting_user_id: uuid.UUID,
    target_user_id: uuid.UUID,
    now: datetime | None = None,
) -> list[uuid.UUID]:
    """Report-and-remove moderation, and leaving (§16.5). Returns the threads it touched.

    The owner removes anyone but themselves; any other member removes only themselves,
    which is leaving. The owner cannot leave: ownership has no succession, so a group
    without its owner would be a group nobody can moderate — deleting it is the owner's
    way out.

    **Whoever goes, their shared threads leave with them.** A thread's creator can always
    post in it, so a removed member whose thread stayed shared would keep speaking to the
    group they were removed from. The threads themselves stay theirs, and private — and
    everyone else who took part in one keeps their copy of it (`_depart`). The departing
    member keeps a copy of every other shared thread they took part in, the same way. The card
    sets they shared leave too; a copy a member already took is that member's own.

    An owner's removal also closes every open report against the member, as
    `member_removed` — the remedy §16.5 names, taken. Leaving closes nothing: the reports
    were about conduct in the group, and whether that is resolved is still the owner's call.

    Removing somebody who is not a member is a no-op, not an error.
    """
    leaving = requesting_user_id == target_user_id
    if not leaving and group.owner_user_id != requesting_user_id:
        raise NotGroupOwnerError
    if target_user_id == group.owner_user_id:
        raise GroupConflictError("The owner cannot leave the group; delete it instead.")

    await _locked(session, group)
    member = await membership(session, group.id, target_user_id)
    if member is None:
        return []
    moment = _now(now)
    everyone = await _member_ids(session, group.id)
    affected: list[uuid.UUID] = []
    for thread in await _shared_into(session, group.id):
        if thread.user_id == target_user_id:
            # Their own thread leaves the group with them: everyone else departs it.
            await _depart(session, thread, everyone - {target_user_id}, moment)
        else:
            await _depart(session, thread, {target_user_id}, moment)
        affected.append(thread.id)
    await session.delete(member)
    _record(
        session,
        group.id,
        StudyGroupEventKind.LEFT if leaving else StudyGroupEventKind.REMOVED,
        actor=requesting_user_id,
        subject=target_user_id,
    )
    await chat_service.unshare_group(session, group.id, created_by=target_user_id)
    await session.execute(
        delete(StudyGroupCardSet).where(
            StudyGroupCardSet.group_id == group.id, StudyGroupCardSet.shared_by == target_user_id
        )
    )
    if not leaving:
        await session.execute(
            update(StudyGroupReport)
            .where(
                StudyGroupReport.group_id == group.id,
                StudyGroupReport.reported_user_id == target_user_id,
                StudyGroupReport.resolved_at.is_(None),
            )
            .values(resolution=ReportResolution.MEMBER_REMOVED, resolved_at=moment)
        )
    await session.flush()
    return affected


async def delete_group(
    session: AsyncSession,
    group: StudyGroup,
    *,
    requesting_user_id: uuid.UUID,
    now: datetime | None = None,
) -> list[uuid.UUID]:
    """The owner's "delete" (§16.5): the group disappears and every thread shared through
    it becomes private to its creator again — and every other participant keeps their copy
    of each thread they took part in (`_depart`). No card set stays shared with it either.
    Returns the threads it touched.

    A flag rather than a row deletion (`StudyGroup.deleted_at`). Idempotent — a retried
    delete is the same request, not a second decision — which is why it accepts a group
    that is already deleted rather than going through `live_group`.
    """
    if group.owner_user_id != requesting_user_id:
        raise NotGroupOwnerError
    await session.refresh(group, with_for_update=True)
    if group.deleted_at is not None:
        return []
    moment = _now(now)
    everyone = await _member_ids(session, group.id)
    affected: list[uuid.UUID] = []
    for thread in await _shared_into(session, group.id):
        await _depart(session, thread, everyone - {thread.user_id}, moment)
        affected.append(thread.id)
    group.deleted_at = moment
    _record(session, group.id, StudyGroupEventKind.DELETED, actor=requesting_user_id)
    await chat_service.unshare_group(session, group.id)
    await session.execute(delete(StudyGroupCardSet).where(StudyGroupCardSet.group_id == group.id))
    await session.flush()
    return affected


async def leave_all(
    session: AsyncSession, user_id: uuid.UUID, now: datetime | None = None
) -> list[uuid.UUID]:
    """What deleting an account does to its groups (§4.6, §16.5): it leaves every group it
    is in, and the groups it owns are deleted. Returns the threads it touched.

    Ownership has no succession, so a group whose owner is gone would be one nobody can
    moderate: its reports would never be read, its invites never withdrawn. That is the
    reason the owner cannot leave (`remove_member`), and deleting the account is the same
    exit by another door — so it takes the owner's way out, `delete_group`, and every
    member keeps their copy of what they took part in. A member's account leaves the way a
    member does: their shared threads become private, everyone else's copy is kept.

    A deleted account is otherwise only hidden (§4.6), and hidden is not gone from a group:
    left where it was, it would go on holding a seat and, for the creator of a shared thread,
    keep that thread in front of everyone who shares it. Called in the transaction that
    marks the account deleted, so the two happen together or not at all.

    **Every group is locked first, in the order of its id**, so two accounts deleted at once
    take the groups they share in the same order, and no thread is held while a group is
    waited for.
    """
    moment = _now(now)
    affected: list[uuid.UUID] = []
    # The owner is a member of their own group (`create_group`), so this finds both kinds.
    found = await session.execute(
        select(StudyGroup)
        .join(StudyGroupMember, StudyGroupMember.group_id == StudyGroup.id)
        .where(StudyGroupMember.user_id == user_id, StudyGroup.deleted_at.is_(None))
        .order_by(StudyGroup.id)
        .with_for_update(of=StudyGroup)
    )
    for group in found.scalars().all():
        if group.owner_user_id == user_id:
            affected += await delete_group(session, group, requesting_user_id=user_id, now=moment)
        else:
            affected += await remove_member(
                session, group, requesting_user_id=user_id, target_user_id=user_id, now=moment
            )
    return affected


def departure(
    database: Database, activity: ThreadActivity
) -> Callable[[AsyncSession, uuid.UUID, datetime], Awaitable[Callable[[], Awaitable[None]]]]:
    """The account-deletion hook this package registers (`eulen.accounts.service`).

    It leaves the groups inside the deletion's own transaction, and hands back what must
    follow the commit: telling everyone watching a touched thread that its queue changed
    (§7.9). After the commit, so no watcher hears of a change that then rolled back.
    """

    async def leave(
        session: AsyncSession, user_id: uuid.UUID, at: datetime
    ) -> Callable[[], Awaitable[None]]:
        affected = await leave_all(session, user_id, at)

        async def publish() -> None:
            for thread_id in affected:
                await conductor.publish_turns(database, activity, thread_id)

        return publish

    return leave


async def _locked(session: AsyncSession, group: StudyGroup) -> None:
    """Take the group's row lock, and refuse a group deleted while we waited for it."""
    await session.refresh(group, with_for_update=True)
    if group.deleted_at is not None:
        raise errors.not_found()


async def _member_ids(session: AsyncSession, group_id: uuid.UUID) -> set[uuid.UUID]:
    found = await session.execute(
        select(StudyGroupMember.user_id).where(StudyGroupMember.group_id == group_id)
    )
    return set(found.scalars().all())


async def _shared_into(session: AsyncSession, group_id: uuid.UUID) -> list[Thread]:
    found = await session.execute(
        select(Thread).where(Thread.shared_thread_id == group_id).order_by(Thread.created_at)
    )
    return list(found.scalars().all())


async def _depart(
    session: AsyncSession, thread: Thread, departing: set[uuid.UUID], at: datetime
) -> None:
    """End `departing`'s access to `thread` without taking anything they are owed (§16.5.1).

    A Deep Research run or a Council session still in flight in the thread is taking part in it
    for whoever is paying for it, so its payer keeps a copy even if they never wrote a word
    there — and the report or answer lands in that copy (`chat.service.deliver`).
    """
    if not departing:
        return
    paying = await session.execute(
        select(DeepResearchRun.user_id)
        .where(
            DeepResearchRun.thread_id == thread.id,
            DeepResearchRun.status.in_((DeepResearchStatus.QUEUED, DeepResearchStatus.RUNNING)),
        )
        .union(
            select(CouncilSession.user_id).where(
                CouncilSession.thread_id == thread.id,
                CouncilSession.status.in_((CouncilStatus.QUEUED, CouncilStatus.RUNNING)),
            )
        )
    )
    await conductor.depart(
        session, thread, departing=departing, paying=set(paying.scalars().all()), at=at
    )


async def members_of(
    session: AsyncSession, group_id: uuid.UUID
) -> list[tuple[StudyGroupMember, str | None]]:
    """A group's members with the display name each chose, oldest membership first.

    Names are what make a shared thread's authorship readable — `messages.author_user_id`
    is an id, and a group's members are the people its participants already know. A
    soft-deleted account is omitted, because §4.6 hides it from every response Eulen makes;
    its messages remain, attributed to an id no longer on the list.
    """
    found = await session.execute(
        select(StudyGroupMember, User.display_name)
        .join(User, User.id == StudyGroupMember.user_id)
        .where(StudyGroupMember.group_id == group_id, User.deleted_at.is_(None))
        .order_by(StudyGroupMember.created_at, StudyGroupMember.id)
    )
    return [(member, name) for member, name in found.all()]


def _sharing_with(user_id: uuid.UUID) -> Select[tuple[uuid.UUID]]:
    """Every account that shares a live group with `user_id`, `user_id` among them where it is in
    one, excluding deleted accounts — who the people of §16.6 are for one student."""
    theirs = (
        select(StudyGroupMember.group_id)
        .join(StudyGroup, StudyGroup.id == StudyGroupMember.group_id)
        .where(StudyGroupMember.user_id == user_id, StudyGroup.deleted_at.is_(None))
    )
    return (
        select(StudyGroupMember.user_id)
        .join(User, User.id == StudyGroupMember.user_id)
        .where(StudyGroupMember.group_id.in_(theirs), User.deleted_at.is_(None))
        .distinct()
    )


async def co_members(session: AsyncSession, user_id: uuid.UUID) -> set[uuid.UUID]:
    """The accounts that share at least one live study group with `user_id`, not counting it.

    The people a student's picture and presence are shown to, and whose they are shown (§16.6):
    one membership in common, in a group its owner has not deleted, is what makes two students
    people to each other. A deleted account shares nothing with anyone (§4.6)."""
    found = await session.execute(_sharing_with(user_id))
    return {member for member in found.scalars().all() if member != user_id}


async def shares_a_group(session: AsyncSession, viewer: uuid.UUID, subject: uuid.UUID) -> bool:
    """Whether `viewer` and `subject` are both members of one live group (§16.6)."""
    found = await session.execute(
        _sharing_with(viewer).where(StudyGroupMember.user_id == subject).limit(1)
    )
    return found.scalar_one_or_none() is not None


async def update_group(
    session: AsyncSession,
    group: StudyGroup,
    *,
    requesting_user_id: uuid.UUID,
    name: str | None = None,
    members_may_steer_others: bool | None = None,
) -> StudyGroup:
    """The owner's settings: the group's name, and §7.9's whether participants may stop or
    steer each other's turns. `None` leaves a setting as it is.

    The steering setting binds the owner too — see `StudyGroup.members_may_steer_others`.
    Turning it off takes effect for the next Stop or Steer; one already asked for has
    already happened.

    **A rename writes no `StudyGroupEvent`.** The history records who is in a group and
    what is shared into it (`StudyGroupEventKind`), for an abuse investigation to find; a
    name is neither, and the steering setting is not recorded either.
    """
    if group.owner_user_id != requesting_user_id:
        raise NotGroupOwnerError
    if name is not None:
        group.name = name
    if members_may_steer_others is not None:
        group.members_may_steer_others = members_may_steer_others
    await session.flush()
    return group


# --------------------------------------------------------------------- shared threads ---


async def share_thread(
    session: AsyncSession, group: StudyGroup, thread: Thread, *, user_id: uuid.UUID
) -> Thread:
    """Share one of `user_id`'s own threads through `group` (§16.5).

    The caller has already established that `thread` is `user_id`'s own. Sharing is
    posting to the group, so it takes a `contributor` or the owner; everything already in
    the thread becomes readable to every member, which is the point of sharing it.
    Idempotent into the same group; a thread already shared through another group is
    refused rather than silently moved, because moving it would end one group's access
    without anyone in it deciding that.
    """
    await _locked(session, group)
    member = await membership(session, group.id, user_id)
    if member is None:
        raise errors.not_found()
    if member.role is GroupRole.READER:
        raise ReadOnlyMemberError
    await session.refresh(thread, with_for_update=True)
    if thread.shared_thread_id == group.id:
        return thread
    if thread.shared_thread_id is not None:
        raise GroupConflictError("This thread is already shared through another group.")
    shared = await chat_service.share(session, thread, group.id)
    _record(
        session, group.id, StudyGroupEventKind.THREAD_SHARED, actor=user_id, thread_id=thread.id
    )
    await session.flush()
    return shared


async def unshare_thread(
    session: AsyncSession,
    group: StudyGroup,
    thread: Thread,
    *,
    user_id: uuid.UUID,
    now: datetime | None = None,
) -> Thread:
    """Make a thread shared through `group` private again (§16.5).

    Its creator may, and so may the owner — "manage" is the owner's permission, and a
    thread they judge should not be in their group is theirs to take out of it. Nobody
    else may, and a thread that is not shared through this group is not found here. Every
    other participant who took part in it keeps their copy (`_depart`).
    """
    await _locked(session, group)
    await session.refresh(thread, with_for_update=True)
    if thread.shared_thread_id != group.id:
        raise errors.not_found()
    if user_id not in (thread.user_id, group.owner_user_id):
        raise NotGroupOwnerError
    await _depart(
        session, thread, await _member_ids(session, group.id) - {thread.user_id}, _now(now)
    )
    unshared = await chat_service.unshare(session, thread)
    _record(
        session, group.id, StudyGroupEventKind.THREAD_UNSHARED, actor=user_id, thread_id=thread.id
    )
    await session.flush()
    return unshared


# ----------------------------------------------------------------- shared card sets ---


class SharedCardSet(Protocol):
    """What a group is shown of a card set, in the words of the block that owns it."""

    @property
    def title(self) -> str: ...
    @property
    def kind(self) -> str: ...
    @property
    def card_count(self) -> int: ...


class SharedCard(Protocol):
    """What a group is shown of one card. Never where it came from: the words it rests on and the
    file they are in are its owner's private material."""

    @property
    def id(self) -> uuid.UUID: ...
    @property
    def kind(self) -> str: ...
    @property
    def prompt(self) -> str: ...
    @property
    def answer(self) -> str: ...
    @property
    def choices(self) -> Sequence[str] | None: ...
    @property
    def explanation(self) -> str | None: ...


class GroupCardSets(Protocol):
    """The card-set operations a group needs (§16.5.2), stated here because `workspace` owns card
    sets and this block may not import it (D3(a)). `workspace.cards.SharedCardSets` satisfies it,
    and the composition root hands one to `AgentRuntime`."""

    async def hold(
        self, session: AsyncSession, owner_user_id: uuid.UUID, card_set_id: uuid.UUID
    ) -> bool:
        """Whether the set is this person's, kept from being deleted until the transaction ends."""
        ...

    async def described(
        self, session: AsyncSession, card_set_ids: Collection[uuid.UUID]
    ) -> Mapping[uuid.UUID, SharedCardSet]: ...

    async def cards(self, session: AsyncSession, card_set_id: uuid.UUID) -> Sequence[SharedCard]:
        """The set's cards, in order."""
        ...

    async def copy(
        self,
        session: AsyncSession,
        card_set_id: uuid.UUID,
        *,
        new_owner_user_id: uuid.UUID,
        idempotency_key: str | None,
    ) -> uuid.UUID:
        """Write the set again as `new_owner_user_id`'s own, never studied, and name it."""
        ...


async def shared_card_set(
    session: AsyncSession, group_id: uuid.UUID, card_set_id: uuid.UUID
) -> StudyGroupCardSet:
    """The set as shared with this group, or `not_found`."""
    shared = await session.get(StudyGroupCardSet, (group_id, card_set_id))
    if shared is None:
        raise errors.not_found()
    return shared


async def shared_card_sets(
    session: AsyncSession,
    group_id: uuid.UUID,
    *,
    limit: int,
    after: pagination.Cursor | None = None,
) -> list[StudyGroupCardSet]:
    """A page of the card sets shared with a group, the latest shared first: a keyset on
    `(created_at, card_set_id)`, as a group's threads are paged (`chat.service.shared_threads`)."""
    found = await session.execute(
        select(StudyGroupCardSet)
        .where(
            StudyGroupCardSet.group_id == group_id,
            *pagination.after(StudyGroupCardSet.created_at, StudyGroupCardSet.card_set_id, after),
        )
        .order_by(StudyGroupCardSet.created_at.desc(), StudyGroupCardSet.card_set_id.desc())
        .limit(limit)
    )
    return list(found.scalars().all())


async def groups_of_card_set(
    session: AsyncSession, user_id: uuid.UUID, card_set_id: uuid.UUID
) -> list[uuid.UUID]:
    """The groups `user_id` has shared this set of theirs with; none for anyone else's set."""
    found = await session.execute(
        select(StudyGroupCardSet.group_id)
        .where(StudyGroupCardSet.card_set_id == card_set_id, StudyGroupCardSet.shared_by == user_id)
        .order_by(StudyGroupCardSet.created_at)
    )
    return list(found.scalars().all())


async def share_card_set(
    session: AsyncSession,
    group: StudyGroup,
    card_set_id: uuid.UUID,
    *,
    user_id: uuid.UUID,
    card_sets: GroupCardSets,
) -> StudyGroupCardSet:
    """Share one of `user_id`'s own card sets with `group`, on the terms a thread is shared on: by a
    `contributor` or the owner, under the group's lock. Idempotent."""
    await _locked(session, group)
    member = await membership(session, group.id, user_id)
    if member is None:
        raise errors.not_found()
    if member.role is GroupRole.READER:
        raise ReadOnlyMemberError
    if not await card_sets.hold(session, user_id, card_set_id):
        raise errors.not_found()
    existing = await session.get(StudyGroupCardSet, (group.id, card_set_id))
    if existing is not None:
        return existing
    shared = StudyGroupCardSet(group_id=group.id, card_set_id=card_set_id, shared_by=user_id)
    session.add(shared)
    _record(
        session,
        group.id,
        StudyGroupEventKind.CARD_SET_SHARED,
        actor=user_id,
        card_set_id=card_set_id,
    )
    await session.flush()
    await session.refresh(shared)
    return shared


async def unshare_card_set(
    session: AsyncSession, group: StudyGroup, card_set_id: uuid.UUID, *, user_id: uuid.UUID
) -> None:
    """Take a card set out of `group`: whoever shared it may, and so may the group's owner. The set
    itself, and every copy a member already took, stay as they are."""
    await _locked(session, group)
    shared = await shared_card_set(session, group.id, card_set_id)
    if user_id not in (shared.shared_by, group.owner_user_id):
        raise NotGroupOwnerError
    await session.delete(shared)
    _record(
        session,
        group.id,
        StudyGroupEventKind.CARD_SET_UNSHARED,
        actor=user_id,
        card_set_id=card_set_id,
    )
    await session.flush()


# ------------------------------------------------------------------------- reports ---


@dataclass(frozen=True, slots=True)
class ReportListing:
    report: StudyGroupReport
    thread_id: uuid.UUID
    """Where the reported message is, so the owner can read it in context."""

    message_text: str | None
    """The reported message's words, as whoever is shown this report can read them now
    through the thread routes, or `None` where they cannot: the message is hidden (§7.4),
    or its thread is no longer one they may read — unshared, or their plan no longer admits
    them (§16.5's live gate). Never more than the thread read would show them."""

    thread_title: str | None
    """The reported message's thread's title, on the same terms — and `None` while the
    thread is still untitled, as the thread read shows it."""


async def _listed(
    session: AsyncSession,
    found: Sequence[tuple[StudyGroupReport, uuid.UUID]],
    *,
    viewer: uuid.UUID,
    entitled: bool,
) -> list[ReportListing]:
    """`found`'s reports, each with what `viewer` may read of its message right now.

    `entitled` is the viewer's live `study_group_membership`: the thread read refuses a
    suspended participant a shared thread, so a report does not show it to them either.
    """
    readable = await chat_service.readable_messages(
        session, [stored.message_id for stored, _ in found], viewer, entitled=entitled
    )
    listings: list[ReportListing] = []
    for stored, thread_id in found:
        message_text: str | None = None
        thread_title: str | None = None
        if (seen := readable.get(stored.message_id)) is not None:
            message, thread = seen
            message_text = message.content if message.deleted_at is None else None
            thread_title = thread.title
        listings.append(
            ReportListing(
                report=stored,
                thread_id=thread_id,
                message_text=message_text,
                thread_title=thread_title,
            )
        )
    return listings


async def report(
    session: AsyncSession,
    group: StudyGroup,
    *,
    reporter_user_id: uuid.UUID,
    message_id: uuid.UUID,
    note: str | None,
    entitled: bool,
) -> ReportListing:
    """§16.5's report: a member flags a message in one of the group's shared threads to
    its owner.

    The message must be one the reporter can see — in a thread shared through this group,
    not deleted — and somebody else's. A repeated report of the same message by the same
    member is the same report, returned rather than duplicated, so one member cannot flood
    the owner's list.

    Returned to the reporter as the owner reads it, with the message's words and thread's
    title as the *reporter* can read them: their own report of a message they can see.
    """
    found = await chat_service.message_for_participant(session, message_id, reporter_user_id)
    if found is None:
        raise errors.not_found()
    message, thread = found
    if thread.shared_thread_id != group.id or message.deleted_at is not None:
        raise errors.not_found()
    author = chat_service.author_of(message, thread)
    if author == reporter_user_id:
        raise GroupConflictError("A member cannot report their own message.")

    await session.execute(
        insert(StudyGroupReport)
        .values(
            id=uuid.uuid4(),
            group_id=group.id,
            message_id=message.id,
            reporter_user_id=reporter_user_id,
            reported_user_id=author,
            note=note,
        )
        .on_conflict_do_nothing(constraint="uq_study_group_reports_message_id_reporter_user_id")
    )
    stored = await session.execute(
        select(StudyGroupReport).where(
            StudyGroupReport.message_id == message.id,
            StudyGroupReport.reporter_user_id == reporter_user_id,
        )
    )
    [listing] = await _listed(
        session,
        [(stored.scalars().one(), thread.id)],
        viewer=reporter_user_id,
        entitled=entitled,
    )
    return listing


async def reports_of(
    session: AsyncSession, group: StudyGroup, *, requesting_user_id: uuid.UUID, entitled: bool
) -> list[ReportListing]:
    """The group's reports, newest first — the owner's alone to read (§16.5).

    Each carries the reported message's words and its thread's title wherever the owner
    may read them now (`ReportListing`), so a report can be judged where it is read.
    """
    if group.owner_user_id != requesting_user_id:
        raise NotGroupOwnerError
    found = await session.execute(
        select(StudyGroupReport, Message.thread_id)
        .join(Message, Message.id == StudyGroupReport.message_id)
        .where(StudyGroupReport.group_id == group.id)
        .order_by(StudyGroupReport.created_at.desc(), StudyGroupReport.id)
    )
    return await _listed(
        session, found.tuples().all(), viewer=requesting_user_id, entitled=entitled
    )


async def dismiss_report(
    session: AsyncSession,
    group: StudyGroup,
    report_id: uuid.UUID,
    *,
    requesting_user_id: uuid.UUID,
    entitled: bool,
    now: datetime | None = None,
) -> ReportListing:
    """The owner keeps the member and closes the report. Idempotent: a report already
    closed — dismissed, or resolved by a removal — is returned as it stands."""
    if group.owner_user_id != requesting_user_id:
        raise NotGroupOwnerError
    found = await session.execute(
        select(StudyGroupReport, Message.thread_id)
        .join(Message, Message.id == StudyGroupReport.message_id)
        .where(StudyGroupReport.id == report_id, StudyGroupReport.group_id == group.id)
        .with_for_update(of=StudyGroupReport)
    )
    row = found.first()
    if row is None:
        raise errors.not_found()
    stored, thread_id = row
    if stored.resolved_at is None:
        stored.resolution = ReportResolution.DISMISSED
        stored.resolved_at = _now(now)
        await session.flush()
    [listing] = await _listed(
        session, [(stored, thread_id)], viewer=requesting_user_id, entitled=entitled
    )
    return listing


__all__ = [
    "GroupCardSets",
    "GroupConflictError",
    "GroupListing",
    "InviteInvalidError",
    "InvitePreview",
    "NotGroupOwnerError",
    "ReadOnlyMemberError",
    "ReportListing",
    "SharedCard",
    "SharedCardSet",
    "create_group",
    "create_invite",
    "delete_group",
    "departure",
    "dismiss_report",
    "groups_of",
    "groups_of_card_set",
    "leave_all",
    "live_group",
    "members_of",
    "membership",
    "open_invites",
    "preview_invite",
    "redeem_invite",
    "remove_member",
    "report",
    "reports_of",
    "revoke_invite",
    "share_card_set",
    "share_thread",
    "shared_card_set",
    "shared_card_sets",
    "unshare_card_set",
    "unshare_thread",
    "update_group",
]
