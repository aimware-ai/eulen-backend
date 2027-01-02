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

**A turn is submitted here and run elsewhere** (§7.9). Sending, editing and
regenerating record a submission with `chat/conductor.py`, which starts it at once or
queues it behind the thread's running turn; the interactive worker runs it. The response
is still the turn's own SSE stream — `accepted`, then `waiting` while queued and `accepted`
again once it starts, then the answer — because the route *follows* the turn rather than
executing it, so a dropped connection or an API deploy no longer ends an answer
mid-sentence.

**Streaming responses do not hold a transaction.** Following reads short sessions and a
per-process stream reader (`StreamHub`), so a long answer holds no database connection and
no Redis connection of its own.

**`Last-Event-ID` is honoured on every SSE route** (§7.5, §32.27). A browser returns the
last id it saw automatically, so reattachment is a reconnect rather than an API call a
client has to know to make.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import AsyncGenerator, Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Header, Query, Request, Response, status
from sqlalchemy import ScalarSelect, select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue, errors, standing
from eulen.accounts.dependencies import (
    ConsumingPrincipalDep,
    IdempotencyKey,
    Principal,
    PrincipalBeforeConsentDep,
    PrincipalDep,
)
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import conductor, feedback, search, service, streaming
from eulen.chat.agent_reads import ReportKind, ReportSource, agent_reads
from eulen.chat.attachments import Attachment
from eulen.chat.models import (
    AnswerFeedback,
    Generation,
    Message,
    MessageRole,
    Thread,
    TurnRequestKind,
    TurnRequestMode,
)
from eulen.chat.models import TurnRequest as TurnRequestRow
from eulen.chat.runtime import ChatRuntime, runtime_of
from eulen.chat.schemas import (
    MAX_PAGE_SIZE,
    THREAD_PAGE_SIZE,
    AnswerFeedbackRequest,
    AnswerFeedbackResponse,
    CitationMarker,
    CitationResponse,
    GenerationResponse,
    MemoryReference,
    MessageAttachmentResponse,
    MessageMatch,
    MessagePatch,
    MessageResponse,
    PageImageResponse,
    RegenerateRequest,
    ScopeRequest,
    TextSpan,
    ThreadCreate,
    ThreadDetail,
    ThreadPage,
    ThreadPatch,
    ThreadResponse,
    ThreadSearchPage,
    ThreadSearchResult,
    TurnRequest,
    TurnRequestPatch,
    TurnRequestResponse,
)
from eulen.chat.streaming import (
    KEEP_ALIVE,
    KEEP_ALIVE_SECONDS,
    SSE_HEADERS,
    TERMINAL,
    EventKind,
    EventStreamResponse,
    NotificationStream,
    ThreadActivity,
)
from eulen.knowledge import retraction
from eulen.knowledge import scope as scoping
from eulen.knowledge.scope import Scope
from eulen.memory import service as memory_service
from eulen.services import pagination
from eulen.services import skills as skill_library
from eulen.services.diagrams import inline_diagrams
from eulen.services.skills import Skill

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["chat"])


def _message(
    message: Message,
    thread: Thread,
    *,
    viewer: uuid.UUID,
    branch: service.Branch,
    citations: Sequence[service.CitedPassage] = (),
    retracted: Collection[uuid.UUID] = (),
    attachments: Sequence[Attachment] = (),
    stopped_by: uuid.UUID | None = None,
    report: ReportKind | None = None,
    research_run_id: uuid.UUID | None = None,
    research_query: str | None = None,
    council_session_id: uuid.UUID | None = None,
    council_question: str | None = None,
    memories: Mapping[uuid.UUID, str] | None = None,
    rated: AnswerFeedback | None = None,
    diagram_max_characters: int,
) -> MessageResponse:
    author = service.author_of(message, thread)
    answer = message.role is MessageRole.ASSISTANT
    return MessageResponse(
        id=message.id,
        parent_message_id=message.parent_message_id,
        role=message.role,
        author_user_id=author,
        content=message.content,
        reasoning_content=message.reasoning_content
        if _sees_reasoning(thread, author, viewer)
        else None,
        branch_position=branch.position,
        branch_total=branch.total,
        branch_previous_id=branch.previous_id,
        branch_next_id=branch.next_id,
        attachments=tuple(_attachment(attachment, viewer) for attachment in attachments),
        citations=tuple(_citation(cited, retracted) for cited in citations),
        citation_markers=tuple(
            CitationMarker(start=marker.start, end=marker.end, citation_ids=marker.citation_ids)
            for marker in service.citation_markers(message.content, citations)
        ),
        diagrams=inline_diagrams(message.content, max_characters=diagram_max_characters)
        if answer
        else (),
        stopped_by_user_id=stopped_by,
        skills=tuple(message.skills),
        follow_ups=tuple(message.follow_ups) if answer else (),
        feedback=_feedback(rated) if answer and rated is not None else None,
        report=report,
        research_run_id=research_run_id,
        research_query=research_query,
        council_session_id=council_session_id,
        council_question=council_question,
        memories=_memories(message, author, viewer, memories),
        created_at=message.created_at,
    )


