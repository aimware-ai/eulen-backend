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

**A set is `created_by=generated`.** Generation is a platform capability rather than a student's
own typing and rather than an agent task's output, and §16.3's `CardSetCreator` exists precisely so
a client can say which of the three produced a set. A set an agent task produces carries its
`source_task_id`; one generated on request carries no task.

**A set follows Eulen's skills** (§15.6): the student's, and — where a category is free and the
student gave the set a title of their own — whatever one selection call over that title picks. A
request with no words of the student's in it has nothing to select from, so none is made. The
skills a set followed are recorded on it (`CardSet.skills`).

## Model Experience

**Model-visible text:** Region A's stable prefix, then one user message (`_request`): the
instructions of the skills the set follows (`services.skills.fold`), the source passages in a
fenced block (at most `MAX_SOURCE_CHARACTERS`), how many cards and of which kind, and the rules a
card keeps. Where a selection runs, one call before it (`services.skills.selection_request`).
`GeneratedSet`'s schema rides in `response_format`, or in a trailing user message on the
structured-call fallback (`inference/structured.py`).

**Token effect:** measured with `inference/tokens.py`: 93 tokens of instruction around the
source, which dominates (up to 40,000 characters). The schema is 323 tokens, paid only on the
fallback. One call per generated set, plus each followed skill's body (468 to 550 tokens) and,
where it runs, the selection call — region A, the title and 276 tokens of menu.

**KV cache effect:** none on the shared prefix. Region A comes first and is unchanged, and the
request is one trailing user message.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final, Literal

from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.credits import refusal_error
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import Action
from eulen.accounts.models import Language, Role
from eulen.accounts.pricing.units import hold_credits, usd_of
from eulen.accounts.subscriptions import Subscription
from eulen.chat import service as chat_service
from eulen.chat.models import Message, MessageRole, Thread
from eulen.data.engine import Database
from eulen.inference.audience import Audience, briefed
from eulen.inference.client import InferenceRequest
from eulen.inference.metered import MeteredInference, request_prediction
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import ReasoningLevels, effort_for
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge import ranking
from eulen.knowledge.models import RETRIEVABLE_KINDS, CorpusChunk
from eulen.services import skills as skill_library
from eulen.services.skills import Skill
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

GENERATION_ACTION: Final = Action.WRITER_DRAFT
"""What one generation reserves (`generate`'s note) — and so what decides whether a tier may
generate at all, which `GET /v1/capabilities` publishes as `card_generation`."""

MAX_SOURCE_CHARACTERS: Final = 40_000
"""The most source text one generation is given.

Bounded because the prompt's cost is held before the call (`request_prediction`), and because a
source longer than this is a whole book, which is a summarisation problem rather than a
flashcard one."""

MAX_CARDS: Final = 50
"""The most cards one generation may produce, matching the route's own bound."""

MAX_CARD_TEXT_CHARACTERS: Final = 2_000
"""The ceiling on any one card's text: its prompt, its answer, or a single choice.

One number for the three, because the shape rule binds them together — an answer must be one
of its card's choices (`cards.CardShapeError`) — so a bound on choices tighter than the
answer's would make an accepted answer unrepresentable. It lives here because both doors to a
card read it: the model's answer is validated against `GeneratedCard` before storage, and the
hand-written route (`cards_router.CardRequest`) is held to the same ceiling, so a card the
model produced and a card a student copied back are judged by one number."""

MAX_CHOICES: Final = 10
"""The most options one multiple-choice card may carry, at either door.

The generated schema's own ceiling until the hand-written route shared it — the two paths
produce rows one review surface renders, and a student may copy a model's card into a set of
their own. Bounds the list only; the floor of two is the shape rule's
(`cards.CardShapeError`), applied where a card's coherence is judged rather than here."""

