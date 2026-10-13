"""§26.2's flashcard and quiz routes: a purpose-built review surface, never chat text
(§16.3)."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from eulen.accounts import errors
from eulen.accounts.dependencies import PrincipalDep
from eulen.workspace import cards, pagination
from eulen.workspace.models import Card, CardKind, CardSet, CardSetCreator, CardSetKind
from eulen.workspace.runtime import runtime_of

router = APIRouter(prefix="/v1", tags=["cards"])


class CardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: CardKind
    prompt: str = Field(min_length=1, max_length=2_000)
    answer: str = Field(min_length=1, max_length=2_000)
    choices: list[str] | None = None


class CardResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: CardKind
    prompt: str
    answer: str
    choices: list[str] | None = None


def _card_response(card: Card) -> CardResponse:
    return CardResponse(
        id=card.id, kind=card.kind, prompt=card.prompt, answer=card.answer, choices=card.choices
    )


class CardSetResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    title: str
    kind: CardSetKind
    created_by: CardSetCreator
    created_at: datetime


def _set_response(card_set: CardSet) -> CardSetResponse:
    return CardSetResponse(
        id=card_set.id,
        title=card_set.title,
        kind=card_set.kind,
        created_by=card_set.created_by,
        created_at=card_set.created_at,
    )


class CreateCardSetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=300)
    kind: CardSetKind
    cards: list[CardRequest] = Field(min_length=1, max_length=500)


@router.post("/card-sets", status_code=status.HTTP_201_CREATED, summary="Create a card set")
async def create_card_set(
    request: Request, principal: PrincipalDep, body: CreateCardSetRequest
) -> CardSetResponse:
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            card_set = await cards.create_set(
                session,
                principal.user_id,
                title=body.title,
                kind=body.kind,
                created_by=CardSetCreator.USER,
                cards=[
                    (entry.kind, entry.prompt, entry.answer, entry.choices) for entry in body.cards
                ],
            )
            session.expunge_all()
    except cards.CardShapeError as error:
        raise errors.invalid_scope(str(error)) from error
    return _set_response(card_set)


@router.get("/card-sets", summary="List card sets")
async def list_card_sets(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    limit: pagination.Limit = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
) -> list[CardSetResponse]:
    """A page of card sets, newest first. The next page, if there is one, is announced on the
    `Link` and `X-Next-Cursor` headers (`workspace/pagination.py`)."""
    position = pagination.parse(cursor)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        page = await cards.list_sets(session, principal.user_id, limit=limit, cursor=position)
        session.expunge_all()
    pagination.announce(request, response, page.next)
    return [_set_response(card_set) for card_set in page.items]


@router.get("/card-sets/{card_set_id}/cards", summary="Review one card set")
async def list_cards_route(
    request: Request, principal: PrincipalDep, card_set_id: uuid.UUID
) -> list[CardResponse]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        rows = await cards.list_cards(session, principal.user_id, card_set_id)
        session.expunge_all()
    return [_card_response(card) for card in rows]


@router.delete(
    "/card-sets/{card_set_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a card set"
)
async def delete_card_set(
    request: Request, principal: PrincipalDep, card_set_id: uuid.UUID
) -> None:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        await cards.delete_set(session, principal.user_id, card_set_id)


__all__ = ["router"]
