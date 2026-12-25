"""A person's own exam dates (§4.2, §32.130): what is saved, what is still ahead, and what the
other blocks read of it.

**Free on every plan.** A date is a row and no model call, so nothing here reads a tier. What a
plan buys is Eulen *preparing* for the exam: the `deadline_prep` task (§14.1), which is separate
and unchanged.

**The person's word, never the university's.** The catalogue publishes no exam timetable, so every
date is one someone typed, and nothing may present it as official.

**One definition of "ahead"** (`is_past`), in the exam's own zone: an exam stays ahead for the
whole of its day, because on the morning of it that is when it matters most.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Final
from zoneinfo import ZoneInfo

from icalendar import Alarm, Calendar, Event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue, errors
from eulen.accounts.ledger import lock_account
from eulen.accounts.models import Course, Exam, User

MAX_EXAMS: Final = 200
"""The most exams one account holds, past ones included: several years of a full degree, and what
bounds every read here."""

MAX_AHEAD: Final = timedelta(days=3 * 366)
"""How far ahead an exam may be. Past it a date is a typing mistake."""

REMIND_DAYS_BEFORE: Final = (7, 1)
"""How long before an exam the calendar file reminds: while there is a week left to study in, and
the day before."""

REMIND_AT: Final = time(9)
"""When those days' reminders ring for an exam saved without a time."""


@dataclass(frozen=True, slots=True)
class ExamFields:
    """What a person says of one exam."""

    title: str
    course_id: uuid.UUID | None
    on_date: date
    at_time: time | None
    timezone: str
    covers: str | None = None
    """What the exam covers, in the person's own words."""


@dataclass(frozen=True, slots=True)
class SavedExam:
    """One exam with the course it is of, where it is of one."""

    exam: Exam
    course: Course | None

    def course_label(self, *, arabic: bool) -> str | None:
        """The course's name and code, exactly as `catalogue.mentioned` writes them."""
        return catalogue.coded(self.course, arabic) if self.course is not None else None


def days_left(exam: Exam, now: datetime) -> int:
    """Calendar days from today to the exam where it is held; negative once its day is over."""
    return (exam.on_date - now.astimezone(ZoneInfo(exam.timezone)).date()).days


def is_past(exam: Exam, now: datetime) -> bool:
    """Whether the exam's day is over where it is held."""
    return days_left(exam, now) < 0


def starts_at(exam: Exam) -> datetime:
    """When the exam starts, or when its day does where no time was given."""
    local = datetime.combine(exam.on_date, exam.at_time or time(), ZoneInfo(exam.timezone))
    return local.astimezone(UTC)


def _require_ahead(fields: ExamFields, now: datetime) -> None:
    """Refuse a day that is over, or years away."""
    today = now.astimezone(ZoneInfo(fields.timezone)).date()
    if not today <= fields.on_date <= today + MAX_AHEAD:
        raise errors.invalid_scope("`on_date` must be from today to three years ahead.")


async def _with_course(session: AsyncSession, exam: Exam) -> SavedExam:
    course = await session.get(Course, exam.course_id) if exam.course_id is not None else None
    return SavedExam(exam, course)


async def create(
    session: AsyncSession, user: User, fields: ExamFields, *, now: datetime
) -> SavedExam:
    """Save an exam. The same exam sent twice is one exam, so a retried request adds nothing."""
    await catalogue.known_course(session, fields.course_id, user)
    _require_ahead(fields, now)
    await lock_account(session, user.id)
    held = (await session.execute(select(Exam).where(Exam.user_id == user.id))).scalars().all()
    for exam in held:
        if _fields_of(exam) == fields:
            return await _with_course(session, exam)
    if len(held) >= MAX_EXAMS:
        raise errors.invalid_scope(f"An account holds at most {MAX_EXAMS} exams.")
    exam = Exam(user_id=user.id, updated_at=now)
    _write(exam, fields)
    session.add(exam)
    await session.flush()
    return await _with_course(session, exam)


async def replace(
    session: AsyncSession, user: User, exam_id: uuid.UUID, fields: ExamFields, *, now: datetime
) -> SavedExam:
    """Save an exam over the one it was. Its day is checked only where it changes, so what an
    exam already sat was called, or covered, can still be corrected."""
    exam = await _own(session, user.id, exam_id, lock=True)
    await catalogue.known_course(session, fields.course_id, user)
    if (fields.on_date, fields.timezone) != (exam.on_date, exam.timezone):
        _require_ahead(fields, now)
    _write(exam, fields)
    exam.updated_at = now
    await session.flush()
    return await _with_course(session, exam)


async def delete(session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID) -> None:
    await session.delete(await _own(session, user_id, exam_id))


