"""§17.2's streak: consecutive days with a real study interaction, in the student's own day.

**A message sent and answered, a card review saved, or `READING_PAGES` pages of their files read**
(founder decisions, 2026-12-22, §32.135, and 2026-12-23, §32.142). **Not app opens, not idle
sessions.** That is the whole definition, and it is why the roll is written from an *answered*
generation, a *stored* review or *stored* pages rather than from a request arriving: a turn that was
refused, failed or stopped before its first word is not a study interaction, and neither is opening
a deck or a file, and counting any of them would inflate a number a student is shown.

**A stopped answer counts if any of it was shown** (`chat.models.was_answered`), here, in the job
and in the conductor that queues it: one rule, so a day never depends on which of them was asked.

**The day boundary is the student's, not UTC's.** §17.2 is explicit that "a day boundary
computed in UTC would break a streak for a student studying at 1am local time, which
would be a fabricated loss". The local date is computed where the roll is written, from
`users.timezone`, and *stored* — so a student who moves timezone does not retroactively
rewrite which days they studied on.

**Where the fallback lives, and why it is a stored preference rather than a per-request
value.** §17.2 names the profile timezone as the source and "a request-derived timezone"
as the fallback. This backend takes the stored value and falls back to UTC, and
`PATCH /v1/me/preferences` is what lets a client set it once from the device — deliberately
in preference to a per-request header. Two sources would give the scheduler (§14.2, which
must read a stored timezone because a task fires with no request in sight) and the streak
two different days for the same student, and the one that disagreed would be whichever
happened to be consulted. `DailyActivity.timezone` records which zone a day was computed
in, so a streak that looks wrong is diagnosable rather than mysterious.

**Nothing here notifies on a break.** §17.2: "A broken streak is stated plainly if the
student looks for it, and never pushed as a loss-aversion notification." Reading a broken
streak is what `current` below does; there is no member of `NotificationCategory` this
module could raise for one even if it wanted to.

**A milestone is real or it is not sent, and it is sent once.** `MILESTONES` is a fixed
ladder, and a streak is at a rung for the whole of the day it reached it — every turn that
day, and every retry of the job behind each, finds it there. So "once" is not a property of
reading the streak; it is the notification's `occurrence`: the streak's first day and the
rung (`Streak.started_on`), which the database records once (`retention.jobs.record_activity`).
A streak that breaks and is rebuilt starts on a later day, so reaching the same rung again is
a new achievement and is told as one.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Final, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.chat import service as chat_service
from eulen.chat.models import Generation, Message, Thread, answered_turn
from eulen.services.models import DailyActivity

logger = logging.getLogger(__name__)

MILESTONES: Final[tuple[int, ...]] = (3, 7, 14, 30, 60, 100, 200, 365)
"""The streak lengths worth telling a student about.