CLAIM_LEASE: Final = timedelta(minutes=25)
"""How long one generation may hold its claim before the lease lapses (§16.3, §18.5).

**Derived from the longest call this backend allows, with room to write afterwards.** A
structured call is bounded by `inference_request_timeout_seconds` — twenty minutes by default —
and the set is written inside the same hold, so twenty-five minutes covers a call that ran to
its own timeout plus the write that follows. Sizing it longer would not make the claim stronger,
only slower to recover from a worker that died holding it; sizing it shorter would let a live
attempt be duplicated, which is the one thing the claim exists to prevent. The route and the
task path read this one number, so a deployment that lengthens the call timeout has one place
to move."""


class GenerationRefusedError(ValueError):
    """The generated set could not be used — it did not parse, or a card failed the same shape
    rules a student's own set passes."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


ChoiceText = Annotated[str, StringConstraints(max_length=MAX_CARD_TEXT_CHARACTERS)]
"""One card's text — a prompt, an answer, or a single option — bounded.

No strip and no floor on the choice use: the answer-membership rule compares the string the
student sent against the options they sent, and normalising either here would change which
sets are coherent rather than only which are sized."""


class GeneratedCard(BaseModel):
    """One card the model produced, in §16.3's typed shape."""

    kind: Literal["flashcard", "multiple_choice", "short_answer"]
    prompt: str = Field(min_length=1, max_length=MAX_CARD_TEXT_CHARACTERS)
    answer: str = Field(min_length=1, max_length=MAX_CARD_TEXT_CHARACTERS)
    choices: list[ChoiceText] | None = Field(default=None, max_length=MAX_CHOICES)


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
        kinds=RETRIEVABLE_KINDS,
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


async def message_text(
    session: AsyncSession, owner_user_id: uuid.UUID, message_id: uuid.UUID, *, entitled: bool
) -> tuple[str, Thread]:
    """One answer's text and its thread, read the way the conversation itself is read.

    **Only an answer the student can read right now**: the thread is resolved through
    `chat.service.readable`, the rule every chat route applies, so a shared thread's member is
    admitted exactly as far as their plan admits them (`entitled`, their live study-group
    membership) and anyone else is told the message does not exist. A message the student sent,
    or one they deleted (§7.4), is not an answer to make cards from and does not exist here
    either.
    """
    message = await session.get(Message, message_id)
    if (
        message is None
        or message.deleted_at is not None
        or message.role is not MessageRole.ASSISTANT
    ):
        raise errors.not_found()
    thread = await chat_service.readable(
        session, message.thread_id, owner_user_id, entitled=entitled
    )
    return message.content, thread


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
    audience: Audience | None = None,
    idempotency_key: str | None = None,
    skills: Sequence[Skill] = (),
    request_text: str | None = None,
    course_id: uuid.UUID | None = None,
    origin: cards.Source | None = None,
) -> CardSet:
    """One structured call, and the set it produced (§16.3, §18.5).

    `skills` are the student's own choice, already checked (§15.6). `request_text` is what the
    student wrote for this set — its title, where they gave one — which is all a selection call
    for a free category has to go on; with none, no selection is made.

    Held before the call and charged exactly after it, through `Action.WRITER_DRAFT` and the same
    admission every other model call uses. `WRITER_DRAFT` rather than `AGENT_TASK` because
    `agent_tasks` is Max's alone (§14.1), and a set is a workspace artifact a student asks
    for: §16.3 has sets produced by *skills*, which Idle has.

    **The write happens inside the hold**, so a set Eulen could not store is a set the student
    was not charged for: a refusal inside the block releases the reservation whole and records
    what the provider billed as Eulen's (`AbsorbedCause.FAILED_ACTION`). Writing after the block
    would charge for an answer nothing came of — the failure mode this module's first version
    had.

    `idempotency_key` makes a retry return the set the first attempt wrote rather than buying a
    second answer (`cards.create_set`). `origin` is what the set was made from, stored on it so
    the material's own page can list its sets.
    """
    source = source_text[:MAX_SOURCE_CHARACTERS]
    if not source.strip():
        raise GenerationRefusedError("there is nothing to make cards from.")
    levels = metered.client.levels
    selection = skill_library.selection(
        skills,
        language=language,
        content=request_text,
        levels=levels,
        output_bound=metered.credits.settings.inference_max_output_tokens_router,
    )
    # Held at the most skill text the set could follow, and for the selection that would choose
    # it; the call itself is made with the skills actually chosen.
    held = _request(
        source=source,
        kind=kind,
        count=count,
        language=language,
        levels=levels,
        audience=audience,
        skills=selection.held,
    )

    now = datetime.now(UTC)
    predicted = request_prediction(metered.credits, metered.client, held, now)
    if selection.request is not None:
        predicted += request_prediction(metered.credits, metered.client, selection.request, now)
    admission = await metered.credits.reserve(
        subscription,
        action=GENERATION_ACTION,
        now=now,
        hold=hold_credits(usd_of(predicted)),
    )
    if admission.reservation is None:
        raise refusal_error(admission)

    try:
        async with metered.adopt(subscription, admission.reservation) as turn:
            applied = await selection.applied(turn)
            request = _request(
                source=source,
                kind=kind,
                count=count,
                language=language,
                levels=levels,
                audience=audience,
                skills=applied,
            )
            result = await turn.parse(request, GeneratedSet)
            generated = result.value
            rows, set_kind = rows_for(generated)
            return await cards.create_set(
                session,
                owner_user_id,
                title=generated.title.strip()[:300] or title[:300],
                kind=set_kind,
                created_by=CardSetCreator.GENERATED,
                skills=skill_library.identifiers(applied),
                cards=rows,
                idempotency_key=idempotency_key,
                source=origin,
                course_id=course_id,
            )
    except cards.DuplicateSetError as lost:
        # **The lease lapsed and someone else wrote the set under this key.** The write raised
        # *inside* the hold, so `adopt` has already released it: the student is charged nothing
        # for an artifact that was discarded, and the redundant call is recorded as Eulen's.
        #
        # That is the right way round, and it is the whole reason this is not a silent return:
        # the student asked once and has their set, and the second call exists only because
        # Eulen's lease — sized to fifteen minutes, released in a `finally` — did not survive a
        # failover or a clock jump. A spend nobody's result reaches is Eulen's, by the same rule
        # that gives away a released action. The alternative, charging it, is what the
        # overlapping case did before this: one artifact, two charges, and no record saying so.
        logger.warning(
            "A generation lost the write race for its key; its call is Eulen's",
            extra={"card_set_id": str(lost.existing.id)},
        )
        return lost.existing
    except (cards.CardShapeError, GenerationRefusedError) as error:
        raise GenerationRefusedError(str(error)) from error


