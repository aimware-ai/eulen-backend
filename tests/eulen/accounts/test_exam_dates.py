"""What an exam date means, and the calendar file made of them (`accounts/exams.py`, §32.130).

No database: how far off an exam is, when it starts, and what a phone's calendar is handed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time

from icalendar import Calendar

from eulen.accounts import exams
from eulen.accounts.models import Course, Exam

AMMAN = "Asia/Amman"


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

    read = Calendar.from_ical(exams.to_ical((undated, timed), arabic=False))

    whole_day, instant = read.walk("VEVENT")
    assert whole_day.decoded("dtstart") == date(2027, 1, 14)
    assert str(whole_day["summary"]) == "Wave Mechanics: Midterm"
    assert str(whole_day["uid"]) == f"exam-{undated.exam.id}@eulen"
    assert instant.decoded("dtstart") == datetime(2027, 1, 14, 6, tzinfo=UTC)
    assert str(instant["summary"]) == "Final, part 1"
    assert "dtend" not in instant


def test_a_title_cannot_write_calendar_lines_and_arabic_survives_folding() -> None:
    """A title is the person's own text: a line break in one must not start a property, and a
    line is folded at 75 octets without splitting a character."""
    title = "امتحان نهائي في الميكانيكا؛ " * 6 + "\r\nBEGIN:VALARM"
    course = Course(name_en=None, name_ar="ميكانيكا الموجات")

    written = exams.to_ical((_saved(title, course=course),), arabic=True)

    assert all(len(line) <= 75 for line in written.split(b"\r\n"))
    assert b"\r\nBEGIN:VALARM" not in written
    [event] = Calendar.from_ical(written).walk("VEVENT")
    assert str(event["summary"]).startswith("ميكانيكا الموجات: امتحان نهائي في الميكانيكا؛")