**Delegated engineering, stated once.** §17.4 names a "streak milestone" category and no
document fixes the ladder, so this is the ladder — chosen to be sparse enough that the
notification stays rare (§17.4's "rare and factual by default") and to sit on the round
numbers a person would recognise as an achievement rather than on an arithmetic
progression that fires every week forever.

It is a ladder rather than "every N days" precisely so the notification gets rarer as the
streak gets longer. A student on day 400 has proved the habit; telling them so weekly
would be re-engagement pressure wearing a milestone's clothes, which §17.4 forecloses.
"""

READING_PAGES: Final = 3
"""How many different pages of their own files a student reads in a day for it to count (§17.2).

**Delegated engineering, stated once** (§32.142): the founder decided that reading counts and named
no amount. A page counts once the reader has rested on it (`workspace.reading.record`), so opening a
file is none and three is past a look at where it left off. The Dashboard states the number, so a
student can check their own day against it.
"""


def resolve_zone(name: str | None) -> tzinfo:
    """The timezone a day is computed in, falling back to UTC.

    **An unrecognised name falls back rather than raising**, unlike §14.2's scheduler,
    which refuses one outright. The difference is what each is deciding: a task refusing
    to be created because its timezone is unknown is an honest refusal a student can act
    on, while a turn that has already been answered must still be counted — dropping it
    would silently shorten a streak to protect a label. The zone actually used is recorded
    on the row, so a UTC day is visible rather than assumed.
    """
    if name is None:
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unrecognised timezone; the day was computed in UTC")
        return UTC


def local_day(at: datetime, zone: tzinfo) -> date:
    """The student's own calendar date for an instant (§17.2)."""
    return at.astimezone(zone).date()


@dataclass(frozen=True, slots=True)
class Streak:
    """A streak as the Dashboard states it (§17.1, §17.2).

    Three fields rather than one number, because §17.2 requires a broken streak to be
    stated plainly when a student looks for it — which needs the *last* active day as well
    as the current length, or "your streak is 0" is the whole of what can be said.
    """

    days: int
    """Consecutive qualifying days ending today or yesterday. Zero when the streak is
    broken."""

    last_active_day: date | None
    """The most recent day that counted, or `None` for an account that has
    never had one. What lets a client say "you last studied on Thursday" instead of
    nothing."""

    active_today: bool
    """Whether today already counts.

    A streak is not broken by a day that is still in progress, so a client showing "keep
    it going" needs to know whether today is already secured — and that is a different
    question from how long the streak is.
    """

    @property
    def started_on(self) -> date | None:
        """The first day of this unbroken run, or `None` where there is none.

        What tells one streak from another: a run's first day never moves while it lasts,
        and a run rebuilt after a break begins on a later one.
        """
        if self.days == 0 or self.last_active_day is None:
            return None
        return self.last_active_day - timedelta(days=self.days - 1)


async def qualifying_turns(
    session: AsyncSession, user_id: uuid.UUID, *, since: datetime, until: datetime
) -> int:
    """How many messages this student sent and had answered in a window (§17.2).

    An answered `generations` row is exactly §17.2's "a message sent and answered": one row per
    user-visible model invocation (§4.2), counted by `chat.models.answered_turn`, the rule the
    conductor queued this work by: an answer that finished, ran out of room, or was stopped
    after its first words. A queued or failed generation, or one stopped before its first word,
    is not a study interaction, and neither is one a program asked for with the student's Eulen Kit
    key (§16.7) — which is the difference between a streak and an app-open counter.
    """
    total = await session.scalar(
        select(func.count())
        .select_from(Generation)
        .join(Message, Message.id == Generation.message_id)
        .join(Thread, Thread.id == Message.thread_id)
        .where(Generation.user_id == user_id)
        .where(chat_service.in_app())
        .where(answered_turn())
        .where(Generation.created_at >= since)
        .where(Generation.created_at < until)
    )
    return int(total or 0)


async def record_turn(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    at: datetime,
    timezone_name: str | None,
) -> DailyActivity | None:
    """Roll the student's local day forward to what actually happened on it (§17.2).

    **It counts rather than increments, and that is what makes it idempotent.** §24.3
    assumes at-least-once execution, so this job runs twice sooner or later; an increment
    would then fabricate a turn, and §17.3's recap reports the figure to the student. The
    roll is therefore set to the count of answered generations in the local day, which is
    the same number however many times it is computed.

    An upsert rather than a read-then-write, because two turns finishing at the same
    instant on two replicas must produce one row rather than a unique violation.

    Returns `None` when the day holds no qualifying turn — which happens when the
    triggering generation was not answered. No row is written for such a day, so an absent
    row keeps meaning exactly "nothing substantive happened".

    Does not commit; the caller owns the transaction.
    """
    zone = resolve_zone(timezone_name)
    day = local_day(at, zone)
    start = datetime.combine(day, time.min, tzinfo=zone)
    turns = await qualifying_turns(session, user_id, since=start, until=start + timedelta(days=1))
    if turns == 0:
        return None

    statement = (
        pg_insert(DailyActivity)
        .values(user_id=user_id, local_day=day, turns=turns, timezone=timezone_name)
        .on_conflict_do_update(
            index_elements=["user_id", "local_day"],
            set_={"turns": turns, "timezone": timezone_name},
        )
        .returning(DailyActivity)
    )
    row = (await session.execute(statement)).scalars().one()
    await session.flush()
    return row


class ReviewedCards(Protocol):
    """How many cards a student answered in saved reviews, in `workspace`'s words (§16.3).

    `workspace` owns the reviews and sits beside `retention` in the layer contract, so this module
    states the read rather than importing the block, as `dashboard.DueCards` does:
    `workspace.cards.ReviewedCards` satisfies it, and `eulen/worker.py` hands one to these jobs.
    """

    async def between(
        self, session: AsyncSession, user_id: uuid.UUID, *, since: datetime, until: datetime
    ) -> int:
        """Cards answered in reviews saved at or after `since` and before `until`."""
        ...


async def record_reviews(
    session: AsyncSession,
    user_id: uuid.UUID,
    cards: ReviewedCards,
    *,
    at: datetime,
    timezone_name: str | None,
) -> DailyActivity | None:
    """Roll the student's local day forward to the cards they reviewed on it (§17.2).

    `record_turn`'s counterpart, and idempotent the same way: it counts the day's reviews rather
    than adding to them. It never lowers the count, because deleting a set deletes its reviews and
    not the studying: a day that counted keeps counting what it held. Returns `None`, writing
    nothing, where the day holds no review.

    Does not commit; the caller owns the transaction.
    """
    zone = resolve_zone(timezone_name)
    day = local_day(at, zone)
    start = datetime.combine(day, time.min, tzinfo=zone)
    reviewed = await cards.between(session, user_id, since=start, until=start + timedelta(days=1))
    if reviewed == 0:
        return None

    statement = (
        pg_insert(DailyActivity)
        .values(user_id=user_id, local_day=day, cards_reviewed=reviewed, timezone=timezone_name)
        .on_conflict_do_update(
            index_elements=["user_id", "local_day"],
            set_={
                "cards_reviewed": func.greatest(DailyActivity.cards_reviewed, reviewed),
                "timezone": timezone_name,
            },
        )
        .returning(DailyActivity)
    )
    row = (await session.execute(statement)).scalars().one()
    await session.flush()
    return row


class PagesRead(Protocol):
    """How many pages of their own files a student read, in `workspace`'s words (§16.1): the port
    `workspace.reading.PagesRead` fills, for `ReviewedCards`' reason."""

    async def between(
        self, session: AsyncSession, user_id: uuid.UUID, *, since: datetime, until: datetime
    ) -> int:
        """Different pages last read at or after `since` and before `until`."""
        ...


async def record_reading(
    session: AsyncSession,
    user_id: uuid.UUID,
    pages: PagesRead,
    *,
    at: datetime,
    timezone_name: str | None,
) -> DailyActivity | None:
    """Roll the student's local day forward to the pages they read on it (§17.2, §32.142).

    `record_reviews`' counterpart, and it never lowers the count for a reason of its own: a page
    read again on a later day is that day's page from then on, and the earlier day keeps what it
    held. Returns `None`, writing nothing, below `READING_PAGES`.

    Does not commit; the caller owns the transaction.
    """
    zone = resolve_zone(timezone_name)
    day = local_day(at, zone)
    start = datetime.combine(day, time.min, tzinfo=zone)
    read = await pages.between(session, user_id, since=start, until=start + timedelta(days=1))
    if read < READING_PAGES:
        return None

    statement = (
        pg_insert(DailyActivity)
        .values(user_id=user_id, local_day=day, pages_read=read, timezone=timezone_name)
        .on_conflict_do_update(
            index_elements=["user_id", "local_day"],
            set_={
                "pages_read": func.greatest(DailyActivity.pages_read, read),
                "timezone": timezone_name,
            },
        )
        .returning(DailyActivity)
    )
    row = (await session.execute(statement)).scalars().one()
    await session.flush()
    return row


async def current(
    session: AsyncSession, user_id: uuid.UUID, *, at: datetime, timezone_name: str | None
) -> Streak:
    """The student's streak right now (§17.2): `as_of` the day `at` falls on in their own
    timezone."""
    return await as_of(session, user_id, day=local_day(at, resolve_zone(timezone_name)))


async def as_of(session: AsyncSession, user_id: uuid.UUID, *, day: date) -> Streak:
    """The student's streak as it stood on their own calendar day `day` (§17.2).

    Counted backwards from `day`, which is already the student's own date — the roll stores
    local days (`record_turn`), so no timezone is needed to read one. **`day` not yet having
    counted does not break the streak** — the day is not over — so a streak that
    ended the day before is still live, and one that ended earlier is not. **Nothing after
    `day` is read**, so a past day's streak is what it was then, whatever the student has done
    since: the weekly recap describes its week as of the week's last day (`recap.collect`),
    not as of whenever the sweep happened to run.

    Reads the roll rather than recomputing from `messages`: the roll is what §17.2
    specifies, and deriving a streak from the message DAG on every Dashboard read would
    make a cheap widget a join across two tables per view. The whole roll up to `day`, one row
    a day at most, because a run has no longest length and a bound would misstate the first one
    to pass it.
    """
    today = day

    rows = await session.execute(
        select(DailyActivity.local_day)
        .where(DailyActivity.user_id == user_id)
        .where(DailyActivity.local_day <= today)
        .order_by(DailyActivity.local_day.desc())
    )
    days = list(rows.scalars().all())
    if not days:
        return Streak(days=0, last_active_day=None, active_today=False)

    last_active = days[0]
    active_today = last_active == today
    if last_active < today - timedelta(days=1):
        return Streak(days=0, last_active_day=last_active, active_today=False)

    length = 0
    expected = last_active
    for active in days:
        if active != expected:
            break
        length += 1
        expected = active - timedelta(days=1)
    return Streak(days=length, last_active_day=last_active, active_today=active_today)


def milestone_reached(streak: Streak) -> int | None:
    """The milestone this streak just reached, or `None`.

    **Only on the day the count first reaches a rung, and only when today is the day that
    did it.** `active_today` is the guard that makes it "just reached" rather than "is
    currently at": without it, every Dashboard read on a 30-day streak would look like a
    fresh milestone, and the notification would fire once per view.
    """
    if not streak.active_today:
        return None
    return streak.days if streak.days in MILESTONES else None


async def milestones_reached(
    session: AsyncSession, user_id: uuid.UUID, *, since: date, until: date
) -> tuple[int, ...]:
    """The rungs the student's streak reached on a day from `since` to `until`, inclusive, each
    once, in the order it first reached them (§17.2).

    Exactly the days a run of consecutive active days reached a rung of `MILESTONES`, read
    from the roll alone — the same moments `retention.jobs.record_activity` notifies on, so the
    recap and the notifications cannot tell two stories about one week. A rung reached before
    `since` is not this window's, and one reached after `until` is not read at all. A run broken
    and rebuilt inside the window reaches a rung twice; it is one rung to report.

    Read from `since` minus the top rung, which is exact rather than a bound: a run that began
    earlier is already past the top rung when the window opens, so its length there being
    under-counted can never make a rung appear.
    """
    rows = await session.execute(
        select(DailyActivity.local_day)
        .where(DailyActivity.user_id == user_id)
        .where(DailyActivity.local_day >= since - timedelta(days=MILESTONES[-1]))
        .where(DailyActivity.local_day <= until)
        .order_by(DailyActivity.local_day)
    )
    reached: list[int] = []
    run = 0
    previous: date | None = None
    for day in rows.scalars().all():
        run = run + 1 if previous is not None and day == previous + timedelta(days=1) else 1
        previous = day
        if day >= since and run in MILESTONES and run not in reached:
            reached.append(run)
    return tuple(reached)


@dataclass(frozen=True, slots=True)
class Reached:
    """A rung of `MILESTONES`, and the first day the student ever reached it."""

    days: int
    on: date


@dataclass(frozen=True, slots=True)
class StudyRecord:
    """What a student has done since they began (§17.2, §32.142). None of it is ever lost: a break
    ends the current streak and leaves all three as they were."""

    longest_streak: int
    study_days: int
    milestones: tuple[Reached, ...]


async def study_record(session: AsyncSession, user_id: uuid.UUID) -> StudyRecord:
    """The student's longest streak, every day they studied, and each rung with the day it was first
    reached.

    **Read from the roll, not stored beside it.** `daily_activity` keeps every day that counted and
    nothing removes one, so it already is the record; a second copy could only come to disagree
    with the days it was made from."""
    rows = await session.execute(
        select(DailyActivity.local_day)
        .where(DailyActivity.user_id == user_id)
        .order_by(DailyActivity.local_day)
    )
    longest = run = total = 0
    reached: dict[int, date] = {}
    previous: date | None = None
    for day in rows.scalars().all():
        run = run + 1 if previous is not None and day == previous + timedelta(days=1) else 1
        previous = day
        total += 1
        longest = max(longest, run)
        if run in MILESTONES:
            reached.setdefault(run, day)
    return StudyRecord(
        longest_streak=longest,
        study_days=total,
        milestones=tuple(Reached(days=rung, on=on) for rung, on in sorted(reached.items())),
    )


async def active_days(
    session: AsyncSession, user_id: uuid.UUID, *, since: date, until: date
) -> tuple[DailyActivity, ...]:
    """The roll over a window, inclusive — the recap's raw material (§17.3).

    Inclusive at both ends because the caller is asking about a week by its first and last
    day, and a half-open bound on a date is the off-by-one that silently drops a Sunday.
    """
    rows = await session.execute(
        select(DailyActivity)
        .where(DailyActivity.user_id == user_id)
        .where(DailyActivity.local_day >= since)
        .where(DailyActivity.local_day <= until)
        .order_by(DailyActivity.local_day)
    )
    return tuple(rows.scalars().all())


__all__ = [
    "MILESTONES",
    "READING_PAGES",
    "PagesRead",
    "Reached",
    "ReviewedCards",
    "Streak",
    "StudyRecord",
    "active_days",
    "as_of",
    "current",
    "local_day",
    "milestone_reached",
    "milestones_reached",
    "qualifying_turns",
    "record_reading",
    "record_reviews",
    "record_turn",
    "resolve_zone",
    "study_record",
]
