"""§26.2's Threads, Messages, Generations and Events routes (§7, §26.2, §26.3).

**Every cost-incurring route goes through `ConsumingPrincipalDep`**, which is §6.2's gate:
an unverified account may sign in and see the product shell but may not consume credits.
The read routes take the ordinary principal, because reading a conversation you already
paid for is not consumption.

**Each handler owns its transaction explicitly**, following the session routes: FastAPI
closes a `yield` dependency *after* the response has been produced, so a commit that
failed there would fail after the client had already been told it succeeded.

**A thread's participants are not only its creator** (§16.5). Reading and posting resolve
the thread through `service.readable` and `service.postable`, which admit the members of a
study group the thread is shared through at the role and plan §16.5 requires; what only a
creator may do — rename, archive — still resolves through the creator-scoped `thread_for`.

**Streaming responses do not hold a transaction.** `TurnRunner` opens short sessions
around each persistence step and none across the provider call, so a long generation
occupies a connection for microseconds rather than for its duration.

**`Last-Event-ID` is honoured on both SSE routes** (§7.5, §32.27). A browser returns the
last id it saw automatically, so reattachment is a reconnect rather than an API call a
client has to know to make.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Annotated, Final

from fastapi import APIRouter, Header, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.dependencies import ConsumingPrincipalDep, Principal, PrincipalDep
from eulen.accounts.service import load_reference_names
from eulen.agent import skills
from eulen.chat import service
from eulen.chat.models import Message, MessageRole, Thread
from eulen.chat.runtime import ChatRuntime, runtime_of
from eulen.chat.schemas import (
    CitationResponse,
    GenerationResponse,
    MessagePatch,
    MessageResponse,
    ScopeRequest,
    ThreadDetail,
    ThreadPage,
    ThreadPatch,
    ThreadResponse,
    TurnRequest,
)
from eulen.chat.turn import Prepared
from eulen.data.engine import Database
from eulen.data.redis import BROKER_UNAVAILABLE
from eulen.inference.context import ContextTooLargeError
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge import scope as scoping
from eulen.knowledge.scope import Scope
from eulen.worker import queue_for

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["chat"])

SSE_MEDIA_TYPE: Final = "text/event-stream"
SSE_HEADERS: Final[dict[str, str]] = {
    "Cache-Control": "no-cache",
    # Proxies that buffer an SSE response defeat the whole point of one, and this is the
    # header the common ones honour. A generation that arrived all at once at the end
    # would be indistinguishable from a very slow non-streaming request.
    "X-Accel-Buffering": "no",
}

THREAD_PAGE_SIZE: Final = 30
MAX_PAGE_SIZE: Final = 100


def _message(
    message: Message,
    thread: Thread,
    *,
    position: int,
    total: int,
    citations: Sequence[service.CitedPassage] = (),
) -> MessageResponse:
    return MessageResponse(
        id=message.id,
        parent_message_id=message.parent_message_id,
        role=message.role,
        author_user_id=service.author_of(message, thread),
        content=message.content,
        reasoning_content=message.reasoning_content,
        branch_position=position,
        branch_total=total,
        citations=tuple(_citation(cited) for cited in citations),
        created_at=message.created_at,
    )


def _citation(cited: service.CitedPassage) -> CitationResponse:
    """One verified span, as §6.2's "exactly where the claim came from" (§10.12).

    Nothing here names a source, a silo or a tier (§26.3) — the document's own title and
    page are the provenance a student can actually check, and the rectangle is what turns
    that into a highlight rather than a page number.
    """
    return CitationResponse(
        id=cited.id,
        quote=cited.quote,
        document_title=cited.document_title,
        page=cited.page,
        bbox=cited.bbox,
        char_start=cited.char_start,
        char_end=cited.char_end,
    )


def _entitled(principal: Principal) -> bool:
    """The caller's live study-group membership entitlement (§16.5, §32.58) — what every
    shared-thread access rule in `service` is decided against."""
    return principal.entitlements.capabilities.study_group_membership


def _scope_of(requested: ScopeRequest | None) -> Scope | None:
    """§10.6's scope, resolved once at the boundary.

    The two refusals — an object-addressing kind with no ids, and `course_context` with
    some — are `eulen/knowledge/scope.py`'s, and they arrive here as `ValueError`. A
    client that sends either has misunderstood the parameter rather than sent a value the
    server should silently reinterpret, so it is a `422` from FastAPI's own validation
    path rather than a turn quietly widened back to automatic.
    """
    if requested is None:
        return None
    try:
        return scoping.of(requested.kind.value, requested.ids)
    except ValueError as invalid:
        raise errors.invalid_scope(str(invalid)) from invalid


# ------------------------------------------------------------------------- threads ---


@router.post("/threads", summary="Open a thread", status_code=status.HTTP_201_CREATED)
async def create_thread(request: Request, principal: PrincipalDep) -> ThreadResponse:
    """Open an empty thread (§7.1). Untitled until its first turn names it."""
    async with runtime_of(request).database.session() as session:
        thread = await service.create_thread(session, principal.user_id)
        session.expunge_all()
    return ThreadResponse.of(thread)


@router.get("/threads", summary="The student's threads, newest first")
async def list_threads(
    request: Request,
    principal: PrincipalDep,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = THREAD_PAGE_SIZE,
    cursor: datetime | None = None,
) -> ThreadPage:
    """A cursor-paginated page (§26.3).

    Offset pagination over a list that grows at the head skips rows whenever a thread is
    created between two page loads, which on this surface means a student scrolling their
    own history sees gaps.
    """
    async with runtime_of(request).database.session() as session:
        threads = await service.threads_for(session, principal.user_id, limit=limit, before=cursor)
        session.expunge_all()
    return ThreadPage(
        threads=tuple(ThreadResponse.of(thread) for thread in threads),
        next_cursor=threads[-1].created_at if len(threads) == limit else None,
    )


@router.get("/threads/{thread_id}", summary="A thread and its active path")
async def read_thread(
    request: Request, principal: PrincipalDep, thread_id: uuid.UUID
) -> ThreadDetail:
    """One root-to-leaf path, with deleted messages already excluded (§7.1, §7.4).

    Any participant may read: the creator, and — in a shared thread — every member of its
    study group at any of §16.5's three roles, while their plan still admits them.
    """
    async with runtime_of(request).database.session() as session:
        thread = await service.readable(
            session, thread_id, principal.user_id, entitled=_entitled(principal)
        )
        path = await service.active_path(session, thread.id)
        branches = [await service.branch_of(session, message) for message in path]
        cited = await service.citations_for(session, [message.id for message in path])
        session.expunge_all()
    return ThreadDetail(
        thread=ThreadResponse.of(thread),
        messages=tuple(
            _message(
                message,
                thread,
                position=branch.position,
                total=branch.total,
                citations=cited.get(message.id, ()),
            )
            for message, branch in zip(path, branches, strict=True)
        ),
    )


@router.patch("/threads/{thread_id}", summary="Rename a thread")
async def rename_thread(
    request: Request, principal: PrincipalDep, thread_id: uuid.UUID, patch: ThreadPatch
) -> ThreadResponse:
    """Set a title the student chose.

    Marks the thread as titled, so the automatic pass never overwrites a name a student
    typed (§18.3's title call runs once per thread and asks exactly that question).
    """
    async with runtime_of(request).database.session() as session:
        thread = await service.thread_for(session, thread_id, principal.user_id)
        if thread is None:
            raise errors.not_found()
        await service.rename(session, thread, patch.title)
        session.expunge_all()
    return ThreadResponse.of(thread)


@router.delete(
    "/threads/{thread_id}", summary="Archive a thread", status_code=status.HTTP_204_NO_CONTENT
)
async def archive_thread(
    request: Request, principal: PrincipalDep, thread_id: uuid.UUID
) -> Response:
    """Hide a thread from the student's list, retaining it (§4.6).

    **Archive rather than delete**, which is what `threads.archived_at` is for (§4.2).
    §4.6 gives three deletion semantics and a thread is none of them: retention is
    indefinite and there is no purge job anywhere in this backend, so removing the row
    would be the one destructive operation in a schema that has none. Idempotent, for the
    reason account deletion is — a retry is the same request, not a second decision.
    """
    async with runtime_of(request).database.session() as session:
        thread = await service.thread_for(session, thread_id, principal.user_id)
        if thread is None:
            raise errors.not_found()
        if thread.archived_at is None:
            thread.archived_at = datetime.now(UTC)
            await session.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------------------ messages ---


async def _profile_names(
    database: Database, principal: PrincipalDep
) -> tuple[str | None, str | None]:
    """The student's university and major, in their own language (§8.3, §22.1)."""
    async with database.session() as session:
        university, major = await load_reference_names(
            session, principal.user, arabic=principal.user.preferred_language.value == "ar"
        )
    return (
        university[1] if university is not None else None,
        major[1] if major is not None else None,
    )


async def _skill_inputs(
    runtime: ChatRuntime, principal: ConsumingPrincipalDep, *, skill_id: uuid.UUID | None
) -> tuple[WireMessage | None, str | None]:
    """§15.3's catalog and, where invoked, one skill's body (Phase 10).

    Composed here rather than inside `TurnRunner`, which knows nothing about skills as
    a concept (`eulen/chat/turn.py::prepare`'s own docstring) — this is the one place
    Phase 6's route layer legitimately reaches into Phase 10's, the same way
    `eulen/main.py` composes every functional area at the process's own root.

    The catalog lookup degrades rather than fails: an unreachable database costs a
    student their catalog for one turn, never the turn itself. An explicit,
    unresolvable `skill_id` does not degrade — it is the one input here a student
    supplied directly, and a silently-dropped invocation would leave them believing a
    skill ran when it did not.
    """
    if runtime.settings is None:  # pragma: no cover — production always supplies one
        return None, None
    settings = runtime.settings
    catalog_message: WireMessage | None = None
    try:
        async with runtime.database.session() as session:
            entries = await skills.catalog_for(
                session,
                principal.user_id,
                subscription=principal.entitlements.subscription,
                max_entries=settings.skill_catalog_max_entries,
            )
            catalog_message = skills.catalog_message(
                entries, description_limit=settings.skill_description_max_characters
            )
    except Exception:
        logger.warning("Skill catalog unavailable for this turn", exc_info=True)

    content_prefix: str | None = None
    if skill_id is not None:
        async with runtime.database.session() as session:
            try:
                content_prefix = await skills.resolve_invocation(
                    session,
                    user_id=principal.user_id,
                    skill_id=skill_id,
                    subscription=principal.entitlements.subscription,
                )
            except skills.SkillNotInvocableError as error:
                raise errors.not_found() from error
    return catalog_message, content_prefix


async def _prepare(
    request: Request,
    principal: ConsumingPrincipalDep,
    thread: Thread,
    content: str,
    parent: Message | None,
    idempotency_key: str | None,
    *,
    at_tip: bool = False,
    alternative: bool = False,
    scope: Scope | None = None,
    skill_id: uuid.UUID | None = None,
) -> Prepared:
    """Persist the turn and check §8.4's floor (§7.2, §8, §10.6)."""
    runtime = runtime_of(request)
    university, major = await _profile_names(runtime.database, principal)
    catalog_message, content_prefix = await _skill_inputs(runtime, principal, skill_id=skill_id)
    try:
        return await runtime.runner.prepare(
            user=principal.user,
            thread=thread,
            content=content,
            university=university,
            major=major,
            parent=parent,
            idempotency_key=idempotency_key,
            at_tip=at_tip,
            alternative=alternative,
            scope=scope,
            catalog=catalog_message,
            content_prefix=content_prefix,
        )
    except ContextTooLargeError as too_large:
        # §8.4 priority 1: the explicit failure, never a truncated safety layer.
        logger.warning(
            "Turn refused: region A and the current turn exceed the budget",
            extra={"required_tokens": too_large.required, "context_budget": too_large.budget},
        )
        raise errors.context_too_large() from too_large


def _stream(
    runtime_request: Request, prepared: Prepared, principal: ConsumingPrincipalDep
) -> StreamingResponse:
    runtime = runtime_of(runtime_request)

    async def frames() -> AsyncIterator[str]:
        async for event in runtime.runner.run(prepared, principal.entitlements.subscription):
            yield event.sse()
        await _dispatch_post_turn(runtime_request, prepared)

    return StreamingResponse(frames(), media_type=SSE_MEDIA_TYPE, headers=SSE_HEADERS)


async def _dispatch_post_turn(request: Request, prepared: Prepared) -> None:
    """Enqueue what happens after the answer (§11.3, §17.2, §18.3).

    Never inside the turn, and never able to fail it: an unreachable broker costs a fact,
    a thread's name or a day on a streak, which is the degradation §11.6 already takes as
    its posture.

    §17.2's activity roll is keyed on the **generation**, not the message, because the
    streak counts "a message sent and answered" — and the generation is the only row that
    knows whether the second half happened. The job re-reads its status and declines for a
    turn that failed, was cancelled, or is somehow still streaming, so dispatching here
    unconditionally cannot inflate a streak.
    """
    runtime = runtime_of(request)
    if runtime.queue is None:
        logger.info("Post-turn queue unavailable; memory and titling skipped for this turn")
        return
    try:
        for job, argument in (
            ("extract_memory", str(prepared.user_message_id)),
            ("generate_title", str(prepared.thread.id)),
            ("record_activity", str(prepared.generation_id)),
        ):
            await runtime.queue.enqueue_job(job, argument, _queue_name=queue_for(job).value)
    except BROKER_UNAVAILABLE:
        logger.warning("Post-turn work could not be enqueued", exc_info=True)


@router.post("/threads/{thread_id}/messages", summary="Send a turn (SSE)")
async def send_message(
    request: Request,
    principal: ConsumingPrincipalDep,
    thread_id: uuid.UUID,
    body: TurnRequest,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> StreamingResponse:
    """One student turn, streamed (§7.2, §7.5, §26.2).

    A repeated `Idempotency-Key` reattaches to the generation the first request opened
    rather than opening a second (§26.3) — so a flaky connection costs a reattachment,
    never a second reservation against the student's window (§18.5).

    `scope` narrows this one turn to a Library item, an attachment, or the student's
    declared course context (§10.6). Absent means automatic scoping, which stays the
    default — an explicit scope does not replace it.

    In a shared thread any `contributor` or the group's `owner` may send (§16.5), and the
    turn is theirs: metered against their own windows and entitlements, with no pooling.
    The parent is resolved inside the turn's own write, under the thread's lock
    (`at_tip`), so two participants sending at once extend the conversation one after the
    other instead of forking it.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        thread = await service.postable(
            session, thread_id, principal.user_id, entitled=_entitled(principal)
        )
        if idempotency_key is not None:
            existing = await service.existing_generation(
                session, principal.user_id, idempotency_key
            )
            if existing is not None:
                session.expunge_all()
                return _reattach(request, existing.id, None)
        session.expunge_all()

    prepared = await _prepare(
        request,
        principal,
        thread,
        body.content,
        None,
        idempotency_key,
        at_tip=True,
        scope=_scope_of(body.scope),
        skill_id=body.skill_id,
    )
    return _stream(request, prepared, principal)


async def _own_message(
    session: AsyncSession, message_id: uuid.UUID, principal: Principal
) -> tuple[Message, Thread]:
    """A student message this participant wrote, in a thread they may post in (§7.3).

    Edit and regenerate both re-send a student's words as a new turn, so both are the
    author's alone: in a shared thread, another participant editing or re-asking someone
    else's question would put words in their mouth under their own name.
    """
    found = await service.message_for_participant(session, message_id, principal.user_id)
    if found is None:
        raise errors.not_found()
    message, thread = found
    if message.role is not MessageRole.USER:
        raise errors.not_editable()
    if service.author_of(message, thread) != principal.user_id:
        raise errors.not_editable()
    await service.postable(session, thread.id, principal.user_id, entitled=_entitled(principal))
    return message, thread


@router.patch("/messages/{message_id}", summary="Edit a message (forks the thread)")
async def edit_message(
    request: Request,
    principal: ConsumingPrincipalDep,
    message_id: uuid.UUID,
    patch: MessagePatch,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> StreamingResponse:
    """§7.3's edit: a new message beside the old one, and a new answer (SSE).

    **Nothing is overwritten and nothing is truncated.** Both subtrees survive and the new
    one becomes the active path, which is what makes the client's branch arrows possible.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        message, thread = await _own_message(session, message_id, principal)
        # §7.3's edit *is* an append under the same parent — so the fork happens inside
        # `prepare`, which persists the turn before any work (§7.2). Forking here as well
        # would put two user messages under one parent for one edit.
        parent_id = message.parent_message_id
        parent = await session.get(Message, parent_id) if parent_id is not None else None
        session.expunge_all()

    prepared = await _prepare(request, principal, thread, patch.content, parent, idempotency_key)
    return _stream(request, prepared, principal)


@router.post("/messages/{message_id}/regenerate", summary="Another answer (SSE)")
async def regenerate(
    request: Request,
    principal: ConsumingPrincipalDep,
    message_id: uuid.UUID,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> StreamingResponse:
    """§7.3's alternative response: a new sibling, generated with sampling varied.

    The variation is the backend's own and no setting is involved (§7.3) — nothing in the
    request body or the response mentions it.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        message, thread = await _own_message(session, message_id, principal)
        content = message.content
        parent_id = message.parent_message_id
        parent = await session.get(Message, parent_id) if parent_id is not None else None
        session.expunge_all()

    prepared = await _prepare(
        request, principal, thread, content, parent, idempotency_key, alternative=True
    )
    return _stream(request, prepared, principal)


@router.delete(
    "/messages/{message_id}",
    summary="Delete a message",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_message(
    request: Request, principal: PrincipalDep, message_id: uuid.UUID
) -> Response:
    """§7.4's soft delete: hidden from the view **and** from context assembly (§4.6).

    In a shared thread, three participants may hide a message (§16.5): its author, taking
    back their own words; the thread's creator, whose conversation it is; and the group's
    owner, whose moderation duty §16.5 names. None of the three needs a current plan —
    withdrawing content only ever reduces what the group can see, and a suspended student
    must still be able to take back what they said. Anyone else who can read the message is
    told it is not theirs to edit, which is the truth.
    """
    async with runtime_of(request).database.session() as session:
        found = await service.message_for_participant(session, message_id, principal.user_id)
        if found is None:
            raise errors.not_found()
        message, thread = found
        moderates = (
            await service.thread_for_participant(
                session, thread.id, principal.user_id, min_role=service.OWNER
            )
            is not None
        )
        if not moderates and service.author_of(message, thread) != principal.user_id:
            raise errors.not_editable()
        await service.soft_delete(session, message, datetime.now(UTC))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------- generations ---


def _reattach(
    request: Request, generation_id: uuid.UUID, last_event_id: str | None
) -> StreamingResponse:
    runtime = runtime_of(request)

    async def frames() -> AsyncIterator[str]:
        for event in await runtime.stream.replay(str(generation_id), after=last_event_id):
            yield event.sse()

    return StreamingResponse(frames(), media_type=SSE_MEDIA_TYPE, headers=SSE_HEADERS)


@router.get("/generations/{generation_id}/stream", summary="Reattach to a generation")
async def reattach(
    request: Request,
    principal: PrincipalDep,
    generation_id: uuid.UUID,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    """§7.5's reattachment: resume exactly where the connection dropped.

    Exclusive of `Last-Event-ID`, so a client receives what it missed and nothing it
    already has — the property that makes a reconnect invisible in the rendered answer.
    """
    async with runtime_of(request).database.session() as session:
        generation = await service.generation_for(session, generation_id, principal.user_id)
        if generation is None:
            raise errors.not_found()
    return _reattach(request, generation_id, last_event_id)


@router.post("/generations/{generation_id}/cancel", summary="Cancel a generation")
async def cancel(
    request: Request, principal: PrincipalDep, generation_id: uuid.UUID
) -> GenerationResponse:
    """Stop a generation in flight (§26.2).

    Idempotent, and it never resurrects a finished one: a cancel that arrived after the
    answer did is a cancel with nothing to do, not an error.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        generation = await service.generation_for(session, generation_id, principal.user_id)
        if generation is None:
            raise errors.not_found()
    await runtime.runner.cancel(generation_id)
    async with runtime.database.session() as session:
        refreshed = await service.generation_for(session, generation_id, principal.user_id)
        if refreshed is None:  # pragma: no cover — read moments earlier
            raise errors.not_found()
        session.expunge_all()
    return GenerationResponse(
        id=refreshed.id,
        message_id=refreshed.message_id,
        status=refreshed.status,
        created_at=refreshed.created_at,
    )


# -------------------------------------------------------------------------- events ---


@router.get("/events", summary="Asynchronous notifications (SSE)")
async def events(
    request: Request,
    principal: PrincipalDep,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    """§7.5's single authenticated notification stream.

    One stream carries every asynchronous notification — agent-task results, Council
    progress, recap ready, usage-window warnings (§17.4). **SSE, never WebSocket**
    (§32.27): all of it is server→client, and a second connection lifecycle would buy
    nothing.

    Phase 6 ships the channel and its reattachment; the notifications themselves arrive
    with the phases that produce them, each publishing here rather than opening a stream
    of its own.
    """
    runtime = runtime_of(request)

    async def frames() -> AsyncIterator[str]:
        for event in await runtime.notifications.since(str(principal.user_id), after=last_event_id):
            yield event.sse()

    return StreamingResponse(frames(), media_type=SSE_MEDIA_TYPE, headers=SSE_HEADERS)
