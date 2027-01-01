"""§26.2's flashcard and quiz routes: a purpose-built review surface, never chat text
(§16.3)."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue, errors, exams
from eulen.accounts.dependencies import (
    ConsumingPrincipalDep,
    IdempotencyKey,
    Principal,
    PrincipalDep,
)
from eulen.chat import service as chat_service
from eulen.chat.models import Message, MessageRole, Thread
from eulen.data.base import shown, unknown_label
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.inference.audience import audience_of
from eulen.knowledge import retraction
from eulen.knowledge.models import CorpusChunk, CorpusDocument
from eulen.services import pagination
from eulen.services import skills as skill_library
from eulen.services.skills import SkillChoice
from eulen.workspace import (
    card_generation,
    cards,
    conversation_review,
    library,
    study_session,
    writer,
)
from eulen.workspace.card_material import Evidence, Pages, whole
from eulen.workspace.library_router import MAX_PAGE, ReadingPlaceResponse
from eulen.workspace.models import (
    Card,
    CardAttempt,
    CardAttemptScope,
    CardKind,
    CardSchedule,
    CardSet,
    CardSetAttempt,
    CardSetCreator,
    CardSetKind,
    CardSetSourceKind,
    LibraryItem,
)
from eulen.workspace.runtime import WorkspaceRuntime, runtime_of

MAX_QUERY_CHARACTERS: Final = 200

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["cards"])

RECORD_CARD_REVIEW_JOB: Final = "record_card_review"
"""`retention.jobs.record_card_review`, by name: `workspace` may not import the block beside it."""


class CardPassageRequest(BaseModel):
    """Words selected in one of the student's own files, looked for in it before they are kept
    (`library.find_in_file`): `passage_not_in_file` where they are not on that page."""

    model_config = ConfigDict(extra="forbid")

    kind: library.FileKind
    id: uuid.UUID
    page: int = Field(ge=1, le=MAX_PAGE)
    text: str = Field(min_length=1, max_length=library.MAX_PASSAGE_CHARACTERS)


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

    explanation: str | None = Field(
        default=None, min_length=1, max_length=card_generation.MAX_CARD_TEXT_CHARACTERS
    )
    """Why the answer is right, shown once the card is answered."""

    passage: CardPassageRequest | None = None
    """The words of one of the student's own files the card was made from, or null."""


class CardScheduleResponse(BaseModel):
    """Where one card stands in its schedule (§16.3): what is known, nothing predicted."""

    model_config = ConfigDict(frozen=True)

    state: Literal["new", "learning", "review", "relearning"]
    """`new` for a card never reviewed since scheduling began."""
    due_at: datetime | None = None
    last_reviewed_at: datetime | None = None
    reps: int = 0
    lapses: int = 0


class CardFileResponse(BaseModel):
    """One of the student's own files, by the door it came in through (`library.FileRef`)."""

    model_config = ConfigDict(frozen=True)

    kind: library.FileKind
    id: uuid.UUID


class CardEvidenceResponse(BaseModel):
    """Where a card's answer is written."""

    model_config = ConfigDict(frozen=True)

    quote: str
    """The material's own words, found in it when the card was made."""
    page: int | None = None
    title: str | None = None
    """What the words are from, as it was titled then."""
    file: CardFileResponse | None = None
    """The file to open at `page`, where it is one of the student's own they can open now."""
    source_retracted: bool = False
    """Whether the words are from a paper known at this read to have been retracted, or from a file
    headed by one (§32.166, §32.167). False says nothing about the source."""


class CardResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: CardKind
    prompt: str
    answer: str
    choices: list[str] | None = None
    explanation: str | None = None
    """Why the answer is right, or null."""
    evidence: CardEvidenceResponse | None = None
    """Where the answer is written, or null where nothing showed it."""
    due: bool = False
    """Whether the schedule says the card is due now. A new card is not due: it has no
    schedule yet."""
    schedule: CardScheduleResponse = CardScheduleResponse(state="new")


def _card_response(
    card: Card,
    schedule: CardSchedule | None,
    files: Mapping[uuid.UUID, library.OwnFile],
    retracted: Collection[uuid.UUID],
    *,
    now: datetime,
) -> CardResponse:
    file = files.get(card.source_document_id) if card.source_document_id is not None else None
    return CardResponse(
        id=card.id,
        kind=card.kind,
        prompt=card.prompt,
        answer=card.answer,
        choices=card.choices,
        explanation=card.explanation,
        evidence=(
            None
            if card.source_quote is None
            else CardEvidenceResponse(
                quote=card.source_quote,
                page=card.source_page,
                title=card.source_title,
                file=None if file is None else CardFileResponse(kind=file.kind, id=file.id),
                source_retracted=card.source_document_id in retracted,
            )
        ),
        due=schedule is not None and schedule.due_at <= now,
        schedule=(
            CardScheduleResponse(state="new")
            if schedule is None
            else CardScheduleResponse(
                state=schedule.state.value,
                due_at=schedule.due_at,
                last_reviewed_at=schedule.last_reviewed_at,
                reps=schedule.reps,
                lapses=schedule.lapses,
            )
        ),
    )


async def _card_responses(
    session: AsyncSession,
    viewer_id: uuid.UUID,
    rows: Sequence[tuple[Card, CardSchedule | None]],
    *,
    now: datetime,
) -> list[CardResponse]:
    """Each card with its schedule, the file its words are in and whether that is, or is headed by,
    a retracted paper, read once for all."""
    sources = {card.source_document_id for card, _ in rows if card.source_document_id is not None}
    files = await library.openable_files(session, viewer_id, sources)
    retracted = await retraction.known(session, sources)
    return [_card_response(card, schedule, files, retracted, now=now) for card, schedule in rows]