def _memories(
    message: Message,
    author: uuid.UUID,
    viewer: uuid.UUID,
    held: Mapping[uuid.UUID, str] | None,
) -> tuple[MemoryReference, ...]:
    """The facts an answer drew on that its reader still holds (§6.6), or none.

    A reader's memory is theirs alone: an answer to another participant's turn names nothing,
    whatever it recorded, and `held` holds only the reader's own facts
    (`memory.service.referenced`), so an id that is not theirs resolves to nothing either.
    """
    if held is None or author != viewer or message.role is not MessageRole.ASSISTANT:
        return ()
    return tuple(
        MemoryReference(id=memory_id, content=held[memory_id])
        for memory_id in message.memory_ids
        if memory_id in held
    )


def _sees_reasoning(thread: Thread, author: uuid.UUID, viewer: uuid.UUID) -> bool:
    """A reasoning trace is its turn's author's, in a shared thread (§16.5.1).

    A trace is where a model restates its context, and the asker's context includes a
    profile marked private to them; so everyone else in a group reads the answer and not
    the thinking behind it. In a private thread there is no one else to keep it from.
    """
    return thread.shared_thread_id is None or author == viewer


def _attachment(attachment: Attachment, viewer: uuid.UUID) -> MessageAttachmentResponse:
    """A file on a message, as any reader of the message sees it (§16.5.1) — with why it
    failed, where it did, for its owner alone."""
    return MessageAttachmentResponse(
        id=attachment.id,
        filename=attachment.filename,
        mime=attachment.mime,
        bytes=attachment.bytes,
        ingest_status=attachment.ingest_status,
        page_count=attachment.page_count,
        error_reason=attachment.error_reason if attachment.owner_user_id == viewer else None,
    )


def _citation(cited: service.CitedPassage, retracted: Collection[uuid.UUID]) -> CitationResponse:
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
        source_retracted=cited.document_id in retracted,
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
async def create_thread(
    request: Request, principal: PrincipalDep, body: ThreadCreate | None = None
) -> ThreadResponse:
    """Open an empty thread (§7.1). Untitled until its first turn names it; filed under the
    catalogue course the body names, if it names one."""
    course_id = body.course_id if body is not None else None
    async with runtime_of(request).database.session() as session:
        await catalogue.known_course(session, course_id, principal.user)
        thread = await service.create_thread(session, principal.user_id, course_id=course_id)
        session.expunge_all()
    return ThreadResponse.of(thread)


@router.get("/threads", summary="The student's threads, most recently active first")
async def list_threads(
    request: Request,
    principal: PrincipalDep,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = THREAD_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
    archived: bool = False,
    course_id: uuid.UUID | None = None,
) -> ThreadPage:
    """A cursor-paginated page, ordered by each thread's last activity (§26.2, §26.3; founder
    decision, 2026-12-05).

    `cursor` is the previous page's `next_cursor`, sent back unchanged; anything else is `422`.
    Offset pagination over a list whose order changes between page loads would skip or repeat
    threads, which on this surface means a student scrolling their own history sees gaps.

    `archived=true` lists the threads the student archived instead, in the same order and on
    the same cursor, for finding one and restoring it (`POST /v1/threads/{id}/restore`).
    `course_id` keeps the threads filed under that course, which is a course page's list.
    """
    after = pagination.parse(cursor)
    async with runtime_of(request).database.session() as session:
        threads = await service.threads_for(
            session,
            principal.user_id,
            limit=limit + 1,
            after=after,
            archived=archived,
            course_id=course_id,
        )
        session.expunge_all()
    page = pagination.paged(
        threads, limit, lambda thread: pagination.Cursor(at=thread.last_activity_at, id=thread.id)
    )
    return ThreadPage(
        threads=tuple(ThreadResponse.of(thread) for thread in page.items),
        next_cursor=page.next.encode() if page.next is not None else None,
    )


@router.get("/threads/search", summary="Search the student's own threads")
async def search_threads(
    request: Request,
    principal: PrincipalDep,
    q: Annotated[str, Query(min_length=1, max_length=search.MAX_QUERY_LENGTH)],
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = THREAD_PAGE_SIZE,
    cursor: pagination.CursorParameter = None,
) -> ThreadSearchPage:
    """The student's own threads — archived ones included — whose title or one visible message
    holds every word of `q`, most recently active first (`eulen/chat/search.py`).

    Matching is by substring, case-insensitive and Arabic-folded (alef forms, alef maqsura, teh
    marbuta, short vowels and tatweel), so a word matches while it is being typed and voweled
    and unvoweled spellings find each other. Each result carries where the title matched and a
    line of the latest matching message with its matches marked. A `q` with no word, or more
    than eight, is `422`, as is a malformed cursor.

    A read of the student's own words, so ungated by plan, as reading a thread is.
    """
    terms = search.terms(q)
    after = pagination.parse(cursor)
    async with runtime_of(request).database.session() as session:
        hits = await service.search_threads(
            session, principal.user_id, terms, limit=limit + 1, after=after
        )
        session.expunge_all()
    page = pagination.paged(
        hits,
        limit,
        lambda hit: pagination.Cursor(at=hit.thread.last_activity_at, id=hit.thread.id),
    )
    return ThreadSearchPage(
        results=tuple(_search_result(hit, terms) for hit in page.items),
        next_cursor=page.next.encode() if page.next is not None else None,
    )


def _span(span: search.Span) -> TextSpan:
    return TextSpan(start=span.start, end=span.end)