async def generate_on_turn(
    turn: MeteredTurn,
    *,
    source_text: str,
    kind: CardSetKind,
    count: int,
    language: Language,
    skills: Sequence[Skill] = (),
) -> GeneratedSet:
    """One structured call for a set, on a metered turn the caller already holds (§16.3),
    following `skills` — the caller's, already chosen (§15.6).

    The seam an **agent task** uses (`agent/tasks.py`): a task that has already made its own
    call and holds its own reservation runs this on the *same* turn, so the set's cost is
    settled with the rest of the run rather than by a second action, and a task that fails
    part-way releases one hold rather than stranding two.
    """
    request = _request(
        source=source_text[:MAX_SOURCE_CHARACTERS],
        kind=kind,
        count=count,
        language=language,
        levels=turn.levels,
        skills=skills,
    )
    result = await turn.parse(request, GeneratedSet)
    return result.value


async def store_task_set(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    task_id: uuid.UUID,
    run_id: uuid.UUID,
    title: str,
    generated: GeneratedSet,
    skills: Sequence[str] = (),
    course_id: uuid.UUID | None = None,
) -> CardSet | None:
    """Write the set an agent task produced, tagged with the task it came from (§16.3, §14),
    and filed under the task's catalogue course, where it names one.

    **Keyed on the run, so a redelivered run cannot produce it twice.** At-least-once delivery
    (§24.3) means the same run can execute again — a worker that died between the model call and
    the checkpoint — and without a key the second attempt would store a second, identical set
    the student never asked for and cannot tell apart from the first.

    Returns `None` when the cards do not satisfy the shape rules: the task's message was already
    posted, and a card set is an extra, so a malformed one is dropped rather than failing a run
    that delivered. The run's own billing is unaffected — see `tasks._store_cards`.
    """
    try:
        rows, set_kind = rows_for(generated)
        return await cards.create_set(
            session,
            owner_user_id,
            title=title[:300],
            kind=set_kind,
            created_by=CardSetCreator.AGENT_TASK,
            source_task_id=task_id,
            skills=skills,
            cards=rows,
            idempotency_key=task_set_key(task_id, run_id),
            course_id=course_id,
        )
    except cards.DuplicateSetError as lost:
        # **The other side of `generate`'s decision, and it is the opposite one on purpose.** A
        # run that reaches here already stored this set — the lookup above is what usually
        # catches that, so this is a redelivery that raced itself — and the run's hold covers the
        # increment it delivered as well as the cards. Releasing it here would give away an
        # increment the student has already read, so the set is returned and the run settles as
        # it would have: what the run cost, once.
        logger.info(
            "A run's second attempt found the set its first attempt stored",
            extra={"task_id": str(task_id), "task_run_id": str(run_id)},
        )
        return lost.existing
    except (cards.CardShapeError, GenerationRefusedError):
        logger.warning(
            "An agent task produced a card set that failed the shape rules; it was not stored",
            extra={"task_id": str(task_id), "task_run_id": str(run_id)},
        )
        return None