async def _new_card(
    session: AsyncSession, viewer_id: uuid.UUID, entry: CardRequest
) -> cards.NewCard:
    """A card as the student sent it, with the words it was made from found in their file."""
    evidence = None
    if entry.passage is not None:
        file = await library.own_file(session, viewer_id, entry.passage.kind, entry.passage.id)
        library.require_page(file, entry.passage.page)
        found = await library.find_in_file(session, file.id, entry.passage.page, entry.passage.text)
        if found is None:
            raise errors.passage_not_in_file()
        document = await session.get(CorpusDocument, file.id)
        chunk = await session.get(CorpusChunk, found.chunk_id)
        evidence = Evidence(
            quote=found.text,
            page=chunk.page if chunk is not None else None,
            title=document.title if document is not None else None,
            document_id=file.id,
        )
    return cards.NewCard(
        kind=entry.kind,
        prompt=entry.prompt,
        answer=entry.answer,
        choices=entry.choices,
        explanation=entry.explanation,
        evidence=evidence,
    )


class CardSetSourceResponse(BaseModel):
    """What a generated set was made from."""

    model_config = ConfigDict(frozen=True)

    kind: CardSetSourceKind
    id: uuid.UUID
    thread_id: uuid.UUID | None = None
    """The answer's thread for a `message` source, and the conversation itself for a `thread` one;
    null otherwise."""
    first_page: int | None = None
    last_page: int | None = None
    """The pages the student chose to make the set from, both ends included, or null for all of
    the source."""
    source_retracted: bool = False
    """Whether the paper a `library_item` source is, is headed by or was taken from is known at this
    read to have been retracted (§32.166, §32.167). False says nothing about the source."""


class CardSetResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    title: str
    kind: CardSetKind
    created_by: CardSetCreator
    skills: tuple[str, ...] = ()
    """The skills a generated set followed, by identifier (§15.6)."""

    created_at: datetime
    course_id: uuid.UUID | None = None
    """The catalogue course the set is filed under, or null."""
    card_count: int = 0
    due_count: int = 0
    """Cards whose schedule says they are due now."""
    new_count: int = 0
    """Cards never reviewed since scheduling began."""
    next_due_at: datetime | None = None
    """The soonest due date among the scheduled cards — already past when some are due — or
    null when none is scheduled."""
    last_reviewed_at: datetime | None = None
    source: CardSetSourceResponse | None = None
    """What the set was generated from, or null for one written by hand or by an agent task."""


async def _set_responses(
    session: AsyncSession, card_sets: Sequence[CardSet]
) -> list[CardSetResponse]:
    """Each set with its schedule status, read in one grouped query for the whole page."""
    now = datetime.now(UTC)
    found = await cards.statuses(session, [card_set.id for card_set in card_sets], now=now)
    retracted = await retraction.known(
        session,
        {
            card_set.source_id
            for card_set in card_sets
            if card_set.source_kind is CardSetSourceKind.LIBRARY_ITEM
            and card_set.source_id is not None
        },
    )
    responses = []
    for card_set in card_sets:
        status_of = found.get(card_set.id, cards.SetStatus())
        responses.append(
            CardSetResponse(
                id=card_set.id,
                title=card_set.title,
                kind=card_set.kind,
                created_by=card_set.created_by,
                skills=tuple(card_set.skills),
                created_at=card_set.created_at,
                course_id=card_set.course_id,
                card_count=status_of.card_count,
                due_count=status_of.due_count,
                new_count=status_of.new_count,
                next_due_at=status_of.next_due_at,
                last_reviewed_at=status_of.last_reviewed_at,
                source=(
                    None
                    if card_set.source_kind is None or card_set.source_id is None
                    else CardSetSourceResponse(
                        kind=card_set.source_kind,
                        id=card_set.source_id,
                        thread_id=(
                            card_set.source_id
                            if card_set.source_kind is CardSetSourceKind.THREAD
                            else card_set.source_thread_id
                        ),
                        first_page=card_set.source_first_page,
                        last_page=card_set.source_last_page,
                        source_retracted=card_set.source_id in retracted,
                    )
                ),
            )
        )
    return responses


async def _set_response(session: AsyncSession, card_set: CardSet) -> CardSetResponse:
    return (await _set_responses(session, [card_set]))[0]


SourceKind = Literal["document", "library_item", "message"]

SetTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
"""What a set is called: trimmed, so one of nothing but spaces is refused."""


class CreateCardSetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: SetTitle
    kind: CardSetKind
    cards: list[CardRequest] = Field(min_length=1, max_length=cards.MAX_SET_CARDS)
    course_id: uuid.UUID | None = None
    """The catalogue course to file the set under, or null."""


@router.post("/card-sets", status_code=status.HTTP_201_CREATED, summary="Create a card set")
async def create_card_set(
    request: Request,
    principal: PrincipalDep,
    body: CreateCardSetRequest,
    idempotency_key: IdempotencyKey = None,
) -> CardSetResponse:
    """Write a set by hand (§16.3).

    **`Idempotency-Key` makes a retry the same set.** A repeat under a key that already named a
    set returns that set rather than making a second — whether the first request has finished or
    is racing this one, which the unique key resolves (`cards.create_set`).
    """
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            await catalogue.known_course(session, body.course_id, principal.user)
            card_set = await cards.by_idempotency_key(session, principal.user_id, idempotency_key)
            if card_set is None:
                try:
                    card_set = await cards.create_set(
                        session,
                        principal.user_id,
                        title=body.title,
                        kind=body.kind,
                        created_by=CardSetCreator.USER,
                        cards=[
                            await _new_card(session, principal.user_id, entry)
                            for entry in body.cards
                        ],
                        idempotency_key=idempotency_key,
                        course_id=body.course_id,
                    )
                except cards.DuplicateSetError as lost:
                    card_set = lost.existing
            response = await _set_response(session, card_set)
    except cards.CardShapeError as error:
        raise errors.invalid_scope(str(error)) from error
    return response


