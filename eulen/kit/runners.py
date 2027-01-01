"""One request, run through the workflow its experience names (§16.7).

## Model Experience

**Model-visible text:** none in an `eulen` turn, whose files the turn itself carries. A Deep
Research run, a Council session and a Writer draft read no attachments, so the files sent with a
request to one are written out as text in front of its question, in the delimiters every attachment
has (`inference.wire.render_attachments`); a draft also reads the conversation so far, oldest first,
in the request it is asked with.

**Token effect:** the text of the request's files, at most `inference_attachment_byte_budget`, and
for a draft at most `drafting.WHOLE_DOCUMENT_CHARACTERS` in all.

**KV cache effect:** none on region A. The files of a run or a session are one message of its
conversation, the same in every call it makes.

---

**Never a raw model call.** Each experience is the workflow the app itself runs: a chat turn
(`chat.conductor`), a Deep Research run and a Council session (`agent.asking`), a Writer draft
(`workspace.drafting`) and a card set (`workspace.card_generation`). Admission, windows, ceilings,
queue priority and charges are theirs. What is done here is to open the thread the work needs, hand
the work over, and say what happens to it as `events`.

**Two kinds of work.** A turn, a run and a session belong to a worker: this process only follows
them, so they survive it, and a background caller reads them back by id. A draft and a card set are
written by the request itself and end with it.

**An answer is read from where it is stored, not from what was streamed.** A stream is a courtesy
(§7.5): what it lost is made up from the message when the answer ends. And a cited answer is
released only once its quotations are verified, so it arrives whole and is sent on in the pieces its
sources tie to (`sources.passages`).

**Someone who leaves stops their answer** (`Work.close`), unless they asked for it in the
background. What was written by then is charged, as it is when a student presses Stop.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Final

from fastapi import Request
from sqlalchemy import exists, select, true

from eulen.accounts.entitlements import permitted_levels
from eulen.accounts.errors import ApiError, ErrorCode
from eulen.accounts.kit_keys import KitPrincipal
from eulen.accounts.models import Language
from eulen.agent import asking
from eulen.agent import runtime as agent_runtime
from eulen.agent.models import CouncilSession, DeepResearchRun
from eulen.chat import attachment_context, conductor, kit_threads, service
from eulen.chat import runtime as chat_runtime
from eulen.chat.attachments import MessageAttachment
from eulen.chat.kit_threads import HistoryMessage
from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Message,
    MessageRole,
    Thread,
    TurnRequest,
    TurnRequestKind,
    TurnRequestMode,
    TurnRequestStatus,
)
from eulen.chat.streaming import KEEP_ALIVE_SECONDS, EventKind
from eulen.chat.streaming import Event as Published
from eulen.data.engine import Database
from eulen.inference.audience import audience_of
from eulen.inference.client import InferenceError, failure_of
from eulen.inference.tokens import count_text
from eulen.inference.wire import Attachment as WireAttachment
from eulen.inference.wire import AttachmentState, render_attachments
from eulen.inference.wire import Message as WireMessage
from eulen.kit import catalogue, files, markdown, requests, sources
from eulen.kit.asks import Ask
from eulen.kit.counting import sent, within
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

Ender = Callable[[], Awaitable[None]]


@dataclass(slots=True)
class Work:
    """One request's answer, on its way."""

    row: KitRequest
    """Detached: what it was when the work began."""

    events: AsyncGenerator[Event]
    stop: Ender
    """Stops the work itself. Called only for an answer nobody is waiting for any more."""

    database: Database
    ended: bool = False
    replayed: bool = False
    """Whether an earlier request with the same `Idempotency-Key` began it."""

    first: list[Event] = field(default_factory=list)

    async def each(self) -> AsyncIterator[Event]:
        """Every event, the one already read (`begun`) included."""
        while self.first:
            yield self.first.pop(0)
        async for event in self.events:
            yield event

    async def begun(self) -> Event:
        """The first thing that happens, which decides whether there is an answer to stream.

        A refusal the work itself makes comes before its first word, and a caller can be told it
        with a proper status only while nothing has been sent. A silence ends the wait too, so a
        connection is never held longer than a keep-alive would be."""
        found = await anext(self.events)
        self.first.append(found)
        return found

    async def close(self) -> None:
        """Let go of the answer, and stop it where it has not ended and nobody will read it."""
        with contextlib.suppress(Exception):
            await self.events.aclose()
        if self.ended or self.row.background:
            return
        self.ended = True
        try:
            await self.stop()
        except ApiError:
            logger.info("An abandoned answer had nothing left to stop")
        await _finish(self.database, self.row.id, KitRequestStatus.CANCELLED)


