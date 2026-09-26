"""§17.1's Dashboard: the widget set by tier, and nothing fabricated to fill a gap.

**Idle gets no dashboard payload at all — not an empty one** (§17.1). "Until agent tasks
and a real usage history exist there is nothing genuine to put on it, and an empty
dashboard would violate the never-fabricate line." The route answers a 404-equivalent
(§26.2), and this module returns `None` rather than a `Dashboard` with every field empty,
because an empty room is a worse answer than a closed door.

**Every widget reads something that exists.** A widget whose source is empty is *absent*
from the payload rather than present and zeroed — a "0 tasks found this week" card for a
student who has no tasks is a card about nothing. The one exception is the streak, which
is genuinely zero for a student who has not studied and says so plainly (§17.2).

**The usage widget reads live; everything else reads a pre-materialised rollup**
(§17.1, §32.23). A stale remaining-credits number would defeat the entire purpose of
disclosing limits before they are hit (§18.8), so that widget goes to the bucket engine on
every read. The rest read rows this backend already materialises — the daily activity roll
(§17.2), the recap row (§17.3), a thread listing, the task schedule — which are Postgres
reads and therefore live as well. `STALENESS_BOUND` is stated as the ceiling those reads
must stay inside if any of them is ever moved behind a Tinybird rollup, and it is
published in the payload so a client renders "as of" honestly rather than guessing.

**Tier gating is read from `accounts/entitlements.py`, never re-derived here.** §17.1's
split is Idle none / Mach basic / Escape full, and `DashboardAccess` already carries it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.credits import CreditService, Usage
from eulen.accounts.entitlements import DashboardAccess, entitlements_for
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription
from eulen.agent.models import (
    ScheduledTask,
    Skill,
    SkillPublication,
    SkillPublicationStatus,
    StudyGroupMember,
    TaskRun,
    TaskRunStatus,
    TaskStatus,
)
from eulen.chat.models import Message, Thread
from eulen.retention import recap as recaps
from eulen.retention import streak as streaks
from eulen.retention.models import Recap

logger = logging.getLogger(__name__)

STALENESS_BOUND: Final = timedelta(minutes=5)
"""§17.1's documented staleness bound for rollup-backed widgets.

A **ceiling**, published in the payload. Every widget below currently reads a live
Postgres row, so the real staleness is zero and the bound is met by construction — it is
stated anyway because §17.1 requires the bound to be documented rather than to be
whatever the implementation happens to achieve, and because the moment a widget moves
behind a Tinybird rollup this is the number it has to stay inside.

The usage widget is outside it entirely (§32.23) and says so in the payload.
"""

RECENT_THREADS: Final = 5
UPCOMING_DEADLINES: Final = 5
MONITORING_RESULTS: Final = 5
"""How many rows each list widget carries.

