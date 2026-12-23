"""What to study in the next few minutes (§16.3, §32.143): one review made of the queues Eulen
already keeps, and the page to go on reading from.

**Put together, never decided again.** Each part is the queue its own review serves
(`cards.exam_queue`, `cards.due_queue`, `cards.missed_cards`, `reading.unfinished`), in its own
order. This module only puts one after the other and leaves out a card that is already in, so a
session can never disagree with the review it takes from. The schedule is not touched, and no model
is called.

**How long the student has is the client's to keep.** A card takes as long as it takes, so the
answer is an order to go through until the time is up, not a guess at how many cards fit.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import exams
from eulen.accounts.models import Role, User
from eulen.workspace import cards, reading

EXAM_DAYS: Final = 14
"""How near an exam is for its cards to come first: the days within which it leads its course's
page in the app too."""


@dataclass(frozen=True, slots=True)
class StudySession:
    """The cards to go through, in order and each once, and where to read on afterwards."""

    cards: tuple[cards.DueCard | cards.QueuedCard, ...]
    for_exams: int
    due: int
    missed: int
    """How many of `cards` each reason brought. A card with two is counted under the first."""

    reading: reading.ReadingPlace | None


async def compose(session: AsyncSession, user: User, *, limit: int, now: datetime) -> StudySession:
    """At most `limit` cards: those of the exams within `EXAM_DAYS`, the nearest exam first, then
    what is due, then what was last answered wrong.

    A lecturer's exam is one they set, not one they sit, so its cards are not put first for them.
    """
    chosen: dict[uuid.UUID, cards.DueCard | cards.QueuedCard] = {}

    def take(queue: Iterable[cards.DueCard | cards.QueuedCard]) -> int:
        before = len(chosen)
        for entry in queue:
            if len(chosen) < limit:
                chosen.setdefault(entry.card.id, entry)
        return len(chosen) - before

    for_exams = 0
    if user.role is not Role.LECTURER:
        for saved in await exams.ahead(session, user.id, now=now):
            exam = saved.exam
            near = exams.days_left(exam, now) <= EXAM_DAYS
            if exam.course_id is None or not near or len(chosen) == limit:
                continue
            queue = await cards.exam_queue(
                session,
                user.id,
                course_id=exam.course_id,
                before=exams.starts_at(exam),
                limit=limit,
            )
            for_exams += take(queue.cards)
    due, _ = await cards.due_queue(session, user.id, limit=limit, now=now)
    due_taken = take(due)
    missed, _ = await cards.missed_cards(session, user.id, limit=limit)
    return StudySession(
        for_exams=for_exams,
        due=due_taken,
        missed=take(missed),
        cards=tuple(chosen.values()),
        reading=await reading.unfinished(session, user.id),
    )


__all__ = ["EXAM_DAYS", "StudySession", "compose"]
