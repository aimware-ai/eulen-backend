"""Flashcards and quizzes: a typed shape per card kind, on a purpose-built review
surface rather than rendered as chat text (§16.3).

**Two surfaces, two verdicts, and the difference is the card's kind.** A flashcard is
flip/reveal: the answer is on the back, so the student is the one who says whether they knew
it, and the server records that self-report and nothing else. A quiz card is checkable: the
answer is a string the server already holds, so it grades the submission itself. §16.3 asks for
exactly those two surfaces, and inventing a third — a semantic grader, a fuzzy match — would be
this module deciding what "correct" means for a student's own question.

**A verdict is computed once, at the attempt, and stored.** A card the student edits later must
not retroactively change a score they have already been shown. The one verdict a student may
give on a quiz card is on a short-answer card, beside their answer, and it is stored as theirs
(`self_graded`) rather than as Eulen's (`verdict`).

**A card can say why its answer is right, and where that is written** (`explanation`, and the
`Evidence` `card_material` found). Both are shown only once the card is answered.

**Every recorded attempt schedules the cards it covered** (`card_scheduling`), in its own
transaction, so what is due is always exactly what the stored attempts imply.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import zip_longest
from typing import Final

from sqlalchemy import ColumnElement, and_, delete, func, literal, not_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.services import pagination
from eulen.workspace import card_scheduling
from eulen.workspace.card_material import Evidence, Pages
from eulen.workspace.csv_safety import neutralise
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
)


class CardShapeError(ValueError):
    """A card's fields do not match what its `kind` requires."""


class DuplicateSetError(RuntimeError):
    """The key already named a set, so this attempt wrote nothing.

    **Raised rather than returning the winner, because the caller has a decision to make that
    only it can.** A caller that lost this race has spent a model call on an artifact that was
    discarded, and whether the student pays for that is a billing decision — the *route* answers
    no (Eulen's lease lapsed, and the student already has their set), while an agent task that
    somehow reached here answers yes, because its run is charged for the increment it delivered
    as well.
    Returning the existing set silently made that decision for everyone, and the answer it made
    was "the student pays for a call whose result nobody will ever see".
    """

    def __init__(self, existing: CardSet) -> None:
        self.existing = existing
        super().__init__(
            f"The idempotency key already named set {existing.id}, so nothing was written."
        )


class AttemptError(ValueError):
    """A submitted review is not one this surface can record.

    A verdict for a card the set does not hold, a missing verdict for one the attempt covers,
    an answer to a card outside a retake's scope, or a quiz card answered with nothing is a
    request the student can fix — and a *partial* attempt is refused rather than scored,
    because `score` out of `total` is only a fact when every card the attempt covers was
    answered.
    """


@dataclass(frozen=True, slots=True)
class Source:
    """What a generated set was made from (§16.3): its kind, its id, and — for an answer — the
    thread it is in; and the pages of it, where only some were chosen."""

    kind: CardSetSourceKind
    id: uuid.UUID
    thread_id: uuid.UUID | None = None
    pages: Pages | None = None


@dataclass(frozen=True, slots=True)
class NewCard:
    """One card to write, by hand or generated."""

    kind: CardKind
    prompt: str
    answer: str
    choices: list[str] | None = None
    explanation: str | None = None
    evidence: Evidence | None = None


MAX_SET_CARDS: Final = 500
"""The most cards one set holds: what one review of a whole set can answer in one request."""


MAX_ATTEMPT_HISTORY: Final = 100
"""The most attempts one request reads back. A student's history with one set is small, and a
bound keeps the read from growing without one."""


def _validate_card(kind: CardKind, prompt: str, answer: str, choices: list[str] | None) -> None:
    if not prompt.strip() or not answer.strip():
        raise CardShapeError("a card needs both a prompt and an answer")
    if kind is CardKind.MULTIPLE_CHOICE:
        if not choices or len(choices) < 2:
            raise CardShapeError("a multiple-choice card needs at least two choices")
        if answer not in choices:
            raise CardShapeError("a multiple-choice card's answer must be one of its choices")
        # Two options that grade as the same answer (`verdict`) would make one of them right
        # and the other wrong while reading alike.
        if len({_spaced(choice) for choice in choices}) != len(choices):
            raise CardShapeError("a multiple-choice card's choices must all be different")
    elif choices is not None:
        raise CardShapeError(f"a {kind.value} card does not take `choices`")


def _fits(set_kind: CardSetKind, card_kind: CardKind) -> bool:
    """Whether a set of `set_kind` can hold such a card: only a quiz presents one to be answered,
    and every other set's are turned over."""
    return set_kind is CardSetKind.QUIZ or card_kind is CardKind.FLASHCARD


def _row(card_set_id: uuid.UUID, index: int, card: NewCard, *, card_id: uuid.UUID) -> Card:
    evidence = card.evidence
    return Card(
        id=card_id,
        card_set_id=card_set_id,
        order_index=index,
        kind=card.kind,
        prompt=card.prompt,
        answer=card.answer,
        choices=card.choices,
        explanation=card.explanation,
        source_quote=evidence.quote if evidence is not None else None,
        source_page=evidence.page if evidence is not None else None,
        source_title=evidence.title if evidence is not None else None,
        source_document_id=evidence.document_id if evidence is not None else None,
    )


async def create_set(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    title: str,
    kind: CardSetKind,
    created_by: CardSetCreator = CardSetCreator.USER,
    source_task_id: uuid.UUID | None = None,
    skills: Sequence[str] = (),
    cards: Sequence[NewCard] = (),
    idempotency_key: str | None = None,
    source: Source | None = None,
    course_id: uuid.UUID | None = None,
) -> CardSet:
    """Write one set and its cards, in one transaction (§16.3).

    **`idempotency_key` makes a retry return what the first attempt wrote.** Generation costs a
    model call, so a client that retried after a dropped connection and got a second set would
    have paid twice for one answer — and a redelivered agent task would have produced the same
    set twice. The write is attempted inside a savepoint so a duplicate key is a select rather
    than a poisoned transaction, which is also what makes two genuinely concurrent attempts
    resolve to one set: the second finds the first's row and raises `DuplicateSetError`, so the
    caller decides what a discarded artifact costs (`DuplicateSetError`'s note).

    The set and its cards are written together and flushed together, so a card that fails its
    shape rules leaves no set behind — the caller's transaction either holds both or neither.
    `skills` are the identifiers of the skills a generated set followed (§15.6); `source` is the
    material it was generated from.
    """
    for card in cards:
        _validate_card(card.kind, card.prompt, card.answer, card.choices)
        if kind is CardSetKind.TERMS and not _fits(kind, card.kind):
            raise CardShapeError("a set of key terms holds only flashcards")

    card_set = CardSet(
        id=uuid.uuid4(),
        user_id=owner_user_id,
        title=title,
        kind=kind,
        created_by=created_by,
        source_task_id=source_task_id,
        skills=list(skills),
        # `or None` rather than the parameter: a blank key is not a key, and storing one would
        # put every keyless set a student makes behind a single unique-index entry
        # (`by_idempotency_key`'s note).
        idempotency_key=idempotency_key or None,
        source_kind=source.kind if source is not None else None,
        source_id=source.id if source is not None else None,
        source_thread_id=source.thread_id if source is not None else None,
        source_first_page=source.pages.first if source and source.pages else None,
        source_last_page=source.pages.last if source and source.pages else None,
        course_id=course_id,
    )
    try:
        async with session.begin_nested():
            session.add(card_set)
            await session.flush()
    except IntegrityError:
        existing = await by_idempotency_key(session, owner_user_id, idempotency_key)
        if existing is None:  # pragma: no cover — the constraint that fired was that one
            raise
        # Detached, so a caller whose session this error rolls back can still read it.
        session.expunge(existing)
        raise DuplicateSetError(existing) from None

    for index, card in enumerate(cards):
        session.add(_row(card_set.id, index, card, card_id=uuid.uuid4()))
    await session.flush()
    return card_set