def task_set_key(task_id: uuid.UUID, run_id: uuid.UUID) -> str:
    """The idempotency key of the set one task *run* produces (§16.3, §24.3).

    **The run, not the task.** A daily task is supposed to produce a new set each time it runs,
    so keying on the task would make every run after the first a no-op; keying on the run makes
    the same run's second attempt — the redelivery §24.3's at-least-once delivery allows — the
    same set.

    One function rather than an f-string at each end, because two ends read it: `store_task_set`
    writes under it, and `tasks._store_cards` *looks the set up* under it before spending a call.
    A drift between the two would not fail loudly — it would quietly turn the lookup into a
    no-op and buy a second answer on every redelivery.
    """
    return f"agent_task:{task_id}:{run_id}"


class TaskCards:
    """`agent.tasks.TaskCardSets`, as `workspace` fills it (§16.3, §4.3 B5, D3(a)).

    The three things a deadline-prep run does with a card set, in this module's own functions:
    look for the set an earlier attempt of the run stored (`task_set_key`), generate the
    flashcards on the run's metered turn (`generate_on_turn`), and store them keyed on the run
    (`store_task_set`). The worker hands one to the task runtime; `agent` imports none of it.
    """

    async def already_stored(
        self,
        session: AsyncSession,
        owner_user_id: uuid.UUID,
        *,
        task_id: uuid.UUID,
        run_id: uuid.UUID,
    ) -> bool:
        key = task_set_key(task_id, run_id)
        return await cards.by_idempotency_key(session, owner_user_id, key) is not None

    async def generate(
        self,
        turn: MeteredTurn,
        *,
        source_text: str,
        count: int,
        language: Language,
        skills: Sequence[Skill] = (),
    ) -> GeneratedSet:
        return await generate_on_turn(
            turn,
            source_text=source_text,
            kind=CardSetKind.FLASHCARDS,
            count=count,
            language=language,
            skills=skills,
        )

    async def store(
        self,
        session: AsyncSession,
        *,
        owner_user_id: uuid.UUID,
        task_id: uuid.UUID,
        run_id: uuid.UUID,
        generated: GeneratedSet,
        skills: Sequence[str] = (),
        course_id: uuid.UUID | None = None,
    ) -> None:
        await store_task_set(
            session,
            owner_user_id=owner_user_id,
            task_id=task_id,
            run_id=run_id,
            title=generated.title,
            generated=generated,
            skills=skills,
            course_id=course_id,
        )