async def get(session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID) -> SavedExam:
    """One of the person's exams. Another person's does not exist here."""
    return await _with_course(session, await _own(session, user_id, exam_id))


async def saved(
    session: AsyncSession, user_id: uuid.UUID, *, course_id: uuid.UUID | None = None
) -> tuple[SavedExam, ...]:
    """The person's exams, past ones included, soonest first; with a course, that course's."""
    statement = (
        select(Exam, Course)
        .outerjoin(Course, Course.id == Exam.course_id)
        .where(Exam.user_id == user_id)
        .order_by(Exam.on_date, Exam.at_time.asc().nulls_first(), Exam.id)
    )
    if course_id is not None:
        statement = statement.where(Exam.course_id == course_id)
    rows = (await session.execute(statement)).tuples()
    return tuple(SavedExam(exam, course) for exam, course in rows)


async def ahead(
    session: AsyncSession, user_id: uuid.UUID, *, now: datetime, course_id: uuid.UUID | None = None
) -> tuple[SavedExam, ...]:
    """The exams whose day is not over, soonest first."""
    held = await saved(session, user_id, course_id=course_id)
    return tuple(entry for entry in held if not is_past(entry.exam, now))


async def _own(
    session: AsyncSession, user_id: uuid.UUID, exam_id: uuid.UUID, *, lock: bool = False
) -> Exam:
    """The person's exam, or a `404`; with `lock`, held so that it is still there when written."""
    statement = select(Exam).where(Exam.id == exam_id, Exam.user_id == user_id)
    exam = await session.scalar(statement.with_for_update() if lock else statement)
    if exam is None:
        raise errors.not_found()
    return exam


def _fields_of(exam: Exam) -> ExamFields:
    return ExamFields(
        title=exam.title,
        course_id=exam.course_id,
        on_date=exam.on_date,
        at_time=exam.at_time,
        timezone=exam.timezone,
        covers=exam.covers,
    )


def _write(exam: Exam, fields: ExamFields) -> None:
    exam.title = fields.title
    exam.course_id = fields.course_id
    exam.on_date = fields.on_date
    exam.at_time = fields.at_time
    exam.timezone = fields.timezone
    exam.covers = fields.covers


def _reminders(exam: Exam, summary: str, *, now: datetime) -> list[Alarm]:
    """An alarm for each of `REMIND_DAYS_BEFORE` that has not passed: at the exam's own time, or at
    `REMIND_AT` where it has none, since its day starts at midnight."""
    at = timedelta() if exam.at_time is not None else timedelta(hours=REMIND_AT.hour)
    alarms = []
    for days in REMIND_DAYS_BEFORE:
        trigger = at - timedelta(days=days)
        if starts_at(exam) + trigger <= now:
            continue
        alarm = Alarm()
        alarm.add("action", "DISPLAY")
        alarm.add("description", summary)
        alarm.add("trigger", trigger)
        alarms.append(alarm)
    return alarms


def to_ical(entries: Sequence[SavedExam], *, arabic: bool, now: datetime) -> bytes:
    """`entries` as an iCalendar file (RFC 5545), for the calendar on the person's phone.

    An exam with no time is an all-day event. One with a time starts at that instant, in UTC, so
    every calendar places it without needing the zone's rules; it carries no end, since nobody
    said one. **Its `UID` is the exam's own id**, which is what lets a calendar that is given the
    file again recognise the event rather than add another. Each carries its reminders
    (`_reminders`), which the calendar gives with no need of Eulen.
    """
    calendar = Calendar()
    calendar.add("prodid", "-//Aimware Labs//Eulen//EN")
    calendar.add("version", "2.0")
    for entry in entries:
        exam = entry.exam
        course = entry.course.name(arabic) if entry.course is not None else None
        event = Event()
        event.add("uid", f"exam-{exam.id}@eulen")
        event.add("dtstamp", exam.updated_at.astimezone(UTC))
        event.add("last-modified", exam.updated_at.astimezone(UTC))
        summary = f"{course}: {exam.title}" if course else exam.title
        event.add("summary", summary)
        if exam.covers is not None:
            event.add("description", exam.covers)
        event.add("dtstart", exam.on_date if exam.at_time is None else starts_at(exam))
        for alarm in _reminders(exam, summary, now=now):
            event.add_component(alarm)
        calendar.add_component(event)
    content: bytes = calendar.to_ical()
    return content


__all__ = [
    "MAX_AHEAD",
    "MAX_EXAMS",
    "ExamFields",
    "SavedExam",
    "ahead",
    "create",
    "days_left",
    "delete",
    "get",
    "is_past",
    "replace",
    "saved",
    "starts_at",
    "to_ical",
]