def _search_result(hit: service.ThreadHit, terms: tuple[str, ...]) -> ThreadSearchResult:
    message = None
    if hit.message_id is not None and hit.message_content is not None:
        excerpt = search.excerpt(hit.message_content, terms)
        message = MessageMatch(
            message_id=hit.message_id,
            excerpt=excerpt.text,
            highlights=tuple(_span(span) for span in excerpt.highlights),
            truncated_start=excerpt.truncated_start,
            truncated_end=excerpt.truncated_end,
        )
    title = hit.thread.title
    return ThreadSearchResult(
        thread=ThreadResponse.of(hit.thread),
        title_highlights=tuple(_span(span) for span in search.highlights(title, terms))
        if title is not None
        else (),
        message=message,
    )


def _run_of(sources: Mapping[uuid.UUID, ReportSource], message_id: uuid.UUID) -> uuid.UUID | None:
    source = sources.get(message_id)
    return source.run_id if source is not None else None


def _question_of(sources: Mapping[uuid.UUID, ReportSource], message_id: uuid.UUID) -> str | None:
    source = sources.get(message_id)
    return source.title if source is not None else None


@router.get("/threads/{thread_id}", summary="A thread along its active path, or a chosen branch")
async def read_thread(
    request: Request,
    principal: PrincipalDep,
    thread_id: uuid.UUID,
    through_message_id: uuid.UUID | None = None,
) -> ThreadDetail:
    """One root-to-leaf path, with deleted messages already excluded (§7.1, §7.4).

    The active path by default. `through_message_id` names a message on the branch the reader
    wants instead — a sibling from a message's `branch_previous_id`/`branch_next_id` — and the
    path is then root → that message → its newest descendants (§7.3). **Choosing a branch is
    reading**: nothing is stored, and what every other participant sees is unchanged. A message
    that is not this thread's, or is hidden, is `not_found`.

    Any participant may read: the creator, and — in a shared thread — every member of its
    study group at any of §16.5's three roles, while their plan still admits them. Each of them
    also gets the thread's Deep Research runs and Council sessions that are still working, whoever
    started them (`ThreadDetail.research_runs`, `council_sessions`). A Deep Research report names
    the run that wrote it, and its question, to that run's student alone
    (`MessageResponse.research_run_id`, `research_query`), as its trail is theirs alone; a
    Council answer names its session and question the same way (`council_session_id`,
    `council_question`).
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        thread = await service.readable(
            session, thread_id, principal.user_id, entitled=_entitled(principal)
        )
        tree = await service.tree_of(session, thread.id)
        path = tree.active() if through_message_id is None else tree.through(through_message_id)
        if path is None:
            raise errors.not_found()
        ids = [message.id for message in path]
        cited = await service.citations_for(session, ids)
        stopped = await service.stopped_by(session, ids)
        # A departure snapshot's message shows the files its original carried (§16.5.1).
        carried = await service.attachments_on(
            session, list({service.origin(message) for message in path})
        )
        sources = await service.reports_among(session, path)
        reports = {message_id: source.kind for message_id, source in sources.items()}
        # A report's run or session and its question, named only to its student: the trail is
        # theirs alone (§12.3, §13.2). A task's result names no run's student, so it never
        # matches.
        own = {
            message_id: source
            for message_id, source in sources.items()
            if source.run_user_id == principal.user_id
        }
        own_research = {
            message_id: source
            for message_id, source in own.items()
            if source.kind is ReportKind.DEEP_RESEARCH
        }
        own_council = {
            message_id: source
            for message_id, source in own.items()
            if source.kind is ReportKind.COUNCIL
        }
        memories = await memory_service.referenced(
            session,
            principal.user_id,
            [
                memory_id
                for message in path
                if service.author_of(message, thread) == principal.user_id
                for memory_id in message.memory_ids
            ],
        )
        # The reader's own ratings, and nobody else's (§7.10).
        rated = await feedback.own(session, principal.user_id, ids)
        turns = await conductor.turns_of(session, thread.id)
        research_runs = await agent_reads().open_research_runs(session, thread_id=thread.id)
        council_sessions = await agent_reads().open_council_sessions(session, thread_id=thread.id)
        # At this read rather than when the answer was written, so an older one says it too.
        retracted = await retraction.known(
            session, {citation.document_id for each in cited.values() for citation in each}
        )
        session.expunge_all()
    return ThreadDetail(
        thread=ThreadResponse.of(thread),
        messages=tuple(
            _message(
                message,
                thread,
                viewer=principal.user_id,
                branch=tree.branch(message),
                citations=cited.get(message.id, ()),
                retracted=retracted,
                attachments=carried.get(service.origin(message), ()),
                stopped_by=stopped.get(message.id),
                report=reports.get(message.id),
                research_run_id=_run_of(own_research, message.id),
                research_query=_question_of(own_research, message.id),
                council_session_id=_run_of(own_council, message.id),
                council_question=_question_of(own_council, message.id),
                memories=memories,
                rated=rated.get(message.id),
                diagram_max_characters=runtime.settings.diagram_max_characters,
            )
            for message in path
        ),
        turns=turns,
        research_runs=research_runs,
        council_sessions=council_sessions,
    )


@router.get("/citations/{citation_id}/page", summary="The page a citation points at")
async def read_cited_page(
    request: Request, principal: PrincipalDep, citation_id: uuid.UUID
) -> PageImageResponse:
    """§6.2's "exactly where the claim came from", as an image to draw the highlight over.

    A citation's `bbox` is a rectangle on a page; for a student's own upload the page is in
    the file they hold, and for a book it is nowhere a student can reach — the library's
    scans are never served (§10.3.1). So the rendered page the ingestion kept (`page/`,
    addressed by `corpus_page_images`) is served here, through the citation and nothing else.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        located = await service.cited_page_image(
            session, citation_id, principal.user_id, entitled=_entitled(principal)
        )
    if not runtime.storage.is_configured():
        raise errors.not_found()
    return PageImageResponse(
        url=await runtime.storage.presigned_read_url(located.storage_key),
        page=located.page,
        width=located.width,
        height=located.height,
    )