async def by_idempotency_key(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    idempotency_key: str | None,
) -> CardSet | None:
    """The set a key already produced, or `None` where it produced none.

    **Whatever kind it holds, because the key names an *attempt*, not a shape.** A generated
    set's kind is read off the cards the model answered with, so refusing a retry whose request
    asked for a different kind would punish the client for the model's choice and lose the very
    answer the first attempt paid for. A client that genuinely means a different set sends a
    different key, which is what a key is for.

    **A blank key is not a key.** An empty string is what a client that builds the header from
    an unset variable sends, and it is the one value that must never reach the unique index:
    every blank-keyed set a student makes would collide with every other, so a client asking
    twice would be handed the first answer. It is treated as absent here and where the row is
    written (`create_set`).
    """
    if not idempotency_key:
        return None
    found = await session.execute(
        select(CardSet).where(
            CardSet.user_id == owner_user_id, CardSet.idempotency_key == idempotency_key
        )
    )
    return found.scalars().first()


async def task_prompts(
    session: AsyncSession, owner_user_id: uuid.UUID, task_id: uuid.UUID, *, limit: int
) -> tuple[str, ...]:
    """What the cards of the sets one agent task already made ask, newest set first, at most
    `limit` of them."""
    found = await session.scalars(
        select(Card.prompt)
        .join(CardSet, CardSet.id == Card.card_set_id)
        .where(CardSet.user_id == owner_user_id, CardSet.source_task_id == task_id)
        .order_by(CardSet.created_at.desc(), CardSet.id, Card.order_index)
        .limit(limit)
    )
    return tuple(found.all())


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
    source: tuple[CardSetSourceKind, uuid.UUID] | None = None,
    course_id: uuid.UUID | None = None,
    query: str | None = None,
) -> pagination.Page[CardSet]:
    """A newest-first page of this student's card sets, and where the next starts — every set,
    or only those generated from one source, filed under one course, or holding `query` in their
    title or in a card's question or answer."""
    narrowed = (
        () if source is None else (CardSet.source_kind == source[0], CardSet.source_id == source[1])
    ) + (() if course_id is None else (CardSet.course_id == course_id,))
    if query:
        narrowed += (
            or_(
                CardSet.title.icontains(query, autoescape=True),
                select(literal(1))
                .where(
                    Card.card_set_id == CardSet.id,
                    or_(
                        Card.prompt.icontains(query, autoescape=True),
                        Card.answer.icontains(query, autoescape=True),
                    ),
                )
                .correlate(CardSet)
                .exists(),
            ),
        )
    found = await session.execute(
        select(CardSet)
        .where(
            CardSet.user_id == owner_user_id,
            *narrowed,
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


@dataclass(frozen=True, slots=True)
class SetStatus:
    """Where one set stands in its schedule (§16.3) — counts and dates, nothing predicted."""

    card_count: int = 0
    due_count: int = 0
    """Cards whose schedule says they are due now."""
    new_count: int = 0
    """Cards never reviewed since scheduling began."""
    next_due_at: datetime | None = None
    """The soonest due date among the set's scheduled cards, which may already have passed."""
    last_reviewed_at: datetime | None = None


async def statuses(
    session: AsyncSession, card_set_ids: Collection[uuid.UUID], *, now: datetime
) -> dict[uuid.UUID, SetStatus]:
    """Each named set's status, in one grouped read however many sets a page holds.

    The caller has already read the sets through their owner; a set with no cards (none can be
    written, but the read does not depend on that) has the empty status.
    """
    if not card_set_ids:
        return {}
    found = await session.execute(
        select(
            Card.card_set_id,
            func.count(Card.id),
            func.count(CardSchedule.card_id).filter(CardSchedule.due_at <= now),
            func.count(Card.id).filter(CardSchedule.card_id.is_(None)),
            func.min(CardSchedule.due_at),
            func.max(CardSchedule.last_reviewed_at),
        )
        .outerjoin(CardSchedule, CardSchedule.card_id == Card.id)
        .where(Card.card_set_id.in_(tuple(card_set_ids)))
        .group_by(Card.card_set_id)
    )
    return {
        row[0]: SetStatus(
            card_count=row[1],
            due_count=row[2],
            new_count=row[3],
            next_due_at=row[4],
            last_reviewed_at=row[5],
        )
        for row in found.tuples().all()
    }


async def list_cards(
    session: AsyncSession, owner_user_id: uuid.UUID, card_set_id: uuid.UUID
) -> tuple[Card, ...]:
    await get_set(session, owner_user_id, card_set_id)
    found = await session.execute(
        select(Card).where(Card.card_set_id == card_set_id).order_by(Card.order_index)
    )
    return tuple(found.scalars().all())


async def scheduled_cards(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    card_set_id: uuid.UUID,
    *,
    due_only: bool = False,
    now: datetime,
) -> tuple[tuple[Card, CardSchedule | None], ...]:
    """A set's cards with each one's schedule (null for a new card), in the set's order — or,
    with `due_only`, only the cards due at `now`, soonest first."""
    await get_set(session, owner_user_id, card_set_id)
    statement = (
        select(Card, CardSchedule)
        .outerjoin(CardSchedule, CardSchedule.card_id == Card.id)
        .where(Card.card_set_id == card_set_id)
    )
    if due_only:
        statement = statement.where(CardSchedule.due_at <= now).order_by(
            CardSchedule.due_at, Card.order_index
        )
    else:
        statement = statement.order_by(Card.order_index)
    found = await session.execute(statement)
    return tuple(found.tuples().all())


async def delete_set(
    session: AsyncSession, owner_user_id: uuid.UUID, card_set_id: uuid.UUID
) -> None:
    """Remove a set, its cards, and the attempts made against it.

    **The attempts go with it, and that is the deliberate part.** An attempt is the student's
    own act, but it is a verdict *about these cards* and means nothing without them — a score
    out of a total held by a set that no longer exists is a row nobody can read. Removing the
    set is the student saying they no longer have it, exactly as removing a Library item takes
    its chunks. Each card's schedule goes for the same reason.
    """
    card_set = await get_set(session, owner_user_id, card_set_id)
    # Under the lock a review takes, so a review in flight finishes before its cards go — or
    # finds the set gone — rather than writing a schedule for a card being deleted.
    await _lock_sets(session, owner_user_id, (card_set_id,))
    await session.execute(
        delete(CardSchedule).where(
            CardSchedule.card_id.in_(select(Card.id).where(Card.card_set_id == card_set_id))
        )
    )
    await session.execute(
        delete(CardAttempt).where(
            CardAttempt.attempt_id.in_(
                select(CardSetAttempt.id).where(CardSetAttempt.card_set_id == card_set_id)
            )
        )
    )
    await session.execute(delete(CardSetAttempt).where(CardSetAttempt.card_set_id == card_set_id))
    for card in await list_cards(session, owner_user_id, card_set_id):
        await session.delete(card)
    await session.delete(card_set)
    await session.flush()


@dataclass(frozen=True, slots=True)
class DescribedSet:
    """A set as a study group is told of it: never the course it is filed under, nor its source."""

    title: str
    kind: str
    card_count: int


@dataclass(frozen=True, slots=True)
class DescribedCard:
    """A card as a study group is told of it: what it asks and answers, and never the words it rests
    on or the file they are in, which are its owner's."""

    id: uuid.UUID
    kind: str
    prompt: str
    answer: str
    choices: tuple[str, ...] | None
    explanation: str | None


class SharedCardSets:
    """`agent.study_groups.GroupCardSets`, as `workspace` fills it (§16.5.2, D3(a)). Who may ask is
    decided before any of it is called, by the block that owns groups."""

    async def hold(
        self, session: AsyncSession, owner_user_id: uuid.UUID, card_set_id: uuid.UUID
    ) -> bool:
        held = await session.scalar(
            select(CardSet.id)
            .where(CardSet.id == card_set_id, CardSet.user_id == owner_user_id)
            .with_for_update(key_share=True)
        )
        return held is not None

    async def described(
        self, session: AsyncSession, card_set_ids: Collection[uuid.UUID]
    ) -> dict[uuid.UUID, DescribedSet]:
        found = await session.execute(
            select(CardSet.id, CardSet.title, CardSet.kind, func.count(Card.id))
            .outerjoin(Card, Card.card_set_id == CardSet.id)
            .where(CardSet.id.in_(tuple(card_set_ids)))
            .group_by(CardSet.id)
        )
        return {
            card_set_id: DescribedSet(title=title, kind=kind.value, card_count=count)
            for card_set_id, title, kind, count in found.tuples()
        }

    async def cards(
        self, session: AsyncSession, card_set_id: uuid.UUID
    ) -> tuple[DescribedCard, ...]:
        found = await session.execute(
            select(Card).where(Card.card_set_id == card_set_id).order_by(Card.order_index)
        )
        return tuple(
            DescribedCard(
                id=card.id,
                kind=card.kind.value,
                prompt=card.prompt,
                answer=card.answer,
                choices=None if card.choices is None else tuple(card.choices),
                explanation=card.explanation,
            )
            for card in found.scalars()
        )

    async def copy(
        self,
        session: AsyncSession,
        card_set_id: uuid.UUID,
        *,
        new_owner_user_id: uuid.UUID,
        idempotency_key: str | None,
    ) -> uuid.UUID:
        """The set again, as `new_owner_user_id`'s own: its title and its cards' questions, answers,
        options and explanations. Not the words a card rests on, which are from the first owner's
        file, nor any schedule or answer. A repeat under one key is the same copy."""
        earlier = await by_idempotency_key(session, new_owner_user_id, idempotency_key)
        if earlier is not None:
            return earlier.id
        original = await session.get(CardSet, card_set_id)
        if original is None:
            raise errors.not_found()
        try:
            copied = await create_set(
                session,
                new_owner_user_id,
                title=original.title,
                kind=original.kind,
                cards=[
                    NewCard(
                        kind=CardKind(card.kind),
                        prompt=card.prompt,
                        answer=card.answer,
                        choices=None if card.choices is None else list(card.choices),
                        explanation=card.explanation,
                    )
                    for card in await self.cards(session, card_set_id)
                ],
                idempotency_key=idempotency_key,
            )
        except DuplicateSetError as lost:
            return lost.existing.id
        return copied.id


async def rename_set(
    session: AsyncSession, owner_user_id: uuid.UUID, card_set_id: uuid.UUID, title: str
) -> CardSet:
    card_set = await get_set(session, owner_user_id, card_set_id)
    card_set.title = title
    await session.flush()
    return card_set


# -------------------------------------------------------------------- one card at a time ---


async def _own_card(
    session: AsyncSession, owner_user_id: uuid.UUID, card_set_id: uuid.UUID, card_id: uuid.UUID
) -> Card:
    """One card of one of the student's sets, under the set's lock, so a change to it and a review
    of it are applied one after the other."""
    await _lock_sets(session, owner_user_id, (card_set_id,))
    await get_set(session, owner_user_id, card_set_id)
    card = await session.get(Card, card_id)
    if card is None or card.card_set_id != card_set_id:
        raise errors.not_found()
    return card


def _keyed_card(card_set_id: uuid.UUID, idempotency_key: str) -> uuid.UUID:
    """The id a card added under this key has, so a retry finds it."""
    return uuid.uuid5(card_set_id, idempotency_key)


async def added_card(
    session: AsyncSession, owner_user_id: uuid.UUID, card_set_id: uuid.UUID, idempotency_key: str
) -> Card | None:
    """The card an earlier request under this key added to one of the student's sets, if it did."""
    await get_set(session, owner_user_id, card_set_id)
    return await session.get(Card, _keyed_card(card_set_id, idempotency_key))


async def add_card(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    card_set_id: uuid.UUID,
    card: NewCard,
    *,
    idempotency_key: str | None = None,
) -> Card:
    """Add one card at the end of a set (§16.3).

    The card's id is derived from the key where the client sent one, so a retry finds the card the
    first request added, and adds nothing."""
    _validate_card(card.kind, card.prompt, card.answer, card.choices)
    await _lock_sets(session, owner_user_id, (card_set_id,))
    card_set = await get_set(session, owner_user_id, card_set_id)
    card_id = _keyed_card(card_set_id, idempotency_key) if idempotency_key else uuid.uuid4()
    existing = await session.get(Card, card_id)
    if existing is not None:
        return existing
    if not _fits(card_set.kind, card.kind):
        raise CardShapeError(f"a {card_set.kind.value} set does not take a {card.kind.value} card")
    held = await session.execute(
        select(func.count(Card.id), func.max(Card.order_index)).where(
            Card.card_set_id == card_set_id
        )
    )
    count, last = held.one()
    if count >= MAX_SET_CARDS:
        raise CardShapeError(f"a set holds at most {MAX_SET_CARDS} cards")
    row = _row(card_set_id, 0 if last is None else last + 1, card, card_id=card_id)
    session.add(row)
    await session.flush()
    return row


async def edit_card(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    card_set_id: uuid.UUID,
    card_id: uuid.UUID,
    *,
    prompt: str,
    answer: str,
    choices: list[str] | None,
    explanation: str | None,
) -> Card:
    """Replace what one card says. Its kind, its schedule and where it came from stay, and so does
    every verdict already recorded on it (this module's note)."""
    card = await _own_card(session, owner_user_id, card_set_id, card_id)
    _validate_card(card.kind, prompt, answer, choices)
    card.prompt = prompt
    card.answer = answer
    card.choices = choices
    card.explanation = explanation
    await session.flush()
    return card


async def remove_card(
    session: AsyncSession, owner_user_id: uuid.UUID, card_set_id: uuid.UUID, card_id: uuid.UUID
) -> None:
    """Take one card out of a set, with its schedule and the answers given to it.

    A past review keeps the score it was given out of the total it had: those are recorded on the
    attempt. The last card stays, because a set with none is one to delete."""
    card = await _own_card(session, owner_user_id, card_set_id, card_id)
    count = await session.scalar(select(func.count(Card.id)).where(Card.card_set_id == card_set_id))
    if count == 1:
        raise CardShapeError("a set keeps at least one card; delete the set instead")
    await session.execute(delete(CardSchedule).where(CardSchedule.card_id == card_id))
    await session.execute(delete(CardAttempt).where(CardAttempt.card_id == card_id))
    await session.delete(card)
    await session.flush()


# ---------------------------------------------------------------- the review surface ---


@dataclass(frozen=True, slots=True)
class Submitted:
    """One card's verdict as the client sent it.

    `correct` is the student's own report: the whole verdict for a flashcard, and — beside the
    required `answer` — an override for a short-answer card, recorded as `self_graded`. `answer`
    is the text a quiz card is graded from. Which applies is the *card's* kind, not the client's
    choice: a multiple-choice card cannot be self-reported correct, and a flashcard has no answer
    to send. `confident: false` marks a right answer as a guess.

    `said` is never a client's: it is what the student wrote in a conversation where they missed
    this (`save_missed`), and a card of any kind is recorded as wrong with it.
    """

    answer: str | None = None
    correct: bool | None = None
    confident: bool | None = None
    said: str | None = None


@dataclass(frozen=True, slots=True)
class Verdict:
    """What one card's result records."""

    answer: str | None
    correct: bool
    self_graded: bool = False


def _spaced(text: str) -> str:
    """A multiple-choice option as it is compared: as it is written, however it is spaced. `Aa` and
    `aa`, `n` and `n!`, `=` and `!=` are different options."""
    return " ".join(text.split())


_ENDING: Final = " .,;:!?،؛؟"
_TWO_LETTERS: Final = re.compile(r"[^\W\d]{2}")


def _normalise(text: str) -> str:
    """A typed answer as it is compared: casefolded, whitespace-collapsed, and without the
    punctuation it ends with, unless that is the whole of it. A `!` straight after a number or a
    single letter is no punctuation: `n!` and `5!` are answers of their own.

    Deliberately a lenient *exact* match rather than a semantic one. A student answering
    "The cell." for "the cell" is right, and a student answering "the cell divides" is not
    something this module can call wrong without inventing a grader — so it does not try, and
    the endpoint's own words say so.
    """
    typed = _spaced(text).casefold()
    said = typed.rstrip(_ENDING)
    if not _TWO_LETTERS.fullmatch(said[-2:]):
        ending = typed[len(said) :]
        said += ending[: len(ending) - len(ending.lstrip("!"))]
    return said or typed


def graded(card: Card, answer: str) -> bool:
    """Eulen's comparison of an answer with a quiz card's own — the one rule both a recorded
    attempt and a single check (`check`) use."""
    if card.kind is CardKind.MULTIPLE_CHOICE:
        return _spaced(answer) == _spaced(card.answer)
    return _normalise(answer) == _normalise(card.answer)


def verdict(card: Card, submitted: Submitted) -> Verdict:
    """One card's recorded answer and correctness, or a refusal naming what is wrong.

    **A short-answer card may be self-graded, and says so.** The comparison is exact by design,
    so a near miss a student knows they had right ("mitochondria" for "the mitochondrion") is
    theirs to call — with their answer still recorded beside the verdict and `self_graded` set,
    so the record never passes their call off as Eulen's. A multiple-choice card has no near
    miss: its options are the card's own, so it is always graded here.
    """
    if submitted.said is not None:
        return Verdict(
            answer=submitted.said, correct=False, self_graded=card.kind is not CardKind.FLASHCARD
        )
    if card.kind is CardKind.FLASHCARD:
        if submitted.correct is None or submitted.answer is not None:
            raise AttemptError(
                f"card {card.id} is a flashcard: send `correct` for what you knew, not an answer."
            )
        return Verdict(answer=None, correct=submitted.correct)
    if submitted.answer is None:
        raise AttemptError(f"card {card.id} is a {card.kind.value} card and needs an `answer`.")
    if submitted.correct is None:
        return Verdict(answer=submitted.answer, correct=graded(card, submitted.answer))
    if card.kind is CardKind.MULTIPLE_CHOICE:
        raise AttemptError(
            f"card {card.id} is a multiple-choice card: its answer is checked here, so send no"
            " `correct`."
        )
    return Verdict(answer=submitted.answer, correct=submitted.correct, self_graded=True)


async def check(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    card_set_id: uuid.UUID,
    card_id: uuid.UUID,
    answer: str,
) -> tuple[bool, str]:
    """Whether `answer` is right for one quiz card, and the card's own answer — recording
    nothing, so a session can show its feedback the moment the student answers while the rule
    that decides it stays here (`graded`)."""
    await get_set(session, owner_user_id, card_set_id)
    card = await session.get(Card, card_id)
    if card is None or card.card_set_id != card_set_id:
        raise errors.not_found()
    if card.kind is CardKind.FLASHCARD:
        raise AttemptError(
            f"card {card.id} is a flashcard: there is no answer to check, only what you knew."
        )
    return graded(card, answer), card.answer


async def _lock_sets(
    session: AsyncSession, owner_user_id: uuid.UUID, card_set_ids: Collection[uuid.UUID]
) -> None:
    """Hold these sets' rows until the transaction ends, always in one order.

    Every write to a card's schedule runs under its set's lock, so two attempts at the same cards
    — a double-tap, a retry racing its original — are applied one after the other, and the
    second reads the schedule (and the idempotency key) the first committed. Taken in id order so
    two reviews spanning the same sets cannot deadlock.
    """
    await session.execute(
        select(CardSet.id)
        .where(CardSet.id.in_(tuple(card_set_ids)), CardSet.user_id == owner_user_id)
        .order_by(CardSet.id)
        .with_for_update()
    )


async def _results(
    session: AsyncSession, attempt: CardSetAttempt
) -> tuple[CardSetAttempt, tuple[CardAttempt, ...]]:
    """One attempt with its per-card rows, in the set's order (`attempt_results`' note)."""
    rows = await session.execute(
        select(CardAttempt)
        .join(Card, Card.id == CardAttempt.card_id)
        .where(CardAttempt.attempt_id == attempt.id)
        .order_by(Card.order_index)
    )
    return attempt, tuple(rows.scalars().all())


async def _stored(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    idempotency_key: str,
    *,
    card_set_id: uuid.UUID | None = None,
) -> tuple[CardSetAttempt, ...]:
    """The attempts this key already wrote — at one set, or at every set."""
    narrowed = () if card_set_id is None else (CardSetAttempt.card_set_id == card_set_id,)
    found = await session.execute(
        select(CardSetAttempt)
        .where(
            CardSetAttempt.user_id == owner_user_id,
            CardSetAttempt.idempotency_key == idempotency_key,
            *narrowed,
        )
        .order_by(CardSetAttempt.id)
    )
    return tuple(found.scalars().all())


async def record_attempt(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    card_set_id: uuid.UUID,
    submitted: Mapping[uuid.UUID, Submitted],
    *,
    retake_of: uuid.UUID | None = None,
    chosen_cards: bool = False,
    idempotency_key: str | None = None,
) -> tuple[CardSetAttempt, tuple[CardAttempt, ...]]:
    """Grade one pass through a set — the whole of it, one attempt's missed cards, or the cards
    the student chose — store it, and schedule each card it covered (§16.3).

    **Every card the attempt covers, or none.** A partial attempt is refused: `score` out of
    `total` is only a fact when every card in scope was answered, and a stored 3/10 that meant
    "answered three" would be a worse record than no record.

    **`retake_of` names the prior attempt being retaken, and that decides the scope.** The
    scope is exactly that attempt's stored `correct = false` cards — the ones the student got
    wrong, whatever the card's kind, and never a card they already had. The review must answer
    every one of them and nothing else, and the new attempt's `score` is out of a `total` that
    is the scope's size rather than the set's. The prior attempt is left exactly as it was: its
    verdicts are a fact about what the student answered then, and a later pass must not rewrite
    them.

    **`chosen_cards` makes the scope the cards submitted** — any of the set's own, each once: a
    review of the cards that are due, or the answered part of a session the student left early.
    It names its own scope, so it cannot also retake an attempt. The attempt records `scope`
    `cards`, and `total` is how many were answered.

    A prior attempt that does not exist, or is not this student's own attempt at this set, does
    not exist here either — `errors.not_found()`, the same refusal `get_set` gives, rather than
    a scope error that would tell a student the attempt is real but not theirs. A prior attempt
    with nothing wrong on it is refused as an empty scope (`AttemptError`): there is no retake
    to sit.

    **Every card covered is reviewed once, at the attempt's time** (`card_scheduling`), under
    the set's lock. **`idempotency_key` makes a retry the same attempt**: a repeat under the key
    returns what the first stored and schedules nothing again — a review counted twice would
    move each card as though it had been answered twice. The lock makes a racing repeat wait
    and then find the first; the unique constraint is what holds if anything bypasses it.

    The attempt, its per-card verdicts and the schedules are written in the caller's
    transaction, so a failure anywhere leaves none of them.
    """
    # The lock first, so the cards read below are the ones still there when the attempt is
    # written — a delete racing this review either finishes first (and the set is not found)
    # or waits for it.
    await _lock_sets(session, owner_user_id, (card_set_id,))
    cards = await list_cards(session, owner_user_id, card_set_id)
    if chosen_cards and retake_of is not None:
        raise AttemptError("a review of chosen cards names its own scope and cannot also retake.")
    if idempotency_key:
        stored = await _stored(session, owner_user_id, idempotency_key, card_set_id=card_set_id)
        if stored:
            return await _results(session, stored[0])
    by_id = {card.id: card for card in cards}

    if retake_of is None:
        scope = set(submitted) if chosen_cards else set(by_id)
    else:
        prior = await session.execute(
            select(CardSetAttempt).where(
                CardSetAttempt.id == retake_of,
                CardSetAttempt.user_id == owner_user_id,
                CardSetAttempt.card_set_id == card_set_id,
            )
        )
        if prior.scalars().first() is None:
            raise errors.not_found()
        rows = await session.execute(select(CardAttempt).where(CardAttempt.attempt_id == retake_of))
        scope = {row.card_id for row in rows.scalars().all() if not row.correct}
        if not scope:
            raise AttemptError("the attempt named by `retake_of` has no incorrect cards to retake.")

    unknown = set(submitted) - set(by_id)
    if unknown:
        raise AttemptError("the review names a card this set does not hold.")
    missing = scope - set(submitted)
    if missing:
        if retake_of is None:
            raise AttemptError("the review must answer every card in the set.")
        raise AttemptError("the review must answer every card the attempt it retakes got wrong.")
    outside = set(submitted) - scope
    if outside:
        raise AttemptError("the review answers a card the attempt it retakes did not get wrong.")

    covered = [card for card in cards if card.id in scope]
    verdicts = {card.id: verdict(card, submitted[card.id]) for card in covered}
    attempt = CardSetAttempt(
        id=uuid.uuid4(),
        user_id=owner_user_id,
        card_set_id=card_set_id,
        scope=(
            CardAttemptScope.CARDS
            if chosen_cards
            else CardAttemptScope.SET
            if retake_of is None
            else CardAttemptScope.RETAKE
        ),
        idempotency_key=idempotency_key or None,
        score=sum(1 for found in verdicts.values() if found.correct),
        total=len(covered),
        retake_of_attempt_id=retake_of,
    )
    try:
        async with session.begin_nested():
            session.add(attempt)
            await session.flush()
    except IntegrityError:  # pragma: no cover — the set lock above serialises keyed writes
        # The constraint's backstop for a writer that never took the lock: the key's only
        # unique constraint fired, so the first request's attempt is what this one returns.
        stored = await _stored(
            session, owner_user_id, idempotency_key or "", card_set_id=card_set_id
        )
        if not stored:
            raise
        return await _results(session, stored[0])

    results = [
        CardAttempt(
            id=uuid.uuid4(),
            attempt_id=attempt.id,
            card_id=card.id,
            answer=verdicts[card.id].answer,
            correct=verdicts[card.id].correct,
            confident=submitted[card.id].confident,
            self_graded=verdicts[card.id].self_graded,
        )
        for card in covered
    ]
    session.add_all(results)
    await session.flush()
    await card_scheduling.review(
        session,
        owner_user_id,
        [
            card_scheduling.Reviewed(
                card_id=row.card_id, correct=row.correct, confident=row.confident
            )
            for row in results
        ],
        at=attempt.created_at,
    )
    return attempt, tuple(results)


async def record_reviews(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    submitted: Mapping[uuid.UUID, Submitted],
    *,
    idempotency_key: str | None = None,
) -> tuple[tuple[CardSetAttempt, tuple[CardAttempt, ...]], ...]:
    """Save one review over due cards from several sets: one `cards`-scoped attempt per set,
    in the order each set first appears in `submitted`, all in the caller's transaction (§16.3).

    Every card must be one of the student's own; a card that is not does not exist here
    (`errors.not_found()`), and any refusal leaves nothing saved — no attempt at any set, and no
    schedule moved. `idempotency_key` is stored on each attempt, so a repeat returns the same
    attempts and schedules nothing again.
    """
    found = await session.execute(
        select(Card.id, Card.card_set_id)
        .join(CardSet, CardSet.id == Card.card_set_id)
        .where(Card.id.in_(tuple(submitted)), CardSet.user_id == owner_user_id)
    )
    set_of = dict(found.tuples().all())
    order = list(dict.fromkeys(set_of[card_id] for card_id in submitted if card_id in set_of))
    await _lock_sets(session, owner_user_id, order)
    # Before the cards are held to exist: one may have been removed since the first request saved.
    if idempotency_key:
        stored = await _stored(session, owner_user_id, idempotency_key)
        if stored:
            position = {card_set_id: index for index, card_set_id in enumerate(order)}
            ranked = sorted(stored, key=lambda row: position.get(row.card_set_id, len(position)))
            return tuple([await _results(session, attempt) for attempt in ranked])
    if set(set_of) != set(submitted):
        raise errors.not_found()
    recorded = []
    for card_set_id in order:
        recorded.append(
            await record_attempt(
                session,
                owner_user_id,
                card_set_id,
                {
                    card_id: entry
                    for card_id, entry in submitted.items()
                    if set_of[card_id] == card_set_id
                },
                chosen_cards=True,
                idempotency_key=idempotency_key,
            )
        )
    return tuple(recorded)


@dataclass(frozen=True, slots=True)
class DueCard:
    """One card in the cross-set review queue, with the set it comes from."""

    card_set: CardSet
    card: Card
    schedule: CardSchedule


def _due_now(owner_user_id: uuid.UUID, now: datetime) -> tuple[ColumnElement[bool], ...]:
    """What "due now" means for one student: their schedules whose `due_at` has come.

    One definition, read by the review queue and by `due_total`, so the count the Dashboard
    shows and the `total_due` the review queue reports are the same number at the same instant.
    A schedule row exists only for a card that has been reviewed (`card_scheduling`), so a new
    card is never due."""
    return (CardSchedule.user_id == owner_user_id, CardSchedule.due_at <= now)


def _in_course(course_id: uuid.UUID | None) -> tuple[ColumnElement[bool], ...]:
    """Sets filed under `course_id`, or no narrowing for `None`."""
    return () if course_id is None else (CardSet.course_id == course_id,)


async def update_set(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    card_set_id: uuid.UUID,
    *,
    course_id: uuid.UUID | None,
) -> CardSet:
    """File one of the student's sets under a course (checked by the caller), or under none."""
    card_set = await get_set(session, owner_user_id, card_set_id)
    card_set.course_id = course_id
    await session.flush()
    return card_set


async def due_total(session: AsyncSession, owner_user_id: uuid.UUID, *, now: datetime) -> int:
    """How many cards are due now across every one of the student's sets — `due_queue`'s total,
    without reading the queue. One indexed count over `(user_id, due_at)`."""
    total = await session.scalar(
        select(func.count()).select_from(CardSchedule).where(*_due_now(owner_user_id, now))
    )
    return int(total or 0)


async def new_total(
    session: AsyncSession, owner_user_id: uuid.UUID, *, course_id: uuid.UUID | None = None
) -> int:
    """How many cards the student has never studied, across every one of their sets or those filed
    under `course_id`: the sum of the sets' own `new_count` (`statuses`) — a card with no schedule,
    which its first review gives it."""
    total = await session.scalar(
        select(func.count(Card.id))
        .join(CardSet, CardSet.id == Card.card_set_id)
        .outerjoin(CardSchedule, CardSchedule.card_id == Card.id)
        .where(
            CardSet.user_id == owner_user_id,
            CardSchedule.card_id.is_(None),
            *_in_course(course_id),
        )
    )
    return int(total or 0)


async def due_by_course(
    session: AsyncSession, owner_user_id: uuid.UUID, *, now: datetime
) -> dict[uuid.UUID, int]:
    """How many cards are due now in the sets filed under each course, for every course with at
    least one (§17.1, §32.131).

    The same "due" as `due_total` and `due_queue` (`_due_now`), so a course's number here is the
    `total_due` of `GET /v1/card-reviews/due?course_id=` at the same instant. A set filed under no
    course counts in `due_total` and in no course here, so the courses' numbers sum to at most the
    total, never more."""
    rows = await session.execute(
        select(CardSet.course_id, func.count(CardSchedule.card_id))
        .select_from(CardSchedule)
        .join(Card, Card.id == CardSchedule.card_id)
        .join(CardSet, CardSet.id == Card.card_set_id)
        .where(*_due_now(owner_user_id, now), CardSet.course_id.is_not(None))
        .group_by(CardSet.course_id)
    )
    return {course_id: int(count) for course_id, count in rows.tuples().all() if course_id}


class DueCards:
    """`retention.dashboard.DueCards`, as `workspace` fills it (§17.1, D3(a)).

    The Dashboard's count of cards due is this module's `due_total`, and its count per course is
    `due_by_course`; `retention` may not import `workspace`, so it states the reads it needs and
    the composition root hands it this."""

    async def due_total(self, session: AsyncSession, user_id: uuid.UUID, *, now: datetime) -> int:
        return await due_total(session, user_id, now=now)

    async def due_by_course(
        self, session: AsyncSession, user_id: uuid.UUID, *, now: datetime
    ) -> dict[uuid.UUID, int]:
        return await due_by_course(session, user_id, now=now)


class ReviewedCards:
    """`retention.streak.ReviewedCards`, as `workspace` fills it (§17.2, D3(a)): the cards a
    student answered in reviews saved in a window, across every one of their sets."""

    async def between(
        self, session: AsyncSession, user_id: uuid.UUID, *, since: datetime, until: datetime
    ) -> int:
        answered = await session.scalar(
            select(func.sum(CardSetAttempt.total)).where(
                CardSetAttempt.user_id == user_id,
                CardSetAttempt.created_at >= since,
                CardSetAttempt.created_at < until,
            )
        )
        return int(answered or 0)


async def due_queue(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    limit: int,
    now: datetime,
    course_id: uuid.UUID | None = None,
) -> tuple[tuple[DueCard, ...], int]:
    """The first `limit` due cards across every set — or every set filed under `course_id` —
    interleaved, and how many are due in all among them.

    **Interleaved so consecutive cards come from different sets where there is a choice.** Each
    set's due cards are taken soonest-due first; the sets are ordered by their soonest card; and
    the queue takes one card from each set in turn. Mixing topics is what makes a review a test
    of recall rather than of what the last card was about.

    Two reads whatever the backlog: the per-set counts decide how many cards each set
    contributes to the first `limit`, and only those are read.
    """
    groups = (
        (
            await session.execute(
                select(Card.card_set_id, func.count(Card.id))
                .join(CardSchedule, CardSchedule.card_id == Card.id)
                .join(CardSet, CardSet.id == Card.card_set_id)
                .where(*_due_now(owner_user_id, now), *_in_course(course_id))
                .group_by(Card.card_set_id)
                .order_by(func.min(CardSchedule.due_at), Card.card_set_id)
            )
        )
        .tuples()
        .all()
    )
    total = sum(count for _, count in groups)
    chosen = groups[:limit]
    takes = dict.fromkeys((card_set_id for card_set_id, _ in chosen), 0)
    remaining = min(limit, total)
    while remaining:
        for card_set_id, count in chosen:
            if remaining and takes[card_set_id] < count:
                takes[card_set_id] += 1
                remaining -= 1
    if not any(takes.values()):
        return (), total

    rank = (
        func.row_number()
        .over(
            partition_by=Card.card_set_id,
            order_by=(CardSchedule.due_at, Card.order_index, Card.id),
        )
        .label("rank")
    )
    ranked = (
        select(Card.id.label("card_id"), rank)
        .join(CardSchedule, CardSchedule.card_id == Card.id)
        .where(*_due_now(owner_user_id, now), Card.card_set_id.in_(tuple(takes)))
        .subquery()
    )
    rows = (
        (
            await session.execute(
                select(Card, CardSchedule, CardSet, ranked.c.rank)
                .join(ranked, ranked.c.card_id == Card.id)
                .join(CardSchedule, CardSchedule.card_id == Card.id)
                .join(CardSet, CardSet.id == Card.card_set_id)
                .where(CardSet.user_id == owner_user_id, ranked.c.rank <= max(takes.values()))
                .order_by(ranked.c.rank)
            )
        )
        .tuples()
        .all()
    )
    # A set can hold fewer than were counted: a card reviewed or deleted since is not read here.
    by_set: dict[uuid.UUID, list[DueCard]] = {card_set_id: [] for card_set_id in takes}
    for card, schedule, card_set, position in rows:
        if position <= takes[card_set.id]:
            by_set[card_set.id].append(DueCard(card_set=card_set, card=card, schedule=schedule))
    turns = zip_longest(*by_set.values())
    return tuple(due for turn in turns for due in turn if due is not None), total


@dataclass(frozen=True, slots=True)
class QueuedCard:
    """One card of a queue across sets that is not the due queue, with the set it comes from."""

    card_set: CardSet
    card: Card
    schedule: CardSchedule | None
    """Null for a card never studied, or last answered before scheduling began."""


@dataclass(frozen=True, slots=True)
class MissedCard(QueuedCard):
    """One card last answered wrong, with what the student's own attempts say of it."""

    last_answer: str | None
    """What they answered then, or null for a flashcard, which they mark themselves."""
    answered_at: datetime
    times_missed: int
    """How many times they have answered it wrong in all, this one included."""


async def missed_cards(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    limit: int,
    course_id: uuid.UUID | None = None,
) -> tuple[tuple[MissedCard, ...], int]:
    """The cards the student got wrong the last time they answered them, most recent first, across
    every set — or every set filed under `course_id` — and how many there are in all (§16.3).

    **The last answer decides**, so answering a card right takes it off the list, and nothing has
    to be marked done. Separate from what is due: a card just answered wrong is due again in
    minutes, but one missed last week and since scheduled forward is still one they got wrong."""
    latest = (
        select(
            CardAttempt.card_id,
            CardAttempt.correct,
            CardAttempt.answer,
            CardSetAttempt.created_at.label("answered_at"),
            func.count()
            .filter(CardAttempt.correct.is_(False))
            .over(partition_by=CardAttempt.card_id)
            .label("times_missed"),
            func.row_number()
            .over(
                partition_by=CardAttempt.card_id,
                order_by=(CardSetAttempt.created_at.desc(), CardSetAttempt.id.desc()),
            )
            .label("recency"),
        )
        .join(CardSetAttempt, CardSetAttempt.id == CardAttempt.attempt_id)
        .where(CardSetAttempt.user_id == owner_user_id)
        .subquery()
    )
    found = await session.execute(
        select(
            CardSet,
            Card,
            CardSchedule,
            latest.c.answer,
            latest.c.answered_at,
            latest.c.times_missed,
            func.count().over(),
        )
        .select_from(Card)
        .join(latest, latest.c.card_id == Card.id)
        .join(CardSet, CardSet.id == Card.card_set_id)
        .outerjoin(CardSchedule, CardSchedule.card_id == Card.id)
        .where(
            CardSet.user_id == owner_user_id,
            latest.c.recency == 1,
            latest.c.correct.is_(False),
            *_in_course(course_id),
        )
        .order_by(latest.c.answered_at.desc(), Card.card_set_id, Card.order_index)
        .limit(limit)
    )
    rows = found.tuples().all()
    return (
        tuple(
            MissedCard(
                card_set=card_set,
                card=card,
                schedule=schedule,
                last_answer=answer,
                answered_at=answered_at,
                times_missed=times_missed,
            )
            for card_set, card, schedule, answer, answered_at, times_missed, _ in rows
        ),
        rows[0][6] if rows else 0,
    )


@dataclass(frozen=True, slots=True)
class KnownMiss:
    """A card the student has answered wrong at least once."""

    card_id: uuid.UUID
    prompt: str
    answer: str
    times_missed: int


async def known_misses(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    thread_id: uuid.UUID,
    course_id: uuid.UUID | None,
    limit: int,
) -> tuple[KnownMiss, ...]:
    """The cards the student has ever answered wrong that a conversation could come back to: those
    of its course, and those saved from it. The most recently missed first."""
    about = [and_(CardSet.source_kind == CardSetSourceKind.THREAD, CardSet.source_id == thread_id)]
    if course_id is not None:
        about.append(CardSet.course_id == course_id)
    missed = func.count(CardAttempt.id)
    found = await session.execute(
        select(Card.id, Card.prompt, Card.answer, missed)
        .join(CardSet, CardSet.id == Card.card_set_id)
        .join(CardAttempt, CardAttempt.card_id == Card.id)
        .join(CardSetAttempt, CardSetAttempt.id == CardAttempt.attempt_id)
        .where(CardSet.user_id == owner_user_id, CardAttempt.correct.is_(False), or_(*about))
        .group_by(Card.id)
        .order_by(func.max(CardSetAttempt.created_at).desc(), Card.id)
        .limit(limit)
    )
    return tuple(KnownMiss(*row) for row in found.tuples())


def _review_key(message_id: uuid.UUID) -> str:
    """What the answers saved from a review of a conversation up to one message are kept under."""
    return f"conversation:{message_id}"


async def reviewed_messages(
    session: AsyncSession, owner_user_id: uuid.UUID, message_ids: Collection[uuid.UUID]
) -> frozenset[uuid.UUID]:
    """The messages among `message_ids` a saved review of their conversation ended at. A later
    review starts after the last of them, so one mistake is never counted twice."""
    keys = {_review_key(message_id): message_id for message_id in message_ids}
    found = await session.scalars(
        select(CardSetAttempt.idempotency_key).where(
            CardSetAttempt.user_id == owner_user_id,
            CardSetAttempt.idempotency_key.in_(tuple(keys)),
        )
    )
    return frozenset(keys[key] for key in found if key is not None)


@dataclass(frozen=True, slots=True)
class MissedInConversation:
    """One thing the student agreed they missed in a conversation: a card they already have, or
    the prompt and answer of a new one."""

    said: str
    card_id: uuid.UUID | None = None
    prompt: str = ""
    answer: str = ""


async def save_missed(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    missed: Sequence[MissedInConversation],
    *,
    thread_id: uuid.UUID,
    through: uuid.UUID,
    title: str,
    course_id: uuid.UUID | None,
) -> CardSet | None:
    """Keep what the student missed in a conversation, up to the message `through` (§16.3, §32.138).

    **A mistake is a card whose latest answer was wrong**, here as in a review, so there is one
    record of them: it is in the missed list, in the count of how often, in the course's next step,
    in exam preparation and in what a conversation about an exam is told, with no second table to
    keep in step. A new one becomes a flashcard in the conversation's own set, made the first time
    and filed under `course_id`; one the student already has a card for is answered wrong once more.

    Returns the conversation's set, or `None` where it has none because every mistake was already a
    card. Saving the same review again changes nothing."""
    known = [entry.card_id for entry in missed if entry.card_id is not None]
    if len(set(known)) != len(known):
        raise AttemptError("the same card is named more than once.")
    held = await session.execute(
        select(Card.id, Card.card_set_id)
        .join(CardSet, CardSet.id == Card.card_set_id)
        .where(Card.id.in_(known), CardSet.user_id == owner_user_id)
    )
    set_of = dict(held.tuples().all())
    key = f"conversation:{thread_id}"
    card_set = await by_idempotency_key(session, owner_user_id, key)
    if card_set is None and len(known) < len(missed):
        try:
            card_set = await create_set(
                session,
                owner_user_id,
                title=title,
                kind=CardSetKind.FLASHCARDS,
                created_by=CardSetCreator.GENERATED,
                idempotency_key=key,
                source=Source(kind=CardSetSourceKind.THREAD, id=thread_id),
                course_id=course_id,
            )
        except DuplicateSetError as lost:
            card_set = lost.existing
    # Every set at once and in one order, as `_lock_sets` asks, before any is written to.
    own = () if card_set is None else (card_set.id,)
    await _lock_sets(session, owner_user_id, {*set_of.values(), *own})
    if await _stored(session, owner_user_id, _review_key(through)):
        return card_set
    answers: dict[uuid.UUID, Submitted] = {}
    for index, entry in enumerate(missed):
        card_id = entry.card_id
        if card_id is None:
            assert card_set is not None  # made above for any entry without a card
            card = await add_card(
                session,
                owner_user_id,
                card_set.id,
                NewCard(kind=CardKind.FLASHCARD, prompt=entry.prompt, answer=entry.answer),
                idempotency_key=f"{through}:{index}",
            )
            card_id = card.id
        answers[card_id] = Submitted(said=entry.said)
    await record_reviews(session, owner_user_id, answers, idempotency_key=_review_key(through))
    return card_set


@dataclass(frozen=True, slots=True)
class ExamQueue:
    """The cards to go through before an exam (§16.3, §32.130)."""

    cards: tuple[QueuedCard, ...]
    coming_due: int
    """Reviewed cards whose next review falls before the exam starts, those due now included."""

    not_started: int
    """Cards never reviewed, which no schedule will bring back on its own."""


async def exam_queue(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    *,
    course_id: uuid.UUID,
    before: datetime,
    limit: int,
) -> ExamQueue:
    """The first `limit` cards of a course's sets to review before `before`, and how many there are.

    What is coming due first, soonest first, then the cards never started, each interleaved across
    sets as `due_queue` is. The schedule itself is untouched: reviewing a card early books its
    next review by the same rule as any review, and a card booked past the exam leaves the queue.
    """
    started = CardSchedule.card_id.is_not(None)
    wanted = (
        CardSet.user_id == owner_user_id,
        CardSet.course_id == course_id,
        or_(CardSchedule.card_id.is_(None), CardSchedule.due_at < before),
    )
    coming_due, not_started = (
        (
            await session.execute(
                select(func.count().filter(started), func.count().filter(not_(started)))
                .select_from(Card)
                .join(CardSet, CardSet.id == Card.card_set_id)
                .outerjoin(CardSchedule, CardSchedule.card_id == Card.id)
                .where(*wanted)
            )
        )
        .tuples()
        .one()
    )
    turn_in_set = func.row_number().over(
        partition_by=(Card.card_set_id, started),
        order_by=(CardSchedule.due_at, Card.order_index, Card.id),
    )
    rows = (
        await session.execute(
            select(Card, CardSet, CardSchedule)
            .join(CardSet, CardSet.id == Card.card_set_id)
            .outerjoin(CardSchedule, CardSchedule.card_id == Card.id)
            .where(*wanted)
            .order_by(started.desc(), turn_in_set, CardSchedule.due_at, CardSet.id)
            .limit(limit)
        )
    ).tuples()
    return ExamQueue(
        cards=tuple(
            QueuedCard(card_set=card_set, card=card, schedule=schedule)
            for card, card_set, schedule in rows
        ),
        coming_due=coming_due,
        not_started=not_started,
    )


async def list_attempts(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    card_set_id: uuid.UUID,
    *,
    limit: int = MAX_ATTEMPT_HISTORY,
) -> tuple[CardSetAttempt, ...]:
    """One student's passes through one set, newest first (§16.3).

    `id` breaks the `created_at` tie between two attempts written in one transaction, the same
    total ordering `writer.list_revisions` uses.
    """
    await get_set(session, owner_user_id, card_set_id)
    found = await session.execute(
        select(CardSetAttempt)
        .where(
            CardSetAttempt.user_id == owner_user_id,
            CardSetAttempt.card_set_id == card_set_id,
        )
        .order_by(CardSetAttempt.created_at.desc(), CardSetAttempt.id.desc())
        .limit(limit)
    )
    return tuple(found.scalars().all())


async def attempt_results(
    session: AsyncSession, owner_user_id: uuid.UUID, attempt_id: uuid.UUID
) -> tuple[CardSetAttempt, tuple[CardAttempt, ...]]:
    """One attempt and what it said about each card.

    Read through the attempt's owner, so another student's attempt does not exist rather than
    being refused — the same refusal `get_set` gives.

    **Ordered by the card's place in the set**, which is the order the student reviewed them in.
    The per-card rows are written in one statement and so share a `created_at` to the microsecond,
    which makes a timestamp order arbitrary — and an arbitrary order would make a result screen
    that does not match the review it reports.
    """
    found = await session.execute(
        select(CardSetAttempt).where(
            CardSetAttempt.id == attempt_id, CardSetAttempt.user_id == owner_user_id
        )
    )
    attempt = found.scalars().first()
    if attempt is None:
        raise errors.not_found()
    return await _results(session, attempt)


def to_csv(cards: tuple[Card, ...]) -> str:
    """Question/answer pairs, with a multiple-choice card's options, why the answer is right and
    where it is written (§16.3's export row).

    A card's prompt and answer are untrusted text — a model can write them from retrieved
    pages — so every field is neutralised before it is written (`eulen.workspace.csv_safety`),
    which is what stops `=HYPERLINK(...)` becoming a live link the student never wrote. A
    multiple-choice card's `choices` ride in a third column: dropping them left the exported
    quiz impossible to sit, and the options are as much the card's content as its answer.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["question", "answer", "choices", "explanation", "source", "page"])
    for card in cards:
        choices = " | ".join(neutralise(choice) for choice in card.choices) if card.choices else ""
        writer.writerow(
            [
                neutralise(card.prompt),
                neutralise(card.answer),
                choices,
                neutralise(card.explanation or ""),
                neutralise(card.source_title or ""),
                card.source_page if card.source_page is not None else "",
            ]
        )
    return buffer.getvalue()


__all__ = [
    "MAX_ATTEMPT_HISTORY",
    "MAX_SET_CARDS",
    "AttemptError",
    "CardShapeError",
    "DescribedCard",
    "DescribedSet",
    "DueCard",
    "DueCards",
    "DuplicateSetError",
    "ExamQueue",
    "KnownMiss",
    "MissedInConversation",
    "NewCard",
    "QueuedCard",
    "ReviewedCards",
    "SetStatus",
    "SharedCardSets",
    "Source",
    "Submitted",
    "Verdict",
    "add_card",
    "added_card",
    "attempt_results",
    "by_idempotency_key",
    "check",
    "create_set",
    "delete_set",
    "due_by_course",
    "due_queue",
    "due_total",
    "edit_card",
    "exam_queue",
    "get_set",
    "graded",
    "known_misses",
    "list_attempts",
    "list_cards",
    "list_sets",
    "missed_cards",
    "new_total",
    "record_attempt",
    "record_reviews",
    "remove_card",
    "rename_set",
    "reviewed_messages",
    "save_missed",
    "scheduled_cards",
    "statuses",
    "task_prompts",
    "to_csv",
    "verdict",
]
