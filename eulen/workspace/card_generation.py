"""Generating flashcards and quizzes from the student's own material (§16.3, §18.5).

**A typed set.** §16.3 requires "a typed shape per card kind", so a call
is structured rather than prose: the model answers with the set and its cards, `Turn.parse`
validates that answer against `GeneratedSet` before anything is stored, and `cards.create_set`
applies the same shape rules a student's own hand-written set passes. A generation that does
not satisfy either is refused with a reason rather than stored half-valid.

**The whole source is read, whatever its length** (§32.134; founder instruction, 2026-12-22).
Material that fits the context budget is one call. Longer material is divided where its own
paragraphs end (`_sections`), each section is asked for its share of the cards, side by side, and
one last call chooses the set from everything they wrote: at most the number asked for, none asking
what another asks, under one title (`_written`). Every section writes at least one card, so a book
with more sections than cards asked for is still read to its end and the choice is made over all of
it. One action covers every call, and it is admitted only where the 31-day cost ceiling has
room for what all of them are predicted to cost, so material the ceiling would cut short is
refused before anything is spent, and is never quietly cut to a part it has room for.

**Each card says why, and where.** The model gives the words of the material an answer rests on,
and the page shown is the one those words are found on (`card_material.Material.evidence`); a card
whose words are not in the material keeps its answer and names no place. A student who wants cards
on part of a file chooses its pages, and only those are read.

**The source is read through the retrieval gates, not around them.** A Library item may be a
bookmark pointing at a document the student did not create, or their own upload, or an
imported record; the text behind it is read with `ranking.eligible`'s predicates — the licence
gate, the tenant filter, current chunks only — so a generation can no more quote an uncleared
or another student's document than a turn can. Reusing that function rather than restating its
predicates is the point: a second copy of the gate is a second place for it to be got wrong.

**A set is written in the language of its material** (founder, 2026-12-30; §32.158), never the one
the person reads Eulen in: a file, a Writer document, an answer in a conversation, or the passages
a preparation retrieved. Region A says to reply in the language the person writes in, and these
calls hold none of their words, so the request says the language itself, last (`_LANGUAGE`). The
model follows the passages rather than being told a language by name, because what could be
detected here is the script and not the language (`knowledge.text.dominant_language`): Persian
would be called Arabic and French English. A part of a longer text can be mostly in another
language than the whole, so every part is shown the same lines from across the whole (`_across`)
and told to write in the main language of that; the choice, which reads only the cards, names the
set in theirs.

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
fenced block — all of them, or one section, which is then said to be one part of a longer text —
how many cards and of which kind (`_ASK`), the questions an exam's earlier preparations already
asked where there were any, the rules a card keeps, what it carries beside its answer
(`_EVIDENCE`), and, last, the language to write in (`_LANGUAGE`), behind the lines from across the
whole text where the passages are a section of it (`_PART_LANGUAGE`). Where the source took several
sections, one call after them (`_choice_request`) that reads the cards they wrote, numbered, and
ends with the language of the title. Where a selection runs, one
call before it (`services.skills.selection_request`). The answer's schema rides in
`response_format`, or in a trailing user message on the structured-call fallback
(`inference/structured.py`).

**Token effect:** measured with `inference/tokens.py`: 200 tokens of instruction around the
source for flashcards, 224 for a quiz and 231 for key terms, 62 of them the language to write in,
beside the source, which dominates (up to the context budget in one call, and the whole source
across them). The schema is 405 tokens, paid only on the fallback. Each card's answer also carries
its reason and its quotation. One call per generated set; for a source longer than the context
budget, one per section (40 tokens more each, and the lines from across the whole text, about 160
in English and 300 in Arabic) and the choice, 95 tokens around the cards it chooses from with a
schema of 118.
Plus, on each call that writes cards, each followed skill's body (468 to 550 tokens) and, where it
runs, the selection call — region A, the title and 276 tokens of menu. Questions already asked
cost what they say, about 20 tokens each. Where an answer holds Chinese characters its call was
not given, at most four short calls write those passages again, on the same hold
(`chat.script_guard`, §32.154).

**KV cache effect:** none on the shared prefix. Region A comes first and is unchanged, and each
request is one trailing user message.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Final, Literal, NamedTuple

from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.credits import refusal_error
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import Action
from eulen.accounts.models import Language, Role
from eulen.accounts.subscriptions import Subscription
from eulen.chat import script_guard
from eulen.chat import service as chat_service
from eulen.chat.models import Message, MessageRole, Thread
from eulen.data.engine import Database
from eulen.inference import caller
from eulen.inference.audience import Audience, briefed
from eulen.inference.client import InferenceRequest
from eulen.inference.metered import MeteredInference, predicted_cost, request_prediction
from eulen.inference.metered import Turn as MeteredTurn
from eulen.inference.prompt import region_a
from eulen.inference.reasoning import ReasoningLevels, effort_for
from eulen.inference.tokens import count_prompt, count_text
from eulen.inference.wire import Message as WireMessage
from eulen.inference.wire import serialise
from eulen.knowledge import passages as knowledge_passages
from eulen.knowledge import ranking
from eulen.knowledge.models import RETRIEVABLE_KINDS, CorpusChunk
from eulen.knowledge.passages import Passage
from eulen.services import skills as skill_library
from eulen.services.skills import Skill
from eulen.workspace import cards, writer_content
from eulen.workspace.card_material import Material, Pages, Piece, retrieved, whole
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

CLAIM_LEASE: Final = timedelta(minutes=65)
"""How long one generation may keep its claim before the lease lapses (§16.3, §18.5).

