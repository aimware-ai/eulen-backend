"""One request, run through the workflow its experience names (§16.7).

## Model Experience

**Model-visible text:** none in an `eulen` turn, whose files the turn itself carries. A Deep
Research run, a Council session and a Writer draft read no attachments, so the files of the
conversation are written out as text in front of the question, in the delimiters every attachment
has (`inference.wire.render_attachments`); a draft also reads the conversation so far, oldest first,
in the request it is asked with.

**Token effect:** the text of the request's files, at most `inference_attachment_byte_budget`, and
for a draft at most `drafting.WHOLE_DOCUMENT_CHARACTERS` in all.

**KV cache effect:** none on region A. The files of a run or a session are one message of its
context, the same in every call it makes.

---

**Never a raw model call.** Each experience is the workflow the app itself runs: a chat turn
(`chat.conductor`), a Deep Research run and a Council session (`agent.asking`), a Writer draft
(`workspace.drafting`) and a card set (`workspace.card_generation`). Admission, windows, ceilings,
queue priority and charges are theirs. What is done here is to open the thread the work needs, hand
the work over, and say what happens to it as `events`.

**Two kinds of work.** A turn, a run and a session belong to a worker: this process only follows
them, so they survive it, and a caller who can name them reads them back. A draft and a card set are
written by the request itself and end with it.

**An answer is read from where it is stored, not from what was streamed.** A stream is a courtesy
(§7.5): what it lost is made up from the message when the answer ends. And a cited answer is
released only once its quotations are verified, so it arrives whole and is sent on in the pieces its
sources tie to (`sources.passages`).

**Someone who leaves stops their answer, unless they said they may come back** (`_left`): by asking
for it in the background, or by an `Idempotency-Key`. Coming back is a resend with the same key. It
only reads (`Work.replayed`): the request's row and its work are its first caller's. While that one
has nothing to follow, being written by its own request or about to be given up, the resend waits
for it (`_awaited`), and is asked afresh if it came to nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.credits import refusal_error
from eulen.accounts.dependencies import Principal
from eulen.accounts.entitlements import permitted_levels
from eulen.accounts.errors import ApiError, ErrorCode
from eulen.accounts.kit_keys import KitKey, KitPrincipal
from eulen.accounts.models import Language
from eulen.agent import asking
from eulen.agent import runtime as agent_runtime
from eulen.chat import attachment_context, conductor, kit_threads, service
from eulen.chat import runtime as chat_runtime
from eulen.chat.kit_threads import HistoryMessage, Linked, Opening
from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Message,
    MessageRole,
    Thread,
    TurnRequest,
)
from eulen.chat.streaming import KEEP_ALIVE_SECONDS, EventKind
from eulen.chat.streaming import Event as Published
from eulen.data.engine import Database
from eulen.inference import caller
from eulen.inference.audience import audience_of
from eulen.inference.client import InferenceError, failure_of
from eulen.inference.tokens import count_text
from eulen.inference.wire import Attachment as WireAttachment
from eulen.inference.wire import AttachmentState, render_attachments
from eulen.inference.wire import Message as WireMessage
from eulen.kit import catalogue, files, markdown, requests, sources
from eulen.kit.asks import Ask, Inline
from eulen.kit.counting import Meter, Usage, sent, within
from eulen.kit.envelopes import INTERNAL, Fault, RefusedError, fault
from eulen.kit.events import (
    Answer,
    Ending,
    Event,
    Failed,
    Finished,
    Passage,
    Quiet,
    Thought,
)
from eulen.kit.models import Experience, KitRequest, KitRequestStatus
from eulen.kit.progress import Narrator
from eulen.observability.correlation import current_correlation_id
from eulen.services import skills as skill_library
from eulen.services.skills import Skill
from eulen.workspace import card_generation, card_material, drafting, writer_content
from eulen.workspace import runtime as workspace_runtime
from eulen.workspace.models import CardSetKind, EditorKind

logger = logging.getLogger(__name__)

DEFAULT_CARD_COUNT: Final = 10

NOT_MADE: Final = "nothing_made"
"""The work ran and gave nothing that can be handed over. Nothing was charged."""

_NO_DRAFT: Final = (
    "Eulen could not write a usable document from this. Nothing was charged for it. Say what the "
    "document should hold, and try again."
)
_NO_CARDS: Final = (
    "Eulen could not make cards from this. Nothing was charged for it. Send the text or the files "
    "the cards should come from, and try again."
)


@dataclass(slots=True)
class Work:
    """One request's answer, on its way."""

    row: KitRequest
    """Detached: what it was when the work began. While `waiting`, not yet settled."""

    meter: Meter
    leave: Callable[[], Awaitable[None]]
    """What its caller's going before the end means for the work itself (`_left`)."""

    replayed: bool = False
    """Whether an earlier request with the same `Idempotency-Key` began it. That one's row and
    work are not this caller's to end, so this one only reads."""

    waiting: bool = False
    """Whether an earlier request is still being waited for, and with it which request this one's
    answer is: `row` and `meter` may yet be another's."""

    instead: Work | None = None
    """What the wait led to: the earlier request's answer, or this one asked afresh. Let go of
    with this."""

    events: AsyncGenerator[Event] = field(init=False)
    ended: bool = False
    """Whether how it ended is recorded."""

    holding: bool = False
    """Whether what is being done for it may no longer be stopped: a finished piece of work being
    stored, which is the caller's from there on and is charged, or its ending being recorded."""

    _doing: asyncio.Task[Any] | None = None
    first: list[Event] = field(default_factory=list)

    async def each(self) -> AsyncIterator[Event]:
        """Every event, the one already read (`begun`) included, each counted as it is given."""
        while self.first:
            yield self._counted(self.first.pop(0))
        async for event in self.events:
            yield self._counted(event)

    def _counted(self, event: Event) -> Event:
        self.meter.take(event)
        return event

    async def begun(self) -> Event:
        """The first thing that happens, which decides whether there is an answer to stream.

        A refusal the work itself makes comes before its first word, and a caller can be told it
        with a proper status only while nothing has been sent. A silence ends the wait too, so a
        connection is never held longer than a keep-alive would be."""
        found = await anext(self.events)
        self.first.append(found)
        return found

    def do[T](self, doing: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        """Carry out part of the work beside whoever listens. They may be cut off at any moment,
        and at every step they then take; what is done here is only ever ended by `put_down`."""
        self._doing = task = asyncio.create_task(doing)
        return task

    async def surely[T](self, doing: Coroutine[Any, Any, T]) -> T:
        """`doing`, to its end, though whoever asks for it is cut off meanwhile: `close` waits."""
        self.holding = True
        task = self.do(doing)
        await asyncio.wait({task})
        return task.result()

    async def put_down(self) -> None:
        """End what is being done, or wait for it where it may no longer be stopped."""
        task = self._doing
        if task is None or task.done():
            return
        if not self.holding:
            # Once: another would cut short what it puts in order as it ends.
            self.holding = True
            task.cancel()
        await asyncio.wait({task})
        if not task.cancelled() and (error := task.exception()) is not None:
            _told_as(error)

    async def close(self) -> None:
        """Let go of the answer, and of its work where it has not ended. Never cancelled
        (`protocol_router._let_go`), so what it finds is what there is."""
        await self.put_down()
        try:
            await self.events.aclose()
        except Exception:
            logger.exception("A Kit answer could not be let go of cleanly")
        if self.instead is not None:
            await self.instead.close()
        if self.ended or self.replayed:
            return
        self.ended = True
        await self.leave()


# ------------------------------------------------------------------------- beginning ---


async def begin(
    request: Request, kit: KitPrincipal, ask: Ask, *, idempotency_key: str | None
) -> Work:
    """Record the request, run it, and return its answer on its way.

    A resend with the same `Idempotency-Key` gets the first request's answer. Whatever refuses the
    request before its work begins is recorded as how it ended, and raised. A caller who goes
    meanwhile (this is cancelled) leaves it as `_left` says.
    """
    previous = await _previous(request, kit, ask)
    measured = await asyncio.to_thread(_measured, kit, ask, idempotency_key)

    async def opened() -> tuple[KitRequest, bool]:
        async with chat_runtime.runtime_of(request).database.session() as session:
            row, new = await requests.opened(
                session,
                key=kit.key,
                experience=ask.experience.value,
                reference=current_correlation_id(),
                background=ask.background,
                idempotency_key=idempotency_key,
                seal=measured.seal,
                sent_tokens=measured.sent,
                previous=previous,
            )
            await session.refresh(row)
            session.expunge(row)
        return row, new

    for _ in range(_ATTEMPTS):
        opening = asyncio.ensure_future(opened())
        try:
            row, new = await _unbroken(opening)
        except asyncio.CancelledError:
            if opening.exception() is None and opening.result()[1]:
                await _unbroken(_left(request, kit.principal, opening.result()[0], None))
            raise
        if new:
            return await _afresh(request, kit, ask, row, previous, measured.language)
        work = await _again(request, kit, row, ask, measured.language, idempotency_key)
        if work is not None:
            return work
        await _require_allowed(request, kit)
    raise _in_use()


_ATTEMPTS: Final = 3
"""How often a resend finds that the request it waited for came to nothing, before it is told to
ask again itself."""


@dataclass(frozen=True, slots=True)
class _Measured:
    """What has to be read of everything a caller sent, which may be millions of characters."""

    sent: int
    seal: bytes | None
    language: Language


def _measured(kit: KitPrincipal, ask: Ask, idempotency_key: str | None) -> _Measured:
    return _Measured(
        sent=sent(ask.sent),
        seal=kit.seal(ask.asked()) if idempotency_key else None,
        language=sources.language_of(ask.question),
    )


async def _afresh(
    request: Request,
    kit: KitPrincipal,
    ask: Ask,
    row: KitRequest,
    previous: KitRequest | None,
    language: Language,
) -> Work:
    """The work of a request just recorded."""
    try:
        return await _run(request, kit, ask, row, previous, language)
    except asyncio.CancelledError:
        await _unbroken(_left(request, kit.principal, row, None))
        raise
    except Exception as refusal:
        database = chat_runtime.runtime_of(request).database
        code = _told_as(refusal).code
        await _unbroken(_finish(database, row.id, KitRequestStatus.FAILED, code=code))
        raise


async def _previous(request: Request, kit: KitPrincipal, ask: Ask) -> KitRequest | None:
    """The request whose answer `ask` continues."""
    if ask.previous is None:
        return None
    param = "previous_response_id"
    if ask.history:
        raise RefusedError(
            "`previous_response_id` already holds what was said before. Send only the new message "
            "in `input`.",
            param=param,
        )
    database = chat_runtime.runtime_of(request).database
    async with database.session() as session:
        try:
            row = await requests.read(session, ask.previous, key=kit.key)
        except ApiError:
            raise RefusedError(
                "There is no response with this id for this key.", param=param
            ) from None
        session.expunge(row)
    if row.message_id is None:
        raise RefusedError(
            "This response has no answer to continue from. Read it first, and continue once its "
            "`status` is `completed`.",
            param=param,
        )
    await _written(database, row)
    return row


async def _run(
    request: Request,
    kit: KitPrincipal,
    ask: Ask,
    row: KitRequest,
    previous: KitRequest | None,
    language: Language,
) -> Work:
    capabilities = kit.principal.entitlements.capabilities
    catalogue.require(ask.experience, capabilities)
    chosen = skill_library.checked(ask.options.skills, chat=ask.experience is Experience.EULEN)
    chat = chat_runtime.runtime_of(request)
    if ask.effort is not None:
        allowed = permitted_levels(capabilities, chat.metered.client.levels)
        if ask.effort not in allowed:
            raise RefusedError(
                f"`{ask.effort}` is not a level this key can use. Use one of: "
                f"{', '.join(allowed)}.",
                param=ask.effort_param,
            )
    for said in ask.history:
        files.require_few(said.files)
    files.require_few(ask.files)
    await _require_worth(request, kit, ask, chosen)
    taken = await files.taken(request, kit, ask.all_files)
    asked = _Asked(
        request=request,
        kit=kit,
        ask=ask,
        row=row,
        opening=Opening(
            key=kit.key,
            history=[
                HistoryMessage(
                    role=MessageRole(said.role.value),
                    content=said.text,
                    attachment_ids=[taken[file] for file in said.files],
                )
                for said in ask.history
            ],
            continues=previous.message_id if previous is not None else None,
        ),
        skills=chosen,
        attachments=tuple(dict.fromkeys(taken[file] for file in ask.files)),
        files=tuple(taken[file] for file in ask.all_files),
        language=language,
    )
    match ask.experience:
        case Experience.EULEN:
            return await _turn(asked)
        case Experience.DEEP_RESEARCH | Experience.COUNCIL:
            return await _long(asked)
        case Experience.WRITER:
            return _composed(asked, _draft)
        case Experience.FLASHCARDS | Experience.QUIZ:
            return _composed(asked, _cards)


async def _require_worth(
    request: Request, kit: KitPrincipal, ask: Ask, chosen: tuple[Skill, ...]
) -> None:
    """Refuse a request that could not be answered anyway before its files are stored and read:
    they stay, and reading them is paid for. Admission itself is the work's own, later."""
    if not any(isinstance(file, Inline) for file in ask.all_files):
        return
    runtime = chat_runtime.runtime_of(request)
    if ask.experience is Experience.EULEN:
        await conductor.require_fit(
            runtime, kit.user, chosen, caller.under(ask.instructions, ask.question)
        )
    async with runtime.database.session() as session:
        refused = await runtime.metered.credits.message_refusal(
            session, kit.principal.entitlements.subscription, now=datetime.now(UTC)
        )
    if refused is not None:
        raise refusal_error(refused)


@dataclass(frozen=True, slots=True)
class _Asked:
    """Everything one experience needs to run."""

    request: Request
    kit: KitPrincipal
    ask: Ask
    row: KitRequest
    opening: Opening
    skills: tuple[Skill, ...]
    attachments: tuple[uuid.UUID, ...]
    """The question's own files."""

    files: tuple[uuid.UUID, ...]
    """Every file the request brought, in the order it was sent."""

    language: Language

    def linked(self, work: str) -> Linked:
        """Ties the work, by its column, to the request, in the transaction that opens it: a
        process that dies next leaves either both or neither."""

        async def tie(session: AsyncSession, thread_id: uuid.UUID, work_id: uuid.UUID) -> None:
            await requests.attached(session, self.row.id, thread_id=thread_id, **{work: work_id})

        return tie


async def _unbroken[T](doing: Coroutine[Any, Any, T] | asyncio.Future[T]) -> T:
    """`doing`, to its end however often whoever waits for it is cancelled, and only then
    cancelled: what it commits outside its own transaction (an admission) is never left without
    an owner."""
    task = asyncio.ensure_future(doing)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as told:
            cancelled = told
    if cancelled is not None:
        if not task.cancelled():
            task.exception()  # seen: nobody is left to be told
        raise cancelled
    return task.result()


def _told_as(error: BaseException) -> Fault:
    """A failure of the work, in the Kit's words."""
    match error:
        case RefusedError():
            return error.fault
        case ApiError():
            return fault(error.code.value, status_code=error.status_code, details=error.details)
        case card_generation.GenerationRefusedError():
            return Fault(400, NOT_MADE, _NO_CARDS)
        case drafting.DraftRefusedError():
            return Fault(400, NOT_MADE, _NO_DRAFT)
        case InferenceError():
            return fault(failure_of(error)[0].value)
    logger.error("A Kit request failed", exc_info=error)
    return fault(INTERNAL, status_code=500)


# ------------------------------------------------------------- work a worker carries out ---


async def _turn(asked: _Asked) -> Work:
    await _unbroken(
        conductor.submit_from_kit(
            chat_runtime.runtime_of(asked.request),
            user=asked.kit.user,
            opening=asked.opening,
            linked=asked.linked("turn_request_id"),
            content=asked.ask.question,
            attachment_ids=asked.attachments,
            skills=asked.skills,
            instructions=asked.ask.instructions,
            level=asked.ask.effort,
        )
    )
    return await _followed(asked)


async def _long(asked: _Asked) -> Work:
    """A Deep Research run or a Council session, begun once the request's files have been read.

    A caller who is connected is told meanwhile that the connection is alive. One who asked for it
    in the background is waiting for its id, which names work that has begun."""
    if asked.ask.background:
        await _begin_long(asked)
        return await _followed(asked)
    return _asked_for(asked, lambda work: _long_events(asked, work))


async def _long_events(asked: _Asked, work: Work) -> AsyncGenerator[Event]:
    beginning = work.do(_begin_long(asked))
    while not beginning.done():
        await asyncio.wait({beginning}, timeout=KEEP_ALIVE_SECONDS)
        if not beginning.done():
            yield Quiet()
    if (refusal := beginning.exception()) is not None:
        yield await _came_to_nothing(asked, work, refusal)
        return
    async with contextlib.aclosing(_follow(asked, work, await _linked_row(asked))) as events:
        async for event in events:
            yield event


async def _came_to_nothing(asked: _Asked, work: Work, refusal: BaseException) -> Failed:
    found = _told_as(refusal)
    database = chat_runtime.runtime_of(asked.request).database
    await work.surely(_finish(database, asked.row.id, KitRequestStatus.FAILED, code=found.code))
    work.ended = True
    return Failed(found)


async def _begin_long(asked: _Asked) -> None:
    runtime = agent_runtime.runtime_of(asked.request)
    research = asked.ask.experience is Experience.DEEP_RESEARCH
    earlier = await _earlier(asked)
    material = _written_out(await _read(asked, (*earlier.files, *asked.files)))
    await _unbroken(
        (asking.research_from_kit if research else asking.council_from_kit)(
            runtime,
            user=asked.kit.user,
            subscription=asked.kit.principal.entitlements.subscription,
            asked=asking.FromKit(
                opening=asked.opening,
                linked=asked.linked("deep_research_run_id" if research else "council_session_id"),
                question=asked.ask.question,
                attachment_ids=asked.attachments,
                material=material or None,
                skills=asked.skills,
                instructions=asked.ask.instructions,
                level=asked.ask.effort,
            ),
        )
    )


# ------------------------------------------------------- work the request itself carries out ---


def _composed(asked: _Asked, write: Callable[[_Asked, Work], Coroutine[Any, Any, str]]) -> Work:
    return _asked_for(asked, lambda work: _composed_events(asked, work, write))


async def _composed_events(
    asked: _Asked, work: Work, write: Callable[[_Asked, Work], Coroutine[Any, Any, str]]
) -> AsyncGenerator[Event]:
    database = chat_runtime.runtime_of(asked.request).database
    writing = work.do(write(asked, work))
    while not writing.done():
        await asyncio.wait({writing}, timeout=KEEP_ALIVE_SECONDS)
        if writing.done():
            break
        barred = None if work.holding else await _barred(database, asked.kit.key)
        # Asked again: it may have been finished, or have begun to be stored, during that look.
        if barred is not None and not work.holding and not writing.done():
            await work.put_down()
            yield await _came_to_nothing(asked, work, barred)
            return
        yield Quiet()
    if (refusal := writing.exception()) is not None:
        yield await _came_to_nothing(asked, work, refusal)
        return
    work.ended = True
    yield Passage(writing.result())
    yield Finished()


async def _barred(database: Database, key: KitKey) -> ApiError | None:
    """Why work asked for with `key` may not go on: its owner ended it, or told it to forget them
    when the work knows them."""
    async with database.session() as session:
        now = await session.get_one(KitKey, key.id)
    if now.revoked_at is not None:
        return errors.kit_key_invalid()
    return errors.provider_unavailable() if key.knows_me and not now.knows_me else None


async def _require_allowed(request: Request, kit: KitPrincipal) -> None:
    """Refuse a resend whose first request came to nothing while it was waited for, where the owner
    has since ended the key or told it to forget them: that may be why it came to nothing."""
    barred = await _barred(chat_runtime.runtime_of(request).database, kit.key)
    if barred is not None:
        raise barred


async def _ended_by_owner(database: Database, key: KitKey) -> Fault | None:
    """What a caller is told whose answer its key's owner stopped (`stop_all`), and not they: what
    they have is not an answer that reached its length."""
    barred = await _barred(database, key)
    if barred is None:
        return None
    told = _told_as(barred)
    return told if told.status < 500 else replace(told, message=_PARTLY_WRITTEN)


_PARTLY_WRITTEN: Final = (
    "Eulen could not finish this. What was written before it stopped is charged. Try again."
)
"""In place of the sentence that says nothing was charged, which is true of a draft alone."""


async def _draft(asked: _Asked, work: Work) -> str:
    runtime = workspace_runtime.runtime_of(asked.request)
    instruction = (await _said(asked)).everything
    if len(instruction) > drafting.WHOLE_DOCUMENT_CHARACTERS:
        raise RefusedError(
            f"The conversation and its files come to more than "
            f"{drafting.WHOLE_DOCUMENT_CHARACTERS} characters, the most one draft reads. Send "
            "less of them.",
            code=ErrorCode.CONTEXT_TOO_LARGE.value,
            status_code=413,
        )
    reader = await asyncio.to_thread(asked.kit.reader, asked.ask.question)
    async with runtime.database.session() as session:
        audience = await audience_of(session, reader)

    async def keep(drafted: drafting.Drafted) -> str:
        content = writer_content.validate(
            EditorKind.DOC, drafted.content, diagram_max_characters=runtime.diagram_max_characters
        )
        assert isinstance(content, writer_content.DocContent)
        return await _keep(asked, work, markdown.written(content), drafted.reservation_id)

    return await drafting.compose(
        metered=runtime.metered,
        subscription=asked.kit.principal.entitlements.subscription,
        instruction=instruction,
        language=reader.preferred_language,
        audience=audience,
        skills=asked.skills,
        caller_instructions=asked.ask.instructions,
        diagram_max_characters=runtime.diagram_max_characters,
        max_content_bytes=runtime.document_content_max_bytes,
        keep=keep,
    )


async def _cards(asked: _Asked, work: Work) -> str:
    runtime = workspace_runtime.runtime_of(asked.request)
    said = await _said(asked)
    material = (
        card_material.Material(
            pieces=tuple(
                card_material.Piece(text=file.text, title=file.label) for file in said.files
            )
        )
        if said.files
        else card_material.whole(said.everything)
    )
    reader = await asyncio.to_thread(asked.kit.reader, asked.ask.question)
    async with runtime.database.session() as session:
        audience = await audience_of(session, reader)
    quiz = asked.ask.experience is Experience.QUIZ

    async def keep(composed: card_generation.Composed) -> str:
        answer = json.dumps(_card_set(composed), ensure_ascii=False, indent=2)
        return await _keep(asked, work, answer, composed.reservation_id)

    return await card_generation.compose(
        metered=runtime.metered,
        subscription=asked.kit.principal.entitlements.subscription,
        material=material,
        kind=CardSetKind.QUIZ if quiz else CardSetKind.FLASHCARDS,
        count=asked.ask.options.count or DEFAULT_CARD_COUNT,
        language=reader.preferred_language,
        audience=audience,
        skills=asked.skills,
        caller_instructions=asked.ask.instructions,
        request_text=asked.ask.question,
        keep=keep,
    )


def _card_set(composed: card_generation.Composed) -> dict[str, Any]:
    return {
        "title": composed.generated.title.strip(),
        "kind": composed.kind.value,
        "cards": [
            {
                "kind": card.kind.value,
                "prompt": card.prompt,
                "answer": card.answer,
                "choices": card.choices,
                "explanation": card.explanation,
                "source": {
                    "quote": card.evidence.quote,
                    "page": card.evidence.page,
                    "title": card.evidence.title,
                }
                if card.evidence is not None
                else None,
            }
            for card in composed.rows
        ],
    }


async def _keep(asked: _Asked, work: Work, answer: str, reservation_id: uuid.UUID) -> str:
    """Store the finished work: the conversation, the question and the answer in the request's
    thread, and the request as answered. All of it or none, inside the metered action, so what
    could not be kept is not charged for."""
    work.holding = True
    async with chat_runtime.runtime_of(asked.request).database.session() as session:
        thread = await kit_threads.open_kit_thread(session, replace(asked.opening, begun=True))
        await kit_threads.ask(session, thread, asked.ask.question, asked.attachments)
        message = await service.extend(
            session, thread, role=MessageRole.ASSISTANT, content=answer, author=asked.kit.user.id
        )
        await requests.attached(
            session, asked.row.id, thread_id=thread.id, reservation_id=reservation_id
        )
        await requests.finished(
            session,
            asked.row.id,
            KitRequestStatus.SUCCEEDED,
            message_id=message.id,
            used=Usage(sent=asked.row.sent_tokens or 0, answer=count_text(answer)),
        )
    return answer


# ------------------------------------------------- what was said before, and its files ---


@dataclass(frozen=True, slots=True)
class _Said:
    """A conversation: what was said, and its files with their words."""

    turns: tuple[str, ...]
    files: tuple[WireAttachment, ...]

    @property
    def everything(self) -> str:
        return "\n\n".join(filter(None, (*self.turns, _written_out(self.files))))


def _written_out(carried: tuple[WireAttachment, ...]) -> str:
    """Files as text, each in the delimiters that say where it begins and ends."""
    return render_attachments(
        WireMessage.user("", attachments=carried), omitted=frozenset(), shown_later=frozenset()
    )


@dataclass(frozen=True, slots=True)
class _Earlier:
    """What the answer being continued was the end of."""

    turns: tuple[str, ...] = ()
    files: tuple[uuid.UUID, ...] = ()


async def _earlier(asked: _Asked) -> _Earlier:
    if asked.opening.continues is None:
        return _Earlier()
    async with chat_runtime.runtime_of(asked.request).database.session() as session:
        path = await kit_threads.earlier(session, asked.kit.key, asked.opening.continues)
        carried = await service.attachments_on(session, [message.id for message in path])
        return _Earlier(
            turns=tuple(message.content for message in path),
            files=tuple(file.id for message in path for file in carried.get(message.id, ())),
        )


async def _said(asked: _Asked) -> _Said:
    """Everything said, the question last, with the words of every file."""
    earlier = await _earlier(asked)
    turns = (*earlier.turns, *(said.text for said in asked.ask.history), asked.ask.question)
    return _Said(
        turns=tuple(turn for turn in turns if turn.strip()),
        files=await _read(asked, (*earlier.files, *asked.files)),
    )


async def _read(asked: _Asked, wanted: Sequence[uuid.UUID]) -> tuple[WireAttachment, ...]:
    """The words of these files, once they have been read. A file that holds none this work can use
    is refused by name: an answer that quietly left it out would look like one that had read it."""
    wanted = tuple(dict.fromkeys(wanted))
    runtime = chat_runtime.runtime_of(asked.request)
    await attachment_context.wait_until_read(
        runtime.database, wanted, seconds=runtime.settings.attachment_ready_wait_seconds
    )
    found = await attachment_context.wire_files(
        runtime.database, wanted, byte_budget=runtime.settings.inference_attachment_byte_budget
    )
    for file in found:
        if file.state is AttachmentState.PENDING:
            raise RefusedError(
                f"`{file.label}` is still being read. Try again in half a minute.",
                code="file_not_read",
                status_code=409,
                retry_after=30,
            )
        if not file.text.strip():
            raise RefusedError(
                _UNREAD[file.state].replace("{name}", file.label),
                code=ErrorCode.ATTACHMENT_TOO_LARGE.value
                if file.state is AttachmentState.OVERSIZE
                else "file_not_read",
            )
    return found


_NO_WORDS: Final = "`{name}` holds no text that could be read. Send its text, or another file."
_UNREAD: Final[dict[AttachmentState, str]] = {
    AttachmentState.INCLUDED: _NO_WORDS,
    AttachmentState.UNREADABLE: _NO_WORDS,
    AttachmentState.OVERSIZE: "`{name}` is too long to read whole. Send the part that matters.",
}


# ------------------------------------------------------------------------ leaving ---


async def _left(
    request: Request, principal: Principal, row: KitRequest, meter: Meter | None
) -> None:
    """What becomes of a request whose caller went before its answer ended.

    **Work that can be come back to goes on**: one asked for in the background, or sent with an
    `Idempotency-Key`, which says that a dropped connection will be tried again, and finds the
    whole answer there, charged once. Any other is stopped, and what was written by then is kept
    and charged, as it is when a student presses Stop. Work of the request's own ends with it."""
    database = chat_runtime.runtime_of(request).database
    async with database.session() as session:
        row = await session.get_one(KitRequest, row.id)
        await requests.settle(session, [row])
        session.expunge(row)
    if row.status != KitRequestStatus.RUNNING:
        return
    if _has_work(row):
        if row.background or row.idempotency_key is not None:
            return
        await _stop(request, principal, row)
    await _stopped(database, row, meter.usage if meter is not None else None)


async def _stopped(database: Database, row: KitRequest, used: Usage | None = None) -> None:
    """Record a request as stopped, unless its work came to its own end before it noticed."""
    message_id = await _partial(database, row)
    async with database.session() as session:
        await requests.settle(session, [await session.get_one(KitRequest, row.id)])
        await requests.finished(
            session, row.id, KitRequestStatus.CANCELLED, message_id=message_id, used=used
        )


def _has_work(row: KitRequest) -> bool:
    """Whether a worker is doing it, under a row of its own."""
    return any((row.turn_request_id, row.deep_research_run_id, row.council_session_id))


async def _partial(database: Database, row: KitRequest) -> uuid.UUID | None:
    """The message a stopped answer is being written in. A run or a session writes none until it
    is done."""
    if row.turn_request_id is None:
        return None
    async with database.session() as session:
        turn = await session.get_one(TurnRequest, row.turn_request_id)
        return (await session.get_one(Generation, turn.generation_id)).message_id


async def _stop(request: Request, principal: Principal, row: KitRequest) -> None:
    """Stop the work of `row` where it is still going on, charged for what it did."""
    try:
        if row.turn_request_id is not None:
            runtime = chat_runtime.runtime_of(request)
            async with runtime.database.session() as session:
                turn = await session.get_one(TurnRequest, row.turn_request_id)
            assert turn.generation_id is not None  # a Kit turn starts as it is stored
            await conductor.stop(
                runtime, generation_id=turn.generation_id, user=principal.user, entitled=False
            )
        elif row.deep_research_run_id is not None:
            await asking.cancel_research(
                agent_runtime.runtime_of(request),
                row.deep_research_run_id,
                user_id=principal.user_id,
                subscription=principal.entitlements.subscription,
            )
        elif row.council_session_id is not None:
            await asking.cancel_council(
                agent_runtime.runtime_of(request),
                row.council_session_id,
                user_id=principal.user_id,
                subscription=principal.entitlements.subscription,
            )
    except ApiError:
        logger.info("A Kit answer had nothing left to stop")


async def cancel(request: Request, kit: KitPrincipal, row: KitRequest) -> None:
    """Stop the work of a request that is still running, as its caller asks."""
    if not _has_work(row):
        raise RefusedError(
            "This response ends with the connection that asked for it. Close that one to stop it.",
            code="not_cancellable",
            status_code=409,
        )
    await _stop(request, kit.principal, row)
    await _stopped(chat_runtime.runtime_of(request).database, row)


async def stop_all(
    request: Request, principal: Principal, key_id: uuid.UUID, *, knowing: bool = False
) -> None:
    """Stop what one of the account's keys has running: all of it once the key is ended, or only
    what may know its owner (`knowing`) once it may not. What a request is writing itself stops at
    its next look at the key (`_barred`)."""
    database = chat_runtime.runtime_of(request).database
    wanted = select(KitRequest).where(
        KitRequest.kit_key_id == key_id, KitRequest.status == KitRequestStatus.RUNNING
    )
    if knowing:
        wanted = wanted.join(Thread, Thread.id == KitRequest.thread_id).where(
            Thread.kit_knows_me.is_(True)
        )
    async with database.session() as session:
        rows = list((await session.scalars(wanted)).all())
        session.expunge_all()
    for row in rows:
        await _stop(request, principal, row)


# ---------------------------------------------------------------------------- following ---


def _asked_for(asked: _Asked, events: Callable[[Work], AsyncGenerator[Event]]) -> Work:
    """A new request's work, whose first caller this is."""
    return _work(
        asked.request,
        asked.kit,
        asked.row,
        # Begins with what the caller sent, and counts what they are given.
        Meter(asked.row.sent_tokens or 0, thought=asked.ask.show_thought),
        events,
    )


def _work(
    request: Request,
    kit: KitPrincipal,
    row: KitRequest,
    meter: Meter,
    events: Callable[[Work], AsyncGenerator[Event]],
    *,
    replayed: bool = False,
) -> Work:
    work = Work(
        row=row,
        meter=meter,
        leave=lambda: _left(request, kit.principal, row, meter),
        replayed=replayed,
    )
    work.events = events(work)
    return work


async def _followed(asked: _Asked) -> Work:
    """Work that has begun, followed by the one who asked for it."""
    row = await _linked_row(asked)
    return _asked_for(asked, lambda work: _follow(asked, work, row))


async def _linked_row(asked: _Asked) -> KitRequest:
    async with chat_runtime.runtime_of(asked.request).database.session() as session:
        row = await session.get_one(KitRequest, asked.row.id)
        session.expunge(row)
    return row


def _follow(asked: _Asked, work: Work, row: KitRequest) -> AsyncGenerator[Event]:
    return _following(
        asked.request,
        asked.kit,
        row,
        work,
        language=asked.language,
        limit=None if row.background else asked.ask.limit,
        files=asked.files,
    )


def _published(request: Request, row: KitRequest) -> AsyncGenerator[Published | None]:
    if row.turn_request_id is not None:
        return conductor.submission_events(chat_runtime.runtime_of(request), row.turn_request_id)
    agents = agent_runtime.runtime_of(request)
    if row.deep_research_run_id is not None:
        return asking.research_events(agents, row.deep_research_run_id)
    assert row.council_session_id is not None
    return asking.council_events(agents, row.council_session_id)


async def _following(
    request: Request,
    kit: KitPrincipal,
    row: KitRequest,
    work: Work,
    *,
    language: Language,
    limit: int | None,
    files: Sequence[uuid.UUID] = (),
) -> AsyncGenerator[Event]:
    """A worker's events as the protocols' own, and the request closed with the work.

    A resend (`work.replayed`) reads and never writes: its ending is the one recorded for the
    request (`read`), and a length of its own cuts only what it is shown."""
    database = chat_runtime.runtime_of(request).database
    narrator = Narrator(language)
    withheld = Experience(row.experience) in catalogue.LONG
    shown = _Shown(limit)
    message_id: uuid.UUID | None = None

    async def ended(
        status: KitRequestStatus,
        *,
        code: str | None = None,
        cut: bool = False,
        going_on: bool = False,
    ) -> None:
        """Record it, and then stop work that is `going_on`: its own ending must not read as a
        stop."""

        async def recorded() -> None:
            await _finish(
                database,
                row.id,
                status,
                code=code,
                message_id=message_id,
                used=work.meter.usage,
                cut_at=shown.length if cut else None,
            )
            if going_on:
                await _stop(request, kit.principal, row)

        if not work.replayed:
            await work.surely(recorded())
        work.ended = True

    async with contextlib.aclosing(_published(request, row)) as published:
        async for event in published:
            if event is None:
                yield Quiet()
                continue
            data = event.data
            match event.kind:
                case EventKind.ACCEPTED:
                    answer_id = data["request"].get("answer_message_id")
                    message_id = uuid.UUID(str(answer_id)) if answer_id else message_id
                case EventKind.GROUNDING:
                    withheld = withheld or bool(data.get("passage_count"))
                case EventKind.REASONING:
                    yield Thought(data["text"])
                case EventKind.RESEARCH_TRAIL:
                    if (line := narrator.research(data)) is not None:
                        yield Thought(line)
                case EventKind.COUNCIL_TRAIL:
                    if (line := narrator.council(data)) is not None:
                        yield Thought(line)
                case EventKind.DELTA if not withheld:
                    if piece := shown.take(data["text"]):
                        yield Passage(piece)
                    if shown.full:
                        await ended(KitRequestStatus.SUCCEEDED, cut=True, going_on=True)
                        yield Finished(Ending.CUT_SHORT)
                        return
                case EventKind.DONE | EventKind.STOPPED | EventKind.ERROR if work.replayed:
                    async with database.session() as session:
                        now = await requests.read(session, row.id, key=kit.key)
                        session.expunge(now)
                    answer = await read(request, now)
                    if answer.ending is Ending.STOPPED:
                        work.ended = True
                        yield Failed(await _ended_by_owner(database, kit.key) or _FIRST_STOPPED)
                        return
                    for last in shown.after(answer.passages):
                        yield last
                    work.ended = True
                    yield _end_of(answer, cut=shown.full)
                    return
                case EventKind.DONE | EventKind.STOPPED | EventKind.ERROR:
                    if data.get("message_id"):
                        message_id = uuid.UUID(str(data["message_id"]))
                    code = data.get("code")
                    if code is not None and code != ErrorCode.OUTPUT_TRUNCATED.value:
                        message_id = None
                        await ended(KitRequestStatus.FAILED, code=code)
                        yield Failed(fault(code, details=data.get("details")))
                        return
                    if message_id is not None:
                        for last in shown.after(await _stored(database, row, message_id, files)):
                            yield last
                    if event.kind is EventKind.STOPPED:
                        await ended(KitRequestStatus.CANCELLED)
                        told = await _ended_by_owner(database, kit.key)
                        yield Finished(Ending.STOPPED) if told is None else Failed(told)
                        return
                    await ended(KitRequestStatus.SUCCEEDED, cut=shown.full)
                    cut = code is not None or shown.full
                    yield Finished(Ending.CUT_SHORT if cut else Ending.COMPLETE)
                    return
    yield Failed(fault(ErrorCode.PROVIDER_UNAVAILABLE.value))


def _end_of(answer: Answer, *, cut: bool = False) -> Failed | Finished:
    """The event a recorded answer ends with."""
    if answer.fault is not None:
        return Failed(answer.fault)
    return Finished(Ending.CUT_SHORT if cut else answer.ending or Ending.COMPLETE)


class _Shown:
    """How much of an answer has been sent, held to the length its caller asked for."""

    def __init__(self, limit: int | None) -> None:
        self._limit = limit
        self._text = ""
        self._at_most = 0
        self.full = False

    @property
    def length(self) -> int:
        return len(self._text)

    def take(self, piece: str) -> str:
        """As much of `piece` as there is room for.

        Counted piece by piece, which can only count too many, until that reaches the limit, and
        as one text from there on."""
        if self.full:
            return ""
        if self._limit is not None:
            self._at_most += count_text(piece)
            if self._at_most > self._limit:
                whole = self._text + piece
                kept = within(whole, self._limit)
                if len(kept) < len(whole):
                    self.full = True
                    piece = kept[len(self._text) :]
        self._text += piece
        return piece

    def after(self, passages: Sequence[Passage]) -> Sequence[Passage]:
        """What of the whole answer follows what was sent, and nothing where the two differ: an
        answer already sent cannot be taken back."""
        if not "".join(passage.text for passage in passages).startswith(self._text):
            return ()
        left: list[Passage] = []
        skip = len(self._text)
        for passage in passages:
            if skip >= len(passage.text) > 0:
                skip -= len(passage.text)
                continue
            text, skip = passage.text[skip:], 0
            kept = self.take(text)
            if kept == text:
                left.append(replace(passage, text=text, marker=min(passage.marker, len(text))))
                continue
            left.append(Passage(kept))
            break
        return [passage for passage in left if passage.text]


async def _stored(
    database: Database, row: KitRequest, message_id: uuid.UUID, files: Sequence[uuid.UUID]
) -> tuple[Passage, ...]:
    async with database.session() as session:
        message = await session.get(Message, message_id)
        if message is None:
            return ()
        return await sources.passages(
            session,
            message_id=message.id,
            content=message.content,
            kit_key_id=row.kit_key_id,
            files=files,
        )


async def _finish(
    database: Database,
    request_id: uuid.UUID,
    status: KitRequestStatus,
    *,
    code: str | None = None,
    message_id: uuid.UUID | None = None,
    used: Usage | None = None,
    cut_at: int | None = None,
) -> None:
    async with database.session() as session:
        await requests.finished(
            session,
            request_id,
            status,
            error_code=code,
            message_id=message_id,
            used=used,
            cut_at=cut_at,
        )


# ------------------------------------------------------------------- reading it again ---


_FIRST_STOPPED: Final = Fault(
    409,
    "first_request_stopped",
    "The first request with this `Idempotency-Key` was stopped before it had finished. Send this "
    "again, and it is answered afresh.",
    retry_after=1,
)
"""What a resend is told that was following it: half an answer is not the answer."""


def _in_use() -> RefusedError:
    return RefusedError(
        "The first request with this `Idempotency-Key` is still being answered. Try again "
        "when it has finished.",
        code="idempotency_key_in_use",
        status_code=409,
        retry_after=5,
    )


async def _again(
    request: Request,
    kit: KitPrincipal,
    row: KitRequest,
    ask: Ask,
    language: Language,
    idempotency_key: str | None,
) -> Work | None:
    """A resend's answer: the first request's, as it ended or as it goes on. `None` where that one
    came to nothing while it was waited for, which leaves this one to be asked afresh."""
    database = chat_runtime.runtime_of(request).database
    row = await _once_begun(database, row, seconds=_BEGUN_WITHIN, every=0.1)
    if row.status in (KitRequestStatus.FAILED, KitRequestStatus.CANCELLED):
        return None
    if row.status != KitRequestStatus.RUNNING:
        answer = await read(request, row)
        return _work(request, kit, row, meter_of(row), lambda _: _replayed(answer), replayed=True)
    meter = Meter(row.sent_tokens or 0, thought=ask.show_thought)
    if not _has_work(row):
        waiting = _work(
            request,
            kit,
            row,
            meter,
            lambda work: _awaited(request, kit, row, ask, work, idempotency_key),
            replayed=True,
        )
        waiting.waiting = True
        return waiting
    return _work(
        request,
        kit,
        row,
        meter,
        lambda work: _following(
            request,
            kit,
            row,
            work,
            language=language,
            limit=None if row.background else ask.limit,
        ),
        replayed=True,
    )


_WAITED_FOR: Final = 300.0
"""The longest a resend waits for a first request that no worker has, in seconds: longer than a
draft or a card set takes."""


async def _awaited(
    request: Request,
    kit: KitPrincipal,
    row: KitRequest,
    ask: Ask,
    work: Work,
    idempotency_key: str | None,
) -> AsyncGenerator[Event]:
    """What a resend is given whose first request goes on with nothing to follow: signs that the
    connection is alive, and then that request's answer, or its own where that came to nothing."""
    database = chat_runtime.runtime_of(request).database
    deadline = asyncio.get_running_loop().time() + _WAITED_FOR
    yield Quiet()
    while row.status == KitRequestStatus.RUNNING and not _has_work(row):
        if (barred := await _barred(database, kit.key)) is not None:
            yield Failed(_told_as(barred))
            return
        if asyncio.get_running_loop().time() >= deadline:
            yield Failed(_in_use().fault)
            return
        row = await _once_begun(database, row, seconds=KEEP_ALIVE_SECONDS, every=1.0)
        yield Quiet()

    async def asked_again() -> Work:
        await _require_allowed(request, kit)
        work.instead = await begin(request, kit, ask, idempotency_key=idempotency_key)
        return work.instead

    beginning = work.do(asked_again())
    while not beginning.done():
        await asyncio.wait({beginning}, timeout=KEEP_ALIVE_SECONDS)
        if not beginning.done():
            yield Quiet()
    if (refusal := beginning.exception()) is not None:
        yield Failed(_told_as(refusal))
        return
    found = beginning.result()
    async with contextlib.aclosing(found.events) as events:
        async for event in events:
            work.row, work.meter, work.waiting = found.row, found.meter, found.waiting
            yield event


_BEGUN_WITHIN: Final = 10.0
"""The longest a resend waits for the first request before anything is sent, in seconds: until then
it can still be answered with a status."""


async def _once_begun(
    database: Database, row: KitRequest, *, seconds: float, every: float
) -> KitRequest:
    """`row`, once a worker has its work or it has ended: two that arrive together are answered
    together. A draft and a card set have no worker, and are waited for to their end."""
    deadline = asyncio.get_running_loop().time() + seconds
    while (
        row.status == KitRequestStatus.RUNNING
        and not _has_work(row)
        and asyncio.get_running_loop().time() < deadline
    ):
        await asyncio.sleep(every)
        async with database.session() as session:
            row = await session.get_one(KitRequest, row.id)
            session.expunge(row)
    return row


async def _replayed(answer: Answer) -> AsyncGenerator[Event]:
    for passage in answer.passages:
        yield passage
    yield _end_of(answer)


async def read(request: Request, row: KitRequest) -> Answer:
    """A request that has ended, from what was kept of it: what its first caller was given."""
    database = chat_runtime.runtime_of(request).database
    answer = Answer()
    if row.status == KitRequestStatus.FAILED:
        answer.fault = fault(row.error_code or ErrorCode.PROVIDER_UNAVAILABLE.value)
        return answer
    whole = await _written(database, row)
    if row.message_id is not None:
        answer.passages = list(await _stored(database, row, row.message_id, ()))
    answer.ending = Ending.COMPLETE
    if row.status == KitRequestStatus.CANCELLED:
        answer.ending = Ending.STOPPED
    elif row.cut_at is not None:
        answer.passages = _first(answer.passages, row.cut_at)
        answer.ending = Ending.CUT_SHORT
    elif not whole:
        answer.ending = Ending.CUT_SHORT
    return answer


def _first(passages: Sequence[Passage], length: int) -> list[Passage]:
    """The first `length` characters of an answer. A piece cut through loses its marker, and with
    it its sources."""
    kept: list[Passage] = []
    for passage in passages:
        if len(passage.text) > length:
            if length:
                kept.append(Passage(passage.text[:length]))
            break
        kept.append(passage)
        length -= len(passage.text)
    return kept


_WRITTEN_WITHIN: Final = 10.0
"""The longest a reader waits for a stopped answer's last words, in seconds. Its worker notices a
stop within one."""


async def _written(database: Database, row: KitRequest) -> bool:
    """Whether an answer came to its own end. One that was stopped, by its caller or by the length
    they asked for, is recorded as ended before its worker has put the last words down, so that is
    waited for first."""
    if row.turn_request_id is None:
        return True
    deadline = asyncio.get_running_loop().time() + _WRITTEN_WITHIN
    while True:
        async with database.session() as session:
            turn = await session.get_one(TurnRequest, row.turn_request_id)
            generation = await session.get_one(Generation, turn.generation_id)
        if generation.status not in (GenerationStatus.QUEUED, GenerationStatus.STREAMING):
            return generation.status is GenerationStatus.COMPLETE
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.1)


def meter_of(row: KitRequest) -> Meter:
    """The count of an answer read again: what its caller was told, or what it comes to now where
    nobody was there to be told."""
    told = (
        Usage(row.sent_tokens or 0, row.answer_tokens, row.thought_tokens or 0)
        if row.answer_tokens is not None
        else None
    )
    return Meter(row.sent_tokens or 0, told=told)


__all__ = ["Work", "begin", "cancel", "meter_of", "read", "stop_all"]
