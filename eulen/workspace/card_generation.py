"""Generating flashcards and quizzes from the student's own material (§16.3, §18.5).

**One model call, one typed set.** §16.3 requires "a typed shape per card kind", so the call
is structured rather than prose: the model answers with the set and its cards, `Turn.parse`
validates that answer against `GeneratedSet` before anything is stored, and `cards.create_set`
applies the same shape rules a student's own hand-written set passes. A generation that does
not satisfy either is refused with a reason rather than stored half-valid.

**The source is read through the retrieval gates, not around them.** A Library item may be a
bookmark pointing at a document the student did not create, or their own upload, or an
imported record; the text behind it is read with `ranking.eligible`'s predicates — the licence
gate, the tenant filter, current chunks only — so a generation can no more quote an uncleared
or another student's document than a turn can. Reusing that function rather than restating its
predicates is the point: a second copy of the gate is a second place for it to be got wrong.

**A set is `created_by=skill`.** Generation is a platform capability rather than a student's own
typing and rather than an agent task's output, and §16.3's `CardSetCreator` exists precisely so
a client can say which of the three produced a set. A set an agent task produces carries its
`source_task_id`; one a skill produces carries no task.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Final, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.credits import refusal_error
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import Action
from eulen.accounts.models import Language, ReasoningTemperature
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.inference.client import InferenceRequest
from eulen.inference.metered import MeteredInference, request_bound
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import effort_for
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge import library as rungs
from eulen.knowledge import ranking
from eulen.knowledge.models import CorpusChunk
from eulen.workspace import cards, writer_content
from eulen.workspace.models import (
    CardKind,
    CardSet,
    CardSetCreator,
    CardSetKind,
    Document,
    EditorKind,
)

logger = logging.getLogger(__name__)

GENERATION_TEMPERATURE: Final = ReasoningTemperature.LOW
"""Fixed low, as every task-shaped call here is; `Purpose.AGENT_TASK` requires one."""

MAX_SOURCE_CHARACTERS: Final = 40_000
"""The most source text one generation is given.

Bounded because the prompt's cost is held before the call (`request_bound`), and because a
source longer than this is a whole book, which is a summarisation problem rather than a
flashcard one."""

MAX_CARDS: Final = 50
"""The most cards one generation may produce, matching the route's own bound."""


class GenerationRefusedError(ValueError):
    """The generated set could not be used — it did not parse, or a card failed the same shape
    rules a student's own set passes."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class GeneratedCard(BaseModel):
    """One card the model produced, in §16.3's typed shape."""

    kind: Literal["flashcard", "multiple_choice", "short_answer"]
    prompt: str = Field(min_length=1, max_length=2_000)
    answer: str = Field(min_length=1, max_length=2_000)
    choices: list[str] | None = Field(default=None, max_length=10)


class GeneratedSet(BaseModel):
    """The whole answer: a title and the cards."""

    title: str = Field(min_length=1, max_length=300)
    cards: list[GeneratedCard] = Field(min_length=1, max_length=MAX_CARDS)


def document_text(document: Document, *, diagram_max_characters: int) -> str:
    """A Writer document's prose, or a refusal for an editor that has none.

    Only `doc` carries prose a question can be asked about. A spreadsheet's cells and a deck's
    bullets are not a passage, and generating questions from them would be inventing a text
    the student never wrote.
    """
    if document.kind is not EditorKind.DOC:
        raise GenerationRefusedError(
            "cards are generated from a document, not a spreadsheet or a slide deck."
        )
    parsed = writer_content.validate(
        document.kind, document.content, diagram_max_characters=diagram_max_characters
    )
    assert isinstance(parsed, writer_content.DocContent)
    return writer_content.plain_text(parsed)


async def library_item_text(
    session: AsyncSession, owner_user_id: uuid.UUID, document_id: uuid.UUID
) -> str:
    """The retrievable text behind a Library item, through §10.3.1's gates and §32.21's.

    The caller resolves a bookmark to the document it points at before this — §10.6's scope
    already treats a Library item as the document it names (`knowledge/library.py`), and this
    is the same resolution for the same reason.

    Read with `ranking.eligible` rather than with a fresh predicate, so what a generation may
    quote is exactly what a turn may ground on: licence-cleared, the student's own or the
    corpus's, and not superseded.
    """
    statement = ranking.eligible(
        select(CorpusChunk.text).order_by(CorpusChunk.order_index),
        kinds=rungs.RETRIEVABLE_KINDS,
        user_id=owner_user_id,
        document_ids=(document_id,),
    )
    rows = await session.execute(statement)
    text = "\n\n".join(rows.scalars())
    if not text.strip():
        raise GenerationRefusedError(
            "there is no readable text behind that item to make cards from."
        )
    return text