def _pages(source: str, first: int | None, last: int | None) -> Pages | None:
    """The pages asked for, or a refusal where they are not a range of a file's."""
    if first is None and last is None:
        return None
    if first is None or last is None or first > last:
        raise errors.invalid_scope("`page_from` and `page_to` name a range together, in order.")
    if source != "library_item":
        raise errors.invalid_scope("only a Library item has pages to choose from.")
    return Pages(first, last)


def _require_pages(item: LibraryItem, pages: Pages | None) -> None:
    """`pages` are pages of `item`, where how many it has is known."""
    if pages is not None and item.page_count is not None and pages.last > item.page_count:
        raise errors.invalid_scope(
            f"page {pages.last} is beyond the item's {item.page_count} pages",
            code="page_out_of_range",
        )


class GenerateCardsRequest(BaseModel):
    """What to generate cards from, and what sort of set to make (§16.3)."""

    model_config = ConfigDict(extra="forbid")

    source: SourceKind
    """Where the material comes from.

    A Writer document or a Library item — the two things in the workspace that hold the
    student's own text — or one answer in a conversation they can read. A bookmarked item's
    source text is resolved to the document it points at and read through §10.3.1's licence gate
    and §32.21's tenant filter (`card_generation.library_item_material`), so a generation cannot
    quote what a turn could not ground on. An answer is read through the conversation's own read
    rule (`card_generation.message_text`)."""

    source_id: uuid.UUID
    kind: CardSetKind
    count: int = Field(default=10, ge=1, le=card_generation.MAX_CARDS)
    title: SetTitle | None = None

    skills: SkillChoice = ()
    """Eulen's skills for this set, by identifier, at most one per category (§15.6). Eulen may
    add one for a category left free from what the set's `title` asks for."""

    course_id: uuid.UUID | None = None
    """The catalogue course to file the set under, or null."""

    page_from: int | None = Field(default=None, ge=1, le=MAX_PAGE)
    page_to: int | None = Field(default=None, ge=1, le=MAX_PAGE)
    """The pages of a Library item to make the set from, both ends included, or null for all of
    it. Counted from the file's first page, as the reader counts them."""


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
    idempotency_key: IdempotencyKey = None,
) -> CardSetResponse:
    """Generate flashcards or a quiz from the student's own material (§16.3).

    One model call, held and charged like every other (§18.5), and a set tagged
    `created_by=generated` because a platform capability produced it rather than the student
    typing it or an agent task running. It follows the skills the request names, and any Eulen
    picks from the student's own title for a category they left free (§15.6).

    **A set belongs to its source's course** unless the request says otherwise: made from a
    Library item, or an answer in the student's own conversation, it is filed where that is.
    `course_id` names another, and `null` files it under none.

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
    pages = _pages(body.source, body.page_from, body.page_to)
    try:
        async with _claimed(runtime, principal.user_id, idempotency_key) as held:
            if not held:
                # Someone else holds this key, so nothing is spent here. The set first, in case
                # they finished between our claim attempt and this read.
                async with runtime.database.session() as session:
                    existing = await cards.by_idempotency_key(
                        session, principal.user_id, idempotency_key
                    )
                    if existing is not None:
                        return await _set_response(session, existing)
                raise errors.too_many_actions()

            async with runtime.database.session() as session:
                existing = await cards.by_idempotency_key(
                    session, principal.user_id, idempotency_key
                )
                if existing is not None:
                    return await _set_response(session, existing)
                await catalogue.known_course(session, body.course_id, principal.user)
                title = body.title
                filed_under: uuid.UUID | None = None
                if body.source == "document":
                    document = await writer.get_document(session, principal.user_id, body.source_id)
                    material = card_generation.document_material(
                        document, diagram_max_characters=runtime.diagram_max_characters
                    )
                    title = title or document.title
                    source = cards.Source(kind=CardSetSourceKind.DOCUMENT, id=document.id)
                elif body.source == "library_item":
                    item = await library.get_item(session, principal.user_id, body.source_id)
                    # A bookmark names the document it points at; every other kind owns its own
                    # (§16.1). The same resolution §10.6's scope makes.
                    _require_pages(item, pages)
                    material = await card_generation.library_item_material(
                        session,
                        principal.user_id,
                        item.bookmarked_document_id or item.id,
                        title=item.title,
                        pages=pages,
                    )
                    title = title or item.title
                    filed_under = library.sole_course(item)
                    source = cards.Source(
                        kind=CardSetSourceKind.LIBRARY_ITEM, id=item.id, pages=pages
                    )
                else:
                    text, thread = await card_generation.message_text(
                        session,
                        principal.user_id,
                        body.source_id,
                        entitled=principal.entitlements.capabilities.study_group_membership,
                    )
                    material = whole(text)
                    title = title or thread.title
                    if thread.user_id == principal.user_id and thread.shared_thread_id is None:
                        filed_under = thread.course_id
                    source = cards.Source(
                        kind=CardSetSourceKind.MESSAGE, id=body.source_id, thread_id=thread.id
                    )
                audience = await audience_of(session, principal.user)
            card_set = await card_generation.generate(
                runtime.database,
                metered=runtime.metered,
                subscription=principal.entitlements.subscription,
                owner_user_id=principal.user_id,
                material=material,
                title=title or "Study set",
                kind=body.kind,
                count=body.count,
                language=principal.user.preferred_language,
                audience=audience,
                idempotency_key=idempotency_key,
                skills=chosen,
                request_text=body.title,
                course_id=body.course_id
                if "course_id" in body.model_fields_set
                else filed_under
                if catalogue.open_to(principal.user)
                else None,
                origin=source,
            )
            async with runtime.database.session() as session:
                return await _set_response(session, card_set)
    except card_generation.GenerationRefusedError as error:
        raise errors.invalid_scope(error.reason) from error


class SubmittedCard(BaseModel):
    """One card's verdict in a review (§16.3).

    Which field applies is the card's kind, not the client's choice: `answer` for a quiz card
    the server grades, `correct` for a flashcard the student reports on — and, beside `answer`,
    for a short-answer card the student says they had right, recorded as `self_graded`. Sending
    a field the card does not take is refused rather than ignored.
    """

    model_config = ConfigDict(extra="forbid")

    card_id: uuid.UUID
    answer: str | None = Field(default=None, max_length=2_000)
    correct: bool | None = None
    confident: bool | None = None
    """`false` marks a right answer as a guess, which brings the card back sooner."""


def _submitted(results: Sequence[SubmittedCard]) -> dict[uuid.UUID, cards.Submitted]:
    """The review's verdicts by card, in the order sent, or a refusal for a card sent twice."""
    submitted = {
        entry.card_id: cards.Submitted(
            answer=entry.answer, correct=entry.correct, confident=entry.confident
        )
        for entry in results
    }
    if len(submitted) != len(results):
        raise errors.invalid_scope("the review answers the same card more than once.")
    return submitted


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    results: list[SubmittedCard] = Field(min_length=1, max_length=500)
    retake_of: uuid.UUID | None = None
    """The prior attempt to retake, or null to answer the whole set.

    A retake covers exactly that attempt's stored incorrect cards — the ones marked wrong,
    whatever their kind — and `results` must answer every one of them and nothing else. The
    earlier attempt is left as it was."""

    scope: Literal["set", "cards"] = "set"
    """`set` answers the whole set (or, with `retake_of`, one attempt's misses); `cards` answers
    any of the set's cards, each once — a review of the due ones, or the answered part of a
    session left early. `cards` cannot be combined with `retake_of`."""


class CardAttemptResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    card_id: uuid.UUID
    answer: str | None = None
    correct: bool
    confident: bool | None = None
    self_graded: bool = False
    """Whether `correct` is the student's own verdict on a short-answer card rather than
    Eulen's comparison."""


class AttemptResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    card_set_id: uuid.UUID
    score: int
    total: int
    scope: CardAttemptScope | Literal["unknown"]
    """What the attempt reviewed (`AttemptSummary.scope`), or `unknown` for a scope this release
    does not know (an attempt a later release recorded, read after a rollback)."""

    unknown_scope: str | None
    """The stored scope exactly as it is, when `scope` is `unknown`; null otherwise."""

    retake_of: uuid.UUID | None = None
    created_at: datetime
    results: tuple[CardAttemptResponse, ...] = ()


class AttemptSummary(BaseModel):
    """One line of a set's attempt history — the score, without its per-card detail.

    `scope` is what makes a line's `total` readable on its own: a `2` out of `2` is a full pass
    through a two-card set for `set`, a retake of two missed cards for `retake` (`retake_of`
    names which), and two chosen cards for `cards`.
    """

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    score: int
    total: int
    scope: CardAttemptScope | Literal["unknown"]
    """Or `unknown` for a scope this release does not know, as `AttemptResponse.scope` is."""

    unknown_scope: str | None
    """The stored scope exactly as it is, when `scope` is `unknown`; null otherwise."""

    retake_of: uuid.UUID | None = None
    created_at: datetime


def _attempt_summary(attempt: CardSetAttempt) -> AttemptSummary:
    return AttemptSummary(
        id=attempt.id,
        score=attempt.score,
        total=attempt.total,
        scope=shown(attempt.scope),
        unknown_scope=unknown_label(attempt.scope),
        retake_of=attempt.retake_of_attempt_id,
        created_at=attempt.created_at,
    )


def _attempt_response(attempt: CardSetAttempt, results: Sequence[CardAttempt]) -> AttemptResponse:
    return AttemptResponse(
        id=attempt.id,
        card_set_id=attempt.card_set_id,
        score=attempt.score,
        total=attempt.total,
        scope=shown(attempt.scope),
        unknown_scope=unknown_label(attempt.scope),
        retake_of=attempt.retake_of_attempt_id,
        created_at=attempt.created_at,
        results=tuple(
            CardAttemptResponse(
                card_id=row.card_id,
                answer=row.answer,
                correct=row.correct,
                confident=row.confident,
                self_graded=row.self_graded,
            )
            for row in results
        ),
    )


async def _count_towards_streak(
    runtime: WorkspaceRuntime, user_id: uuid.UUID, attempt: CardSetAttempt
) -> None:
    """Have the saved review counted as study on its day (§17.2, §32.135), off the request.

    By job name, because `retention` owns the streak and this block may not import it. The review
    is already saved, so an unreachable queue is logged and not an error; the next review that
    day counts the whole day, this one included."""
    if runtime.queue is None or runtime.queue_of is None:
        logger.warning("No job queue is reachable; the review is not counted towards the streak")
        return
    try:
        await runtime.queue.enqueue_job(
            RECORD_CARD_REVIEW_JOB,
            str(user_id),
            attempt.created_at.isoformat(),
            _queue_name=runtime.queue_of(RECORD_CARD_REVIEW_JOB),
        )
    except BROKER_UNAVAILABLE:
        logger.warning("The review could not be counted towards the streak", exc_info=True)


