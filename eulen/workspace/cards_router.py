"""§26.2's flashcard and quiz routes: a purpose-built review surface, never chat text
(§16.3)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Request, status
from pydantic import BaseModel, ConfigDict, Field

from eulen.accounts import errors
from eulen.accounts.dependencies import ConsumingPrincipalDep, PrincipalDep
from eulen.workspace import card_generation, cards, library, writer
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


class GenerateCardsRequest(BaseModel):
    """What to generate cards from, and what sort of set to make (§16.3)."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["document", "library_item"]
    """Where the material comes from.

    A Writer document or a Library item — the two things in the workspace that hold the
    student's own text. A bookmarked item's source text is resolved to the document it points
    at and read through §10.3.1's licence gate and §32.21's tenant filter
    (`card_generation.library_item_text`), so a generation cannot quote what a turn could not
    ground on."""

    source_id: uuid.UUID
    kind: CardSetKind
    count: int = Field(default=10, ge=1, le=card_generation.MAX_CARDS)
    title: str | None = Field(default=None, min_length=1, max_length=300)


@router.post(
    "/card-sets/generate", status_code=status.HTTP_201_CREATED, summary="Generate a card set"
)
async def generate_card_set(
    request: Request, principal: ConsumingPrincipalDep, body: GenerateCardsRequest
) -> CardSetResponse:
    """Generate flashcards or a quiz from the student's own material (§16.3).

    One model call, held and charged like every other (§18.5), and a set tagged
    `created_by=skill` because a platform capability produced it rather than the student
    typing it or an agent task running. The set is written only once the answer has passed
    both the response schema and `cards.create_set`'s own shape rules.
    """
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            title = body.title
            if body.source == "document":
                document = await writer.get_document(session, principal.user_id, body.source_id)
                text = card_generation.document_text(
                    document, diagram_max_characters=runtime.diagram_max_characters
                )
                title = title or document.title
            else:
                item = await library.get_item(session, principal.user_id, body.source_id)
                # A bookmark names the document it points at; every other kind owns its own
                # (§16.1). The same resolution §10.6's scope makes.
                text = await card_generation.library_item_text(
                    session, principal.user_id, item.bookmarked_document_id or item.id
                )
                title = title or item.title
            card_set = await card_generation.generate(
                runtime.database,
                session,
                metered=runtime.metered,
                subscription=principal.entitlements.subscription,
                owner_user_id=principal.user_id,
                source_text=text,
                title=title or "Study set",
                kind=body.kind,
                count=body.count,
                language=principal.user.preferred_language,
            )
            session.expunge_all()
    except card_generation.GenerationRefusedError as error:
        raise errors.invalid_scope(error.reason) from error
    return _set_response(card_set)


@router.get("/card-sets", summary="List card sets")
async def list_card_sets(request: Request, principal: PrincipalDep) -> list[CardSetResponse]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        sets = await cards.list_sets(session, principal.user_id)
        session.expunge_all()
    return [_set_response(card_set) for card_set in sets]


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
