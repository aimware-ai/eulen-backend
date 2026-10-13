"""§26.2's flashcard and quiz routes: a purpose-built review surface, never chat text
(§16.3)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Request, status
from pydantic import BaseModel, ConfigDict, Field

from eulen.accounts import errors
from eulen.accounts.dependencies import ConsumingPrincipalDep, PrincipalDep
from eulen.workspace import card_generation, cards, library, writer
from eulen.workspace.models import (
    Card,
    CardAttempt,
    CardKind,
    CardSet,
    CardSetAttempt,
    CardSetCreator,
    CardSetKind,
)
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
    request: Request,
    principal: ConsumingPrincipalDep,
    body: GenerateCardsRequest,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> CardSetResponse:
    """Generate flashcards or a quiz from the student's own material (§16.3).

    One model call, held and charged like every other (§18.5), and a set tagged
    `created_by=skill` because a platform capability produced it rather than the student
    typing it or an agent task running.

    **`Idempotency-Key` makes a retry free — the retry that actually happens.** Answering costs
    a model call, so a client that retried after a dropped connection would otherwise buy a
    second answer to the same request: with a key it is handed the set the first attempt wrote
    and charged once.

    What a key does *not* do is serialise two requests that are genuinely in flight at the same
    instant. Both pass the check above, both call the model, and the unique constraint on
    `(user_id, idempotency_key)` discards the second's set — so one set is stored either way and
    the cost of the overlap is one wasted call, not a duplicate. Closing that would need a
    cross-request lock, which is a new primitive in the cache for a case a client cannot
    meaningfully produce; the honest record is what the constraint guarantees.
    """
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            existing = await cards.by_idempotency_key(
                session, principal.user_id, idempotency_key
            )
            if existing is not None:
                session.expunge_all()
                return _set_response(existing)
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
                idempotency_key=idempotency_key,
            )
            session.expunge_all()
    except card_generation.GenerationRefusedError as error:
        raise errors.invalid_scope(error.reason) from error
    return _set_response(card_set)


class SubmittedCard(BaseModel):
    """One card's verdict in a review (§16.3).

    Which field applies is the card's kind, not the client's choice: `answer` for a quiz card
    the server grades, `correct` for a flashcard the student reports on. Sending the wrong one
    is refused rather than ignored.
    """

    model_config = ConfigDict(extra="forbid")

    card_id: uuid.UUID
    answer: str | None = Field(default=None, max_length=2_000)
    correct: bool | None = None


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    results: list[SubmittedCard] = Field(min_length=1, max_length=500)


class CardAttemptResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    card_id: uuid.UUID
    answer: str | None = None
    correct: bool


class AttemptResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    card_set_id: uuid.UUID
    score: int
    total: int
    created_at: datetime
    results: tuple[CardAttemptResponse, ...] = ()


class AttemptSummary(BaseModel):
    """One line of a set's attempt history — the score, without its per-card detail."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    score: int
    total: int
    created_at: datetime


async def _attempt_response(
    attempt: CardSetAttempt, results: Sequence[CardAttempt]
) -> AttemptResponse:
    return AttemptResponse(
        id=attempt.id,
        card_set_id=attempt.card_set_id,
        score=attempt.score,
        total=attempt.total,
        created_at=attempt.created_at,
        results=tuple(
            CardAttemptResponse(card_id=row.card_id, answer=row.answer, correct=row.correct)
            for row in results
        ),
    )


@router.post(
    "/card-sets/{card_set_id}/attempts",
    status_code=status.HTTP_201_CREATED,
    summary="Review a card set",
)
async def review_card_set(
    request: Request, principal: PrincipalDep, card_set_id: uuid.UUID, body: ReviewRequest
) -> AttemptResponse:
    """Grade one pass through a set and keep the result (§16.3).

    **Every card, or none**: a `score` out of `total` is only a fact about the set when the
    whole set was answered, so a partial review is refused rather than stored. A quiz card is
    graded against the answer the set holds; a flashcard is flip/reveal, so the student's own
    `correct` is what is recorded.
    """
    runtime = runtime_of(request)
    submitted = {
        entry.card_id: cards.Submitted(answer=entry.answer, correct=entry.correct)
        for entry in body.results
    }
    if len(submitted) != len(body.results):
        raise errors.invalid_scope("the review answers the same card more than once.")
    try:
        async with runtime.database.session() as session:
            attempt, results = await cards.record_attempt(
                session, principal.user_id, card_set_id, submitted
            )
            session.expunge_all()
    except cards.AttemptError as error:
        raise errors.invalid_scope(str(error)) from error
    return await _attempt_response(attempt, results)


@router.get(
    "/card-sets/{card_set_id}/attempts",
    summary="A set's review history",
)
async def list_card_set_attempts(
    request: Request, principal: PrincipalDep, card_set_id: uuid.UUID
) -> list[AttemptSummary]:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        attempts = await cards.list_attempts(session, principal.user_id, card_set_id)
        session.expunge_all()
    return [
        AttemptSummary(
            id=attempt.id,
            score=attempt.score,
            total=attempt.total,
            created_at=attempt.created_at,
        )
        for attempt in attempts
    ]


@router.get(
    "/card-sets/{card_set_id}/attempts/{attempt_id}",
    summary="One review, card by card",
)
async def read_card_set_attempt(
    request: Request,
    principal: PrincipalDep,
    card_set_id: uuid.UUID,
    attempt_id: uuid.UUID,
) -> AttemptResponse:
    """What one past review said about each card — the detail behind a history line."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        attempt, results = await cards.attempt_results(
            session, principal.user_id, attempt_id
        )
        if attempt.card_set_id != card_set_id:
            raise errors.not_found()
        session.expunge_all()
    return await _attempt_response(attempt, results)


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