@router.post(
    "/card-sets/{card_set_id}/attempts",
    status_code=status.HTTP_201_CREATED,
    summary="Review a card set",
)
async def review_card_set(
    request: Request,
    principal: PrincipalDep,
    card_set_id: uuid.UUID,
    body: ReviewRequest,
    idempotency_key: IdempotencyKey = None,
) -> AttemptResponse:
    """Grade one pass through a set, keep the result, and schedule its cards (§16.3).

    **Every card the attempt covers, or none**: a `score` out of `total` is only a fact when
    the whole scope was answered, so a partial review is refused rather than stored. A quiz
    card is graded against the answer the set holds; a flashcard is flip/reveal, so the
    student's own `correct` is what is recorded.

    **`retake_of` narrows the scope to one attempt's missed cards**, and **`scope: cards`** to
    the cards sent; the answers are still graded here, the earlier attempts are still left as
    they were, and the new attempt's `score` is out of a `total` that is the scope's size. Each
    card covered is reviewed once in its schedule (`card_scheduling`).

    **`Idempotency-Key` makes a retry the same attempt**: the stored one is returned with its
    results, and no card is scheduled twice.
    """
    runtime = runtime_of(request)
    submitted = _submitted(body.results)
    try:
        async with runtime.database.session() as session:
            attempt, results = await cards.record_attempt(
                session,
                principal.user_id,
                card_set_id,
                submitted,
                retake_of=body.retake_of,
                chosen_cards=body.scope == "cards",
                idempotency_key=idempotency_key,
            )
            session.expunge_all()
    except cards.AttemptError as error:
        raise errors.invalid_scope(str(error)) from error
    await _count_towards_streak(runtime, principal.user_id, attempt)
    return _attempt_response(attempt, results)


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
    return [_attempt_summary(attempt) for attempt in attempts]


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
    return _attempt_response(attempt, results)


@router.get("/card-sets", summary="List card sets")
async def list_card_sets(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    limit: pagination.Limit = pagination.DEFAULT_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
    source_kind: CardSetSourceKind | None = None,
    source_id: uuid.UUID | None = None,
    course_id: uuid.UUID | None = None,
    query: Annotated[str | None, Query(max_length=MAX_QUERY_CHARACTERS)] = None,
) -> list[CardSetResponse]:
    """A page of card sets, newest first — every set, or with `source_kind` and `source_id`
    together, only those generated from that one source; `course_id` keeps those filed under that
    course, and `query` those holding it in their title or in a card. The next page, if
    there is one, is announced on the `Link` and `X-Next-Cursor` headers
    (`services/pagination.py`)."""
    if (source_kind is None) != (source_id is None):
        raise errors.invalid_scope("`source_kind` and `source_id` filter together, or not at all.")
    position = pagination.parse(cursor)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        page = await cards.list_sets(
            session,
            principal.user_id,
            limit=limit,
            cursor=position,
            source=None if source_kind is None or source_id is None else (source_kind, source_id),
            course_id=course_id,
            query=query,
        )
        responses = await _set_responses(session, page.items)
    pagination.announce(request, response, page.next)
    return responses


@router.get("/card-sets/{card_set_id}", summary="One card set")
async def read_card_set(
    request: Request, principal: PrincipalDep, card_set_id: uuid.UUID
) -> CardSetResponse:
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        card_set = await cards.get_set(session, principal.user_id, card_set_id)
        return await _set_response(session, card_set)


@router.get("/card-sets/{card_set_id}/cards", summary="Review one card set")
async def list_cards_route(
    request: Request,
    principal: PrincipalDep,
    card_set_id: uuid.UUID,
    due: bool = False,
) -> list[CardResponse]:
    """A set's cards in order, each with its schedule — or, with `due=true`, only the cards due
    now, soonest first."""
    runtime = runtime_of(request)
    now = datetime.now(UTC)
    async with runtime.database.session() as session:
        rows = await cards.scheduled_cards(
            session, principal.user_id, card_set_id, due_only=due, now=now
        )
        return await _card_responses(session, principal.user_id, rows, now=now)


@router.post(
    "/card-sets/{card_set_id}/cards",
    status_code=status.HTTP_201_CREATED,
    summary="Add a card to a set",
)
async def add_card(
    request: Request,
    principal: PrincipalDep,
    card_set_id: uuid.UUID,
    body: CardRequest,
    idempotency_key: IdempotencyKey = None,
) -> CardResponse:
    """Add one card at the end of a set, up to `cards.MAX_SET_CARDS`. `Idempotency-Key` makes a
    retry the same card."""
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            # Before the passage is looked for: its file may have been removed since.
            if idempotency_key:
                added = await cards.added_card(
                    session, principal.user_id, card_set_id, idempotency_key
                )
                if added is not None:
                    return await _one_card(session, principal.user_id, added)
            card = await cards.add_card(
                session,
                principal.user_id,
                card_set_id,
                await _new_card(session, principal.user_id, body),
                idempotency_key=idempotency_key,
            )
            return await _one_card(session, principal.user_id, card)
    except cards.CardShapeError as error:
        raise errors.invalid_scope(str(error)) from error


async def _one_card(session: AsyncSession, viewer_id: uuid.UUID, card: Card) -> CardResponse:
    schedule = await session.get(CardSchedule, card.id)
    [response] = await _card_responses(
        session, viewer_id, [(card, schedule)], now=datetime.now(UTC)
    )
    return response


class CardEdit(BaseModel):
    """What a card says, whole. Its kind, its schedule and where it came from are not edited."""

    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, max_length=card_generation.MAX_CARD_TEXT_CHARACTERS)
    answer: str = Field(min_length=1, max_length=card_generation.MAX_CARD_TEXT_CHARACTERS)
    choices: list[card_generation.ChoiceText] | None = Field(
        default=None, max_length=card_generation.MAX_CHOICES
    )
    explanation: str | None = Field(
        default=None, min_length=1, max_length=card_generation.MAX_CARD_TEXT_CHARACTERS
    )