Small, because these are dashboard cards rather than list views — every one of them has a
real endpoint behind it (§26.2's Threads and Agent tasks routes) that a student uses when
they want the whole list.
"""


@dataclass(frozen=True, slots=True)
class ThreadCard:
    id: uuid.UUID
    title: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class DeadlineCard:
    """One scheduled task with a deadline still ahead of it (§14.1, §17.1)."""

    task_id: uuid.UUID
    instruction: str
    due_at: datetime


@dataclass(frozen=True, slots=True)
class MonitoringCard:
    """One recurring-monitoring run that surfaced something (§14.3, §17.1).

    Only surfaced runs. §14.1 makes silence the default and a result the exception, and a
    dashboard listing every run would invert that — most of them found nothing, which is
    the ordinary outcome rather than a finding.
    """

    task_id: uuid.UUID
    instruction: str
    finished_at: datetime
    result_ref: str | None


@dataclass(frozen=True, slots=True)
class SkillCard:
    """One community skill this student has not adopted (§15.4, §17.1).

    A real published row, never a generated recommendation. §17.1 calls the widget
    "suggested skill"; the honest suggestion available without inventing a
    recommendation model is the newest listed skill the student does not already have.
    """

    skill_id: uuid.UUID
    name: str
    description: str


@dataclass(frozen=True, slots=True)
class Dashboard:
    """§17.1's payload, assembled for one student at one instant.

    Every optional field is `None` when its source is empty rather than an empty
    container, so a client renders §17.5's situational empty state for the widget instead
    of an empty card. The two are different: a missing widget means "nothing here yet",
    and an empty card means "here is a thing, containing nothing".
    """

    access: DashboardAccess
    generated_at: datetime
    staleness_bound_seconds: int
    """§17.1's ≤5-minute bound, published so a client can render "as of" rather than
    imply live data everywhere."""

    streak: streaks.Streak
    usage: Usage
    """Read live from the buckets, never from a rollup (§17.1, §32.23, §18.8)."""

    recent_threads: tuple[ThreadCard, ...]
    latest_recap: Recap | None
    suggested_skill: SkillCard | None
    upcoming_deadlines: tuple[DeadlineCard, ...] = ()
    """Escape only (§17.1). Empty on Mach, because Mach has no agent tasks."""

    monitoring_results: tuple[MonitoringCard, ...] = ()
    """Escape only (§17.1)."""


async def build(
    session: AsyncSession,
    metering: CreditService,
    *,
    user: User,
    subscription: Subscription,
    now: datetime,
) -> Dashboard | None:
    """Assemble one student's Dashboard, or `None` where their tier has none (§17.1).

    `None` is Idle, and the route turns it into a 404-equivalent. Returning an empty
    `Dashboard` instead would be the fabrication §17.1 rules out — and would also make the
    Idle case indistinguishable from a Mach student whose every widget happened to be
    empty, which is a real and different state.
    """
    access = entitlements_for(subscription).dashboard
    if access is DashboardAccess.NONE:
        return None

    full = access is DashboardAccess.FULL
    return Dashboard(
        access=access,
        generated_at=now,
        staleness_bound_seconds=int(STALENESS_BOUND.total_seconds()),
        streak=await streaks.current(session, user.id, at=now, timezone_name=user.timezone),
        usage=await metering.usage(session, subscription, now),
        recent_threads=await _recent_threads(session, user.id),
        latest_recap=await recaps.latest(session, user.id),
        suggested_skill=await _suggested_skill(session, user.id),
        # §17.1's two Escape-only widgets. Not queried at all on Mach rather than queried
        # and discarded: a Mach student has no agent tasks (§10.2's matrix), so both
        # queries would be two round trips guaranteed to return nothing.
        upcoming_deadlines=await _deadlines(session, user.id, now=now) if full else (),
        monitoring_results=await _monitoring(session, user.id, now=now) if full else (),
    )


async def _recent_threads(session: AsyncSession, user_id: uuid.UUID) -> tuple[ThreadCard, ...]:
    """The student's most recent conversations (§17.1).

    Their own threads, and the shared threads of groups they are still in that they have
    written in (§16.5.1) — a conversation they take part in is theirs to come back to,
    whoever started it. A thread they could once read but no longer can is not listed; the
    copy their departure left them is one of their own.

    Archived threads are excluded: a student who archived a conversation has said they do
    not want it in front of them, and a dashboard is exactly in front of them.
    """
    groups = select(StudyGroupMember.group_id).where(StudyGroupMember.user_id == user_id)
    written = select(Message.thread_id).where(
        Message.author_user_id == user_id, Message.deleted_at.is_(None)
    )
    rows = await session.execute(
        select(Thread)
        .where(
            or_(
                Thread.user_id == user_id,
                and_(Thread.shared_thread_id.in_(groups), Thread.id.in_(written)),
            )
        )
        .where(Thread.archived_at.is_(None))
        .order_by(Thread.created_at.desc())
        .limit(RECENT_THREADS)
    )
    return tuple(
        ThreadCard(id=thread.id, title=thread.title, created_at=thread.created_at)
        for thread in rows.scalars().all()
    )


async def _deadlines(
    session: AsyncSession, user_id: uuid.UUID, *, now: datetime
) -> tuple[DeadlineCard, ...]:
    """Deadline-driven tasks still ahead (§14.1, §17.1).

    Active tasks only, and only those with a deadline in the future. A paused task's
    deadline is not upcoming — §14.5 makes a paused task one that will not run — and a
    deadline that has passed is history rather than a thing to prepare for.
    """
    rows = await session.execute(
        select(ScheduledTask)
        .where(ScheduledTask.user_id == user_id)
        .where(ScheduledTask.status == TaskStatus.ACTIVE)
        .where(ScheduledTask.deadline_at.is_not(None))
        .where(ScheduledTask.deadline_at >= now)
        .order_by(ScheduledTask.deadline_at)
        .limit(UPCOMING_DEADLINES)
    )
    return tuple(
        DeadlineCard(
            task_id=task.id,
            instruction=recaps.label(task.instruction),
            due_at=deadline,
        )
        for task in rows.scalars().all()
        if (deadline := task.deadline_at) is not None
    )


async def _monitoring(
    session: AsyncSession, user_id: uuid.UUID, *, now: datetime
) -> tuple[MonitoringCard, ...]:
    """Recent recurring-monitoring runs that surfaced something (§14.3, §17.1)."""
    since = now - timedelta(days=30)
    rows = await session.execute(
        select(ScheduledTask, TaskRun)
        .join(TaskRun, TaskRun.task_id == ScheduledTask.id)
        .where(ScheduledTask.user_id == user_id)
        .where(TaskRun.status == TaskRunStatus.SUCCEEDED)
        .where(TaskRun.surfaced.is_(True))
        .where(TaskRun.finished_at >= since)
        .order_by(TaskRun.finished_at.desc())
        .limit(MONITORING_RESULTS)
    )
    return tuple(
        MonitoringCard(
            task_id=task.id,
            instruction=recaps.label(task.instruction),
            finished_at=finished,
            result_ref=run.result_ref,
        )
        for task, run in rows.all()
        if (finished := run.finished_at) is not None
    )


async def _suggested_skill(session: AsyncSession, user_id: uuid.UUID) -> SkillCard | None:
    """The newest listed community skill this student has not already adopted (§15.4).

    `None` where the library is empty or the student has adopted everything in it — a
    "suggested skill" card with nothing to suggest is a card about nothing, and §17.1's
    never-fabricate line applies to a widget as much as to the dashboard as a whole.
    """
    adopted = (
        select(Skill.adopted_from_skill_id)
        .where(Skill.owner_user_id == user_id)
        .where(Skill.adopted_from_skill_id.is_not(None))
        .scalar_subquery()
    )
    found = await session.execute(
        select(Skill)
        .join(SkillPublication, SkillPublication.skill_id == Skill.id)
        .where(SkillPublication.status == SkillPublicationStatus.LISTED)
        .where(Skill.owner_user_id != user_id)
        .where(Skill.id.not_in(adopted))
        .order_by(Skill.created_at.desc())
        .limit(1)
    )
    skill = found.scalars().first()
    if skill is None:
        return None
    return SkillCard(skill_id=skill.id, name=skill.name, description=skill.description)


async def recap_weeks(session: AsyncSession, user_id: uuid.UUID) -> Sequence[date]:
    """Which weeks this student already has a recap for.

    Used by the weekly job to skip a student whose week is already written, so a re-run
    reads one small query rather than re-measuring a week it would then decline to store.
    """
    rows = await session.execute(select(Recap.week_start).where(Recap.user_id == user_id))
    return list(rows.scalars().all())


def now() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "MONITORING_RESULTS",
    "RECENT_THREADS",
    "STALENESS_BOUND",
    "UPCOMING_DEADLINES",
    "Dashboard",
    "DeadlineCard",
    "MonitoringCard",
    "SkillCard",
    "ThreadCard",
    "build",
    "now",
    "recap_weeks",
]