# ------------------------------------------------------------------------- beginning ---


async def begin(
    request: Request, kit: KitPrincipal, ask: Ask, *, idempotency_key: str | None
) -> Work:
    """Record the request, run it, and return its answer on its way.

    A resend with the same `Idempotency-Key` gets the first request's answer. Whatever refuses the
    request before its work begins is recorded as how it ended, and raised.
    """
    database = chat_runtime.runtime_of(request).database
    previous = await _previous(database, kit, ask)
    async with database.session() as session:
        row, new = await requests.opened(
            session,
            key=kit.key,
            experience=ask.experience.value,
            reference=current_correlation_id(),
            background=ask.background,
            idempotency_key=idempotency_key,
            previous=previous,
        )
        await session.refresh(row)
        session.expunge(row)
    try:
        if not new:
            return await _again(request, kit, row, ask)
        return await _run(request, kit, ask, row, previous)
    except BaseException as refusal:
        code = (
            refusal.code.value
            if isinstance(refusal, ApiError)
            else refusal.fault.code
            if isinstance(refusal, RefusedError)
            else INTERNAL
        )
        if new:
            await asyncio.shield(_finish(database, row.id, KitRequestStatus.FAILED, code=code))
        raise


async def _previous(database: Database, kit: KitPrincipal, ask: Ask) -> KitRequest | None:
    if ask.previous is None:
        return None
    param = "previous_response_id"
    if ask.history:
        raise RefusedError(
            "`previous_response_id` already holds what was said before. Send only the new message "
            "in `input`.",
            param=param,
        )
    async with database.session() as session:
        try:
            row = await requests.read(session, ask.previous, key=kit.key)
        except ApiError:
            raise RefusedError(
                "There is no response with this id for this key.", param=param
            ) from None
        session.expunge(row)
    if row.message_id is None or row.thread_id is None:
        raise RefusedError(
            "This response has no answer to continue from. Read it first, and continue once its "
            "`status` is `completed`.",
            param=param,
        )
    return row


