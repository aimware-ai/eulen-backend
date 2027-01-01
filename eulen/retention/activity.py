"""The courses a student has worked on, latest first (§32.127, founder instruction 2026-12-22).

**Courses with real work in them come before courses without.** A study plan lists every course a
programme holds, in the plan's order; the courses a student is actually taking are the ones they
have filed something under or talked about. `GET /v1/course-activity` names those, each with the
last time the student worked on it, so a client can put them first and leave the rest of the plan
below in its own order. Nothing is inferred: a course appears only because a row names it.

**What counts as work** is the student's own act in the course: a conversation filed under it
(`threads.course_id`, by its `last_activity_at`, as the thread list orders conversations — an
archived one left out, as the Dashboard leaves it out), a file added to it, a card set made in it,
a review of one of those sets, and a task set or rescheduled for it (§32.134). The three about
files and cards are `workspace`'s tables, read through the
`FiledWork` port this module declares (D3(a)), because `retention` may not import the block beside
it; the composition root hands it `workspace.filed_work.FiledWork`. The tasks are `agent`'s, read
through `chat.agent_reads`, as the Dashboard reads its deadlines.

**Any course, not only the plan's.** An elective, a course from another university a student opened
by search — if they worked on it, it is theirs, and it is listed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import Course
from eulen.chat import service as chat_service
from eulen.chat.agent_reads import agent_reads
from eulen.chat.models import Thread

MAX_COURSES: Final = 50
"""The most courses the read returns. A student works on a handful a term; fifty is several years
of courses, and a bound keeps one response small whatever an account holds."""


class FiledWork(Protocol):
    """The one read of `workspace`'s course work this module needs, in `workspace`'s words."""

    async def latest_by_course(
        self, session: AsyncSession, user_id: uuid.UUID
    ) -> dict[uuid.UUID, datetime]:
        """The latest instant the student added a file to, made a set in or reviewed a set of
        each course they have filed work under."""
        ...


@dataclass(frozen=True, slots=True)
class CourseActivity:
    """One course the student has worked on, and when they last did."""

    course: Course
    last_activity_at: datetime


async def _conversations_by_course(
    session: AsyncSession, user_id: uuid.UUID
) -> dict[uuid.UUID, datetime]:
    """The latest activity of the student's own unarchived conversations filed under each course.

    The student's own threads only: filing is the creator's act (§32.127), and a study group's
    shared thread is never filed under one member's course."""
    rows = await session.execute(
        select(Thread.course_id, func.max(Thread.last_activity_at))
        .where(
            Thread.user_id == user_id,
            chat_service.in_app(),
            Thread.course_id.is_not(None),
            Thread.archived_at.is_(None),
        )
        .group_by(Thread.course_id)
    )
    return {course_id: at for course_id, at in rows.tuples().all() if course_id is not None}


async def courses_worked_on(
    session: AsyncSession, filed: FiledWork, user_id: uuid.UUID
) -> tuple[CourseActivity, ...]:
    """Every course the student has worked on, the most recently worked on first, at most
    `MAX_COURSES`. Ties break on the course's id so the order is stable between reads."""
    latest = await _conversations_by_course(session, user_id)
    for source in (
        await filed.latest_by_course(session, user_id),
        await agent_reads().last_scheduled_by_course(session, user_id=user_id),
    ):
        for course_id, at in source.items():
            if course_id not in latest or at > latest[course_id]:
                latest[course_id] = at
    if not latest:
        return ()
    ranked = sorted(latest.items(), key=lambda item: (item[1], item[0]), reverse=True)
    chosen = dict(ranked[:MAX_COURSES])
    courses = await session.scalars(select(Course).where(Course.id.in_(chosen)))
    found = {course.id: course for course in courses.all()}
    return tuple(
        CourseActivity(course=found[course_id], last_activity_at=at)
        for course_id, at in chosen.items()
        if course_id in found
    )


__all__ = ["MAX_COURSES", "CourseActivity", "FiledWork", "courses_worked_on"]
