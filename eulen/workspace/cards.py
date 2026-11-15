"""Flashcards and quizzes: a typed shape per card kind, on a purpose-built review
surface rather than rendered as chat text (§16.3).

**Two surfaces, two verdicts, and the difference is the card's kind.** A flashcard is
flip/reveal: the answer is on the back, so the student is the one who says whether they knew
it, and the server records that self-report and nothing else. A quiz card is checkable: the
answer is a string the server already holds, so it grades the submission itself. §16.3 asks for
exactly those two surfaces, and inventing a third — a semantic grader, a fuzzy match — would be
this module deciding what "correct" means for a student's own question.

**A verdict is computed once, at the attempt, and stored.** A card the student edits later must
not retroactively change a score they have already been shown.
"""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.services import pagination
from eulen.workspace.csv_safety import neutralise
from eulen.workspace.models import (
    Card,
    CardAttempt,
    CardKind,
    CardSet,
    CardSetAttempt,
    CardSetCreator,
    CardSetKind,
)


class CardShapeError(ValueError):
    """A card's fields do not match what its `kind` requires."""


class DuplicateSetError(RuntimeError):
    """The key already named a set, so this attempt wrote nothing.

    **Raised rather than returning the winner, because the caller has a decision to make that
    only it can.** A caller that lost this race has spent a model call on an artifact that was
    discarded, and whether the student pays for that is a billing decision — the *route* answers
    no (Eulen's lease lapsed, and the student already has their set), while an agent task that
    somehow reached here answers yes, because its hold covers the increment it delivered as well.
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
    skills: Sequence[str] = (),
    cards: Sequence[tuple[CardKind, str, str, list[str] | None]] = (),
    idempotency_key: str | None = None,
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
    `skills` are the identifiers of the skills a generated set followed (§15.6).
    """
    for card_kind, prompt, answer, choices in cards:
        _validate_card(card_kind, prompt, answer, choices)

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
    )
    try:
        async with session.begin_nested():
            session.add(card_set)
            await session.flush()
    except IntegrityError:
        existing = await by_idempotency_key(session, owner_user_id, idempotency_key)
        if existing is None:  # pragma: no cover — the constraint that fired was that one
            raise
        raise DuplicateSetError(existing) from None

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
    """Remove a set, its cards, and the attempts made against it.

    **The attempts go with it, and that is the deliberate part.** An attempt is the student's
    own act, but it is a verdict *about these cards* and means nothing without them — a score
    out of a total held by a set that no longer exists is a row nobody can read. Removing the
    set is the student saying they no longer have it, exactly as removing a Library item takes
    its chunks.
    """
    card_set = await get_set(session, owner_user_id, card_set_id)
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


# ---------------------------------------------------------------- the review surface ---


@dataclass(frozen=True, slots=True)
class Submitted:
    """One card's verdict as the client sent it.

    `correct` is the student's own report and is used only for a flashcard; `answer` is the
    text a quiz card is graded from. Which of the two applies is the *card's* kind, not the
    client's choice — a client cannot self-report a quiz card correct.
    """

    answer: str | None = None
    correct: bool | None = None


def _normalise(text: str) -> str:
    """A quiz answer as it is compared: casefolded, whitespace-collapsed, punctuation-trimmed.

    Deliberately a lenient *exact* match rather than a semantic one. A student answering
    "The cell." for "the cell" is right, and a student answering "the cell divides" is not
    something this module can call wrong without inventing a grader — so it does not try, and
    the endpoint's own words say so.
    """
    return " ".join(text.split()).casefold().strip(" .,;:!?،؛؟")


def verdict(card: Card, submitted: Submitted) -> tuple[str | None, bool]:
    """One card's recorded answer and correctness, or a refusal naming what is missing."""
    if card.kind is CardKind.FLASHCARD:
        if submitted.correct is None:
            raise AttemptError(
                f"card {card.id} is a flashcard: send `correct` for what you knew, not an answer."
            )
        return None, submitted.correct
    if submitted.answer is None:
        raise AttemptError(f"card {card.id} is a {card.kind.value} card and needs an `answer`.")
    return submitted.answer, _normalise(submitted.answer) == _normalise(card.answer)