**Derived from the longest call this backend allows, with room to write afterwards.** A
structured call is bounded by `inference_request_timeout_seconds` — twenty minutes by default —
and a generation makes at most three one after another, however long its source: the skill
selection, the sections, which run side by side, and the choice among their cards. The set is
written inside the same action, so sixty-five minutes covers three calls that each ran to its own
timeout plus the write that follows, and stays inside the two hours an action may live
(`metering_concurrency_lease_seconds`). Sizing it longer would not make the claim stronger,
only slower to recover from a worker that died holding it; sizing it shorter would let a live
attempt be duplicated, which is the one thing the claim exists to prevent. The route and the
task path read this one number, so a deployment that lengthens the call timeout has one place
to move."""


class GenerationRefusedError(ValueError):
    """What was asked, or what came back, could not be used: a source with nothing to make cards
    from, or a card that failed the shape rules a student's own set passes."""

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
    explanation: ChoiceText | None = None
    quote: ChoiceText | None = None


class GeneratedSet(BaseModel):
    """The whole answer: a title and the cards."""

    title: str = Field(min_length=1, max_length=300)
    cards: list[GeneratedCard] = Field(min_length=1, max_length=MAX_CARDS)


class ChosenCards(BaseModel):
    """Which of the sections' cards make the set, by number, and what the set is called."""

    title: str = Field(min_length=1, max_length=300)
    keep: list[int] = Field(min_length=1, max_length=MAX_CARDS)


def document_material(document: Document, *, diagram_max_characters: int) -> Material:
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
    return whole(writer_content.plain_text(parsed), title=document.title)


def on_pages(found: Sequence[int | None], pages: Pages) -> list[bool]:
    """Which stretches of a file, each with the page it was read from, are on `pages`.

    One whose page could not be told is kept where the pages known on either side of it allow it
    to be there: left out, it would be missing from the set with nothing saying so. A file with no
    page known anywhere has none of them on any page."""
    after: list[int | None] = []
    following: int | None = None
    for page in reversed(found):
        following = page if page is not None else following
        after.append(following)
    after.reverse()
    kept: list[bool] = []
    before: int | None = None
    for page, later in zip(found, after, strict=True):
        before = page if page is not None else before
        kept.append(
            (before is not None or later is not None)
            and (before is None or before <= pages.last)
            and (later is None or later >= pages.first)
        )
    return kept