async def generate(
    database: Database,
    session: AsyncSession,
    *,
    metered: MeteredInference,
    subscription: Subscription,
    owner_user_id: uuid.UUID,
    source_text: str,
    title: str,
    kind: CardSetKind,
    count: int,
    language: Language,
) -> CardSet:
    """One structured call, and the set it produced (§16.3, §18.5).

    Held before the call and charged exactly after it, through `Action.AGENT_TASK` and the same
    admission every other model call uses. The set is written only once its cards have passed
    both the model's schema and `cards.create_set`'s own rules, so a malformed answer leaves
    nothing behind but the charge for a call that was actually made.
    """
    source = source_text[:MAX_SOURCE_CHARACTERS]
    if not source.strip():
        raise GenerationRefusedError("there is nothing to make cards from.")
    request = _request(source=source, kind=kind, count=count, language=language)

    now = datetime.now(UTC)
    async with database.session() as hold_session:
        admission = await metered.credits.reserve(
            hold_session,
            subscription,
            action=Action.AGENT_TASK,
            now=now,
            hold=hold_credits(usd_of(request_bound(metered.credits, metered.client, request, now))),
        )
    if admission.reservation is None:
        raise refusal_error(admission)

    async with metered.adopt(subscription, admission.reservation) as turn:
        result = await turn.parse(request, GeneratedSet)
    generated = result.value
    rows = _rows_for(kind, generated)

    try:
        return await cards.create_set(
            session,
            owner_user_id,
            title=generated.title.strip()[:300] or title[:300],
            kind=kind,
            created_by=CardSetCreator.SKILL,
            cards=rows,
        )
    except cards.CardShapeError as error:
        raise GenerationRefusedError(str(error)) from error


async def generate_on_turn(
    turn: MeteredTurn,
    *,
    source_text: str,
    kind: CardSetKind,
    count: int,
    language: Language,
) -> GeneratedSet:
    """One structured call for a set, on a metered turn the caller already holds (§16.3).

    The seam an **agent task** uses (`agent/tasks.py`): a task that has already made its own
    call and holds its own reservation runs this on the *same* turn, so the set's cost is
    settled with the rest of the run rather than by a second action, and a task that fails
    part-way releases one hold rather than stranding two.
    """
    request = _request(
        source=source_text[:MAX_SOURCE_CHARACTERS], kind=kind, count=count, language=language
    )
    result = await turn.parse(request, GeneratedSet)
    return result.value


async def store_task_set(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    task_id: uuid.UUID,
    title: str,
    kind: CardSetKind,
    generated: GeneratedSet,
) -> CardSet | None:
    """Write a set an agent task produced, tagged with the task it came from (§16.3, §14).

    Separate from `generate` because the call has already happened: `_run_deadline_prep` makes
    one model call that is both the study material it posts and — when it answers in this shape
    — the cards it stores, so the set is written from what was already parsed rather than by a
    second call. Returns `None` where the cards do not satisfy the shape rules, because a task
    whose prose was fine must not fail for a malformed card: the message it posted is the
    result, and the set is a bonus.
    """
    try:
        return await cards.create_set(
            session,
            owner_user_id,
            title=title[:300],
            kind=kind,
            created_by=CardSetCreator.AGENT_TASK,
            source_task_id=task_id,
            cards=_rows_for(kind, generated),
        )
    except (cards.CardShapeError, GenerationRefusedError):
        # Both halves of the shape rule: the set/card mismatch is refused before the write
        # (`_rows_for`) and the per-card rules are refused by `create_set` itself.
        logger.warning(
            "An agent task produced a card set that failed the shape rules; it was not stored",
            extra={"task_id": str(task_id)},
        )
        return None


def _rows_for(
    kind: CardSetKind, generated: GeneratedSet
) -> list[tuple[CardKind, str, str, list[str] | None]]:
    """A generated set as `create_set`'s rows, refused where the shapes disagree.

    A quiz of flashcards and a flashcard set of multiple choice are both answers to a question
    the student did not ask, and silently accepting one would make the set's own `kind` a lie.
    """
    allowed = (
        {CardKind.FLASHCARD}
        if kind is CardSetKind.FLASHCARDS
        else {CardKind.MULTIPLE_CHOICE, CardKind.SHORT_ANSWER}
    )
    rows: list[tuple[CardKind, str, str, list[str] | None]] = []
    for card in generated.cards:
        card_kind = CardKind(card.kind)
        if card_kind not in allowed:
            raise GenerationRefusedError(f"a {kind.value} set cannot contain a {card.kind} card.")
        rows.append((card_kind, card.prompt, card.answer, card.choices))
    if not rows:  # pragma: no cover — `GeneratedSet` requires at least one card
        raise GenerationRefusedError("the assistant produced no cards.")
    return rows


def _request(*, source: str, kind: CardSetKind, count: int, language: Language) -> InferenceRequest:
    """One structured call asking for a set in §16.3's shape.

    The schema is not restated: `Turn.parse` appends `GeneratedSet`'s own JSON schema, so what
    the model is asked for and what this module validates are one object.
    """
    expected = (
        "flashcard cards (kind `flashcard`)"
        if kind is CardSetKind.FLASHCARDS
        else "quiz cards (kind `multiple_choice` or `short_answer`)"
    )
    return InferenceRequest(
        messages=(
            region_a(language),
            WireMessage.user(
                "Build a set of study material from the passages below.\n\n"
                f"```\n{source}\n```\n\n"
                f"Write at most {count} {expected}, each testing one thing the passages "
                "actually say. Give the set a short, specific title. Ask about what matters "
                "rather than about trivia, and never ask about something the passages do not "
                "state. For a multiple-choice card, give at least two plausible choices with "
                "exactly one of them correct."
            ),
        ),
        purpose=Purpose.AGENT_TASK,
        effort=effort_for(Purpose.AGENT_TASK, GENERATION_TEMPERATURE),
    )


__all__ = [
    "GENERATION_TEMPERATURE",
    "MAX_CARDS",
    "MAX_SOURCE_CHARACTERS",
    "GeneratedCard",
    "GeneratedSet",
    "GenerationRefusedError",
    "document_text",
    "generate",
    "generate_on_turn",
    "library_item_text",
    "store_task_set",
]