async def record_attempt(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    card_set_id: uuid.UUID,
    submitted: Mapping[uuid.UUID, Submitted],
    *,
    retake_of: uuid.UUID | None = None,
) -> tuple[CardSetAttempt, tuple[CardAttempt, ...]]:
    """Grade one pass through a set — the whole of it, or one attempt's missed cards — and
    store it (§16.3).

    **Every card the attempt covers, or none.** A partial attempt is refused: `score` out of
    `total` is only a fact when every card in scope was answered, and a stored 3/10 that meant
    "answered three" would be a worse record than no record.

    **`retake_of` names the prior attempt being retaken, and that decides the scope.** The
    scope is exactly that attempt's stored `correct = false` cards — the ones the student got
    wrong, whatever the card's kind, and never a card they already had. The review must answer
    every one of them and nothing else, and the new attempt's `score` is out of a `total` that
    is the scope's size rather than the set's, which is what `retake_of_attempt_id` on the row
    records. The prior attempt is left exactly as it was: its verdicts are a fact about what
    the student answered then, and a later pass must not rewrite them.

    A prior attempt that does not exist, or is not this student's own attempt at this set, does
    not exist here either — `errors.not_found()`, the same refusal `get_set` gives, rather than
    a scope error that would tell a student the attempt is real but not theirs. A prior attempt
    with nothing wrong on it is refused as an empty scope (`AttemptError`): there is no retake
    to sit.

    The attempt and its per-card verdicts are written in the caller's transaction, so a failure
    anywhere leaves neither.
    """
    cards = await list_cards(session, owner_user_id, card_set_id)
    by_id = {card.id: card for card in cards}

    if retake_of is None:
        scope = set(by_id)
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
    attempt = CardSetAttempt(
        id=uuid.uuid4(),
        user_id=owner_user_id,
        card_set_id=card_set_id,
        score=0,
        total=len(covered),
        retake_of_attempt_id=retake_of,
    )
    session.add(attempt)
    await session.flush()

    results: list[CardAttempt] = []
    for card in covered:
        answer, correct = verdict(card, submitted[card.id])
        results.append(
            CardAttempt(
                id=uuid.uuid4(),
                attempt_id=attempt.id,
                card_id=card.id,
                answer=answer,
                correct=correct,
            )
        )
    attempt.score = sum(1 for row in results if row.correct)
    session.add_all(results)
    await session.flush()
    return attempt, tuple(results)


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
    rows = await session.execute(
        select(CardAttempt)
        .join(Card, Card.id == CardAttempt.card_id)
        .where(CardAttempt.attempt_id == attempt.id)
        .order_by(Card.order_index)
    )
    return attempt, tuple(rows.scalars().all())


def to_csv(cards: tuple[Card, ...]) -> str:
    """Question/answer pairs, with a multiple-choice card's options (§16.3's export row).

    A card's prompt and answer are untrusted text — a model can write them from retrieved
    pages — so every field is neutralised before it is written (`eulen.workspace.csv_safety`),
    which is what stops `=HYPERLINK(...)` becoming a live link the student never wrote. A
    multiple-choice card's `choices` ride in a third column: dropping them left the exported
    quiz impossible to sit, and the options are as much the card's content as its answer.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["question", "answer", "choices"])
    for card in cards:
        choices = " | ".join(neutralise(choice) for choice in card.choices) if card.choices else ""
        writer.writerow([neutralise(card.prompt), neutralise(card.answer), choices])
    return buffer.getvalue()


__all__ = [
    "MAX_ATTEMPT_HISTORY",
    "AttemptError",
    "CardShapeError",
    "DuplicateSetError",
    "Submitted",
    "attempt_results",
    "by_idempotency_key",
    "create_set",
    "delete_set",
    "get_set",
    "list_attempts",
    "list_cards",
    "list_sets",
    "record_attempt",
    "to_csv",
    "verdict",
]
