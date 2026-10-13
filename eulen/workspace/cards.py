"""Flashcards and quizzes: a typed shape per card kind, on a purpose-built review
surface rather than rendered as chat text (§16.3).
"""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.workspace import pagination
from eulen.workspace.models import Card, CardKind, CardSet, CardSetCreator, CardSetKind


class CardShapeError(ValueError):
    """A card's fields do not match what its `kind` requires."""


def _validate_card(kind: CardKind, prompt: str, answer: str, choices: list[str] | None) -> None:
    if not prompt.strip() or not answer.strip():
        raise CardShapeError("a card needs both a prompt and an answer")
    if kind is CardKind.MULTIPLE_CHOICE:
        if not choices or len(choices) < 2:
            raise CardShapeError("a multiple-choice card needs at least two choices")
        if answer not in choices:
            raise CardShapeError("a multiple-choice card's answer must be one of its choices")
    elif choices is not None:
        raise CardShapeError(f"a {kind.value} card does not take `choices`")


async def create_set(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    title: str,
    kind: CardSetKind,
    created_by: CardSetCreator = CardSetCreator.USER,
    source_task_id: uuid.UUID | None = None,
    source_skill_id: uuid.UUID | None = None,
    cards: Sequence[tuple[CardKind, str, str, list[str] | None]] = (),
) -> CardSet:
    for card_kind, prompt, answer, choices in cards:
        _validate_card(card_kind, prompt, answer, choices)

    card_set = CardSet(
        id=uuid.uuid4(),
        user_id=owner_user_id,
        title=title,
        kind=kind,
        created_by=created_by,
        source_task_id=source_task_id,
        source_skill_id=source_skill_id,
    )
    session.add(card_set)
    await session.flush()

    for index, (card_kind, prompt, answer, choices) in enumerate(cards):
        session.add(
            Card(
                id=uuid.uuid4(),
                card_set_id=card_set.id,
                order_index=index,
                kind=card_kind,
                prompt=prompt,
                answer=answer,
                choices=choices,
            )
        )
    await session.flush()
    return card_set


async def get_set(
    session: AsyncSession, owner_user_id: uuid.UUID, card_set_id: uuid.UUID
) -> CardSet:
    card_set = await session.get(CardSet, card_set_id)
    if card_set is None or card_set.user_id != owner_user_id:
        raise errors.not_found()
    return card_set


async def list_sets(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    limit: int = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.Cursor | None = None,
) -> pagination.Page[CardSet]:
    """A newest-first page of this student's card sets, and where the next starts."""
    found = await session.execute(
        select(CardSet)
        .where(
            CardSet.user_id == owner_user_id,
            *pagination.after(CardSet.created_at, CardSet.id, cursor),
        )
        .order_by(CardSet.created_at.desc(), CardSet.id.desc())
        .limit(limit + 1)
    )
    return pagination.paged(
        found.scalars().all(),
        limit,
        lambda card_set: pagination.Cursor(card_set.created_at, card_set.id),
    )


async def list_cards(
    session: AsyncSession, owner_user_id: uuid.UUID, card_set_id: uuid.UUID
) -> tuple[Card, ...]:
    await get_set(session, owner_user_id, card_set_id)
    found = await session.execute(
        select(Card).where(Card.card_set_id == card_set_id).order_by(Card.order_index)
    )
    return tuple(found.scalars().all())


async def delete_set(
    session: AsyncSession, owner_user_id: uuid.UUID, card_set_id: uuid.UUID
) -> None:
    card_set = await get_set(session, owner_user_id, card_set_id)
    for card in await list_cards(session, owner_user_id, card_set_id):
        await session.delete(card)
    await session.delete(card_set)
    await session.flush()


_FORMULA_LEADS: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")
"""What makes a spreadsheet read a cell as a formula rather than as text (OWASP's list)."""


def _cell(text: str) -> str:
    """`text` as a CSV cell no spreadsheet will evaluate.

    A card's prompt and answer are text, and can be written by a model reading retrieved
    pages (an agent task's practice questions), so a card opening with `=` is untrusted
    content — opened in a spreadsheet, `=HYPERLINK(...)` would be a live link the student
    never wrote. A leading apostrophe is the standard neutraliser: spreadsheets show the text
    as written and evaluate nothing.
    """
    return f"'{text}" if text.startswith(_FORMULA_LEADS) else text


def to_csv(cards: tuple[Card, ...]) -> str:
    """Question/answer pairs, per §16.3's export row and §16.4's table."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["question", "answer"])
    for card in cards:
        writer.writerow([_cell(card.prompt), _cell(card.answer)])
    return buffer.getvalue()


__all__ = [
    "CardShapeError",
    "create_set",
    "delete_set",
    "get_set",
    "list_cards",
    "list_sets",
    "to_csv",
]