@router.patch("/threads/{thread_id}", summary="Rename a thread or file it under a course")
async def rename_thread(
    request: Request, principal: PrincipalDep, thread_id: uuid.UUID, patch: ThreadPatch
) -> ThreadResponse:
    """Set a title the student chose, or the course the conversation is about.

    A title marks the thread as titled, so the automatic pass never overwrites a name a student
    typed (§18.3's title call runs once per thread and asks exactly that question).
    """
    present = patch.model_fields_set
    if not present & {"title", "course_id"} or ("title" in present and patch.title is None):
        raise errors.invalid_scope("Send a `title`, a `course_id`, or both.")
    async with runtime_of(request).database.session() as session:
        thread = await service.thread_for(session, thread_id, principal.user_id)
        if thread is None:
            raise errors.not_found()
        if patch.title is not None:
            await service.rename(session, thread, patch.title)
        if "course_id" in present:
            await catalogue.known_course(session, patch.course_id, principal.user)
            await service.file_under(session, thread, patch.course_id)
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


@router.post("/threads/{thread_id}/restore", summary="Restore an archived thread")
async def restore_thread(
    request: Request, principal: PrincipalDep, thread_id: uuid.UUID
) -> ThreadResponse:
    """Undo an archive: the thread returns to the student's list, in its own place.

    Archiving hides and keeps (`DELETE /v1/threads/{id}`), so the undo is clearing the mark.
    Neither moves `last_activity_at`, which the list orders by, so the thread comes back where
    its last message places it — exactly where it was, unless something newer has happened
    elsewhere since, in which case it is below that. The thread's creator's alone, as
    archiving is; anyone else is told it does not exist (§21.2). Idempotent: restoring a thread
    that is not archived returns it as it is. Ungated by plan, as archiving is: it changes
    nothing anyone else sees.
    """
    async with runtime_of(request).database.session() as session:
        thread = await service.thread_for(session, thread_id, principal.user_id)
        if thread is None:
            raise errors.not_found()
        if thread.archived_at is not None:
            thread.archived_at = None
            await session.flush()
        session.expunge_all()
    return ThreadResponse.of(thread)


# ------------------------------------------------------------------------ messages ---


def _stream(
    runtime: ChatRuntime, user_id: uuid.UUID, frames: AsyncGenerator[str]
) -> EventStreamResponse:
    """The response that sends `frames` to `user_id`, for as long as they may use the account."""

    async def admitted() -> bool:
        async with runtime.database.session() as session:
            return await standing.admitted(session, user_id)

    return EventStreamResponse(
        streaming.ended_when_unreadable(streaming.while_admitted(frames, admitted)),
        headers=SSE_HEADERS,
    )


async def _while_readable(
    runtime: ChatRuntime,
    frames: AsyncGenerator[str],
    *,
    thread_id: uuid.UUID,
    user_id: uuid.UUID,
    every: float,
) -> AsyncGenerator[str]:
    """`frames`, ended once this participant may no longer read the thread they tell of (§16.5.1).

    A stream outlives the request that was let in. Meanwhile its reader can leave the group or
    lose their plan, and a thread taken back from a group is its creator's private one under the
    same id. So access is asked for again before a frame is sent, at most once in `every` seconds.
    """
    checked = time.monotonic()
    try:
        async for frame in frames:
            if time.monotonic() - checked >= every:
                try:
                    async with runtime.database.session() as session:
                        plan = entitlements_for(await resolve_subscription(session, user_id))
                        await service.readable(
                            session, thread_id, user_id, entitled=plan.study_group_membership
                        )
                except errors.ApiError:
                    return
                checked = time.monotonic()
            yield frame
    finally:
        await frames.aclose()


async def _submitted(
    request: Request,
    principal: Principal,
    *,
    thread_id: uuid.UUID,
    kind: TurnRequestKind,
    mode: TurnRequestMode,
    content: str,
    source: Message | None = None,
    scope: Scope | None = None,
    skills: tuple[Skill, ...] = (),
    attachment_ids: tuple[uuid.UUID, ...] = (),
    through: uuid.UUID | None = None,
    idempotency_key: str | None,
) -> EventStreamResponse:
    """Submit, then follow the submission (§7.9). A refusal the submitter can act on —
    their window, their role, a full queue — is the typed HTTP error, before any stream."""
    runtime = runtime_of(request)
    submitted = await conductor.submit(
        runtime,
        user=principal.user,
        entitled=_entitled(principal),
        thread_id=thread_id,
        kind=kind,
        mode=mode,
        content=content,
        source=source,
        scope=scope,
        skills=skills,
        attachment_ids=attachment_ids,
        through=through,
        idempotency_key=idempotency_key,
    )
    if submitted.refused is not None:
        raise submitted.refused
    return _stream(
        runtime, principal.user_id, conductor.follow_submission(runtime, submitted.request_id)
    )