@router.put("/card-sets/{card_set_id}/cards/{card_id}", summary="Edit a card")
async def edit_card(
    request: Request,
    principal: PrincipalDep,
    card_set_id: uuid.UUID,
    card_id: uuid.UUID,
    body: CardEdit,
) -> CardResponse:
    """Replace what one card says. Past reviews keep the verdicts they gave (`workspace/cards`)."""
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            card = await cards.edit_card(
                session,
                principal.user_id,
                card_set_id,
                card_id,
                prompt=body.prompt,
                answer=body.answer,
                choices=body.choices,
                explanation=body.explanation,
            )
            return await _one_card(session, principal.user_id, card)
    except cards.CardShapeError as error:
        raise errors.invalid_scope(str(error)) from error


@router.delete(
    "/card-sets/{card_set_id}/cards/{card_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Take a card out of a set",
)
async def remove_card(
    request: Request, principal: PrincipalDep, card_set_id: uuid.UUID, card_id: uuid.UUID
) -> None:
    """Delete one card, its schedule and the answers given to it. The last card of a set is
    refused: that is deleting the set."""
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            await cards.remove_card(session, principal.user_id, card_set_id, card_id)
    except cards.CardShapeError as error:
        raise errors.invalid_scope(str(error)) from error


class CheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str = Field(min_length=1, max_length=2_000)


class CheckResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    correct: bool
    expected: str
    """The card's own answer, to show beside the student's."""


@router.post("/card-sets/{card_set_id}/cards/{card_id}/check", summary="Check one answer")
async def check_card_answer(
    request: Request,
    principal: PrincipalDep,
    card_set_id: uuid.UUID,
    card_id: uuid.UUID,
    body: CheckRequest,
) -> CheckResponse:
    """Whether one quiz answer is right, by the same rule an attempt is graded by — recording
    nothing (§16.3). What lets a session show its feedback the moment the student answers,
    while what counts as right stays decided here. A flashcard has nothing to check."""
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            correct, expected = await cards.check(
                session, principal.user_id, card_set_id, card_id, body.answer
            )
    except cards.AttemptError as error:
        raise errors.invalid_scope(str(error)) from error
    return CheckResponse(correct=correct, expected=expected)


MAX_DUE_QUEUE: Final = 200
"""The most cards one review queue returns, due or missed. A session longer than this is saved and
the queue read again; the total says how many remain."""


class DueCardResponse(BaseModel):
    """One card of a review across sets, with the set it comes from."""

    model_config = ConfigDict(frozen=True)

    card_set_id: uuid.UUID
    card_set_title: str
    card_set_kind: CardSetKind
    card: CardResponse


class DueQueueResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    cards: tuple[DueCardResponse, ...]
    total_due: int
    """How many cards are due across every set, however many this page holds."""

    total_new: int
    """How many cards in the same sets the student has never studied: the sum of their
    `new_count`. A new card is not due, so it is never among `cards`."""


@router.get("/card-reviews/due", summary="Due cards across every set")
async def due_cards(
    request: Request,
    principal: PrincipalDep,
    limit: Annotated[int, Query(ge=1, le=MAX_DUE_QUEUE)] = 50,
    course_id: uuid.UUID | None = None,
) -> DueQueueResponse:
    """The cards due now across all of the student's sets — or the sets filed under `course_id` —
    interleaved so consecutive cards come from different sets where there is a choice
    (`cards.due_queue`), soonest due first, with the total due among them and the number of cards
    never studied."""
    runtime = runtime_of(request)
    now = datetime.now(UTC)
    async with runtime.database.session() as session:
        queue, total = await cards.due_queue(
            session, principal.user_id, limit=limit, now=now, course_id=course_id
        )
        new = await cards.new_total(session, principal.user_id, course_id=course_id)
        entries = await _queue_responses(session, principal.user_id, queue, now=now)
    return DueQueueResponse(cards=entries, total_due=total, total_new=new)


async def _queue_responses(
    session: AsyncSession,
    viewer_id: uuid.UUID,
    queue: Sequence[cards.DueCard | cards.QueuedCard],
    *,
    now: datetime,
) -> tuple[DueCardResponse, ...]:
    responses = await _card_responses(
        session, viewer_id, [(entry.card, entry.schedule) for entry in queue], now=now
    )
    return tuple(
        DueCardResponse(
            card_set_id=entry.card_set.id,
            card_set_title=entry.card_set.title,
            card_set_kind=entry.card_set.kind,
            card=response,
        )
        for entry, response in zip(queue, responses, strict=True)
    )


class MissedCardResponse(DueCardResponse):
    """A card last answered wrong, with what the student's own attempts say of it."""

    last_answer: str | None
    """What they answered then, or null for a flashcard, which they mark themselves. A client shows
    it once the card is answered again: before that it gives away one wrong option."""
    answered_at: datetime
    times_missed: int
    """How many times they have answered it wrong in all."""


class MissedCardsResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    cards: tuple[MissedCardResponse, ...]
    total: int
    """How many cards were last answered wrong, however many this page holds."""


async def _own_conversation(
    session: AsyncSession, principal: Principal, thread_id: uuid.UUID
) -> tuple[Thread, list[Message]]:
    """A private conversation of the student's own, and its messages as they read them. A shared one
    does not exist here: its answers are several people's."""
    thread = await chat_service.thread_for_participant(session, thread_id, principal.user_id)
    if thread is None or thread.user_id != principal.user_id or thread.shared_thread_id is not None:
        raise errors.not_found()
    path = await chat_service.active_path(session, thread_id)
    return thread, [message for message in path if message.content.strip()]


