"""§17.1's Dashboard: the widget set by tier, and nothing fabricated to fill a gap.

**Idle gets no dashboard payload at all — not an empty one** (§17.1). "Until agent tasks
and a real usage history exist there is nothing genuine to put on it, and an empty
dashboard would violate the never-fabricate line." The route answers a 404-equivalent
(§26.2), and this module returns `None` rather than a `Dashboard` with every field empty,
because an empty room is a worse answer than a closed door.

**Every widget reads something that exists.** A widget whose source is empty is *absent*
from the payload rather than present and zeroed — a "0 tasks found this week" card for a
student who has no tasks is a card about nothing. The exceptions are the facts whose zero is
itself true and worth saying: the streak, genuinely zero for a student who has not studied
(§17.2); the cards due, where zero means there is nothing to review; and the study days, an
empty list for a student who has not studied in the window.

**The usage widget reads live; everything else reads a pre-materialised rollup**
(§17.1, §32.23). A stale remaining-credits number would defeat the entire purpose of
disclosing limits before they are hit (§18.8), so that widget goes to the bucket engine on
every read. The rest read rows this backend already materialises — the daily activity roll
(§17.2), the recap row (§17.3), a thread listing, the task schedule — which are Postgres
reads and therefore live as well. `STALENESS_BOUND` is stated as the ceiling those reads
must stay inside if any of them is ever moved behind a Tinybird rollup, and it is
published in the payload so a client renders "as of" honestly rather than guessing.

**Tier gating is read from `accounts/entitlements.py`, never re-derived here.** §17.1's
split is Idle none / Plus basic / Max full, and `DashboardAccess` already carries it.

**What another block owns is asked for, never imported** (`EULEN_MODULAR_MONOLITH.md` §4).
`agent`'s rows come through `chat.agent_reads` (B6); the count of cards due is `workspace`'s, and
comes through `DueCards`, the port declared below and filled where the application is assembled
(D3(a)). Where a task result leads is `chat`'s read rule (`service.openable_threads`), the
one `GET /v1/notifications` applies to the same pointer.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import exams
from eulen.accounts.catalogue import open_to
from eulen.accounts.credits import CreditService, Usage
from eulen.accounts.entitlements import DashboardAccess, entitlements_for
from eulen.accounts.models import Course, Exam, User
from eulen.accounts.subscriptions import Subscription
from eulen.chat import service as chat_service
from eulen.chat.agent_reads import TaskDeadline, agent_reads
from eulen.chat.models import Message, Thread
from eulen.retention import recap as recaps
from eulen.retention import streak as streaks
from eulen.services.labels import label
from eulen.services.models import Recap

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
UPCOMING_EXAMS: Final = 5
MONITORING_RESULTS: Final = 5
"""How many rows each list widget carries.