@router.post(
    "/threads/{thread_id}/messages",
    summary="Send a turn (SSE)",
    response_class=EventStreamResponse,
)
async def send_message(
    request: Request,
    principal: ConsumingPrincipalDep,
    thread_id: uuid.UUID,
    body: TurnRequest,
    idempotency_key: IdempotencyKey = None,
) -> EventStreamResponse:
    """One student turn (§7.2, §7.5, §7.9, §26.2).

    Starts at once on an idle thread; waits in the thread's queue behind a running turn
    (`mode: queue`, the default); or interrupts the running turn and runs next
    (`mode: steer`). Either way the response is this submission's stream. A repeated
    `Idempotency-Key` is the same submission (§26.3) — a flaky connection costs a
    reattachment, never a second reservation (§18.5).

    `scope` narrows this one turn to a Library item, an attachment, a Writer document, or the
    student's declared course context (§10.6). `skills` applies Eulen's skills to this answer, at
    most one per category (§15.6) — `422 unknown_skill` or `skill_conflict` before anything is
    stored. In a shared thread any `contributor` or the group's `owner` may send, and the turn is
    theirs: metered against their own windows, with no pooling (§16.5). `through_message_id`
    continues the branch the student is viewing rather than the active path (§7.3).
    """
    scope = _scope_of(body.scope)
    if scope is not None and scope.course_id is not None and not catalogue.open_to(principal.user):
        raise errors.invalid_scope("Courses are not part of this account's role.")
    return await _submitted(
        request,
        principal,
        thread_id=thread_id,
        kind=TurnRequestKind.SEND,
        mode=body.mode,
        content=body.content,
        scope=scope,
        skills=skill_library.checked(body.skills, chat=True),
        attachment_ids=body.attachment_ids,
        through=body.through_message_id,
        idempotency_key=idempotency_key,
    )


async def _own_message(
    request: Request, message_id: uuid.UUID, principal: Principal
) -> tuple[Message, Thread, Scope | None]:
    """A student message this participant wrote, in a thread they can read (§7.3), and the
    scope it was asked with (`conductor.scope_sent_with`).

    Edit and regenerate both re-send a student's words as a new turn, so both are the
    author's alone: in a shared thread, another participant editing or re-asking someone
    else's question would put words in their mouth under their own name. Whether they may
    still post is the conductor's to decide when the turn starts.
    """
    async with runtime_of(request).database.session() as session:
        found = await service.message_for_participant(session, message_id, principal.user_id)
        if found is None:
            raise errors.not_found()
        message, thread = found
        if message.role is not MessageRole.USER:
            raise errors.not_editable()
        if service.author_of(message, thread) != principal.user_id:
            raise errors.not_editable()
        scope = await conductor.scope_sent_with(session, message)
        session.expunge_all()
    return message, thread, scope


@router.patch(
    "/messages/{message_id}",
    summary="Edit a message (forks the thread)",
    response_class=EventStreamResponse,
)
async def edit_message(
    request: Request,
    principal: ConsumingPrincipalDep,
    message_id: uuid.UUID,
    patch: MessagePatch,
    idempotency_key: IdempotencyKey = None,
) -> EventStreamResponse:
    """§7.3's edit: a new message beside the old one, and a new answer (SSE).

    **Nothing is overwritten and nothing is truncated.** Both subtrees survive and the new
    one becomes the active path, which is what makes the client's branch arrows possible.
    Queued or steered like any submission (§7.9). The edited message keeps the original's skills
    (§15.6), attachments and scope (§10.6): an edit rewords a request, it does not change how it
    is to be answered. The scope is checked again as a send's is, so an item that can no longer
    be used refuses the edit with `scope_unavailable` rather than being dropped from it.
    """
    message, thread, scope = await _own_message(request, message_id, principal)
    return await _submitted(
        request,
        principal,
        thread_id=thread.id,
        kind=TurnRequestKind.EDIT,
        mode=patch.mode,
        content=patch.content,
        source=message,
        scope=scope,
        skills=skill_library.recall(message.skills),
        idempotency_key=idempotency_key,
    )


@router.post(
    "/messages/{message_id}/regenerate",
    summary="Another answer (SSE)",
    response_class=EventStreamResponse,
)
async def regenerate(
    request: Request,
    principal: ConsumingPrincipalDep,
    message_id: uuid.UUID,
    body: RegenerateRequest | None = None,
    idempotency_key: IdempotencyKey = None,
) -> EventStreamResponse:
    """§7.3's alternative response: a new sibling, generated with sampling varied.

    The variation is the backend's own and no setting is involved (§7.3). The optional
    body says only how it meets a running turn (§7.9). The message is re-asked with its own
    skills (§15.6), files and scope (§10.6), so an alternative answer is another answer to the
    same request rather than an answer to a different one. The scope is checked again as a
    send's is (`scope_unavailable`).
    """
    message, thread, scope = await _own_message(request, message_id, principal)
    return await _submitted(
        request,
        principal,
        thread_id=thread.id,
        kind=TurnRequestKind.REGENERATE,
        mode=body.mode if body is not None else TurnRequestMode.QUEUE,
        content=message.content,
        source=message,
        scope=scope,
        skills=skill_library.recall(message.skills),
        idempotency_key=idempotency_key,
    )


