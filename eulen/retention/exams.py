"""The exam dates a student records for their courses (§32.130, founder decision of 2026-12-22).

**A date, per course, and nothing scheduled from it.** A student says when they sit an exam in a
course; Eulen names the course and counts down to it — on the course's own page and in the
Dashboard's `upcoming_exams` — and does nothing else with it. There is no timetable, no study
schedule and no calendar behind it (§32.130 says why); preparing for an exam is a `deadline_prep`
task, Max's, and a separate act (§14.1).

**Recorded on every paid plan, read by whoever recorded them.** Writing one needs
`TierEntitlements.exam_dates` (Plus, Pro, Max), checked by the route. Reading and removing do not:
a date a student recorded is their own record, and a student whose plan lapsed to Idle still sees,
and may clear, what they wrote — as every other paused capability keeps its data (§10.5).

**Counted in the student's own days.** "Today" is the streak's day (`streak.local_day` in
`users.timezone`, UTC where none is set), so a date that is upcoming on the Dashboard is upcoming
on the course page, and the Dashboard's `activity.today` is the day a client counts down from.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import Course, User
from eulen.retention.models import CourseExam
from eulen.retention.streak import local_day, resolve_zone

MAX_PER_COURSE: Final = 10
"""How many dates one student may hold for one course.

A course has a midterm, a final, perhaps quizzes or a resit: a handful. Ten is more than any real
course sets and few enough that a client listing them never pages, and it bounds what a script
could write into one account."""

HORIZON: Final = timedelta(days=731)
"""How far ahead a date may be: two years and a day, the longest a course runs plus a resit.

A date further out is a typo (2062 for 2026) far more often than an exam, and a countdown of
thousands of days is a number nobody can act on."""

UPCOMING: Final = 5
"""How many upcoming dates the Dashboard carries, soonest first — a card, not a list view; the
course pages hold every date."""


class ExamRefusal(StrEnum):
    """Why a date was not recorded: the stable `details.code` a client words
    (`errors.invalid_scope`).

    Each is the student's own choice failing a stated rule, which a student needs to hear in
    their language rather than as a request-shape error."""

    IN_THE_PAST = "exam_in_the_past"
    TOO_FAR_AHEAD = "exam_too_far_ahead"
    TOO_MANY = "too_many_exams"


class ExamDateError(ValueError):
    """A date this module will not record, and why."""

    def __init__(self, refusal: ExamRefusal, reason: str) -> None:
        super().__init__(reason)
        self.refusal = refusal


@dataclass(frozen=True, slots=True)
class UpcomingExam:
    """One date still ahead, with the course it is in — the Dashboard's countdown row."""

    exam: CourseExam
    course: Course


def today_of(user: User, now: datetime) -> date:
    """The student's own date at `now`: the day the streak and the Dashboard count by (§17.2)."""
    return local_day(now, resolve_zone(user.timezone))


async def of_course(
    session: AsyncSession, user_id: uuid.UUID, course_id: uuid.UUID
) -> tuple[CourseExam, ...]:
    """Every date this student holds for one course, past ones included, earliest first.

    Past dates stay listed on the course's page: when a student sat an exam is part of their
    record of the course, and removing it is theirs to do."""
    rows = await session.scalars(
        select(CourseExam)
        .where(CourseExam.user_id == user_id, CourseExam.course_id == course_id)
        .order_by(CourseExam.exam_on, CourseExam.id)
    )
    return tuple(rows.all())


async def record(
    session: AsyncSession,
    user_id: uuid.UUID,
    course_id: uuid.UUID,
    exam_on: date,
    *,
    today: date,
) -> CourseExam:
    """Record one date for a course the caller has already found in the catalogue, or return the
    one already held for that day.

    **The same day twice is the same exam**, so a retried request or a second tab gets the row
    the first wrote rather than a conflict: `ON CONFLICT DO NOTHING` on the unique triple, then
    the read that finds whichever row won.

    Raises `ExamDateError` for a day before `today`, one beyond `HORIZON`, or a course already
    holding `MAX_PER_COURSE` dates. The count is a read before the write, so two requests racing
    past the ceiling could hold one date more than it; the ceiling bounds abuse, not correctness,
    and one more date is harmless.
    """
    if exam_on < today:
        raise ExamDateError(ExamRefusal.IN_THE_PAST, "The exam date is before today.")
    if exam_on > today + HORIZON:
        raise ExamDateError(
            ExamRefusal.TOO_FAR_AHEAD, f"The exam date is more than {HORIZON.days} days ahead."
        )
    existing = await _on_day(session, user_id, course_id, exam_on)
    if existing is not None:
        return existing
    held = await session.scalar(
        select(func.count())
        .select_from(CourseExam)
        .where(CourseExam.user_id == user_id, CourseExam.course_id == course_id)
    )
    if int(held or 0) >= MAX_PER_COURSE:
        raise ExamDateError(
            ExamRefusal.TOO_MANY, f"A course holds at most {MAX_PER_COURSE} exam dates."
        )
    await session.execute(
        pg_insert(CourseExam)
        .values(id=uuid.uuid4(), user_id=user_id, course_id=course_id, exam_on=exam_on)
        .on_conflict_do_nothing(constraint="uq_course_exams_user_id_course_id_exam_on")
    )
    recorded = await _on_day(session, user_id, course_id, exam_on)
    if recorded is None:  # pragma: no cover — the row was inserted or already there
        raise RuntimeError("An exam date was neither inserted nor found.")
    return recorded


async def _on_day(
    session: AsyncSession, user_id: uuid.UUID, course_id: uuid.UUID, exam_on: date
) -> CourseExam | None:
    found = await session.scalars(
        select(CourseExam).where(
            CourseExam.user_id == user_id,
            CourseExam.course_id == course_id,
            CourseExam.exam_on == exam_on,
        )
    )
    return found.first()


async def remove(
    session: AsyncSession, user_id: uuid.UUID, course_id: uuid.UUID, exam_id: uuid.UUID
) -> bool:
    """Remove one of this student's dates for this course. `False` where they hold no such date,
    which the route answers `404` — the same answer for someone else's id as for no id at all."""
    exam = (
        await session.scalars(
            select(CourseExam).where(
                CourseExam.id == exam_id,
                CourseExam.user_id == user_id,
                CourseExam.course_id == course_id,
            )
        )
    ).first()
    if exam is None:
        return False
    await session.delete(exam)
    await session.flush()
    return True


async def upcoming(
    session: AsyncSession, user_id: uuid.UUID, *, today: date, limit: int = UPCOMING
) -> Sequence[UpcomingExam]:
    """This student's dates from `today` on, soonest first, each with its course (§17.1).

    Today's exam is still upcoming — the day has not ended — and a date the student's day has
    passed is not, so the Dashboard never counts down to something that is over."""
    rows = await session.execute(
        select(CourseExam, Course)
        .join(Course, Course.id == CourseExam.course_id)
        .where(CourseExam.user_id == user_id, CourseExam.exam_on >= today)
        .order_by(CourseExam.exam_on, CourseExam.id)
        .limit(limit)
    )
    return tuple(UpcomingExam(exam=exam, course=course) for exam, course in rows.tuples().all())


__all__ = [
    "HORIZON",
    "MAX_PER_COURSE",
    "UPCOMING",
    "ExamDateError",
    "ExamRefusal",
    "UpcomingExam",
    "of_course",
    "record",
    "remove",
    "today_of",
    "upcoming",
]