Small, because these are dashboard cards rather than list views — every one of them has a
real endpoint behind it (§26.2's Threads and Agent tasks routes) that a student uses when
they want the whole list.
"""


STUDY_DAYS: Final = 63
"""How many of the student's own days the study-days widget covers, today included.

Nine weeks of room: the window holds the week in progress and the eight whole weeks before it,
whichever day a client's week starts on — the locale decides that, and a client buckets the days
itself. A client may chart fewer weeks (the web app charts the week in progress and the seven
before it). The week in progress reaches back at most 6 days and eight whole weeks 8 × 7 more,
so at most 62 days before today, and 63 days is the smallest window that holds them for every
starting day.
"""


class DueCards(Protocol):
    """The two card reads the Dashboard needs, in `workspace`'s words (§16.3, §17.1, D3(a)): the
    total due, and the due per course.

    `workspace` owns card schedules and sits beside `retention` in the layer contract, so this
    module states the reads rather than importing the block: `workspace.cards.DueCards`
    satisfies it structurally, and `eulen/main.py` hands one to the retention runtime.
    """

    async def due_total(self, session: AsyncSession, user_id: uuid.UUID, *, now: datetime) -> int:
        """How many cards are due at `now` across every one of the student's sets — the
        `total_due` `GET /v1/card-reviews/due` reports at the same instant."""
        ...

    async def due_by_course(
        self, session: AsyncSession, user_id: uuid.UUID, *, now: datetime
    ) -> dict[uuid.UUID, int]:
        """How many cards are due at `now` in the sets filed under each course, for every course
        with any — each the `total_due` of `GET /v1/card-reviews/due?course_id=`."""
        ...


@dataclass(frozen=True, slots=True)
class ThreadCard:
    id: uuid.UUID
    title: str | None
    created_at: datetime
    last_activity_at: datetime
    """What the card is ordered by: the conversation's latest activity, as the thread list
    orders it (`GET /v1/threads`)."""


@dataclass(frozen=True, slots=True)
class StudyDays:
    """The days the student studied in the last `STUDY_DAYS` of their own days (§17.2).

    Days, not volume: a day counts when it holds a qualifying turn — the streak's own rule,
    read from the same roll — and how many turns it held is not carried, because the widget
    shows whether a student studied, not how much.
    """

    today: date
    """The student's own date now, in the zone their streak is counted in."""

    since: date
    """The first day the window covers: `today` minus `STUDY_DAYS - 1` days."""

    days: tuple[date, ...]
    """Every day in `[since, today]` with a qualifying turn, oldest first. Empty for a student
    who has not studied in the window."""


@dataclass(frozen=True, slots=True)
class DeadlineCard:
    """One scheduled task with a deadline still ahead of it (§14.1, §17.1)."""

    task_id: uuid.UUID
    instruction: str
    due_at: datetime
    course: Course | None = None
    """The catalogue course the task prepares for, where it is filed under one (§32.127), so the
    card names the course beside the student's own instruction. `None` for a task filed under no
    course."""


@dataclass(frozen=True, slots=True)
class CourseDue:
    """The cards due now in one course's sets (§17.1, §32.131): "Up next" names which course each
    due review belongs to."""

    course: Course
    due: int
    """Always at least one: a course with nothing due is absent, not zero."""


@dataclass(frozen=True, slots=True)
class MonitoringCard:
    """One task run that surfaced something (§17.1), of any task kind: recurring monitoring,
    deadline prep or parallel research (founder decision D18, 2026-12-10), despite the name.

    Only surfaced runs. §14.1 makes silence the default and a result the exception, and a
    dashboard listing every run would invert that — most of them found nothing, which is
    the ordinary outcome rather than a finding.
    """

    task_id: uuid.UUID
    instruction: str
    finished_at: datetime
    result_ref: str | None
    thread_id: uuid.UUID | None
    message_id: uuid.UUID | None
    """Where the result leads: the message it was posted as, and its thread — both set only
    where the student may open that message right now (`chat.service.openable_threads`), and
    both null otherwise. Resolved when read, as a notification's `thread_id` is."""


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
    cards_due: int
    """Cards due now across every set (§16.3). Zero is a real answer — nothing to review — so it
    is a number on every plan that has a dashboard, never absent."""

    activity: StudyDays
    courses_due: tuple[CourseDue, ...] = ()
    """The courses whose filed sets have cards due now, the most due first, each with its count
    (§32.131). Their counts sum to at most `cards_due`: a set filed under no course is in the total
    and in no course. Empty for someone Courses are not for (`catalogue.open_to`)."""

    upcoming_exams: tuple[exams.SavedExam, ...] = ()
    """The exam dates the student saved that are still ahead (§32.130), soonest first, on every
    plan that has a Dashboard."""

    upcoming_deadlines: tuple[DeadlineCard, ...] = ()
    """Max only (§17.1). Empty on Plus, because Plus has no agent tasks."""

    monitoring_results: tuple[MonitoringCard, ...] = ()
    """Max only (§17.1)."""


async def build(
    session: AsyncSession,
    metering: CreditService,
    cards: DueCards,
    *,
    user: User,
    subscription: Subscription,
    now: datetime,
) -> Dashboard | None:
    """Assemble one student's Dashboard, or `None` where their tier has none (§17.1).

    `None` is Idle, and the route turns it into a 404-equivalent. Returning an empty
    `Dashboard` instead would be the fabrication §17.1 rules out — and would also make the
    Idle case indistinguishable from a Plus student whose every widget happened to be
    empty, which is a real and different state.
    """
    access = entitlements_for(subscription).dashboard
    if access is DashboardAccess.NONE:
        return None

    full = access is DashboardAccess.FULL
    # The streak and the study days are one student's days, so they are read from one `today`,
    # computed as `streak.current` computes it.
    today = streaks.local_day(now, streaks.resolve_zone(user.timezone))
    ahead = (await exams.ahead(session, user.id, now=now))[:UPCOMING_EXAMS]
    # Courses are for students and lecturers (§5.5): someone they are not for has no course work,
    # so none is asked for.
    courses = open_to(user)
    return Dashboard(
        access=access,
        generated_at=now,
        staleness_bound_seconds=int(STALENESS_BOUND.total_seconds()),
        streak=await streaks.as_of(session, user.id, day=today),
        usage=await metering.usage(session, subscription, now),
        recent_threads=await _recent_threads(session, user.id),
        latest_recap=await recaps.latest(session, user.id),
        cards_due=await cards.due_total(session, user.id, now=now),
        activity=await _study_days(session, user.id, today=today),
        upcoming_exams=ahead,
        courses_due=await _courses_due(session, cards, user.id, now=now) if courses else (),
        # §17.1's two Max-only widgets. Not queried at all on Plus rather than queried
        # and discarded: a Plus student has no agent tasks (§10.2's matrix), so both
        # queries would be two round trips guaranteed to return nothing.
        upcoming_deadlines=await _deadlines(session, user.id, ahead, now=now) if full else (),
        monitoring_results=(
            await _monitoring(
                session,
                user.id,
                now=now,
                entitled=entitlements_for(subscription).study_group_membership,
            )
            if full
            else ()
        ),
    )


async def _recent_threads(session: AsyncSession, user_id: uuid.UUID) -> tuple[ThreadCard, ...]:
    """The student's most recently active conversations (§17.1).

    **Ordered by `last_activity_at`, as the thread list is** (`chat.service.threads_for`,
    founder decision 2026-12-05): "continue where you left off" means the conversation the
    student was last in, and an old thread they came back to yesterday is more recent than a
    new one they opened and left. `id` breaks a tie, as it does there.

    Their own threads, and the shared threads of groups they are still in that they have
    written in (§16.5.1) — a conversation they take part in is theirs to come back to,
    whoever started it. A thread they could once read but no longer can is not listed; the
    copy their departure left them is one of their own.

    Archived threads are excluded: a student who archived a conversation has said they do
    not want it in front of them, and a dashboard is exactly in front of them.

    The groups the student is still in are `agent`'s table, read through `agent_reads()`
    (B6); the threads themselves and the write they must have made are chat's, and stay
    here.
    """
    groups = await agent_reads().shared_group_ids(session, user_id=user_id)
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
        .order_by(Thread.last_activity_at.desc(), Thread.id.desc())
        .limit(RECENT_THREADS)
    )
    return tuple(
        ThreadCard(
            id=thread.id,
            title=thread.title,
            created_at=thread.created_at,
            last_activity_at=thread.last_activity_at,
        )
        for thread in rows.scalars().all()
    )