async def _moderated_message(
    session: AsyncSession, message_id: uuid.UUID, principal: Principal
) -> Message:
    """A message this participant may hide or restore (§7.4, §16.5).

    Three participants may: its author, taking back their own words; the thread's creator,
    whose conversation it is; and the group's owner, whose moderation duty §16.5 names. Anyone
    else who can read the message is told it is not theirs to edit, which is the truth; anyone
    who cannot is told it does not exist (§21.2).
    """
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
    return message


@router.delete(
    "/messages/{message_id}",
    summary="Delete a message, with its answers",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_message(
    request: Request, principal: PrincipalDep, message_id: uuid.UUID
) -> Response:
    """§7.4's soft delete: hidden from the view **and** from context assembly (§4.6).

    **A student's message goes with its answers** (founder decision, 2026-12-07): every answer
    directly beneath it is hidden in the same transaction at the same instant, so the exchange
    leaves together and `POST /v1/messages/{id}/restore` brings it back together. What came
    after it stays, in its place (§7.3). Refused `answer_in_progress` while an answer to it is
    still being written or waits in the queue. An answer is hidden alone.

    In a shared thread its author, the thread's creator or the group's owner may delete
    (§16.5). None of the three needs a current plan — withdrawing content only ever reduces what
    the group can see, and a suspended student must still be able to take back what they said.
    Idempotent.
    """
    async with runtime_of(request).database.session() as session:
        message = await _moderated_message(session, message_id, principal)
        await service.delete_exchange(session, message, datetime.now(UTC))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/messages/{message_id}/restore",
    summary="Restore a deleted message, with the answers deleted with it",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def restore_message(
    request: Request, principal: PrincipalDep, message_id: uuid.UUID
) -> Response:
    """Undo `DELETE /v1/messages/{id}` (§7.4; founder decision, 2026-12-07).

    The message is shown again and, for a student's message, exactly the answers its delete hid
    with it — an answer deleted on its own before stays hidden. The participants who may delete
    may restore. Unlike deleting, restoring shows content to the thread again, so it needs what
    reading does: a participant whose plan no longer admits them to a shared thread is
    `not_entitled`. Not activity: the thread keeps its place in the list. Idempotent: restoring a
    message that is not hidden changes nothing.
    """
    async with runtime_of(request).database.session() as session:
        message = await _moderated_message(session, message_id, principal)
        await service.readable(
            session, message.thread_id, principal.user_id, entitled=_entitled(principal)
        )
        await service.restore(session, message)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------------ answer feedback ---


def _feedback(row: AnswerFeedback) -> AnswerFeedbackResponse:
    return AnswerFeedbackResponse(
        rating=row.rating,
        reasons=tuple(row.reasons),
        note=row.note,
        updated_at=row.updated_at,
    )


@router.put("/messages/{message_id}/feedback", summary="Rate an answer")
async def rate_answer(
    request: Request,
    principal: PrincipalDep,
    message_id: uuid.UUID,
    body: AnswerFeedbackRequest,
) -> AnswerFeedbackResponse:
    """Set the reader's own rating of an answer, replacing any they gave before (§7.10).

    Any participant who can read the answer may rate it — in a shared thread every member, at any
    role, while their plan admits them to the thread (`not_entitled` otherwise) — and each rating
    is theirs alone: it is never shown to anyone else. Only an answer (`422 not_an_answer` for a
    student's message), and only once it has ended (`409 answer_not_finished` while it is being
    written or waits its turn); a stopped answer may be rated. A message the reader cannot see,
    or one hidden, is `not_found`. Answers with what is now stored.
    """
    async with runtime_of(request).database.session() as session:
        message = await _readable_message(session, message_id, principal)
        await feedback.require_rateable(session, message)
        stored = await feedback.record(
            session,
            message_id=message.id,
            user_id=principal.user_id,
            rating=body.rating,
            reasons=body.reasons,
            note=body.note,
        )
        return _feedback(stored)


@router.delete(
    "/messages/{message_id}/feedback",
    summary="Remove a rating of an answer",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_answer_rating(
    request: Request, principal: PrincipalDep, message_id: uuid.UUID
) -> Response:
    """Remove the reader's own rating of an answer (§7.10). Idempotent: removing a rating that
    is not there changes nothing.

    Any participant of the thread may remove their own, at any role and whatever their plan —
    taking back what they said only ever reduces what is kept, as deleting a message does
    (§7.4). A student's message is `422 not_an_answer`; a message the reader cannot see, or one
    hidden, is `not_found`.
    """
    async with runtime_of(request).database.session() as session:
        found = await service.message_for_participant(session, message_id, principal.user_id)
        if found is None or found[0].deleted_at is not None:
            raise errors.not_found()
        if found[0].role is not MessageRole.ASSISTANT:
            raise errors.not_an_answer()
        await feedback.remove(session, message_id=message_id, user_id=principal.user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _readable_message(
    session: AsyncSession, message_id: uuid.UUID, principal: Principal
) -> Message:
    """A message shown in a thread this participant may read right now (§16.5): `not_found`
    where it is not theirs to see or is hidden (§7.4, §21.2), `not_entitled` where their plan no
    longer admits them to the shared thread it is in."""
    found = await service.message_for_participant(session, message_id, principal.user_id)
    if found is None or found[0].deleted_at is not None:
        raise errors.not_found()
    message, thread = found
    await service.readable(session, thread.id, principal.user_id, entitled=_entitled(principal))
    return message


# ------------------------------------------------------------------ the thread's queue ---


@router.get("/turn-requests/{request_id}", summary="One submission")
async def read_turn_request(
    request: Request, principal: PrincipalDep, request_id: uuid.UUID
) -> TurnRequestResponse:
    """A submission, as every participant who can read its thread sees it (§7.9) — how a
    student learns why their queued message did not run, if it did not. The refusal's `details`,
    which can say what they have left to spend, are its author's alone."""
    async with runtime_of(request).database.session() as session:
        found = await session.get(TurnRequestRow, request_id)
        if found is None:
            raise errors.not_found()
        await service.readable(
            session, found.thread_id, principal.user_id, entitled=_entitled(principal)
        )
        return await conductor.describe(
            session, found, await conductor.position_of(session, found), reader=principal.user_id
        )


@router.patch("/turn-requests/{request_id}", summary="Reword a queued message")
async def edit_turn_request(
    request: Request,
    principal: ConsumingPrincipalDep,
    request_id: uuid.UUID,
    patch: TurnRequestPatch,
) -> TurnRequestResponse:
    """Pull a queued message back and reword it, keeping its place (§7.9). Its author's
    alone, and only until its turn begins."""
    runtime = runtime_of(request)
    await _only_the_apps(runtime, _thread_of_request(request_id))
    edited = await conductor.edit(
        runtime, request_id=request_id, user=principal.user, content=patch.content
    )
    async with runtime.database.session() as session:
        return await conductor.describe(
            session, edited, await conductor.position_of(session, edited), reader=principal.user_id
        )


@router.delete(
    "/turn-requests/{request_id}",
    summary="Withdraw a queued message",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def withdraw_turn_request(
    request: Request, principal: PrincipalBeforeConsentDep, request_id: uuid.UUID
) -> Response:
    """Withdraw a queued message before it starts, never charged (§7.9) — its author, the
    thread's creator, or the group's owner. Open before consent (§5.7): it only stops work."""
    runtime = runtime_of(request)
    await _only_the_apps(runtime, _thread_of_request(request_id))
    await conductor.withdraw(
        runtime,
        request_id=request_id,
        user=principal.user,
        entitled=_entitled(principal),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/threads/{thread_id}/activity",
    summary="A thread's turns, live (SSE)",
    response_class=EventStreamResponse,
)
async def thread_activity(
    request: Request,
    principal: PrincipalDep,
    thread_id: uuid.UUID,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> EventStreamResponse:
    """What a thread is answering and what waits behind it, as it changes (§7.9).

    For every participant: in a shared thread this is how the group sees whose turn is
    running and what is queued, without asking again. The first event is the current
    snapshot, so a client connecting needs nothing else to start from. One that resumes is
    sent the other events it missed and no older snapshot: it could hold words deleted, reworded
    or withdrawn since. The stream ends when its reader may no longer read the thread.
    """
    runtime = runtime_of(request)
    # Read before the snapshot, so a change landing between the two is followed, not missed.
    latest = await runtime.activity.latest(str(thread_id))
    async with runtime.database.session() as session:
        thread = await service.readable(
            session, thread_id, principal.user_id, entitled=_entitled(principal)
        )
        own = thread.user_id == principal.user_id
        current = await conductor.turns_of(session, thread_id)

    async def frames() -> AsyncGenerator[str]:
        yield streaming.turns(current.model_dump(mode="json")).sse()
        superseded = streaming.position(latest or "0-0")
        events = runtime.hub.follow(
            ThreadActivity.key(str(thread_id)),
            after=streaming.resume_cursor(last_event_id) or latest,
        )
        try:
            async for event in events:
                if event is None:
                    yield KEEP_ALIVE
                elif (
                    event.kind is not EventKind.TURNS
                    or streaming.position(str(event.id)) > superseded
                ):
                    yield event.sse()
        finally:
            await events.aclose()

    if own:
        return _stream(runtime, principal.user_id, frames())
    return _stream(
        runtime,
        principal.user_id,
        _while_readable(runtime, frames(), thread_id=thread_id, user_id=principal.user_id, every=0),
    )


# --------------------------------------------------------------------- generations ---


async def _only_the_apps(runtime: ChatRuntime, thread_id: ScalarSelect[uuid.UUID]) -> None:
    """`not_found` where `thread_id` is a conversation held with an Eulen Kit key (§16.7).

    For the three acts that find their thread by what is in it, and would otherwise find the
    account's own work: a program's is its key's to change and to stop."""
    async with runtime.database.session() as session:
        if await session.scalar(
            select(Thread.id).where(Thread.id == thread_id, Thread.kit_key_id.is_not(None))
        ):
            raise errors.not_found()


def _thread_of_request(request_id: uuid.UUID) -> ScalarSelect[uuid.UUID]:
    return select(TurnRequestRow.thread_id).where(TurnRequestRow.id == request_id).scalar_subquery()


async def _generation_in_view(
    runtime: ChatRuntime, generation_id: uuid.UUID, principal: Principal
) -> tuple[Generation, Thread]:
    """A generation and its thread, where the caller may read that thread."""
    async with runtime.database.session() as session:
        found = (
            await session.execute(
                select(Generation, Thread)
                .join(Message, Message.id == Generation.message_id)
                .join(Thread, Thread.id == Message.thread_id)
                .where(Generation.id == generation_id, service.in_app())
            )
        ).first()
        if found is None:
            raise errors.not_found()
        generation: Generation = found[0]
        thread: Thread = found[1]
        if generation.user_id != principal.user_id:
            await service.readable(
                session, thread.id, principal.user_id, entitled=_entitled(principal)
            )
        session.expunge_all()
    return generation, thread


@router.get(
    "/generations/{generation_id}/stream",
    summary="Follow a generation",
    response_class=EventStreamResponse,
)
async def reattach(
    request: Request,
    principal: PrincipalDep,
    generation_id: uuid.UUID,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> EventStreamResponse:
    """§7.5's reattachment, live: resume exactly where the connection dropped, and keep
    following to the end.

    Exclusive of `Last-Event-ID`, so a client receives what it missed and nothing it
    already has. Anyone who can read the thread may follow, for as long as they can — in a
    shared thread, that is how the group watches a member's answer arrive (§7.9) — and only the
    turn's author sees its reasoning there (§16.5.1), or the budget it left them (§18.8).
    """
    runtime = runtime_of(request)
    generation, thread = await _generation_in_view(runtime, generation_id, principal)
    frames = conductor.follow_generation(
        runtime,
        generation_id,
        after=streaming.resume_cursor(last_event_id),
        reasoning=_sees_reasoning(thread, generation.user_id, principal.user_id),
        budget=generation.user_id == principal.user_id,
    )
    if principal.user_id in (generation.user_id, thread.user_id):
        return _stream(runtime, principal.user_id, frames)
    # Now and then rather than before every fragment: an answer arrives in hundreds of them.
    return _stream(
        runtime,
        principal.user_id,
        _while_readable(
            runtime,
            frames,
            thread_id=thread.id,
            user_id=principal.user_id,
            every=KEEP_ALIVE_SECONDS,
        ),
    )


@router.post("/generations/{generation_id}/cancel", summary="Stop a generation")
async def cancel(
    request: Request, principal: PrincipalBeforeConsentDep, generation_id: uuid.UUID
) -> GenerationResponse:
    """§7.9's Stop: the answer ends where it is, keeps what it produced, and the student is
    charged for the work performed and nothing more (§18.5).

    Its author may always stop it; another participant only where the group's owner allows
    it. Idempotent, and it never resurrects a finished generation: a Stop that arrives after
    the answer did has nothing to do. The response is the generation as it stands — still
    `streaming` for the moment it takes the worker to stop; the stream then says `stopped`.
    Open before consent (§5.7): it only stops work.
    """
    runtime = runtime_of(request)
    await _only_the_apps(
        runtime,
        select(Message.thread_id)
        .join(Generation, Generation.message_id == Message.id)
        .where(Generation.id == generation_id)
        .scalar_subquery(),
    )
    generation = await conductor.stop(
        runtime, generation_id=generation_id, user=principal.user, entitled=_entitled(principal)
    )
    return GenerationResponse(
        id=generation.id,
        message_id=generation.message_id,
        status=generation.status,
        stopped_by_user_id=generation.interrupted_by_user_id,
        created_at=generation.created_at,
    )


# -------------------------------------------------------------------------- events ---


@router.get(
    "/events", summary="Asynchronous notifications (SSE)", response_class=EventStreamResponse
)
async def events(
    request: Request,
    principal: PrincipalDep,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> EventStreamResponse:
    """§7.5's single authenticated notification stream: live, and resumable with
    `Last-Event-ID`.

    One stream carries every asynchronous notification — agent-task results, Council
    progress, recap ready, usage-window warnings (§17.4). **SSE, never WebSocket**
    (§32.27): all of it is server→client, and a second connection lifecycle would buy
    nothing.

    **What was missed, then what happens next.** A client is given everything published since
    `Last-Event-ID` — everything, where it carries none — and the connection then stays open for
    what arrives while it watches, which is what "asynchronous" means for a deliberation that
    runs for minutes: each stage reaches the student when it happens rather than on their next
    reconnect. A terminal event ends the stream, as it ends a generation's, so a client that has
    been told a finished task is finished reconnects on its own terms.

    The quiet stretches are filled with a keep-alive comment, and every stream this process
    follows is read over `StreamHub`'s single connection (§7.5, §7.9) — an idle watcher costs no
    Redis connection of its own.
    """
    runtime = runtime_of(request)

    async def frames() -> AsyncGenerator[str]:
        events = runtime.hub.follow(
            NotificationStream.key(str(principal.user_id)),
            after=streaming.resume_cursor(last_event_id),
        )
        try:
            async for event in events:
                if event is None:
                    yield KEEP_ALIVE
                    continue
                yield event.sse()
                if event.kind in TERMINAL:
                    return
        finally:
            await events.aclose()

    return _stream(runtime, principal.user_id, frames())
