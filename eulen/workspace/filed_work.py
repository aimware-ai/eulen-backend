"""When a student last worked on each course, from what `workspace` holds (§32.127, §32.130).

`retention`'s course activity (`GET /v1/course-activity`) puts the courses a student has actually
worked on first. Two of its sources are this block's tables — the Library items and the card sets
filed under a course, and the reviews of those sets — and `retention` may not import the block
beside it, so it states the read it needs (`retention.activity.FiledWork`) and the composition root
hands it this. Conversations, the third source, are `chat`'s, beneath both, and `retention` reads
them itself.

**What counts is the student's own act**: a file they added (`library_items.created_at`, removed
ones left out), a set they made (`card_sets.created_at`) and a pass they took through one
(`card_set_attempts.created_at`). An item merely sitting there does not make a course recent; the
moment the student put it there, or last studied from it, does.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.workspace.models import CardSet, CardSetAttempt, LibraryItem


async def latest_by_course(session: AsyncSession, user_id: uuid.UUID) -> dict[uuid.UUID, datetime]:
    """The latest instant this student added a file to, made a set in or reviewed a set of each
    course they have filed work under. One statement: the three sources unioned, grouped once."""
    acts = union_all(
        select(LibraryItem.course_id.label("course_id"), LibraryItem.created_at.label("at")).where(
            LibraryItem.user_id == user_id,
            LibraryItem.course_id.is_not(None),
            LibraryItem.deleted_at.is_(None),
        ),
        select(CardSet.course_id, CardSet.created_at).where(
            CardSet.user_id == user_id, CardSet.course_id.is_not(None)
        ),
        select(CardSet.course_id, CardSetAttempt.created_at)
        .join(CardSet, CardSet.id == CardSetAttempt.card_set_id)
        .where(CardSet.user_id == user_id, CardSet.course_id.is_not(None)),
    ).subquery()
    rows = await session.execute(
        select(acts.c.course_id, func.max(acts.c.at)).group_by(acts.c.course_id)
    )
    return dict(rows.tuples().all())


class FiledWork:
    """`retention.activity.FiledWork`, as `workspace` fills it."""

    async def latest_by_course(
        self, session: AsyncSession, user_id: uuid.UUID
    ) -> dict[uuid.UUID, datetime]:
        return await latest_by_course(session, user_id)


__all__ = ["FiledWork", "latest_by_course"]