class ProposedMissResponse(BaseModel):
    """One thing the student could not answer or explain in a conversation, for them to check."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["question", "concept"]
    prompt: str
    answer: str
    said: str
    """What they wrote, in their own words."""

    card_id: uuid.UUID | None = None
    """The card they already have for it, or null for one not saved before."""

    times_missed: int = 0
    """How often they had missed it before this conversation."""


class ConversationReviewResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    missed: tuple[ProposedMissResponse, ...]
    reviewed_through: uuid.UUID | None = None
    """The last message read, to send back with what is saved; null where there was nothing new."""

    complete: bool = True
    """Whether all that is new was read. A very long conversation is read from its newest part."""


@router.post(
    "/threads/{thread_id}/missed/review", summary="Find what a conversation shows is not known yet"
)
async def review_conversation(
    request: Request, principal: ConsumingPrincipalDep, thread_id: uuid.UUID
) -> ConversationReviewResponse:
    """Read what is new in one of the student's private conversations, and propose the questions
    they missed and the concepts they could not explain (§32.138). Saves nothing. One model call,
    charged as making cards is; none where they answered nothing since the last saved review."""
    runtime = runtime_of(request)
    async with _claimed(runtime, principal.user_id, f"conversation-review:{thread_id}") as held:
        if not held:
            raise errors.too_many_actions()
        async with runtime.database.session() as session:
            thread, messages = await _own_conversation(session, principal, thread_id)
            done = await cards.reviewed_messages(
                session, principal.user_id, [message.id for message in messages]
            )
            last = max((n for n, message in enumerate(messages) if message.id in done), default=-1)
            # The message a saved review ended at is read again where it is Eulen's, because it may
            # hold the question the student has answered since.
            start = last if last >= 0 and messages[last].role is MessageRole.ASSISTANT else last + 1
            read = conversation_review.excerpt(messages[start:])
            if not conversation_review.answered(read.messages):
                return ConversationReviewResponse(missed=())
            known = await cards.known_misses(
                session,
                principal.user_id,
                thread_id=thread.id,
                course_id=thread.course_id,
                limit=conversation_review.KNOWN_LIMIT,
            )
        found = await conversation_review.review(
            runtime.metered,
            principal.entitlements.subscription,
            read.messages,
            known,
            language=principal.user.preferred_language,
        )
    return ConversationReviewResponse(
        missed=tuple(
            ProposedMissResponse(
                kind=entry.kind,
                prompt=entry.prompt,
                answer=entry.answer,
                said=entry.said,
                card_id=entry.known.card_id if entry.known is not None else None,
                times_missed=entry.known.times_missed if entry.known is not None else 0,
            )
            for entry in found
        ),
        reviewed_through=read.messages[-1].id,
        complete=read.complete,
    )


class MissedRequest(BaseModel):
    """One mistake the student agreed to keep: `card_id` for a card they have, or the `prompt` and
    `answer` of a new one, as they left them."""

    model_config = ConfigDict(extra="forbid")

    said: str = Field(min_length=1, max_length=card_generation.MAX_CARD_TEXT_CHARACTERS)
    card_id: uuid.UUID | None = None
    prompt: str | None = Field(
        default=None, min_length=1, max_length=card_generation.MAX_CARD_TEXT_CHARACTERS
    )
    answer: str | None = Field(
        default=None, min_length=1, max_length=card_generation.MAX_CARD_TEXT_CHARACTERS
    )

    @model_validator(mode="after")
    def _one_card(self) -> MissedRequest:
        new = self.prompt is not None and self.answer is not None
        named = self.prompt is not None or self.answer is not None
        if (self.card_id is None and not new) or (self.card_id is not None and named):
            raise ValueError("send `card_id`, or `prompt` and `answer`")
        return self


class SaveMissedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewed_through: uuid.UUID
    missed: list[MissedRequest] = Field(min_length=1, max_length=conversation_review.MAX_FOUND)


class SavedMissedResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    card_set: CardSetResponse | None = None
    """The conversation's set, or null where every mistake was a card of another set."""


@router.post(
    "/threads/{thread_id}/missed", summary="Keep what a conversation showed is not known yet"
)
async def save_conversation_missed(
    request: Request, principal: PrincipalDep, thread_id: uuid.UUID, body: SaveMissedRequest
) -> SavedMissedResponse:
    """Save the mistakes the student agreed with as flashcards answered wrong once
    (`cards.save_missed`). Nothing is spent, and sending the same review again changes nothing."""
    runtime = runtime_of(request)
    try:
        async with runtime.database.session() as session:
            thread, messages = await _own_conversation(session, principal, thread_id)
            if body.reviewed_through not in {message.id for message in messages}:
                raise errors.not_found()
            card_set = await cards.save_missed(
                session,
                principal.user_id,
                [
                    cards.MissedInConversation(
                        said=entry.said,
                        card_id=entry.card_id,
                        prompt=entry.prompt or "",
                        answer=entry.answer or "",
                    )
                    for entry in body.missed
                ],
                thread_id=thread.id,
                through=body.reviewed_through,
                title=thread.title or "Study set",
                course_id=thread.course_id if catalogue.open_to(principal.user) else None,
            )
            return SavedMissedResponse(
                card_set=await _set_response(session, card_set) if card_set is not None else None
            )
    except (cards.CardShapeError, cards.AttemptError) as error:
        raise errors.invalid_scope(str(error)) from error


@router.get("/card-reviews/missed", summary="Cards last answered wrong, across every set")
async def missed_cards(
    request: Request,
    principal: PrincipalDep,
    limit: Annotated[int, Query(ge=1, le=MAX_DUE_QUEUE)] = 50,
    course_id: uuid.UUID | None = None,
) -> MissedCardsResponse:
    """The cards the student got wrong the last time they answered them (`cards.missed_cards`),
    most recent first, across every set or the sets filed under `course_id`. Saved like any
    review across sets (`POST /v1/card-reviews`); a card answered right leaves the list."""
    runtime = runtime_of(request)
    now = datetime.now(UTC)
    async with runtime.database.session() as session:
        queue, total = await cards.missed_cards(
            session, principal.user_id, limit=limit, course_id=course_id
        )
        entries = await _queue_responses(session, principal.user_id, queue, now=now)
    return MissedCardsResponse(
        cards=tuple(
            MissedCardResponse(
                **dict(response),
                last_answer=entry.last_answer,
                answered_at=entry.answered_at,
                times_missed=entry.times_missed,
            )
            for entry, response in zip(queue, entries, strict=True)
        ),
        total=total,
    )