async def library_item_material(
    session: AsyncSession,
    owner_user_id: uuid.UUID,
    document_id: uuid.UUID,
    *,
    title: str,
    pages: Pages | None = None,
) -> Material:
    """The retrievable text behind a Library item — all of it, or `pages` of it — through
    §10.3.1's gates and §32.21's.

    The caller resolves a bookmark to the document it points at before this — §10.6's scope
    already treats a Library item as the document it names (`knowledge/library.py`), and this
    is the same resolution for the same reason.

    Read with `ranking.eligible` rather than with a fresh predicate, so what a generation may
    quote is exactly what a turn may ground on: licence-cleared, the student's own or the
    corpus's, and not superseded.
    """
    statement = ranking.eligible(
        select(
            CorpusChunk.text,
            CorpusChunk.carried_characters,
            CorpusChunk.page,
            CorpusChunk.order_index,
        ).order_by(CorpusChunk.order_index),
        kinds=RETRIEVABLE_KINDS,
        user_id=owner_user_id,
        document_ids=(document_id,),
    )
    rows = (await session.execute(statement)).all()
    if pages is not None:
        kept = on_pages([row.page for row in rows], pages)
        rows = [row for row, here in zip(rows, kept, strict=True) if here]
    pieces = tuple(
        Piece(
            text=row.text,
            # What a chunk repeats is only a repeat where the chunk before it is here too.
            carried=(
                row.carried_characters
                if index and rows[index - 1].order_index == row.order_index - 1
                else 0
            ),
            page=row.page,
            title=title,
            document_id=document_id,
        )
        for index, row in enumerate(rows)
    )
    if not any(piece.text.strip() for piece in pieces):
        raise GenerationRefusedError(
            "there is no readable text on those pages to make cards from."
            if pages is not None
            else "there is no readable text behind that item to make cards from."
        )
    return Material(pieces=pieces)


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


@dataclass(frozen=True, slots=True)
class Composed:
    """A set as it was written and checked, which nothing has stored yet."""

    generated: GeneratedSet
    rows: list[cards.NewCard]
    kind: CardSetKind
    skills: tuple[Skill, ...]
    reservation_id: uuid.UUID


async def compose[T](
    *,
    metered: MeteredInference,
    subscription: Subscription,
    material: Material,
    kind: CardSetKind,
    count: int,
    language: Language,
    audience: Audience | None = None,
    skills: Sequence[Skill] = (),
    caller_instructions: str | None = None,
    request_text: str | None = None,
    keep: Callable[[Composed], Awaitable[T]],
) -> T:
    """The set `generate` would make, handed to `keep` instead of the card list: admitted,
    written, checked and charged in the same way. What the Eulen Kit gives a program (§16.7), whose
    cards are its own to keep and no business of the owner's card list. `keep` runs inside the
    metered action, so a set its caller could not store is not charged for. `caller_instructions`
    are that program's (`inference.caller`)."""
    return await _made(
        metered=metered,
        subscription=subscription,
        material=material,
        kind=kind,
        count=count,
        language=language,
        audience=audience,
        skills=skills,
        caller_instructions=caller_instructions,
        request_text=request_text,
        store=keep,
    )