async def _study_days(session: AsyncSession, user_id: uuid.UUID, *, today: date) -> StudyDays:
    """The days studied in the last `STUDY_DAYS` of the student's own days (§17.2).

    Read from the daily roll the streak reads (`streak.active_days`), whose rows are already
    the student's local days, so a turn at 01:00 their time is on their date, not UTC's.
    """
    since = today - timedelta(days=STUDY_DAYS - 1)
    rolled = await streaks.active_days(session, user_id, since=since, until=today)
    return StudyDays(today=today, since=since, days=tuple(day.local_day for day in rolled))


async def _deadlines(
    session: AsyncSession,
    user_id: uuid.UUID,
    ahead: Sequence[exams.SavedExam],
    *,
    now: datetime,
) -> tuple[DeadlineCard, ...]:
    """Deadline-driven tasks still ahead (§14.1, §17.1).

    The query and its rules live in `agent.queries` (B6), beside the table they read. This is
    the card shape §17.1 renders, with the student's own instruction labelled the way the recap
    labels it.

    **One exam is one entry.** The preparation for a course on the day of an exam saved for that
    course is that exam, which `upcoming_exams` already lists; its course's page holds both.
    """
    deadlines = await agent_reads().upcoming_deadlines(
        session, user_id=user_id, now=now, limit=UPCOMING_DEADLINES
    )
    courses = await _courses(
        session, {deadline.course_id for deadline in deadlines if deadline.course_id is not None}
    )
    return tuple(
        DeadlineCard(
            task_id=deadline.task_id,
            instruction=label(deadline.instruction),
            due_at=deadline.due_at,
            course=courses.get(deadline.course_id) if deadline.course_id is not None else None,
        )
        for deadline in deadlines
        if not any(_prepares_for(deadline, entry.exam) for entry in ahead)
    )


