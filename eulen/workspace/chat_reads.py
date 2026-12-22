"""What a conversation reads of `workspace`: the student's Writer documents and the practice
questions they last got wrong (`chat.workspace_reads.WorkspaceReads`, §10.6, §16.3)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.chat.workspace_reads import Miss, WrittenDocument
from eulen.workspace import writer_content
from eulen.workspace.models import Card, CardAttempt, CardSet, CardSetAttempt, Document


class ChatReads:
    """`chat.workspace_reads.WorkspaceReads`, as `workspace` fills it (D3(a))."""

    async def recent_misses(
        self, session: AsyncSession, *, user_id: uuid.UUID, course_id: uuid.UUID, limit: int
    ) -> Sequence[Miss]:
        """A question since answered right is not one of them: each card's latest answer decides."""
        latest = (
            select(
                CardAttempt.card_id,
                CardAttempt.answer.label("given"),
                CardAttempt.correct,
                CardSetAttempt.created_at.label("answered_at"),
            )
            .join(CardSetAttempt, CardSetAttempt.id == CardAttempt.attempt_id)
            .join(CardSet, CardSet.id == CardSetAttempt.card_set_id)
            .where(
                CardSetAttempt.user_id == user_id,
                CardSet.user_id == user_id,
                CardSet.course_id == course_id,
            )
            .distinct(CardAttempt.card_id)
            .order_by(CardAttempt.card_id, CardSetAttempt.created_at.desc(), CardAttempt.id)
            .subquery()
        )
        rows = await session.execute(
            select(Card.prompt, Card.answer, latest.c.given)
            .join(latest, latest.c.card_id == Card.id)
            .where(latest.c.correct.is_(False))
            .order_by(latest.c.answered_at.desc(), Card.order_index, Card.id)
            .limit(limit)
        )
        return [Miss(prompt=row.prompt, answer=row.answer, given=row.given) for row in rows]

    async def documents(
        self, session: AsyncSession, *, user_id: uuid.UUID, document_ids: Sequence[uuid.UUID]
    ) -> Sequence[WrittenDocument]:
        rows = await session.execute(
            select(Document.id, Document.title, Document.kind, Document.content).where(
                Document.id.in_(document_ids),
                Document.user_id == user_id,
                Document.deleted_at.is_(None),
            )
        )
        # Parsing a long document is CPU work, so it is kept off the event loop.
        return [
            WrittenDocument(
                id=row.id,
                title=row.title,
                text=await asyncio.to_thread(writer_content.plain_text_of, row.kind, row.content),
            )
            for row in rows
        ]


__all__ = ["ChatReads"]