def set_kind_of(generated: GeneratedSet) -> CardSetKind:
    """Which kind of set these cards are, from the cards themselves (§16.3).

    **Derived rather than dictated, which removes a whole class of refusal.** A set's `kind` is
    what a client renders the review surface from — a quiz is answerable, a flashcard set is
    flipped — so it has to be true of the cards it holds. Asking the model for a kind and then
    rejecting its answer when the two disagreed made an unusable set out of an otherwise good
    answer, and charged for it. Reading the kind off the cards cannot disagree with them.
    """
    if all(CardKind(card.kind) is CardKind.FLASHCARD for card in generated.cards):
        return CardSetKind.FLASHCARDS
    if all(CardKind(card.kind) is not CardKind.FLASHCARD for card in generated.cards):
        return CardSetKind.QUIZ
    # A mixed answer is neither: a flashcard set with a checkable question in it would render a
    # surface that cannot present it, and a quiz whose cards have no answers to check is not a
    # quiz. Refused rather than coerced, and the prompt asks for one or the other.
    raise GenerationRefusedError("the assistant mixed flashcard and quiz cards in one set.")


def rows_for(
    generated: GeneratedSet,
) -> tuple[list[tuple[CardKind, str, str, list[str] | None]], CardSetKind]:
    """A generated set as `create_set`'s rows and the kind those rows make it."""
    kind = set_kind_of(generated)
    rows: list[tuple[CardKind, str, str, list[str] | None]] = [
        (CardKind(card.kind), card.prompt, card.answer, card.choices) for card in generated.cards
    ]
    if not rows:  # pragma: no cover — `GeneratedSet` requires at least one card
        raise GenerationRefusedError("the assistant produced no cards.")
    return rows, kind


_FOR: Final[Mapping[Role, str]] = {
    Role.STUDENT: "They will revise from the set themselves. ",
    Role.LECTURER: (
        "The set is for their students to revise from: pitch it at them, at the level of the "
        "course the material belongs to. "
    ),
    Role.RESEARCHER: (
        "The set is for keeping hold of the material: prefer its claims, methods, findings and "
        "limits to its definitions. "
    ),
}
"""Whom the cards are for, which decides what is worth asking on them (§5.5, §16.3)."""


def _request(
    *,
    source: str,
    kind: CardSetKind,
    count: int,
    language: Language,
    levels: ReasoningLevels,
    audience: Audience | None = None,
    skills: Sequence[Skill] = (),
) -> InferenceRequest:
    """One structured call asking for a set in §16.3's shape, behind the instructions of the
    skills it follows (`services.skills.fold`).

    The schema is not restated: `Turn.parse` appends `GeneratedSet`'s own JSON schema, so what
    the model is asked for and what this module validates are one object.
    """
    expected = (
        "flashcard cards (kind `flashcard`)"
        if kind is CardSetKind.FLASHCARDS
        else "quiz cards (kind `multiple_choice` or `short_answer`)"
    )
    role = audience.role if audience is not None else None
    return InferenceRequest(
        messages=(
            region_a(language),
            WireMessage.user(
                skill_library.fold(
                    skills,
                    briefed(audience, "Build a set of cards from the passages below.") + "\n\n"
                    f"```\n{source}\n```\n\n"
                    f"{_FOR[role] if role is not None else ''}"
                    f"Write at most {count} {expected}, each testing one thing the passages "
                    "actually say. Give the set a short, specific title. Ask about what matters "
                    "rather than about trivia, and never ask about something the passages do not "
                    "state. For a multiple-choice card, give at least two plausible choices with "
                    "exactly one of them correct.",
                )
            ),
        ),
        purpose=Purpose.AGENT_TASK,
        effort=effort_for(Purpose.AGENT_TASK, levels.internal, levels),
    )


__all__ = [
    "CLAIM_LEASE",
    "MAX_CARDS",
    "MAX_SOURCE_CHARACTERS",
    "GeneratedCard",
    "GeneratedSet",
    "GenerationRefusedError",
    "TaskCards",
    "document_text",
    "generate",
    "generate_on_turn",
    "library_item_text",
    "rows_for",
    "set_kind_of",
    "store_task_set",
    "task_set_key",
]
