"""Answer feedback: one reader's rating of one answer (§7.10, §32.124).

**Per answer and per account.** Every participant who can read an answer may mark it helpful or
not, with reasons from a short list and a note of their own, and may change or remove it; each
reads back only their own (`own`). A rating exists to judge answer quality inside Eulen and is
never shown to another member of a group (founder decision, 2026-12-14).

**Only an answer, and only once it has ended** (`require_rateable`). A student's message is not
rated, and an answer still being written or waiting its turn is refused until it ends — a stopped
answer has ended and may be rated, since what was stopped is still what the student read.

**The note is the reader's own words and is treated as untrusted**: stored as written once
invisible and control characters are gone (`schemas.AnswerFeedbackRequest`), returned only to its
writer, never logged and never sent to a model. What is logged when a rating is set is its shape —
the rating, the reasons, whether there is a note — which is what answer quality is read from.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.chat.models import (
    AnswerFeedback,
    AnswerRating,
    FeedbackReason,
    Generation,
    GenerationStatus,
    Message,
    MessageRole,
)

logger = logging.getLogger(__name__)


async def require_rateable(session: AsyncSession, message: Message) -> None:
    """Refuse a message that is not an answer (`not_an_answer`), or an answer that has not ended
    (`answer_not_finished`)."""
    if message.role is not MessageRole.ASSISTANT:
        raise errors.not_an_answer()
    unfinished = await session.scalar(
        select(func.count())
        .select_from(Generation)
        .where(
            Generation.message_id == message.id,
            Generation.status.in_((GenerationStatus.QUEUED, GenerationStatus.STREAMING)),
        )
    )
    if unfinished:
        raise errors.answer_not_finished()


async def record(
    session: AsyncSession,
    *,
    message_id: uuid.UUID,
    user_id: uuid.UUID,
    rating: AnswerRating,
    reasons: Sequence[FeedbackReason],
    note: str | None,
) -> AnswerFeedback:
    """Set the reader's rating of an answer, replacing any they gave before, whole.

    One statement — an insert that updates on the `(message_id, user_id)` key — so two devices
    rating at once leave one row, the later one's.
    """
    values = {
        "rating": rating,
        "reasons": [reason.value for reason in reasons],
        "note": note,
    }
    statement = pg_insert(AnswerFeedback).values(message_id=message_id, user_id=user_id, **values)
    stored = await session.execute(
        statement.on_conflict_do_update(
            index_elements=[AnswerFeedback.message_id, AnswerFeedback.user_id],
            set_={**values, "updated_at": func.now()},
        ).returning(AnswerFeedback)
    )
    feedback = stored.scalar_one()
    logger.info(
        "Answer rated",
        extra={
            "message_id": str(message_id),
            "feedback_rating": rating.value,
            "feedback_reasons": [reason.value for reason in reasons],
            "feedback_has_note": note is not None,
        },
    )
    return feedback


async def remove(session: AsyncSession, *, message_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Remove the reader's rating of an answer. Idempotent: removing none changes nothing."""
    await session.execute(
        delete(AnswerFeedback).where(
            AnswerFeedback.message_id == message_id, AnswerFeedback.user_id == user_id
        )
    )


async def own(
    session: AsyncSession, user_id: uuid.UUID, message_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, AnswerFeedback]:
    """The reader's own ratings among these messages, by message — one query for a thread's read,
    for `service.citations_for`'s reason."""
    if not message_ids:
        return {}
    found = await session.execute(
        select(AnswerFeedback).where(
            AnswerFeedback.user_id == user_id,
            AnswerFeedback.message_id.in_(tuple(message_ids)),
        )
    )
    return {row.message_id: row for row in found.scalars().all()}


__all__ = ["own", "record", "remove", "require_rateable"]