async def _courses(session: AsyncSession, ids: set[uuid.UUID]) -> dict[uuid.UUID, Course]:
    """The catalogue's courses by id, in one read. A course is never deleted (`Course`), so every
    id a student's work names is found."""
    if not ids:
        return {}
    rows = await session.scalars(select(Course).where(Course.id.in_(ids)))
    return {course.id: course for course in rows.all()}


async def _courses_due(
    session: AsyncSession, cards: DueCards, user_id: uuid.UUID, *, now: datetime
) -> tuple[CourseDue, ...]:
    """The courses with cards due now, the most due first, then by name for a stable order
    (§32.131). Every course with any is listed: a student studies a handful at once, and each
    is a row "Up next" leads to that course's review from."""
    due = await cards.due_by_course(session, user_id, now=now)
    courses = await _courses(session, set(due))
    return tuple(
        sorted(
            (
                CourseDue(course=courses[course_id], due=count)
                for course_id, count in due.items()
                if course_id in courses and count > 0
            ),
            key=lambda entry: (-entry.due, entry.course.name(arabic=False), entry.course.id),
        )
    )


def _prepares_for(deadline: TaskDeadline, exam: Exam) -> bool:
    day = deadline.due_at.astimezone(ZoneInfo(exam.timezone)).date()
    return exam.course_id is not None and (deadline.course_id, day) == (
        exam.course_id,
        exam.on_date,
    )


def result_message(reference: object) -> uuid.UUID | None:
    """The message a task run's `result_ref` names, if it names one.

    `result_ref` (`task_runs.result_ref`, `agent.tasks`) overloads three things: the id of the
    message the result was posted as (a monitoring digest or a deadline-prep increment delivered
    to the task's thread, or a parallel-research report once its run lands), the id of the Deep
    Research run a parallel-research occurrence launched (until then), or the result's own text
    where it was delivered nowhere (a task with no thread, a digest that could not be posted).
    Only a uuid can be a message id, so anything else is no pointer rather than an error; a uuid
    that names a research run names no message, and
    `chat.service.openable_threads` answers it by absence. The Dashboard's monitoring cards and
    `GET /v1/notifications`' `agent_task_result` rows read the pointer through this one rule.
    """
    if not isinstance(reference, str):
        return None
    try:
        return uuid.UUID(reference)
    except ValueError:
        return None


async def _monitoring(
    session: AsyncSession, user_id: uuid.UUID, *, now: datetime, entitled: bool
) -> tuple[MonitoringCard, ...]:
    """Recent task runs that surfaced something, of any task kind (§17.1, D18), each with where
    it leads.

    The query lives in `agent.queries` (B6); the window is this widget's own — a dashboard
    card shows the recent past, and thirty days is what "recent" means for it.

    **Where a result leads is resolved as a notification's is**, in one query for every card:
    `chat.service.openable_threads` with the plan's study-group membership as `entitled` — the
    value `GET /v1/notifications` passes from the principal, which is
    `entitlements_for(subscription)` itself. A result message the student has since deleted, or
    one in a thread they may no longer read, leads nowhere, and both ids are null.
    """
    since = now - timedelta(days=30)
    results = await agent_reads().monitored_results(
        session, user_id=user_id, since=since, limit=MONITORING_RESULTS
    )
    pointers = [result_message(result.result_ref) for result in results]
    threads = await chat_service.openable_threads(
        session,
        {message_id for message_id in pointers if message_id is not None},
        user_id,
        entitled=entitled,
    )
    cards: list[MonitoringCard] = []
    for result, message_id in zip(results, pointers, strict=True):
        thread_id = threads.get(message_id) if message_id is not None else None
        cards.append(
            MonitoringCard(
                task_id=result.task_id,
                instruction=label(result.instruction),
                finished_at=result.finished_at,
                result_ref=result.result_ref,
                thread_id=thread_id,
                message_id=message_id if thread_id is not None else None,
            )
        )
    return tuple(cards)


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
    "STUDY_DAYS",
    "UPCOMING_DEADLINES",
    "CourseDue",
    "Dashboard",
    "DeadlineCard",
    "DueCards",
    "MonitoringCard",
    "StudyDays",
    "ThreadCard",
    "build",
    "now",
    "recap_weeks",
    "result_message",
]
