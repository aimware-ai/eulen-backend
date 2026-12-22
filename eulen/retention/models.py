"""Announcements, and which account closed which (`components/Announcement.md`, D28); and the exam
dates a student records for their courses (§32.130, `CourseExam` below).

**An announcement is a short notice an operator publishes to every account** — a tip, or a change
worth knowing — that stays in the student's view until they close it. Its words are authored in
both languages at once (§22.1), so there is no state in which a notice exists in one and not the
other, and the database holds the pair together rather than trusting the authoring path alone.

**The identifier is the announcement's identity, and its words never change under it.** There is
no edit: a notice whose meaning changes is a new announcement with a new id, which is what makes
"closed" mean "closed for good" — a dismissal is never quietly reopened by a rewrite, and a
rewrite that must be seen again is seen again because it is a different row. Withdrawing one
stops it being shown; the row and its history stay, because a dismissal names it.

**A dismissal is one row per account and announcement, and nothing else.** The primary key is the
pair, so a second close — the same student on a second device, two tabs at once, a retried
request — finds the row already there rather than writing another (`announcements.dismiss`). It
is never expired and never reopened by the server (D28): what the student closed stays closed on
every device and in every session.

**Owned here, read nowhere else.** `retention` is the only block that reads these tables;
`analytics`' account export receives the dismissals through `retention.account_rows`, the same
contribution `agent`, `workspace` and `billing` make (D6(a)), and the announcements themselves are
platform content rather than any account's record (`account_export.OUT_OF_SCOPE`).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    PrimaryKeyConstraint,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base, UserScopedMixin


class Announcement(Base):
    """One notice, in both languages, as an operator published it.

    `created_at` is when it was published and began to show. A platform table: it names no
    account, so it carries no `user_id` (`data.base.UserScopedMixin`'s "visible decision").
    """

    __tablename__ = "announcements"
    __table_args__ = (
        # Both languages or neither: a description that exists in one language only is the
        # one-language string §22.1 forbids, written into the database instead of the code.
        CheckConstraint("(body_en IS NULL) = (body_ar IS NULL)", name="body_in_both_languages"),
        # A withdrawal records who did it and why, as every operator act does (§19.6).
        CheckConstraint(
            "(withdrawn_at IS NULL) = (withdrawn_by IS NULL) "
            "AND (withdrawn_at IS NULL) = (withdrawal_evidence IS NULL)",
            name="withdrawal_recorded_whole",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    """The stable identifier a dismissal is keyed by. Issued here, never by the operator."""

    title_en: Mapped[str] = mapped_column(nullable=False)
    title_ar: Mapped[str] = mapped_column(nullable=False)
    body_en: Mapped[str | None] = mapped_column(default=None)
    body_ar: Mapped[str | None] = mapped_column(default=None)
    """The optional line or two beneath the title, in both languages or in neither."""

    published_by: Mapped[str] = mapped_column(nullable=False)
    """The operator who published it, as their tooling names them."""

    publication_evidence: Mapped[str] = mapped_column(nullable=False)
    """Why: the decision or ticket the notice answers."""

    withdrawn_at: Mapped[datetime | None] = mapped_column(default=None)
    """When it stopped showing, or null while it shows. Never cleared: a withdrawn notice that
    must show again is published again, under a new id."""

    withdrawn_by: Mapped[str | None] = mapped_column(default=None)
    withdrawal_evidence: Mapped[str | None] = mapped_column(default=None)


class AnnouncementDismissal(Base, UserScopedMixin):
    """One account's closing of one announcement (D28). `created_at` is when it was first closed.

    Keyed by the pair, so it exists at most once however many times, and from however many
    devices, the student closes the same notice.
    """

    __tablename__ = "announcement_dismissals"
    __table_args__ = (
        PrimaryKeyConstraint("user_id", "announcement_id", name="pk_announcement_dismissals"),
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_announcement_dismissals_user_id_users"
        ),
        ForeignKeyConstraint(
            ["announcement_id"],
            ["announcements.id"],
            name="fk_announcement_dismissals_announcement_id_announcements",
        ),
    )

    announcement_id: Mapped[uuid.UUID] = mapped_column(nullable=False)


class CourseExam(Base, UserScopedMixin):
    """`course_exams`: a day one student sits an exam in one catalogue course (§32.130).

    **A date and nothing else.** No time, no title, no schedule: what the student tells Eulen is
    "my Data Structures exam is on 14 January", and what Eulen does with it is count down to it
    and name it beside the course (the Dashboard's `upcoming_exams`, the course's own page). A
    time and a room would make it a calendar entry, and Eulen keeps no calendar; a day in the
    student's own calendar (`users.timezone`, the zone the streak counts in) is exactly what a
    countdown needs, and no time zone can move it.

    **Several per course, one per day.** A course has a midterm and a final, so a course holds
    more than one date; the same course on the same day twice is one exam, so the triple is
    unique.

    **The student's own record, on every paid plan** (founder decision, 2026-12-22). Recording a
    date is not agent work, so it is not gated as Max's agent tasks are: Plus, Pro and Max record
    them (`TierEntitlements.exam_dates`). Preparing for one is still a `deadline_prep` task, and
    still Max's (§14.1).

    **Owned here** because everything that reads it is here — the Dashboard, the course page's
    exams and the student's day they are counted from (`streak.local_day`). The course is the
    catalogue's (`accounts`), beneath this block, so the foreign key points down.
    """

    __tablename__ = "course_exams"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_course_exams_user_id_users"),
        ForeignKeyConstraint(
            ["course_id"], ["courses.id"], name="fk_course_exams_course_id_courses"
        ),
        UniqueConstraint(
            "user_id", "course_id", "exam_on", name="uq_course_exams_user_id_course_id_exam_on"
        ),
        # The Dashboard's countdown: one student's dates, soonest first, from their today on.
        Index("ix_course_exams_user_id_exam_on", "user_id", "exam_on"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    course_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    exam_on: Mapped[date] = mapped_column(nullable=False)
    """The day of the exam, in the student's own calendar."""


__all__ = ["Announcement", "AnnouncementDismissal", "CourseExam"]