class StudySessionResponse(BaseModel):
    """What to study in the next few minutes (`study_session.compose`)."""

    model_config = ConfigDict(frozen=True)

    cards: tuple[DueCardResponse, ...]
    """In the order to go through, each card once."""

    for_exams: int
    due: int
    missed: int
    """How many of `cards` are for an exam in the next two weeks, are due, and were last answered
    wrong. A card that is more than one of these is counted under the first."""

    reading: ReadingPlaceResponse | None
    """Where to read on once the cards are done, or null with no unfinished file."""


@router.get("/card-reviews/session", summary="What to study in the next few minutes")
async def study_session_now(
    request: Request,
    principal: PrincipalDep,
    limit: Annotated[int, Query(ge=1, le=MAX_DUE_QUEUE)] = 50,
) -> StudySessionResponse:
    """One session across every set (§32.143), on every plan: the cards of the exams in the next two
    weeks, then those due, then those last answered wrong, and the page to go on reading from.
    Saved like any review across sets (`POST /v1/card-reviews`)."""
    now = datetime.now(UTC)
    async with runtime_of(request).database.session() as session:
        found = await study_session.compose(session, principal.user, limit=limit, now=now)
        return StudySessionResponse(
            cards=await _queue_responses(session, principal.user_id, found.cards, now=now),
            for_exams=found.for_exams,
            due=found.due,
            missed=found.missed,
            reading=None if found.reading is None else ReadingPlaceResponse.of(found.reading),
        )


class ExamReviewResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    cards: tuple[DueCardResponse, ...]
    coming_due: int
    """Reviewed cards whose next review falls before the exam, however many this page holds."""

    not_started: int
    """Cards of the course's sets never reviewed."""


@router.get("/card-reviews/exam/{exam_id}", summary="The cards to go through before an exam")
async def exam_cards(
    request: Request,
    principal: PrincipalDep,
    exam_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=MAX_DUE_QUEUE)] = 50,
) -> ExamReviewResponse:
    """The cards of the exam's course that come due before it starts, then those never started
    (`cards.exam_queue`), on every plan (§32.130). An exam of no course has no cards."""
    now = datetime.now(UTC)
    async with runtime_of(request).database.session() as session:
        exam = (await exams.get(session, principal.user_id, exam_id)).exam
        if exam.course_id is None:
            return ExamReviewResponse(cards=(), coming_due=0, not_started=0)
        queue = await cards.exam_queue(
            session,
            principal.user_id,
            course_id=exam.course_id,
            before=exams.starts_at(exam),
            limit=limit,
        )
        return ExamReviewResponse(
            cards=await _queue_responses(session, principal.user_id, queue.cards, now=now),
            coming_due=queue.coming_due,
            not_started=queue.not_started,
        )


class CrossSetReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    results: list[SubmittedCard] = Field(min_length=1, max_length=500)


class CrossSetReviewResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    attempts: tuple[AttemptResponse, ...]
    """One `cards`-scoped attempt per set, in the order each set first appears in `results`."""


@router.post(
    "/card-reviews", status_code=status.HTTP_201_CREATED, summary="Save a review across sets"
)
async def review_due_cards(
    request: Request,
    principal: PrincipalDep,
    body: CrossSetReviewRequest,
    idempotency_key: IdempotencyKey = None,
) -> CrossSetReviewResponse:
    """Save a session over cards from several sets: one attempt per set, every one or none
    (§16.3). Graded and scheduled exactly as a review of one set is; a card that is not the
    student's own does not exist here. `Idempotency-Key` makes a retry return the same attempts.
    """
    runtime = runtime_of(request)
    submitted = _submitted(body.results)
    try:
        async with runtime.database.session() as session:
            recorded = await cards.record_reviews(
                session, principal.user_id, submitted, idempotency_key=idempotency_key
            )
            session.expunge_all()
    except cards.AttemptError as error:
        raise errors.invalid_scope(str(error)) from error
    # One saved review, so one instant: every attempt in it was written in one transaction.
    await _count_towards_streak(runtime, principal.user_id, recorded[0][0])
    return CrossSetReviewResponse(
        attempts=tuple(_attempt_response(attempt, results) for attempt, results in recorded)
    )


class CardSetUpdate(BaseModel):
    """`PATCH /v1/card-sets/{id}`: the set's title, and which course it is filed under. A field
    left out is left as it is."""

    model_config = ConfigDict(extra="forbid")

    title: SetTitle = ""
    course_id: uuid.UUID | None = None
    """The catalogue course, or `null` to file it under none."""


@router.patch("/card-sets/{card_set_id}", summary="Rename a card set, or file it under a course")
async def update_card_set(
    request: Request, principal: PrincipalDep, card_set_id: uuid.UUID, body: CardSetUpdate
) -> CardSetResponse:
    if not body.model_fields_set:
        raise errors.invalid_scope("send the `title` or the `course_id` to change.")
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        card_set = await cards.get_set(session, principal.user_id, card_set_id)
        if "title" in body.model_fields_set:
            card_set = await cards.rename_set(session, principal.user_id, card_set_id, body.title)
        if "course_id" in body.model_fields_set:
            await catalogue.known_course(session, body.course_id, principal.user)
            card_set = await cards.update_set(
                session, principal.user_id, card_set_id, course_id=body.course_id
            )
        return await _set_response(session, card_set)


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