async def _run(
    request: Request, kit: KitPrincipal, ask: Ask, row: KitRequest, previous: KitRequest | None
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
    taken = await files.taken(request, kit.principal, ask.all_files)

    async with chat.database.session() as session:
        if previous is not None and previous.thread_id is not None:
            thread = await kit_threads.continue_kit_thread(
                session, key=kit.key, thread_id=previous.thread_id
            )
        else:
            thread = await kit_threads.open_kit_thread(
                session,
                key=kit.key,
                history=[
                    HistoryMessage(
                        role=MessageRole(said.role.value),
                        content=said.text,
                        attachment_ids=[taken[file] for file in said.files],
                    )
                    for said in ask.history
                ],
            )
        thread_id = thread.id
        await requests.attached(session, row.id, thread_id=thread_id)
    asked = _Asked(
        request=request,
        kit=kit,
        ask=ask,
        row=row,
        thread_id=thread_id,
        through=previous.message_id if previous is not None else None,
        skills=chosen,
        attachments=tuple(dict.fromkeys(taken[file] for file in ask.files)),
        files=tuple(taken[file] for file in ask.all_files),
        language=sources.language_of(ask.question),
    )
    match ask.experience:
        case Experience.EULEN:
            return await _turn(asked)
        case Experience.DEEP_RESEARCH:
            return await _research(asked)
        case Experience.COUNCIL:
            return await _council(asked)
        case Experience.WRITER:
            return _composed(asked, _draft)
        case Experience.FLASHCARDS | Experience.QUIZ:
            return _composed(asked, _cards)


@dataclass(frozen=True, slots=True)
class _Asked:
    """Everything one experience needs to run."""

    request: Request
    kit: KitPrincipal
    ask: Ask
    row: KitRequest
    thread_id: uuid.UUID
    through: uuid.UUID | None
    skills: tuple[Skill, ...]
    attachments: tuple[uuid.UUID, ...]
    """The question's own files."""

    files: tuple[uuid.UUID, ...]
    """Every file of the conversation, in the order it was sent."""

    language: Language


# ------------------------------------------------------------- work a worker carries out ---


async def _turn(asked: _Asked) -> Work:
    runtime = chat_runtime.runtime_of(asked.request)
    kit = asked.kit
    submitted = await conductor.submit(
        runtime,
        user=kit.user,
        entitled=kit.principal.entitlements.capabilities.study_group_membership,
        thread_id=asked.thread_id,
        kind=TurnRequestKind.SEND,
        mode=TurnRequestMode.QUEUE,
        content=asked.ask.question,
        source=None,
        scope=None,
        idempotency_key=None,
        attachment_ids=asked.attachments,
        skills=asked.skills,
        through=asked.through,
        instructions=asked.ask.instructions,
        level=asked.ask.effort,
        kit_key_id=kit.key.id,
    )
    async with runtime.database.session() as session:
        await requests.attached(session, asked.row.id, turn_request_id=submitted.request_id)
    if submitted.refused is not None:
        raise submitted.refused
    return _followed_turn(
        asked.request,
        kit,
        asked.row,
        submitted.request_id,
        limit=asked.ask.limit,
        files=asked.files,
    )


def _followed_turn(
    request: Request,
    kit: KitPrincipal,
    row: KitRequest,
    turn_request_id: uuid.UUID,
    *,
    limit: int | None = None,
    files: Sequence[uuid.UUID] = (),
) -> Work:
    runtime = chat_runtime.runtime_of(request)

    async def stop() -> None:
        await stop_turn(request, kit, turn_request_id)

    return _following(
        runtime.database,
        row,
        conductor.submission_events(runtime, turn_request_id),
        stop,
        language=Language.EN,  # a turn has no steps to word
        limit=limit,
        files=files,
    )


async def stop_turn(request: Request, kit: KitPrincipal, turn_request_id: uuid.UUID) -> None:
    """Stop a turn that is running, or take it back while it waits."""
    runtime = chat_runtime.runtime_of(request)
    entitled = kit.principal.entitlements.capabilities.study_group_membership
    async with runtime.database.session() as session:
        turn = await session.get_one(TurnRequest, turn_request_id)
        waiting, generation_id = turn.status is TurnRequestStatus.PENDING, turn.generation_id
    if waiting:
        try:
            await conductor.withdraw(
                runtime, request_id=turn_request_id, user=kit.user, entitled=entitled
            )
            return
        except ApiError:
            # It began in between, so it is stopped like any other.
            async with runtime.database.session() as session:
                turn = await session.get_one(TurnRequest, turn_request_id)
                generation_id = turn.generation_id
    if generation_id is not None:
        await conductor.stop(runtime, generation_id=generation_id, user=kit.user, entitled=entitled)


async def _research(asked: _Asked) -> Work:
    runtime = agent_runtime.runtime_of(asked.request)
    await _carried(asked)
    run_id = await asking.research(
        runtime,
        user=asked.kit.user,
        subscription=asked.kit.principal.entitlements.subscription,
        thread_id=asked.thread_id,
        query=asked.ask.question,
        confirmed=True,
        skills=asked.skills,
        instructions=asked.ask.instructions,
        level=asked.ask.effort,
    )
    async with runtime.database.session() as session:
        await requests.attached(session, asked.row.id, deep_research_run_id=run_id)
    return _followed_research(asked.request, asked.kit, asked.row, run_id, asked.language)


def _followed_research(
    request: Request, kit: KitPrincipal, row: KitRequest, run_id: uuid.UUID, language: Language
) -> Work:
    runtime = agent_runtime.runtime_of(request)

    async def stop() -> None:
        await asking.cancel_research(
            runtime,
            run_id,
            user_id=kit.user.id,
            subscription=kit.principal.entitlements.subscription,
        )

    return _following(
        runtime.database, row, asking.research_events(runtime, run_id), stop, language=language
    )


async def _council(asked: _Asked) -> Work:
    runtime = agent_runtime.runtime_of(asked.request)
    await _carried(asked)
    session_id = await asking.council(
        runtime,
        user=asked.kit.user,
        subscription=asked.kit.principal.entitlements.subscription,
        thread_id=asked.thread_id,
        question=asked.ask.question,
        skills=asked.skills,
        instructions=asked.ask.instructions,
        level=asked.ask.effort,
    )
    async with runtime.database.session() as session:
        await requests.attached(session, asked.row.id, council_session_id=session_id)
    return _followed_council(asked.request, asked.kit, asked.row, session_id, asked.language)


def _followed_council(
    request: Request, kit: KitPrincipal, row: KitRequest, session_id: uuid.UUID, language: Language
) -> Work:
    runtime = agent_runtime.runtime_of(request)

    async def stop() -> None:
        await asking.cancel_council(
            runtime,
            session_id,
            user_id=kit.user.id,
            subscription=kit.principal.entitlements.subscription,
        )

    return _following(
        runtime.database, row, asking.council_events(runtime, session_id), stop, language=language
    )


async def _carried(asked: _Asked) -> None:
    """Put the words of the request's files in the thread a run or a session reads.

    Those read the conversation and not its attachments, so a file sent with a question to one
    would otherwise be passed over in silence."""
    if not asked.files:
        return
    database = chat_runtime.runtime_of(asked.request).database
    message_id = await _say(asked, "", asked.files)
    carried = await _read(asked, [message_id])
    async with database.session() as session:
        message = await session.get_one(Message, message_id)
        message.content = _written_out(carried)


# ------------------------------------------------------- work the request itself carries out ---


def _composed(asked: _Asked, write: Callable[[_Asked], Awaitable[str]]) -> Work:
    database = chat_runtime.runtime_of(asked.request).database

    async def events() -> AsyncGenerator[Event]:
        writing = asyncio.ensure_future(write(asked))
        try:
            while not writing.done():
                await asyncio.wait({writing}, timeout=KEEP_ALIVE_SECONDS)
                if not writing.done():
                    yield Quiet()
            found = _failure(writing)
            if found is not None:
                work.ended = True
                await _finish(database, asked.row.id, KitRequestStatus.FAILED, code=found.code)
                yield Failed(found)
                return
            work.ended = True
            yield Passage(writing.result())
            yield Finished()
        finally:
            if not writing.done():
                writing.cancel()
                await asyncio.wait({writing})

    async def stop() -> None:
        """Nothing to stop: the work ended with `events`."""

    work = Work(row=asked.row, events=events(), stop=stop, database=database)
    return work


def _failure(writing: asyncio.Future[str]) -> Fault | None:
    """Why the work came to nothing, or `None` where it did not."""
    error = writing.exception()
    match error:
        case None:
            return None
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


async def _draft(asked: _Asked) -> str:
    runtime = workspace_runtime.runtime_of(asked.request)
    said = await _gathered(asked)
    instruction = said.everything
    if len(instruction) > drafting.WHOLE_DOCUMENT_CHARACTERS:
        raise RefusedError(
            f"The conversation and its files come to more than "
            f"{drafting.WHOLE_DOCUMENT_CHARACTERS} characters, the most one draft reads. Send "
            "less of them.",
            code=ErrorCode.CONTEXT_TOO_LARGE.value,
            status_code=413,
        )
    reader = asked.kit.reader(asked.ask.question)
    async with runtime.database.session() as session:
        audience = await audience_of(session, reader)
    drafted = await drafting.compose(
        metered=runtime.metered,
        subscription=asked.kit.principal.entitlements.subscription,
        instruction=instruction,
        language=reader.preferred_language,
        audience=audience,
        skills=asked.skills,
        caller_instructions=asked.ask.instructions,
        diagram_max_characters=runtime.diagram_max_characters,
        max_content_bytes=runtime.document_content_max_bytes,
    )
    content = writer_content.validate(
        EditorKind.DOC, drafted.content, diagram_max_characters=runtime.diagram_max_characters
    )
    assert isinstance(content, writer_content.DocContent)
    return await _keep(asked, markdown.written(content), drafted.reservation_id)


async def _cards(asked: _Asked) -> str:
    runtime = workspace_runtime.runtime_of(asked.request)
    said = await _gathered(asked)
    material = (
        card_material.Material(
            pieces=tuple(
                card_material.Piece(text=file.text, title=file.label) for file in said.files
            )
        )
        if said.files
        else card_material.whole(said.everything)
    )
    reader = asked.kit.reader(asked.ask.question)
    async with runtime.database.session() as session:
        audience = await audience_of(session, reader)
    quiz = asked.ask.experience is Experience.QUIZ
    composed = await card_generation.compose(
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
    )
    answer = {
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
    return await _keep(
        asked, json.dumps(answer, ensure_ascii=False, indent=2), composed.reservation_id
    )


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


async def _gathered(asked: _Asked) -> _Said:
    """The question kept in the thread behind what was said before it, and all of it read."""
    database = chat_runtime.runtime_of(asked.request).database
    await _say(asked, asked.ask.question, asked.attachments)
    async with database.session() as session:
        path = await service.active_path(session, asked.thread_id)
        turns = tuple(message.content for message in path if message.content.strip())
        ids = [message.id for message in path]
    return _Said(turns, await _read(asked, ids))


async def _say(asked: _Asked, content: str, attachments: Sequence[uuid.UUID]) -> uuid.UUID:
    async with chat_runtime.runtime_of(asked.request).database.session() as session:
        thread = await session.get_one(Thread, asked.thread_id)
        message = await service.extend(
            session, thread, role=MessageRole.USER, content=content, author=asked.kit.user.id
        )
        await attachment_context.attach(session, message.id, attachments)
        return message.id


async def _read(asked: _Asked, message_ids: Sequence[uuid.UUID]) -> tuple[WireAttachment, ...]:
    """The words of the files these messages carry, once they have been read. A file that holds
    none this work can use is refused by name: an answer that quietly left it out would look like
    one that had read it."""
    runtime = chat_runtime.runtime_of(asked.request)
    await attachment_context.wait_until_read(
        runtime.database, asked.files, seconds=runtime.settings.attachment_ready_wait_seconds
    )
    carried = await attachment_context.wire_attachments(
        runtime.database, message_ids, byte_budget=runtime.settings.inference_attachment_byte_budget
    )
    found: list[WireAttachment] = []
    for file in (file for message_id in message_ids for file in carried.get(message_id, ())):
        if not file.text.strip():
            raise RefusedError(
                _UNREAD[file.state].replace("{name}", file.label),
                code=ErrorCode.ATTACHMENT_TOO_LARGE.value
                if file.state is AttachmentState.OVERSIZE
                else "file_not_read",
            )
        found.append(file)
    return tuple(found)


_NO_WORDS: Final = "`{name}` holds no text that could be read. Send its text, or another file."
_UNREAD: Final[dict[AttachmentState, str]] = {
    AttachmentState.INCLUDED: _NO_WORDS,
    AttachmentState.UNREADABLE: _NO_WORDS,
    AttachmentState.OVERSIZE: "`{name}` is too long to read whole. Send the part that matters.",
    AttachmentState.PENDING: "`{name}` is still being read. Try again in a minute.",
}


async def _keep(asked: _Asked, answer: str, reservation_id: uuid.UUID) -> str:
    """Store the finished work as the thread's answer, so it can be read back and continued."""
    async with chat_runtime.runtime_of(asked.request).database.session() as session:
        thread = await session.get_one(Thread, asked.thread_id)
        message = await service.extend(
            session, thread, role=MessageRole.ASSISTANT, content=answer, author=asked.kit.user.id
        )
        await requests.attached(session, asked.row.id, reservation_id=reservation_id)
        await requests.finished(
            session, asked.row.id, KitRequestStatus.SUCCEEDED, message_id=message.id
        )
    return answer


# ---------------------------------------------------------------------------- following ---


def _following(
    database: Database,
    row: KitRequest,
    published: AsyncGenerator[Published | None],
    stop: Ender,
    *,
    language: Language,
    limit: int | None = None,
    files: Sequence[uuid.UUID] = (),
) -> Work:
    """A worker's events as the protocols' own, and the request closed with the work."""
    narrator = Narrator(language)
    withheld = Experience(row.experience) in catalogue.LONG
    shown = _Shown(limit)
    message_id: uuid.UUID | None = None

    async def ended(status: KitRequestStatus, *, code: str | None = None) -> None:
        work.ended = True
        await _finish(database, row.id, status, code=code, message_id=message_id)

    async def rest() -> AsyncIterator[Event]:
        """What of the stored answer has not been sent, then how it ended."""
        if message_id is None:
            return
        for piece in shown.after(await _stored(database, row, message_id, files)):
            yield piece

    async def events() -> AsyncGenerator[Event]:
        nonlocal withheld, message_id
        async with contextlib.aclosing(published):
            async for event in published:
                if event is None:
                    yield Quiet()
                    continue
                data = event.data
                match event.kind:
                    case EventKind.ACCEPTED:
                        answer = data["request"].get("answer_message_id")
                        message_id = uuid.UUID(str(answer)) if answer else message_id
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
                            # Recorded first: the stop's own ending must not read as a stop.
                            await ended(KitRequestStatus.SUCCEEDED)
                            await _quietly(stop)
                            yield Finished(Ending.CUT_SHORT)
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
                        async for piece_ in rest():
                            yield piece_
                        if event.kind is EventKind.STOPPED:
                            await ended(KitRequestStatus.CANCELLED)
                            yield Finished(Ending.STOPPED)
                            return
                        await ended(KitRequestStatus.SUCCEEDED)
                        cut = code is not None or shown.full
                        yield Finished(Ending.CUT_SHORT if cut else Ending.COMPLETE)
                        return
                    case EventKind.WITHDRAWN:
                        code = data["code"]
                        message_id = None
                        if code == conductor.WITHDRAWN_BY_AUTHOR:
                            await ended(KitRequestStatus.CANCELLED)
                            yield Finished(Ending.STOPPED)
                            return
                        await ended(KitRequestStatus.FAILED, code=code)
                        yield Failed(fault(code))
                        return
        yield Failed(fault(ErrorCode.PROVIDER_UNAVAILABLE.value))

    work = Work(row=row, events=events(), stop=stop, database=database)
    return work


class _Shown:
    """How much of an answer has been sent, held to the length its caller asked for."""

    def __init__(self, limit: int | None) -> None:
        self._limit = limit
        self._text = ""
        self._at_most = 0
        self.full = False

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


async def _quietly(stop: Ender) -> None:
    try:
        await stop()
    except ApiError:
        logger.info("An answer at its length had already ended")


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
            owner_id=row.user_id,
            files=files,
        )


async def _finish(
    database: Database,
    request_id: uuid.UUID,
    status: KitRequestStatus,
    *,
    code: str | None = None,
    message_id: uuid.UUID | None = None,
) -> None:
    async with database.session() as session:
        await requests.finished(session, request_id, status, error_code=code, message_id=message_id)


# ------------------------------------------------------------------- reading it again ---


async def _again(request: Request, kit: KitPrincipal, row: KitRequest, ask: Ask) -> Work:
    """A resend's answer: the first request's, as it ended or as it goes on.

    Leaving this one stops nothing, because the first may still have its reader."""
    if row.experience != ask.experience:
        raise RefusedError(
            "This `Idempotency-Key` was already used for another request. Send a new one.",
            code="idempotency_key_reused",
            status_code=409,
        )
    database = chat_runtime.runtime_of(request).database
    async with database.session() as session:
        row = await requests.read(session, row.id, key=kit.key)
        session.expunge(row)
    if row.status != KitRequestStatus.RUNNING:
        answer = await read(request, row)
        return Work(
            row=row,
            events=_replayed(answer),
            stop=_nothing,
            database=database,
            ended=True,
            replayed=True,
        )
    language = sources.language_of(ask.question)
    if row.turn_request_id is not None:
        work = _followed_turn(request, kit, row, row.turn_request_id, limit=ask.limit)
    elif row.deep_research_run_id is not None:
        work = _followed_research(request, kit, row, row.deep_research_run_id, language)
    elif row.council_session_id is not None:
        work = _followed_council(request, kit, row, row.council_session_id, language)
    else:
        raise RefusedError(
            "The first request with this `Idempotency-Key` is still being answered. Try again "
            "when it has finished.",
            code="idempotency_key_in_use",
            status_code=409,
        )
    work.stop, work.replayed = _nothing, True
    return work


async def _nothing() -> None:
    """Leaves the work to whoever else is following it."""


async def _replayed(answer: Answer) -> AsyncGenerator[Event]:
    for passage in answer.passages:
        yield passage
    if answer.fault is not None:
        yield Failed(answer.fault)
    else:
        yield Finished(answer.ending or Ending.COMPLETE)


async def read(request: Request, row: KitRequest) -> Answer:
    """A request that has ended, from what was kept of it."""
    database = chat_runtime.runtime_of(request).database
    answer = Answer()
    if row.status == KitRequestStatus.FAILED:
        answer.fault = fault(row.error_code or ErrorCode.PROVIDER_UNAVAILABLE.value)
        return answer
    if row.message_id is not None:
        answer.passages = list(await _stored(database, row, row.message_id, ()))
    answer.ending = Ending.COMPLETE
    if row.status == KitRequestStatus.CANCELLED:
        answer.ending = Ending.STOPPED
    elif row.turn_request_id is not None:
        async with database.session() as session:
            turn = await session.get_one(TurnRequest, row.turn_request_id)
            generation = await session.get(Generation, turn.generation_id)
        if generation is not None and generation.status is not GenerationStatus.COMPLETE:
            answer.ending = Ending.CUT_SHORT
    return answer


async def sent_for(request: Request, row: KitRequest) -> int:
    """What the caller sent for a request, counted again from the conversation it opened: the
    messages that came with it, and the question of a run or a session. Instructions are not kept,
    so they are not in it."""
    async with chat_runtime.runtime_of(request).database.session() as session:
        said = list(
            (
                await session.scalars(
                    select(Message.content).where(
                        Message.thread_id == row.thread_id,
                        Message.role == MessageRole.USER,
                        Message.created_at >= row.created_at,
                        Message.created_at <= (row.finished_at or datetime.now(UTC)),
                        ~exists().where(MessageAttachment.message_id == Message.id)
                        if row.turn_request_id is None
                        else true(),
                    )
                )
            ).all()
        )
        if row.deep_research_run_id is not None:
            said.append((await session.get_one(DeepResearchRun, row.deep_research_run_id)).query)
        if row.council_session_id is not None:
            said.append((await session.get_one(CouncilSession, row.council_session_id)).question)
    return sent(said)


async def cancel(request: Request, kit: KitPrincipal, row: KitRequest) -> None:
    """Stop the work of a request that is still running."""
    language = Language.EN
    if row.turn_request_id is not None:
        work = _followed_turn(request, kit, row, row.turn_request_id)
    elif row.deep_research_run_id is not None:
        work = _followed_research(request, kit, row, row.deep_research_run_id, language)
    elif row.council_session_id is not None:
        work = _followed_council(request, kit, row, row.council_session_id, language)
    else:
        raise RefusedError(
            "This response ends with the connection that asked for it. Close that one to stop it.",
            code="not_cancellable",
            status_code=409,
        )
    await work.events.aclose()
    await _quietly(work.stop)