async def generate(
    database: Database,
    *,
    metered: MeteredInference,
    subscription: Subscription,
    owner_user_id: uuid.UUID,
    material: Material,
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
    """The set made from the whole of `material` (§16.3, §18.5, §32.134).

    `skills` are the student's own choice, already checked (§15.6). `request_text` is what the
    student wrote for this set — its title, where they gave one — which is all a selection call
    for a free category has to go on; with none, no selection is made.

    Admitted before the first call, with room under the cost ceiling for every call the source
    needs, and charged exactly after the last, through `Action.WRITER_DRAFT` and the same
    admission every other model call uses. `WRITER_DRAFT` rather than `AGENT_TASK` because
    `agent_tasks` is Max's alone (§14.1), and a set is a workspace artifact a student asks
    for: §16.3 has sets produced by *skills*, which Idle has.

    **The write happens inside the action**, so a set Eulen could not store is a set the student
    was not charged for: a refusal inside the block releases the action and records
    what the provider billed as Eulen's (`AbsorbedCause.FAILED_ACTION`). Writing after the block
    would charge for an answer nothing came of — the failure mode this module's first version
    had. It is made in a session of its own on `database`, opened once the cards are written, so
    no connection is held while the model answers (`inference/metered.py`).

    `idempotency_key` makes a retry return the set the first attempt wrote rather than buying a
    second answer (`cards.create_set`). `origin` is what the set was made from, stored on it so
    the material's own page can list its sets.
    """

    async def store(composed: Composed) -> CardSet:
        async with database.session() as session:
            return await cards.create_set(
                session,
                owner_user_id,
                title=composed.generated.title.strip()[:300] or title[:300],
                kind=composed.kind,
                created_by=CardSetCreator.GENERATED,
                skills=skill_library.identifiers(composed.skills),
                cards=composed.rows,
                idempotency_key=idempotency_key,
                source=origin,
                course_id=course_id,
            )

    try:
        return await _made(
            metered=metered,
            subscription=subscription,
            material=material,
            kind=kind,
            count=count,
            language=language,
            audience=audience,
            skills=skills,
            caller_instructions=None,
            request_text=request_text,
            store=store,
        )
    except cards.DuplicateSetError as lost:
        # **The lease lapsed and someone else wrote the set under this key.** The write raised
        # *inside* the action, so `adopt` has already released it: the student is charged nothing
        # for an artifact that was discarded, and the redundant call is recorded as Eulen's.
        #
        # That is the right way round, and it is the whole reason this is not a silent return:
        # the student asked once and has their set, and the second call exists only because
        # Eulen's lease (`CLAIM_LEASE`, released in a `finally`) did not survive a
        # failover or a clock jump. A spend nobody's result reaches is Eulen's, by the same rule
        # that gives away a released action. The alternative, charging it, is what the
        # overlapping case did before this: one artifact, two charges, and no record saying so.
        logger.warning(
            "A generation lost the write race for its key; its call is Eulen's",
            extra={"card_set_id": str(lost.existing.id)},
        )
        return lost.existing


async def _made[T](
    *,
    metered: MeteredInference,
    subscription: Subscription,
    material: Material,
    kind: CardSetKind,
    count: int,
    language: Language,
    audience: Audience | None,
    skills: Sequence[Skill],
    caller_instructions: str | None,
    request_text: str | None,
    store: Callable[[Composed], Awaitable[T]],
) -> T:
    """Admit, write and check one set, and hand it to `store` inside the action, so a set that
    could not be kept is not charged for."""
    source_text = material.text
    if not source_text.strip():
        raise GenerationRefusedError("there is nothing to make cards from.")
    levels = metered.client.levels
    selection = skill_library.selection(
        skills,
        language=language,
        content=request_text,
        levels=levels,
        output_bound=metered.credits.settings.inference_max_output_tokens_router,
    )

    def requests(sections: Sequence[str], following: Sequence[Skill]) -> list[InferenceRequest]:
        """One call per section, each asked for its share of the cards, rounded up."""
        total = sum(map(len, sections))
        lines = _across(source_text) if len(sections) > 1 else ""
        return [
            _request(
                source=section,
                kind=kind,
                count=-(-count * len(section) // total) if total else count,
                language=language,
                levels=levels,
                audience=audience,
                skills=following,
                caller_instructions=caller_instructions,
                part=Part(number, len(sections), lines) if len(sections) > 1 else None,
            )
            for number, section in enumerate(sections, start=1)
        ]

    now = datetime.now(UTC)

    def planned() -> tuple[list[str], Decimal]:
        """The sections the source is read in, and what reading all of them is predicted to
        cost. Predicted at the most skill text the set could follow, and with the selection that
        would choose it; the calls themselves are made with the skills actually chosen."""
        # Framed as a section, the longest a call that writes cards is.
        frame, _ = requests(["", ""], selection.held)
        sections = _sections(source_text, _window(metered, frame))
        calls = requests(sections, selection.held)
        if selection.request is not None:
            calls.append(selection.request)
        predicted = sum(
            (request_prediction(metered.credits, metered.client, call, now) for call in calls),
            Decimal(0),
        )
        if len(sections) > 1:
            predicted += _choice_prediction(metered, len(sections), count, language, now)
        return sections, predicted

    # On a worker thread: counting a whole book's tokens is seconds of CPU the event loop would
    # otherwise spend serving nobody else.
    sections, predicted = await asyncio.to_thread(planned)
    admission = await metered.credits.reserve(
        subscription, action=GENERATION_ACTION, now=now, room=predicted
    )
    if admission.reservation is None:
        raise refusal_error(admission)

    try:
        async with metered.adopt(subscription, admission.reservation) as turn:
            applied = await selection.applied(turn)
            generated = await _written(
                turn, requests(sections, applied), count=count, language=language
            )
            # Off the event loop for `Material.evidence`'s reason.
            rows, set_kind = await asyncio.to_thread(rows_for, generated, material, asked=kind)
            return await store(
                Composed(generated, rows, set_kind, tuple(applied), admission.reservation.id)
            )
    except (cards.CardShapeError, GenerationRefusedError) as error:
        raise GenerationRefusedError(str(error)) from error


def _window(metered: MeteredInference, frame: InferenceRequest) -> int:
    """The most source text one call reads, in tokens: the context budget (§8.1) less `frame`,
    the same call with no source in it. The budget is the bound every other prompt is held to; the
    answer has an output bound of its own and takes nothing from it."""
    settings = metered.credits.settings
    return settings.context_budget_tokens - count_prompt(
        serialise(frame.messages, attachment_byte_budget=settings.inference_attachment_byte_budget),
        effort=frame.effort,
    )


def _sections(text: str, window: int) -> list[str]:
    """`text` in order, in sections of at most `window` tokens, nothing left out but blank space.

    Halved until each part fits, so sections come out of similar length, and cut at the last
    paragraph, else line, else word, that ends in the quarter before the middle. Text with none of
    them there is cut at the middle: a boundary is a preference and reading everything is not."""
    if count_text(text) <= window:
        return [text] if text.strip() else []
    middle = len(text) // 2
    cut = next(
        (
            at + len(boundary)
            for boundary in ("\n\n", "\n", " ")
            if (at := text.rfind(boundary, middle // 2, middle)) != -1
        ),
        middle,
    )
    return [*_sections(text[:cut], window), *_sections(text[cut:], window)]


_LINES: Final = 8
_LINE_CHARACTERS: Final = 80


def _across(text: str) -> str:
    """The first words of each eighth of `text`: what every section is shown of the whole, so that
    all of them write in its main language and not each in its own."""
    starts = (len(text) * number // _LINES for number in range(_LINES))
    lines = (" ".join(text[at : at + _LINE_CHARACTERS].split()) for at in starts)
    return "\n".join(line for line in lines if line)


async def _all[T](calls: Sequence[Coroutine[Any, Any, T]]) -> list[T]:
    """Run `calls` together, and if one fails cancel the rest and raise its error, so nothing is
    still being generated once the action it was charged to has been released."""
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(call) for call in calls]
    except BaseExceptionGroup as failed:
        raise failed.exceptions[0] from None
    return [task.result() for task in tasks]


async def _answered[T: BaseModel](
    turn: MeteredTurn, request: InferenceRequest, model: type[T]
) -> T:
    """`request`'s structured answer, with Chinese characters the call was not given written
    again by calls on the same hold (`chat.script_guard.Guard`, §32.154). Nobody typed a request
    for a set, so only the source decides: a set made from a source that is itself Chinese is
    left as written, and a term any other source holds is in what the call was given."""
    answer = (await turn.parse(request, model)).value
    return await script_guard.Guard(
        script_guard.shown(request.messages),
        request.purpose,
        turn.complete,
        turn.levels,
        person="",
    ).value(answer)


async def _written(
    turn: MeteredTurn, requests: Sequence[InferenceRequest], *, count: int, language: Language
) -> GeneratedSet:
    """One set of at most `count` cards from every section's call.

    One section's answer is the set. Several are candidates for one: a card that asks what an
    earlier one asked, word for word, is dropped here, and one call over the rest chooses the set
    and names it, which is the judgement of what matters across the whole source that no section
    could make alone. The cards kept are in the source's order."""
    drafts = await _all([_answered(turn, call, GeneratedSet) for call in requests])
    if len(drafts) == 1:
        return drafts[0].model_copy(update={"cards": drafts[0].cards[:count]})
    distinct: dict[str, GeneratedCard] = {}
    for draft in drafts:
        for card in draft.cards:
            distinct.setdefault(" ".join(card.prompt.casefold().split()), card)
    candidates = list(distinct.values())
    answer = await _answered(
        turn,
        _choice_request(candidates, count=count, language=language, levels=turn.levels),
        ChosenCards,
    )
    numbered = range(1, len(candidates) + 1)
    kept = [number for number in dict.fromkeys(answer.keep) if number in numbered][:count]
    if not kept:
        raise GenerationRefusedError("the assistant chose none of the cards it wrote.")
    return GeneratedSet(
        title=answer.title, cards=[candidates[number - 1] for number in sorted(kept)]
    )


def _choice_prediction(
    metered: MeteredInference, sections: int, count: int, language: Language, at: datetime
) -> Decimal:
    """What choosing among the sections' cards is predicted to cost: its prompt is what the
    sections are predicted to write, which does not exist yet."""
    frame = _choice_request((), count=count, language=language, levels=metered.client.levels)
    written = metered.credits.predicted_output(
        frame.purpose.value,
        frame.effort,
        cap=metered.client.max_output_tokens(frame.effort),
        at=at,
    )
    framing = count_prompt(serialise(frame.messages, attachment_byte_budget=0), effort=frame.effort)
    return predicted_cost(
        metered.credits,
        metered.client,
        input_tokens=framing + sections * written,
        purpose=frame.purpose,
        effort=frame.effort,
        at=at,
    )


async def generate_on_turn(
    turn: MeteredTurn,
    *,
    source: str,
    kind: CardSetKind,
    count: int,
    language: Language,
    skills: Sequence[Skill] = (),
    asked: Sequence[str] = (),
) -> GeneratedSet:
    """One structured call for a set, on a metered turn the caller already has open (§16.3),
    following `skills` — the caller's, already chosen (§15.6) — and asking none of `asked`, the
    questions its earlier sets already hold.

    One call, whole: what a task reads is the passages its retrieval kept, which sit far
    inside the context budget.

    The seam an **agent task** uses (`agent/tasks.py`): a task that has already made its own
    call and has its own action open runs this on the *same* turn, so the set's cost is
    settled with the rest of the run rather than by a second action, and a task that fails
    part-way releases one action rather than stranding two.
    """
    request = _request(
        source=source,
        kind=kind,
        count=count,
        language=language,
        levels=turn.levels,
        skills=skills,
        asked=asked,
    )
    return await _written(turn, [request], count=count, language=language)


async def store_task_set(
    session: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    task_id: uuid.UUID,
    run_id: uuid.UUID,
    draft: TaskDraft,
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
        rows, set_kind = rows_for(draft.generated, draft.material)
        return await cards.create_set(
            session,
            owner_user_id,
            title=draft.generated.title,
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
        # catches that, so this is a redelivery that raced itself — and the run's action covers the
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


@dataclass(frozen=True, slots=True)
class TaskDraft:
    """The set a run generated, with the material its cards' words are looked for in."""

    generated: GeneratedSet
    material: Material


class TaskCards:
    """`agent.tasks.TaskCardSets`, as `workspace` fills it (§16.3, §4.3 B5, D3(a)).

    What a deadline-prep run does with the student's cards, in `workspace`'s own functions: read
    what they last got wrong in the course (`cards.missed_cards`), look for the set an earlier
    attempt of the run stored (`task_set_key`), read what the task's earlier sets asked
    (`cards.task_prompts`), generate the flashcards on the run's metered turn
    (`generate_on_turn`), and store them keyed on the run
    (`store_task_set`). The worker hands one to the task runtime; `agent` imports none of it.
    """

    async def missed(
        self, session: AsyncSession, owner_user_id: uuid.UUID, *, course_id: uuid.UUID, limit: int
    ) -> tuple[str, ...]:
        found, _ = await cards.missed_cards(
            session, owner_user_id, limit=limit, course_id=course_id
        )
        return tuple(entry.card.prompt for entry in found)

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

    async def asked(
        self, session: AsyncSession, owner_user_id: uuid.UUID, *, task_id: uuid.UUID
    ) -> tuple[str, ...]:
        return await cards.task_prompts(session, owner_user_id, task_id, limit=MAX_CARDS)

    async def generate(
        self,
        turn: MeteredTurn,
        *,
        passages: Sequence[Passage],
        count: int,
        language: Language,
        skills: Sequence[Skill] = (),
        asked: Sequence[str] = (),
    ) -> TaskDraft:
        material = retrieved(passages)
        generated = await generate_on_turn(
            turn,
            # As the run's own call reads them, without the instruction to cite: nothing checks a
            # marker in a card, and what a card rests on is found by its quotation.
            source="\n\n".join(
                (
                    knowledge_passages.GROUNDING_OPEN,
                    knowledge_passages.DISCLOSURE_INSTRUCTION,
                    knowledge_passages.render(passages),
                    knowledge_passages.GROUNDING_CLOSE,
                )
            ),
            kind=CardSetKind.FLASHCARDS,
            count=count,
            language=language,
            skills=skills,
            asked=asked,
        )
        return TaskDraft(generated=generated, material=material)

    async def store(
        self,
        session: AsyncSession,
        *,
        owner_user_id: uuid.UUID,
        task_id: uuid.UUID,
        run_id: uuid.UUID,
        generated: TaskDraft,
        skills: Sequence[str] = (),
        course_id: uuid.UUID | None = None,
    ) -> None:
        await store_task_set(
            session,
            owner_user_id=owner_user_id,
            task_id=task_id,
            run_id=run_id,
            draft=generated,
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
    generated: GeneratedSet, material: Material, *, asked: CardSetKind | None = None
) -> tuple[list[cards.NewCard], CardSetKind]:
    """A generated set as `create_set`'s rows and the kind those rows make it.

    A card's evidence is what `material` holds of the words it quoted, and nothing where it does
    not hold them. Flashcards `asked` for as key terms are a set of key terms; the cards look the
    same, so only the request can say."""
    kind = set_kind_of(generated)
    if kind is CardSetKind.FLASHCARDS and asked is CardSetKind.TERMS:
        kind = CardSetKind.TERMS
    evidence = material.evidence([card.quote for card in generated.cards])
    rows = [
        cards.NewCard(
            kind=CardKind(card.kind),
            prompt=card.prompt,
            answer=card.answer,
            choices=card.choices,
            explanation=(card.explanation or "").strip() or None,
            evidence=found,
        )
        for card, found in zip(generated.cards, evidence, strict=True)
    ]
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


_ASK: Final[Mapping[CardSetKind, str]] = {
    CardSetKind.FLASHCARDS: (
        "Write at most {count} flashcard cards (kind `flashcard`), each testing one thing the "
        "passages actually say. "
    ),
    CardSetKind.QUIZ: (
        "Write at most {count} quiz cards (kind `multiple_choice` or `short_answer`), each testing "
        "one thing the passages actually say. For a multiple-choice card, give at least two "
        "plausible choices with exactly one of them correct. "
    ),
    CardSetKind.TERMS: (
        "Write at most {count} key terms as cards (kind `flashcard`): the prompt is the term "
        "alone, as the passages write it, and the answer is what it means there, in one or two "
        "sentences. Choose the terms the rest of the material depends on. "
    ),
}
"""What to write, by the kind of set asked for."""

_EVIDENCE: Final = (
    "For every card, also give `quote`: the one sentence or phrase of the passages the answer "
    "rests on, copied exactly and in their own language. And give `explanation`: in a sentence or "
    "two, why the answer is right, and for a multiple-choice card what is wrong with its most "
    "tempting other choice; leave it null where it would only repeat the answer."
)
"""What each card carries beside its answer. The quotation is checked (`Material.evidence`), so it
is asked for word for word and in the material's language, whatever language the card is in."""


_WRITTEN: Final = (
    "whatever language anything else here is in: the title and every prompt, answer, choice and "
    "explanation. Keep to the register the passages use. A term the passages give in another "
    "language stays as they give it, and `quote` stays word for word."
)

_LANGUAGE: Final = f"Write the set in the main language of the passages, {_WRITTEN}"
"""Said last, where nothing after it can be taken for the language to write in. The register is
named because region A asks an Arabic answer for the person's dialect (§22.2), and a card is
the material's."""

_PART_LANGUAGE: Final = (
    "These lines are from across the whole text the passages are part of:\n\n{lines}\n\n"
    "Write the set in the main language of that whole text, even where this part is in another, "
    f"and {_WRITTEN}"
)
"""`_LANGUAGE` for one section, the same words to every one of them."""


class Part(NamedTuple):
    """Which section of how many a source is, and the lines every section is shown (`_across`)."""

    number: int
    of: int
    lines: str


def _fenced(source: str) -> str:
    """`source` in a fence longer than any run of backticks in it, so nothing it holds closes it."""
    longest = max((len(run) for run in re.findall(r"`+", source)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{source}\n{fence}"


def _request(
    *,
    source: str,
    kind: CardSetKind,
    count: int,
    language: Language,
    levels: ReasoningLevels,
    audience: Audience | None = None,
    skills: Sequence[Skill] = (),
    part: Part | None = None,
    asked: Sequence[str] = (),
    caller_instructions: str | None = None,
) -> InferenceRequest:
    """One structured call asking for a set in §16.3's shape, behind the instructions of the
    skills it follows (`services.skills.fold`). `part` is given where `source` is one section of a
    longer text; `asked` are questions the person already has cards for.

    The schema is not restated: `Turn.parse` appends `GeneratedSet`'s own JSON schema, so what
    the model is asked for and what this module validates are one object.
    """
    role = audience.role if audience is not None else None
    section = (
        f"The passages are part {part.number} of {part.of} of one longer text. " if part else ""
    )
    written = _PART_LANGUAGE.format(lines=_fenced(part.lines)) if part else _LANGUAGE
    already = (
        "They already have cards asking these, so ask none of them again:\n"
        + "\n".join(f"- {prompt}" for prompt in asked)
        + "\n\n"
        if asked
        else ""
    )
    return InferenceRequest(
        messages=(
            region_a(language),
            WireMessage.user(
                skill_library.fold(
                    skills,
                    caller.under(
                        caller_instructions,
                        briefed(audience, "Build a set of cards from the passages below."),
                    )
                    + "\n\n"
                    f"{_fenced(source)}\n\n"
                    f"{already}"
                    f"{section}"
                    f"{_FOR[role] if role is not None else ''}"
                    f"{_ASK[kind].format(count=count)}"
                    "Give the set a short, specific title. Choose what matters rather than "
                    "trivia, and never write about something the passages do not state. "
                    f"{_EVIDENCE}\n\n{written}",
                )
            ),
        ),
        purpose=Purpose.AGENT_TASK,
        effort=effort_for(Purpose.AGENT_TASK, levels.internal, levels),
    )


def _choice_request(
    candidates: Sequence[GeneratedCard],
    *,
    count: int,
    language: Language,
    levels: ReasoningLevels,
) -> InferenceRequest:
    """The call that chooses one set from the cards several sections of one text produced."""
    listed = "\n".join(
        f"{number}. {card.prompt} — {card.answer}" for number, card in enumerate(candidates, 1)
    )
    return InferenceRequest(
        messages=(
            region_a(language),
            WireMessage.user(
                "These cards were written from the parts of one longer text, in its order.\n\n"
                f"{_fenced(listed)}\n\n"
                f"Choose at most {count} of them to make one set, and give their numbers. Prefer "
                "what matters most in the text as a whole, spread over all of it, and never keep "
                "two that ask the same thing. Give the set a short, specific title that fits the "
                "whole text.\n\n"
                "Write the title in the main language of the cards, whatever language this request "
                "is in."
            ),
        ),
        purpose=Purpose.AGENT_TASK,
        effort=effort_for(Purpose.AGENT_TASK, levels.internal, levels),
    )


__all__ = [
    "CLAIM_LEASE",
    "MAX_CARDS",
    "ChosenCards",
    "Composed",
    "GeneratedCard",
    "GeneratedSet",
    "GenerationRefusedError",
    "TaskCards",
    "TaskDraft",
    "compose",
    "document_material",
    "generate",
    "generate_on_turn",
    "library_item_material",
    "rows_for",
    "set_kind_of",
    "store_task_set",
    "task_set_key",
]
