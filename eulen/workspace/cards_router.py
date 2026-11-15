"""§26.2's flashcard and quiz routes: a purpose-built review surface, never chat text
(§16.3)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from eulen.accounts import errors
from eulen.accounts.dependencies import ConsumingPrincipalDep, PrincipalDep
from eulen.services import pagination
from eulen.services import skills as skill_library
from eulen.services.skills import SkillChoice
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
from eulen.workspace.runtime import WorkspaceRuntime, runtime_of

router = APIRouter(prefix="/v1", tags=["cards"])


class CardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: CardKind
    prompt: str = Field(min_length=1, max_length=card_generation.MAX_CARD_TEXT_CHARACTERS)
    answer: str = Field(min_length=1, max_length=card_generation.MAX_CARD_TEXT_CHARACTERS)
    choices: list[card_generation.ChoiceText] | None = Field(
        default=None, max_length=card_generation.MAX_CHOICES
    )
    """The options of a multiple-choice card, bounded at both doors the same way — ten of
    them, 2,000 characters each (`card_generation`). The floor stays with the shape rule:
    fewer than two, or an answer that is not among them, is `invalid_scope` from
    `cards.CardShapeError`, not a schema refusal."""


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
    skills: tuple[str, ...] = ()
    """The skills a generated set followed, by identifier (§15.6)."""

    created_at: datetime


def _set_response(card_set: CardSet) -> CardSetResponse:
    return CardSetResponse(
        id=card_set.id,
        title=card_set.title,
        kind=card_set.kind,
        created_by=card_set.created_by,
        skills=tuple(card_set.skills),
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

    skills: SkillChoice = ()
    """Eulen's skills for this set, by identifier, at most one per category (§15.6). Eulen may
    add one for a category left free from what the set's `title` asks for."""


@asynccontextmanager
async def _claimed(
    runtime: WorkspaceRuntime, user_id: uuid.UUID, idempotency_key: str | None
) -> AsyncIterator[bool]:
    """Hold this generation's claim, or yield immediately where there is nothing to claim.

    **A request with no `Idempotency-Key` is a client asking twice, and two of those are two
    answers** — so there is no claim to take and nobody to contend with. Yielding `True` rather
    than refusing keeps one code path in the route, and the branch is here rather than in
    `Claims.hold` because "no key means no identity to claim under" is this endpoint's policy
    rather than the primitive's rule. A *blank* header is that same case rather than a third one:
    a key is a claim's whole identity, and a key of nothing identifies nobody — and it is also
    what a client sends when it builds the header from a variable that was never set, which is
    not a client asking to be deduplicated.
    """
    if not idempotency_key:
        yield True
        return
    async with runtime.claims.hold(
        "card-generation", str(user_id), idempotency_key, ttl=card_generation.CLAIM_LEASE
    ) as held:
        yield held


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
    `created_by=generated` because a platform capability produced it rather than the student
    typing it or an agent task running. It follows the skills the request names, and any Eulen
    picks from the student's own title for a category they left free (§15.6).

    **`Idempotency-Key` makes a retry free, including the retry that overlaps.** Answering costs
    a model call, so a client that retried after a dropped connection would otherwise buy a
    second answer to the same request: with a key it is handed the set the first attempt wrote
    and charged once. Two mechanisms, and neither is sufficient alone:

    - **A lease, taken before anything is spent** (`runtime.claims`), so a second request that
      arrives while the first is still generating is told the work is in flight rather than
      buying its own answer. The loser re-reads the set first, because the holder may have
      finished in between; only if it has not does the request fail with `too_many_actions` —
      the same answer §18.5 gives a running action, and one whose remedy is to ask again.
      The lease is released after the write has been committed, never before, so a retry that
      slips in behind a *successful* attempt always finds the set.
    - **The unique constraint on `(user_id, idempotency_key)`**, which is what makes the claim
      durable rather than merely likely: if the lease ever lapsed early — a process killed
      mid-call, a clock jump, a Redis failover — both callers would write and exactly one would
      win, so no sequence of failures can produce two sets.

    The lease is a *lease*, so nothing has to be repaired after a crash: it expires, and the next
    retry runs. That is the property the two mechanisms share — this endpoint can be retried at
    any moment, in any order, with any overlap, and it spends once.
    """
    runtime = runtime_of(request)
    chosen = skill_library.checked(body.skills)
    try:
        async with _claimed(runtime, principal.user_id, idempotency_key) as held:
            if not held:
                # Someone else holds this key, so nothing is spent here. The set first, in case
                # they finished between our claim attempt and this read.
                async with runtime.database.session() as session:
                    existing = await cards.by_idempotency_key(
                        session, principal.user_id, idempotency_key
                    )
                    session.expunge_all()
                if existing is not None:
                    return _set_response(existing)
                raise errors.too_many_actions()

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
                    skills=chosen,
                    request_text=body.title,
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
    retake_of: uuid.UUID | None = None
    """The prior attempt to retake, or null to answer the whole set.

    A retake covers exactly that attempt's stored incorrect cards — the ones marked wrong,
    whatever their kind — and `results` must answer every one of them and nothing else. The
    earlier attempt is left as it was."""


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
    retake_of: uuid.UUID | None = None
    created_at: datetime
    results: tuple[CardAttemptResponse, ...] = ()


class AttemptSummary(BaseModel):
    """One line of a set's attempt history — the score, without its per-card detail.

    `retake_of` is what makes a line's `total` readable on its own: a `2` out of `2` is a full
    pass through a two-card set when it is null, and a retake of two missed cards when it is
    not.
    """

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    score: int
    total: int
    retake_of: uuid.UUID | None = None
    created_at: datetime


async def _attempt_response(
    attempt: CardSetAttempt, results: Sequence[CardAttempt]
) -> AttemptResponse:
    return AttemptResponse(
        id=attempt.id,
        card_set_id=attempt.card_set_id,
        score=attempt.score,
        total=attempt.total,
        retake_of=attempt.retake_of_attempt_id,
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

    **Every card the attempt covers, or none**: a `score` out of `total` is only a fact when
    the whole scope was answered, so a partial review is refused rather than stored. A quiz
    card is graded against the answer the set holds; a flashcard is flip/reveal, so the
    student's own `correct` is what is recorded.

    **`retake_of` narrows the scope to one attempt's missed cards** and nothing else about the
    contract changes: the answers are still graded here, the earlier attempt is still left as
    it was, and the new attempt's `score` is out of a `total` that is the scope's size. That
    is the whole of it — no regenerating the set, and no scheduling of what to see next.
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
                session, principal.user_id, card_set_id, submitted, retake_of=body.retake_of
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
            retake_of=attempt.retake_of_attempt_id,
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
        attempt, results = await cards.attempt_results(session, principal.user_id, attempt_id)
        if attempt.card_set_id != card_set_id:
            raise errors.not_found()
        session.expunge_all()
    return await _attempt_response(attempt, results)


@router.get("/card-sets", summary="List card sets")
async def list_card_sets(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    limit: pagination.Limit = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
) -> list[CardSetResponse]:
    """A page of card sets, newest first. The next page, if there is one, is announced on the
    `Link` and `X-Next-Cursor` headers (`services/pagination.py`)."""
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
