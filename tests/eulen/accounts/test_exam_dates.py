"""What an exam date means, and the calendar file made of them (`accounts/exams.py`, §32.130).

No database: how far off an exam is, when it starts, and what a phone's calendar is handed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta

import pytest
from icalendar import Calendar
from pydantic import ValidationError

from eulen.accounts import exams
from eulen.accounts.exams_router import MAX_COVERS, ExamRequest
from eulen.accounts.models import Course, Exam, Role
from eulen.inference.audience import exam_line

AMMAN = "Asia/Amman"
LONG_BEFORE = datetime(2026, 12, 22, 9, tzinfo=UTC)


def _saved(
    title: str = "Midterm",
    *,
    on: date = date(2027, 1, 14),
    at: time | None = None,
    zone: str = AMMAN,
    course: Course | None = None,
) -> exams.SavedExam:
    return exams.SavedExam(
        Exam(
            id=uuid.uuid4(),
            title=title,
            on_date=on,
            at_time=at,
            timezone=zone,
            updated_at=datetime(2026, 12, 22, 9, tzinfo=UTC),
        ),
        course,
    )


def test_days_are_counted_where_the_exam_is_held_and_its_whole_day_is_ahead() -> None:
    """22:30 UTC on the 13th is already the 14th in Amman, and 20:59 on the 14th still is."""
    exam = _saved(at=time(9)).exam

    assert exams.days_left(exam, datetime(2027, 1, 13, 20, 30, tzinfo=UTC)) == 1
    assert exams.days_left(exam, datetime(2027, 1, 13, 22, 30, tzinfo=UTC)) == 0
    assert not exams.is_past(exam, datetime(2027, 1, 14, 20, 59, tzinfo=UTC))
    assert exams.is_past(exam, datetime(2027, 1, 14, 21, 0, tzinfo=UTC))


def test_an_exam_starts_at_its_time_or_with_its_day() -> None:
    assert exams.starts_at(_saved(at=time(9)).exam) == datetime(2027, 1, 14, 6, tzinfo=UTC)
    assert exams.starts_at(_saved().exam) == datetime(2027, 1, 13, 21, tzinfo=UTC)


def test_a_calendar_reads_back_the_day_or_the_instant_and_the_exams_own_id() -> None:
    course = Course(name_en="Wave Mechanics", name_ar="ميكانيكا الموجات", code="WAV 210")
    undated, timed = _saved(course=course), _saved("Final, part 1", at=time(9))

    read = Calendar.from_ical(exams.to_ical((undated, timed), arabic=False, now=LONG_BEFORE))

    whole_day, instant = read.walk("VEVENT")
    assert whole_day.decoded("dtstart") == date(2027, 1, 14)
    assert str(whole_day["summary"]) == "Wave Mechanics: Midterm"
    assert str(whole_day["uid"]) == f"exam-{undated.exam.id}@eulen"
    assert instant.decoded("dtstart") == datetime(2027, 1, 14, 6, tzinfo=UTC)
    assert str(instant["summary"]) == "Final, part 1"
    assert "dtend" not in instant


def _rings(entry: exams.SavedExam, *, now: datetime) -> list[timedelta]:
    read = Calendar.from_ical(exams.to_ical((entry,), arabic=False, now=now))
    alarms = read.walk("VALARM")
    assert all(str(alarm["description"]) == entry.exam.title for alarm in alarms)
    return [alarm.decoded("trigger") for alarm in alarms]


def test_an_exam_reminds_a_week_and_a_day_before_at_its_time_or_in_the_morning() -> None:
    """With no time the event starts at midnight, so 09:00 the day before is fifteen hours early."""
    timed, undated = _saved(at=time(9)), _saved()

    assert _rings(timed, now=LONG_BEFORE) == [-timedelta(days=7), -timedelta(days=1)]
    assert _rings(undated, now=LONG_BEFORE) == [-timedelta(days=6, hours=15), -timedelta(hours=15)]


def test_a_reminder_already_past_is_left_out() -> None:
    timed = _saved(at=time(9))

    assert _rings(timed, now=datetime(2027, 1, 7, 6, tzinfo=UTC)) == [-timedelta(days=1)]
    assert _rings(timed, now=datetime(2027, 1, 13, 7, tzinfo=UTC)) == []


def test_what_an_exam_covers_is_told_to_chat_and_to_the_calendar_only_where_said() -> None:
    said, unsaid = _saved(), _saved("Final")
    said.exam.covers = "Chapters 1 to 4, not 3"

    told = exam_line(
        (said, unsaid), Role.STUDENT, now=datetime(2027, 1, 10, 9, tzinfo=UTC), arabic=False
    )
    events = Calendar.from_ical(exams.to_ical((said, unsaid), arabic=False, now=LONG_BEFORE)).walk(
        "VEVENT"
    )

    assert told is not None
    assert (
        '"Midterm", Thursday 14 January 2027 (in 4 days), covering Chapters 1 to 4, not 3;' in told
    )
    assert told.count("covering") == 1
    assert [str(event.get("description", "")) for event in events] == ["Chapters 1 to 4, not 3", ""]


def test_a_long_account_of_what_an_exam_covers_is_cut_for_chat() -> None:
    entry = _saved()
    entry.exam.covers = "chapter " * 37

    told = exam_line((entry,), Role.STUDENT, now=datetime(2027, 1, 10, tzinfo=UTC), arabic=False)

    assert told is not None
    assert "…" in told
    assert len(told) < 400


def test_what_an_exam_covers_is_one_line_and_blank_is_unsaid() -> None:
    def covers(text: str) -> str | None:
        body = {"title": "Midterm", "on_date": "2027-01-14", "timezone": AMMAN, "covers": text}
        return ExamRequest.model_validate(body).fields().covers

    assert covers(" Chapters 1\n to 4 ") == "Chapters 1 to 4"
    assert covers("  ") is None
    with pytest.raises(ValidationError):
        covers("x" * (MAX_COVERS + 1))


def test_a_title_cannot_write_calendar_lines_and_arabic_survives_folding() -> None:
    """A title is the person's own text: a line break in one must not start a property, and a
    line is folded at 75 octets without splitting a character."""
    title = "امتحان نهائي في الميكانيكا؛ " * 6 + "\r\nBEGIN:VALARM"
    course = Course(name_en=None, name_ar="ميكانيكا الموجات")

    written = exams.to_ical((_saved(title, course=course),), arabic=True, now=LONG_BEFORE)

    assert all(len(line) <= 75 for line in written.split(b"\r\n"))
    # The two alarms are the reminders; the title added none.
    assert written.count(b"\r\nBEGIN:VALARM") == len(exams.REMIND_DAYS_BEFORE)
    [event] = Calendar.from_ical(written).walk("VEVENT")
    assert str(event["summary"]).startswith("ميكانيكا الموجات: امتحان نهائي في الميكانيكا؛")
