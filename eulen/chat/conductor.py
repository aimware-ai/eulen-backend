"""The turn conductor: the queue, Steer and Stop, and where every turn runs (§7.9).

**A submission is not a turn until its turn comes.** Every message a student sends — a new
turn, an edit, an alternative answer — is recorded first as a `turn_requests` row. A
thread runs one turn at a time; the next starts only when the running one ends, and a
submission that arrives while a turn runs waits in the thread's queue, invisible to the
model, editable and withdrawable by its author. Starting a turn is one transaction under
the thread's lock: re-check the author may still post, reserve their credits (§18.5),
write the messages and open the generation (§7.2), mark the request running. The
database holds at most one running request per thread (`uq_turn_requests_running`).

**Queue is "do this next, after you finish"; Steer is "stop and handle this now".** A
steer is recorded like any submission, but it first interrupts the running turn and then
runs ahead of everything queued. Stop is a steer with nothing to say. Both keep what the
interrupted answer had already produced and charge only the work performed (§18.5,
`chat/turn.py::run`). In a shared thread anyone may stop or steer their own turn; another
participant's only where the group's owner allows it (`members_may_steer_others`), and
that setting binds the owner too.

**Every turn runs on the interactive worker, never in the request that asked for it**
(`RUN_TURN`). A request that starts a turn dispatches it and then *follows* its stream,
so what the student sees is unchanged — but a dropped connection or an API deploy no
longer ends the answer, and a queued turn starts with nobody connected. The worker
publishes a heartbeat while it runs; the stalled-turn sweeper closes a turn whose worker
went silent, free (§20.5), and moves the queue on — so a crashed process can delay a
thread by `turn_stall_seconds`, never stop it.

**What it costs is decided where it runs.** The turn is admitted when it starts — so a
student whose window has nothing left is told so, typed, before anything is written
(§18.8) — and the worker adopts it and charges what it cost (`MeteredInference.adopt`).
Every turn is metered against its own author (§16.5's no pooling).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Final

import sqlalchemy as sa
from arq.constants import job_key_prefix
from sqlalchemy import case, exists, func, or_, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from eulen.accounts import catalogue, consent, errors
from eulen.accounts.catalogue import CourseContext
from eulen.accounts.credits import refusal_error
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.ledger import Purpose, Reservation, reservation_for
from eulen.accounts.metering import Action
from eulen.accounts.models import User
from eulen.accounts.service import load_reference_names
from eulen.accounts.subscriptions import Subscription
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import attachment_context, kit_threads, service, streaming
from eulen.chat.models import (
    ANSWERED,
    Generation,
    GenerationStatus,
    Message,
    Thread,
    TurnRequest,
    TurnRequestKind,
    TurnRequestMode,
    TurnRequestStatus,
    was_answered,
)
from eulen.chat.runtime import ChatRuntime
from eulen.chat.schemas import Refusal, TurnRequestResponse, TurnsSnapshot
from eulen.chat.streaming import (
    TERMINAL,
    Event,
    EventKind,
    GenerationStream,
    ThreadActivity,
)
from eulen.chat.turn import Interrupt, Opened, course_of, remaining_budget
from eulen.data.engine import Database
from eulen.data.locks import lock_content_address
from eulen.data.redis import BROKER_UNAVAILABLE, KeyRole, RedisConnection, namespaced_key
from eulen.data.scheduling import DueWorkRepository, ensure_system_schedule
from eulen.inference import caller
from eulen.inference import context as assembly
from eulen.knowledge import scope as scoping
from eulen.knowledge.scope import Scope, ScopeKind
from eulen.services import skills as skill_library
from eulen.services.skills import Skill

logger = logging.getLogger(__name__)

RUN_TURN: Final = "run_turn"
"""The interactive worker's job: run one started turn to its end (§7.9)."""

SWEEP_STALLED_TURNS: Final = "sweep_stalled_turns"
"""The scheduled sweep that closes turns whose worker went silent (§7.9)."""

SWEEP_INTERVAL: Final = timedelta(minutes=1)
CONTROL_POLL_SECONDS: Final = 0.25
"""How often a running turn looks for a Stop — the most a student waits for one to land."""

INTERRUPT_TTL: Final = timedelta(hours=1)
"""How long a Stop request is kept: longer than any turn runs, so one asked for before its
worker picked the turn up is still there when it does."""


# ------------------------------------------------------------------------ control ---


def _interrupt_key(generation_id: uuid.UUID) -> str:
    return namespaced_key(KeyRole.CACHE, "turn-interrupt", str(generation_id))


def _heartbeat_key(generation_id: uuid.UUID) -> str:
    return namespaced_key(KeyRole.CACHE, "turn-heartbeat", str(generation_id))


async def request_stop(redis: RedisConnection, generation_id: uuid.UUID, by: uuid.UUID) -> None:
    """Ask a running turn to stop (§7.9). The first request names who stopped it."""
    await redis.client.set(
        _interrupt_key(generation_id),
        str(by),
        nx=True,
        ex=int(INTERRUPT_TTL.total_seconds()),
    )


class TurnControl:
    """A running turn's link to the outside: its Stop flag and its heartbeat (§7.9).

    One watcher task per turn, polling one small key. The interrupt it sets is raced
    against every wait inside the turn, and the heartbeat it keeps is what tells the
    sweeper this worker is alive. A Redis blip costs a late Stop or one missed beat —
    never the turn — so a failed read is logged and retried.
    """

    def __init__(
        self,
        redis: RedisConnection,
        generation_id: uuid.UUID,
        *,
        heartbeat_seconds: float,
        stall_seconds: float,
    ) -> None:
        self._redis = redis
        self._generation_id = generation_id
        self._heartbeat_seconds = heartbeat_seconds
        self._stall_seconds = stall_seconds
        self._task: asyncio.Task[None] | None = None
        self.interrupt = Interrupt()

    async def beat(self) -> None:
        await self._redis.client.set(
            _heartbeat_key(self._generation_id), "1", ex=math.ceil(self._stall_seconds)
        )

    async def forget(self) -> None:
        # The heartbeat key is advisory and expires on its own, so a broker that cannot be
        # reached here must not replace whatever the turn body is already raising.
        with contextlib.suppress(*BROKER_UNAVAILABLE):
            await self._redis.client.delete(_heartbeat_key(self._generation_id))

    async def __aenter__(self) -> TurnControl:
        # Unanswered, the watcher asks again in a moment.
        with contextlib.suppress(*BROKER_UNAVAILABLE):
            await self._check()
        self._task = asyncio.create_task(self._watch())
        return self

    async def __aexit__(self, *_: object) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.forget()

    async def _check(self) -> None:
        value = await self._redis.client.get(_interrupt_key(self._generation_id))
        if value:
            self.interrupt.request(uuid.UUID(value))

    async def _watch(self) -> None:
        last_beat = time.monotonic()
        while True:
            await asyncio.sleep(CONTROL_POLL_SECONDS)
            try:
                if not self.interrupt.requested:
                    await self._check()
                if time.monotonic() - last_beat >= self._heartbeat_seconds:
                    await self.beat()
                    last_beat = time.monotonic()
            except BROKER_UNAVAILABLE:
                logger.warning(
                    "Turn control unreachable; retrying",
                    exc_info=True,
                    extra={"generation_id": str(self._generation_id)},
                )


# --------------------------------------------------------------------- the group ---

_GROUPS = sa.table(
    "study_groups",
    sa.column("id", postgresql.UUID(as_uuid=True)),
    sa.column("name", sa.Text()),
    sa.column("owner_user_id", postgresql.UUID(as_uuid=True)),
    sa.column("members_may_steer_others", sa.Boolean()),
    sa.column("deleted_at", sa.DateTime(timezone=True)),
)
_GROUP_MEMBERS = sa.table(
    "study_group_members",
    sa.column("id", postgresql.UUID(as_uuid=True)),
    sa.column("group_id", postgresql.UUID(as_uuid=True)),
    sa.column("user_id", postgresql.UUID(as_uuid=True)),
    sa.column("role", sa.Text()),
    sa.column("created_at", sa.DateTime(timezone=True)),
)
"""`study_groups` and `study_group_members`, read by table name — the reason
`service._MEMBERS` states: they are `eulen.agent`'s tables, and this is a read."""


@dataclass(frozen=True, slots=True)
class GroupMember:
    user_id: uuid.UUID
    role: str
    display_name: str | None


@dataclass(frozen=True, slots=True)
class GroupView:
    """What a turn in a shared thread needs to know about its group (§16.5.1, §7.9)."""

    id: uuid.UUID
    name: str
    owner_user_id: uuid.UUID
    members_may_steer_others: bool
    members: tuple[GroupMember, ...]
    """In the order they joined, soft-deleted accounts omitted (§4.6)."""

    def label(self, user_id: uuid.UUID, display_name: str | None) -> str:
        """How the model, and only the model, is told who someone is.

        Their own display name where they set one — the name the group already sees them
        by. A member who set none gets a stable stand-in by join order, so two of them are
        never merged into one; someone no longer in the group is a former member.
        """
        if display_name:
            return display_name
        unnamed = [member.user_id for member in self.members if not member.display_name]
        if user_id in unnamed:
            return f"member {unnamed.index(user_id) + 1} (no name set)"
        return "a former member"


async def group_view(session: AsyncSession, group_id: uuid.UUID) -> GroupView | None:
    found = (
        await session.execute(
            select(
                _GROUPS.c.id,
                _GROUPS.c.name,
                _GROUPS.c.owner_user_id,
                _GROUPS.c.members_may_steer_others,
            ).where(_GROUPS.c.id == group_id, _GROUPS.c.deleted_at.is_(None))
        )
    ).first()
    if found is None:
        return None
    members = await session.execute(
        select(
            _GROUP_MEMBERS.c.user_id, sa.cast(_GROUP_MEMBERS.c.role, sa.Text()), User.display_name
        )
        .join(User, User.id == _GROUP_MEMBERS.c.user_id)
        .where(_GROUP_MEMBERS.c.group_id == group_id, User.deleted_at.is_(None))
        .order_by(_GROUP_MEMBERS.c.created_at, _GROUP_MEMBERS.c.id)
    )
    return GroupView(
        id=found.id,
        name=found.name,
        owner_user_id=found.owner_user_id,
        members_may_steer_others=bool(found.members_may_steer_others),
        members=tuple(
            GroupMember(user_id=user_id, role=role, display_name=name)
            for user_id, role, name in members.all()
        ),
    )


# ----------------------------------------------------------------------- the queue ---

_ORDER = (
    case((TurnRequest.mode == TurnRequestMode.STEER, 0), else_=1),
    TurnRequest.created_at,
    TurnRequest.id,
)
"""A thread's dispatch order: every steer ahead of every queued message, then oldest first."""


async def _running(session: AsyncSession, thread_id: uuid.UUID) -> TurnRequest | None:
    found = await session.execute(
        select(TurnRequest).where(
            TurnRequest.thread_id == thread_id, TurnRequest.status == TurnRequestStatus.RUNNING
        )
    )
    return found.scalars().first()


async def _pending(session: AsyncSession, thread_id: uuid.UUID) -> list[TurnRequest]:
    found = await session.execute(
        select(TurnRequest)
        .where(TurnRequest.thread_id == thread_id, TurnRequest.status == TurnRequestStatus.PENDING)
        .order_by(*_ORDER)
    )
    return list(found.scalars().all())


async def _exchange_of(
    session: AsyncSession, generation_id: uuid.UUID
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """The student's message a started turn answers and the answer's own, by id."""
    found = (
        await session.execute(
            select(Message.parent_message_id, Message.id)
            .join(Generation, Generation.message_id == Message.id)
            .where(Generation.id == generation_id)
        )
    ).first()
    return (found[0], found[1]) if found is not None else (None, None)


async def describe(
    session: AsyncSession,
    request: TurnRequest,
    position: int | None,
    *,
    reader: uuid.UUID | None = None,
) -> TurnRequestResponse:
    """One submission, as every participant who can read its thread sees it.

    Why it was refused is told to all of them as its code. The details, which can say how much
    its author has left to spend, are shown only where `reader` is that author.

    The messages of its turn are read only once it has started, so describing a queue asks
    nothing more of the database.
    """
    refusal = request.refusal
    question, answer = (
        await _exchange_of(session, request.generation_id)
        if request.generation_id is not None
        else (None, None)
    )
    return TurnRequestResponse(
        id=request.id,
        thread_id=request.thread_id,
        author_user_id=request.author_user_id,
        kind=request.kind,
        mode=request.mode,
        status=request.status,
        content=request.content,
        position=position,
        generation_id=request.generation_id,
        question_message_id=question,
        answer_message_id=answer,
        skills=tuple(request.skills),
        refusal=Refusal(
            code=refusal["code"],
            details=refusal.get("details") if reader == request.author_user_id else None,
        )
        if refusal is not None
        else None,
        resume_at=request.resume_at if request.status is TurnRequestStatus.PENDING else None,
        created_at=request.created_at,
    )


async def turns_of(session: AsyncSession, thread_id: uuid.UUID) -> TurnsSnapshot:
    """What a thread is answering now and what waits behind it, in the order it will run."""
    running = await _running(session, thread_id)
    pending = await _pending(session, thread_id)
    return TurnsSnapshot(
        running=await describe(session, running, None) if running is not None else None,
        queue=tuple(
            [
                await describe(session, request, index)
                for index, request in enumerate(pending, start=1)
            ]
        ),
    )


async def position_of(session: AsyncSession, request: TurnRequest) -> int | None:
    if request.status is not TurnRequestStatus.PENDING:
        return None
    pending = await _pending(session, request.thread_id)
    return next((index for index, row in enumerate(pending, 1) if row.id == request.id), None)


async def publish_turns(database: Database, activity: ThreadActivity, thread_id: uuid.UUID) -> None:
    """Tell everyone watching a thread what it is doing now (§7.9). Advisory: a failure to
    publish costs a watcher a moment, never the turn, so it is logged and absorbed."""
    try:
        async with database.session() as session:
            snapshot = await turns_of(session, thread_id)
        await activity.publish(str(thread_id), streaming.turns(snapshot.model_dump(mode="json")))
    except BROKER_UNAVAILABLE:
        logger.warning(
            "Thread activity could not be published",
            exc_info=True,
            extra={"thread_id": str(thread_id)},
        )


@dataclass(frozen=True, slots=True)
class Started:
    """A request that began: its thread and the generation a worker must now run."""

    request_id: uuid.UUID
    thread_id: uuid.UUID
    generation_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class Submitted:
    """What a submission came to, as the route answers it."""

    request_id: uuid.UUID
    thread_id: uuid.UUID
    refused: errors.ApiError | None = None
    """The typed refusal, where this submission was the one started and could not be."""


async def submit(
    runtime: ChatRuntime,
    *,
    user: User,
    entitled: bool,
    thread_id: uuid.UUID,
    kind: TurnRequestKind,
    mode: TurnRequestMode,
    content: str,
    source: Message | None,
    scope: Scope | None,
    idempotency_key: str | None,
    attachment_ids: Sequence[uuid.UUID] = (),
    skills: Sequence[Skill] = (),
    through: uuid.UUID | None = None,
) -> Submitted:
    """Record a submission, interrupt the running turn if it steers, and start whatever is
    next (§7.9).

    Under the thread's lock throughout, so a submission and a start never race: two
    students pressing send at once are two rows in one order. Refusals the submitter can
    act on are raised here, typed, before anything is stored — a reader (`read_only`), a
    suspended member (`not_entitled`), a full queue (`queue_full`), a steer at someone
    else's turn the group does not allow (`steer_not_permitted`), a message too long to
    ever fit (`context_too_large`) — with the most skill text it could still carry once the
    router has chosen (`services.skills.worst_case`), so a turn accepted here is never refused
    for a skill later.

    `skills` are already checked against the library (`services.skills.checked`, or carried
    from the message an edit or a regeneration stands beside) and stored as identifiers.

    `through`, on a send, names a visible message of this thread whose branch the message
    continues (§7.3); it is checked here, under the lock, and stored as the request's
    `parent_message_id` — where the branch's tip is is read only when the turn starts. A message
    not in this thread, or hidden, is `not_found`, the answer an absent one gets (§21.2).

    A retried submission with the same `Idempotency-Key` is the same submission (§26.3), looked
    up under a lock of its own: a key is its author's, and two threads have two locks.

    **A blank key is not a key, and the difference is a student's message.** `(author_user_id,
    idempotency_key)` is unique and an empty string is not null, so storing one would make every
    keyless turn a student submits collide with their first: the second message they wrote would
    be answered as a retry of the first — silently, since that is exactly what a retry looks
    like. It is what a client sends when it builds the header from an unset variable, so it is
    normalised to "no key" once, at the top of the submission, which is where every read and
    every write of it below passes through.
    """
    settings = runtime.settings
    idempotency_key = idempotency_key or None
    steer_target: uuid.UUID | None = None
    started: Started | None = None
    async with runtime.database.session() as session:
        await service.hold(session, thread_id)
        if idempotency_key is not None:
            await lock_content_address(session, str(user.id), idempotency_key)
            existing = (
                (
                    await session.execute(
                        select(TurnRequest).where(
                            TurnRequest.author_user_id == user.id,
                            TurnRequest.idempotency_key == idempotency_key,
                        )
                    )
                )
                .scalars()
                .first()
            )
            if existing is not None:
                return Submitted(request_id=existing.id, thread_id=existing.thread_id)

        thread = await service.postable(session, thread_id, user.id, entitled=entitled)
        carried = tuple(dict.fromkeys(attachment_ids))
        if carried and not await attachment_context.owned(session, user.id, carried):
            # Another student's file, or none at all: the same answer for both (§21.2).
            raise errors.not_found()
        if through is not None and not _continuable(await session.get(Message, through), thread):
            raise errors.not_found()
        if unavailable := await scoping.unavailable_scope_ids(session, scope, user_id=user.id):
            raise errors.scope_unavailable(unavailable)
        if (
            scope is not None
            and thread.course_id is None
            and thread.user_id == user.id
            and thread.shared_thread_id is None
        ):
            # The student's own conversation, about the course they picked: it is filed under it,
            # so it is on the course's page and later turns are about it too. One that opens on
            # Library items filed under a course is about that course as well. A shared thread is
            # the group's, and stays where its owner filed it.
            thread.course_id = scope.course_id
            if (
                thread.course_id is None
                and catalogue.open_to(user)
                and await _unopened(session, thread.id)
            ):
                thread.course_id = await scoping.course_filed_under(session, scope, user_id=user.id)
        running = await _running(session, thread.id)
        if mode is TurnRequestMode.STEER and running is not None:
            if running.author_user_id != user.id:
                await _require_steer_permission(session, thread)
            steer_target = running.generation_id

        pending = await _pending(session, thread.id)
        if len(pending) >= settings.turn_queue_max_pending_per_thread or (
            sum(1 for row in pending if row.author_user_id == user.id)
            >= settings.turn_queue_max_pending_per_author
        ):
            raise errors.queue_full()
        await require_fit(runtime, user, skills, content)

        request = TurnRequest(
            thread_id=thread.id,
            author_user_id=user.id,
            kind=kind,
            mode=mode,
            status=TurnRequestStatus.PENDING,
            content=content,
            source_message_id=source.id if source is not None else None,
            parent_message_id=source.parent_message_id if source is not None else through,
            scope={"kind": scope.kind.value, "ids": [str(id_) for id_ in scope.ids]}
            if scope is not None
            else None,
            skills=skill_library.identifiers(skills),
            attachment_ids=[str(identifier) for identifier in carried] or None,
            idempotency_key=idempotency_key,
        )
        session.add(request)
        await session.flush()
        started, refusals = await _advance(runtime, session, thread, submitted=request.id)
        if steer_target is not None:
            # Before the commit, so a steer that cannot interrupt is not stored and its retry is a
            # whole submission. The turn it stops waits for this lock before the queue moves on.
            await request_stop(runtime.redis, steer_target, user.id)
        request_id = request.id

    own_refusal = refusals.get(request_id)
    if started is not None and not await _dispatch(runtime, started):
        await _close_failed(runtime, started.generation_id, errors.ErrorCode.PROVIDER_UNAVAILABLE)
        await conclude(runtime, started.generation_id, advance=False)
        if started.request_id == request_id:
            own_refusal = errors.provider_unavailable()
    await publish_turns(runtime.database, runtime.activity, thread_id)
    return Submitted(request_id=request_id, thread_id=thread_id, refused=own_refusal)


async def require_fit(
    runtime: ChatRuntime, user: User, skills: Sequence[Skill], content: str
) -> None:
    """Refuse a message too long to ever be answered, with the most skill text it could carry."""
    try:
        await runtime.runner.ensure_fits(
            user, skill_library.fold(skill_library.worst_case(skills, chat=True), content)
        )
    except assembly.ContextTooLargeError as too_large:
        raise errors.context_too_large() from too_large


async def submit_from_kit(
    runtime: ChatRuntime,
    *,
    user: User,
    opening: kit_threads.Opening,
    linked: kit_threads.Linked,
    content: str,
    attachment_ids: Sequence[uuid.UUID] = (),
    skills: Sequence[Skill] = (),
    instructions: str | None = None,
    level: str | None = None,
) -> uuid.UUID:
    """Open a thread for one request of the Eulen Kit and start its turn (§16.7). The
    submission's id.

    **One transaction**: the thread, the turn and what `linked` records are stored together or not
    at all, so a request refused for any reason leaves nothing, and a turn that runs is always tied
    to the request it answers. The turn starts at once or is refused: nothing else is in the
    thread, and a Kit request never waits (`_advance`).

    `instructions` and `level` are what the caller asked of this one answer: its own instructions,
    at most `caller.MAX_CHARACTERS`, and a reasoning level in place of the owner's, held to the
    plan as theirs is. `skills` are already checked, and every file must be the key's own.
    """
    if instructions is not None and len(instructions) > caller.MAX_CHARACTERS:
        raise errors.context_too_large()
    await require_fit(runtime, user, skills, caller.under(instructions, content))
    carried = tuple(dict.fromkeys(attachment_ids))
    admitted: tuple[Subscription, uuid.UUID] | None = None
    try:
        async with runtime.database.session() as session:
            thread = await kit_threads.open_kit_thread(session, opening)
            await kit_threads.require_own(session, thread, carried)
            request = TurnRequest(
                thread_id=thread.id,
                author_user_id=user.id,
                kind=TurnRequestKind.SEND,
                mode=TurnRequestMode.QUEUE,
                status=TurnRequestStatus.PENDING,
                content=content,
                skills=skill_library.identifiers(skills),
                attachment_ids=[str(identifier) for identifier in carried] or None,
                instructions=instructions,
                reasoning_level=level,
            )
            session.add(request)
            await session.flush()
            started, refusals = await _advance(runtime, session, thread, submitted=request.id)
            if started is None:
                raise refusals[request.id]
            generation = await session.get_one(Generation, started.generation_id)
            assert generation.reservation_id is not None  # a started turn is an admitted one
            admitted = await resolve_subscription(session, user.id), generation.reservation_id
            await linked(session, thread.id, request.id)
    except BaseException:
        if admitted is not None:
            # Admitted in a transaction of its own, for a turn that is not stored.
            await asyncio.shield(runtime.metered.credits.abandon(*admitted, now=datetime.now(UTC)))
        raise
    if not await _dispatch(runtime, started):
        await _close_failed(runtime, started.generation_id, errors.ErrorCode.PROVIDER_UNAVAILABLE)
        await conclude(runtime, started.generation_id, advance=False)
        raise errors.provider_unavailable()
    return started.request_id


async def _unopened(session: AsyncSession, thread_id: uuid.UUID) -> bool:
    """Whether nothing has been asked in this conversation yet, waiting messages included."""
    return not await session.scalar(
        select(
            or_(
                exists().where(Message.thread_id == thread_id),
                exists().where(TurnRequest.thread_id == thread_id),
            )
        )
    )


async def _require_steer_permission(session: AsyncSession, thread: Thread) -> None:
    """Another participant's running turn may be stopped or steered only in a shared
    thread whose group allows it (§7.9) — and the setting binds its owner too."""
    view = (
        await group_view(session, thread.shared_thread_id)
        if thread.shared_thread_id is not None
        else None
    )
    if view is None or not view.members_may_steer_others:
        raise errors.steer_not_permitted()


@dataclass(frozen=True, slots=True)
class _Waiting:
    """A submission its author's usage window has nothing left for now, and the instant the
    window alone will have something again (`users.auto_resume`)."""

    until: datetime


async def _advance(
    runtime: ChatRuntime,
    session: AsyncSession,
    thread: Thread,
    *,
    submitted: uuid.UUID | None = None,
) -> tuple[Started | None, dict[uuid.UUID, errors.ApiError]]:
    """Start the next pending submission, if nothing is running (§7.9).

    The caller holds the thread's lock. A submission that can no longer start — its author
    left, lost their role or their plan, ran out of window, or edited a message since
    hidden — is refused with the typed reason and the next one is tried, so one student's
    lapse never stalls a group's thread. Returns what started and every refusal, keyed by
    request, so a submitter refused on the spot is told so directly.

    **A spent window is a wait, not a refusal, for an author who asked for that**
    (`users.auto_resume`, founder decision 2026-12-13). The submission stays pending with the
    instant the window has something left again (`TurnRequest.resume_at`); its author's later
    submissions wait behind it, so their order holds, and other participants' turns go ahead.
    The stalled-turn sweep starts it once the window has refilled (`sweep`). The window is
    kept, not lifted.

    **So is not having accepted the texts in force** (§5.7): the sweep starts what waited once the
    author accepts them.

    **So is having as many actions running as an author may** (§18.5): one of them ends, and the
    sweep starts what waited for it. Only `submitted`, the message being sent by this very call,
    is refused for it, because its author is there to be told.

    **A Kit request never waits for any of these** (§16.7). Its caller is a program that has to be
    told now, and that decides for itself when to ask again.
    """
    refusals: dict[uuid.UUID, errors.ApiError] = {}
    if await _running(session, thread.id) is not None:
        return None, refusals
    waiting: set[uuid.UUID] = set()
    for request in await _pending(session, thread.id):
        if request.author_user_id in waiting:
            continue
        refused = await _start(runtime, session, thread, request)
        if refused is None:
            assert request.generation_id is not None
            return (
                Started(
                    request_id=request.id, thread_id=thread.id, generation_id=request.generation_id
                ),
                refusals,
            )
        if isinstance(refused, _Waiting):
            request.resume_at = refused.until
            waiting.add(request.author_user_id)
            await session.flush()
            continue
        if thread.kit_key_id is None and (
            refused.code is errors.ErrorCode.CONSENT_REQUIRED
            or (refused.code is errors.ErrorCode.TOO_MANY_ACTIONS and request.id != submitted)
        ):
            waiting.add(request.author_user_id)
            continue
        refusals[request.id] = refused
        request.status = TurnRequestStatus.REFUSED
        request.refusal = {"code": refused.code.value, "details": refused.details}
        request.closed_at = datetime.now(UTC)
        await session.flush()
    return None, refusals


async def _start(
    runtime: ChatRuntime, session: AsyncSession, thread: Thread, request: TurnRequest
) -> errors.ApiError | _Waiting | None:
    """Start one submission, or return why it cannot start now (§7.9, §18.5, §7.2) — or, where
    only its author's spent window stands in the way and they asked for it, when it can
    (`_Waiting`)."""
    author = await session.get(User, request.author_user_id)
    if author is None or author.deleted_at is not None or author.is_shut_out:
        # Dropped rather than held: what was written before an operator shut the account out must
        # not be answered, or shown to a group, once it is opened again (§5.8).
        return errors.not_found()
    unagreed = (await consent.standing(session, author.id)).reason
    if unagreed is not None:
        return errors.consent_required(unagreed, consent.VERSION)
    subscription = await resolve_subscription(session, author.id)
    # The level the turn is recorded and sent at: the author's dial, held to the plan they are
    # on now (§9.5), so a stored level above it is never what a turn runs at.
    level = runtime.runner.level_of(author, subscription, asked=request.reasoning_level)
    now = datetime.now(UTC)
    if (
        request.resume_at is not None
        and request.resume_at > now
        and await runtime.metered.credits.message_refusal(
            session, subscription, now=now, room=runtime.runner.answer_room(level, now)
        )
        is not None
    ):
        # Asked before its instant, because a new plan or bought credits let it start sooner.
        return _Waiting(until=request.resume_at)
    if thread.kit_key_id is None:
        try:
            await service.postable(
                session,
                thread.id,
                author.id,
                entitled=entitlements_for(subscription).study_group_membership,
            )
        except errors.ApiError as refused:
            return refused

    parent: Message | None = None
    through: Message | None = None
    if request.kind is TurnRequestKind.SEND and request.parent_message_id is not None:
        # The branch it continues may have been hidden while it waited (§7.4).
        through = await session.get(Message, request.parent_message_id)
        if not _continuable(through, thread):
            return errors.not_found()
    if request.kind is not TurnRequestKind.SEND:
        source = (
            await session.get(Message, request.source_message_id)
            if request.source_message_id is not None
            else None
        )
        if source is None or source.deleted_at is not None:
            return errors.not_found()
        if request.parent_message_id is not None:
            # Hidden or not: a message keeps its place in the tree (§7.4).
            parent = await session.get(Message, request.parent_message_id)
            if parent is None:
                return errors.not_found()

    now = datetime.now(UTC)
    admission = await runtime.metered.credits.reserve(
        subscription,
        action=Action.REASONING_MESSAGE,
        now=now,
        room=runtime.runner.answer_room(level, now),
    )
    if admission.reservation is None:
        if (
            admission.waits_for_reset
            and admission.reset_at is not None
            and author.auto_resume
            and thread.kit_key_id is None
        ):
            return _Waiting(until=admission.reset_at)
        return refusal_error(admission)

    try:
        opened = await runtime.runner.open_turn(
            session,
            user=author,
            thread=thread,
            content=request.content,
            parent=parent,
            idempotency_key=None,
            level=level,
            at_tip=request.kind is TurnRequestKind.SEND,
            through=through,
            reservation_id=admission.reservation.id,
            attachment_ids=await _attachments_of(session, request),
            skills=skill_library.identifiers(skill_library.recall(request.skills)),
        )
    except BaseException:
        # The admission is durable before this transaction opens: `reserve` commits it in a
        # transaction of its own (§18.5), so a turn that cannot be opened would leave an
        # action open for a turn that does not exist — counted by the concurrency limit
        # until the sweeper's lease expired. Released here, while the cause is still in
        # hand; the release is idempotent, so the sweeper finding nothing left to close is
        # the same outcome.
        #
        # **A release that fails is logged, never raised.** It would replace the failure
        # that caused it, and that failure is what says why the turn did not start. The
        # sweeper reaches an action its owner never closed (`release_stranded`), so this
        # costs nothing but time — the posture `websearch` takes for a settlement that
        # cannot be written.
        try:
            async with runtime.database.session() as returning:
                await runtime.metered.credits.release(
                    returning,
                    subscription,
                    reservation=admission.reservation,
                    at=datetime.now(UTC),
                )
        except Exception:
            logger.warning(
                "A turn that could not be opened left its action to the sweeper",
                exc_info=True,
            )
        raise
    request.status = TurnRequestStatus.RUNNING
    request.generation_id = opened.generation_id
    request.started_at = datetime.now(UTC)
    request.resume_at = None
    await session.flush()
    return None


def _stored_scope(stored: dict[str, Any] | None) -> Scope | None:
    """A request's `scope` column read back as the `Scope` it was stored from."""
    if stored is None:
        return None
    return scoping.of(stored["kind"], [uuid.UUID(value) for value in stored["ids"]])


async def scope_sent_with(session: AsyncSession, message: Message) -> Scope | None:
    """The scope the student message `message` was asked with (§7.3, §10.6), or `None`.

    Every turn writes its own student message (`TurnRunner.open_turn`), so the request behind a
    message is the one whose generation answers it. An edit and a regeneration are asked from
    the same sources as the message they stand beside, as they keep its skills and its files;
    the conductor checks the scope again when they are submitted, exactly as a send's.

    A departed member's copy (§16.5.1) was asked with its original's scope. A message no
    request wrote — written before requests were kept — was asked unscoped.
    """
    asked = aliased(Message)
    for written in (message.id, message.copied_from_message_id):
        if written is None:
            continue
        stored = (
            await session.execute(
                select(TurnRequest.scope)
                .join(Generation, Generation.id == TurnRequest.generation_id)
                .join(asked, asked.id == Generation.message_id)
                .where(asked.parent_message_id == written)
                .order_by(TurnRequest.created_at)
                .limit(1)
            )
        ).first()
        if stored is not None:
            return _stored_scope(stored.scope)
    return None


def _continuable(message: Message | None, thread: Thread) -> bool:
    """Whether a send may continue the branch through `message` (§7.3): a message of this
    thread that is not hidden. Anything else is `not_found` to the sender (§21.2)."""
    return message is not None and message.thread_id == thread.id and message.deleted_at is None


async def _attachments_of(session: AsyncSession, request: TurnRequest) -> list[uuid.UUID]:
    """The files the message this request becomes will carry.

    What the student named, for a new message; the source message's own, for an edit or a
    regenerated answer — **a fork references its parent's attachments and never copies them**
    (§4.3, §7.3), so editing a question about a file is still a question about that file.
    """
    if request.attachment_ids:
        return [uuid.UUID(identifier) for identifier in request.attachment_ids]
    if request.kind is not TurnRequestKind.SEND and request.source_message_id is not None:
        return await attachment_context.attached_ids(session, request.source_message_id)
    return []


async def _dispatch(runtime: ChatRuntime, started: Started) -> bool:
    """Hand a started turn to the interactive worker, and say whether it arrived.

    A started turn is an open action, so one no worker will ever pick up counts as running
    while nothing happens; the caller closes it at once rather than leaving it for
    the sweeper. `_job_id` makes a repeated dispatch of one turn a single job.
    """
    if runtime.queue is None or runtime.queue_of is None:
        logger.warning("No job queue is reachable; a started turn cannot be dispatched")
        return False
    try:
        await runtime.queue.enqueue_job(
            RUN_TURN,
            str(started.generation_id),
            _queue_name=runtime.queue_of(RUN_TURN),
            _job_id=f"{RUN_TURN}:{started.generation_id}",
        )
    except BROKER_UNAVAILABLE:
        logger.warning(
            "A started turn could not be enqueued",
            exc_info=True,
            extra={"generation_id": str(started.generation_id)},
        )
        return False
    return True


# -------------------------------------------------------------- editing the queue ---


async def _pending_request(
    session: AsyncSession, request_id: uuid.UUID
) -> tuple[TurnRequest, Thread] | None:
    found = (
        await session.execute(
            select(TurnRequest, Thread)
            .join(Thread, Thread.id == TurnRequest.thread_id)
            .where(TurnRequest.id == request_id)
        )
    ).first()
    return (found[0], found[1]) if found is not None else None


async def edit(
    runtime: ChatRuntime, *, request_id: uuid.UUID, user: User, content: str
) -> TurnRequest:
    """Reword a message still waiting (§7.9) — its author's alone, and only while it waits."""
    async with runtime.database.session() as session:
        found = await _pending_request(session, request_id)
        if found is None or found[0].author_user_id != user.id:
            raise errors.not_found()
        request, thread = found
        await service.hold(session, thread.id)
        await session.refresh(request)
        if request.status is not TurnRequestStatus.PENDING:
            raise errors.turn_already_started()
        try:
            await runtime.runner.ensure_fits(
                user,
                skill_library.fold(
                    skill_library.worst_case(skill_library.recall(request.skills), chat=True),
                    content,
                ),
            )
        except assembly.ContextTooLargeError as too_large:
            raise errors.context_too_large() from too_large
        request.content = content
        await session.flush()
        session.expunge(request)
    await publish_turns(runtime.database, runtime.activity, request.thread_id)
    return request


WITHDRAWN_BY_AUTHOR: Final = "withdrawn_by_author"
WITHDRAWN_BY_MODERATOR: Final = "withdrawn_by_moderator"
ACCESS_ENDED: Final = "access_ended"


async def withdraw(
    runtime: ChatRuntime, *, request_id: uuid.UUID, user: User, entitled: bool
) -> TurnRequest:
    """Pull back a message still waiting (§7.9), never charged.

    Its author may, whatever has become of their plan or their place in the group: taking one's
    own words back is never gated (§16.5.1). So may the thread's creator and the group's owner,
    because a queued message is visible to everyone in the thread (`TurnRequestResponse`) and
    moderating it must not have to wait until it has been answered.
    """
    async with runtime.database.session() as session:
        found = await _pending_request(session, request_id)
        if found is None:
            raise errors.not_found()
        request, thread = found
        by_author = request.author_user_id == user.id
        if not by_author:
            await service.readable(session, thread.id, user.id, entitled=entitled)
            moderates = (
                await service.thread_for_participant(
                    session, thread.id, user.id, min_role=service.OWNER
                )
                is not None
            )
            if not moderates:
                raise errors.not_editable()
        await service.hold(session, thread.id)
        await session.refresh(request)
        if request.status is not TurnRequestStatus.PENDING:
            raise errors.turn_already_started()
        request.status = TurnRequestStatus.WITHDRAWN
        request.refusal = {
            "code": WITHDRAWN_BY_AUTHOR if by_author else WITHDRAWN_BY_MODERATOR,
            "details": {"by": str(user.id)},
        }
        request.closed_at = datetime.now(UTC)
        await session.flush()
        session.expunge(request)
    await publish_turns(runtime.database, runtime.activity, request.thread_id)
    return request


async def stop(
    runtime: ChatRuntime, *, generation_id: uuid.UUID, user: User, entitled: bool
) -> Generation:
    """Stop a running turn (§7.9): its author always; another participant only where the
    group allows it. A turn that has already ended is left as it ended."""
    async with runtime.database.session() as session:
        found = (
            await session.execute(
                select(Generation, Thread)
                .join(Message, Message.id == Generation.message_id)
                .join(Thread, Thread.id == Message.thread_id)
                .where(Generation.id == generation_id)
            )
        ).first()
        if found is None:
            raise errors.not_found()
        generation: Generation = found[0]
        thread: Thread = found[1]
        if generation.user_id != user.id:
            if await service.thread_for_participant(session, thread.id, user.id) is None:
                raise errors.not_found()
            await service.postable(session, thread.id, user.id, entitled=entitled)
            await _require_steer_permission(session, thread)
        session.expunge(generation)
    if generation.status in (GenerationStatus.QUEUED, GenerationStatus.STREAMING):
        await request_stop(runtime.redis, generation_id, user.id)
    return generation


# -------------------------------------------------------------------- departures ---


async def depart(
    session: AsyncSession,
    thread: Thread,
    *,
    departing: set[uuid.UUID],
    paying: set[uuid.UUID],
    at: datetime,
) -> None:
    """Close `departing`'s access to a shared thread cleanly (§16.5.1).

    Each of them who took part in it — wrote in it, has a turn running in it, or is paying
    for work that will land in it (`paying`, the caller's Deep Research runs) — keeps an
    exact private copy of it as of `at`. Every message any of them still has waiting is
    withdrawn, never charged: it was never part of the conversation, and it cannot be
    answered in a thread its author can no longer read.

    The caller holds the group's lock; this takes the thread's, in that order everywhere.
    """
    await service.hold(session, thread.id)
    took_part = await service.participants(session, thread) | paying
    for member in sorted(departing & took_part):
        await service.snapshot(session, thread, member, at)
    await session.execute(
        update(TurnRequest)
        .where(
            TurnRequest.thread_id == thread.id,
            TurnRequest.status == TurnRequestStatus.PENDING,
            TurnRequest.author_user_id.in_(departing),
        )
        .values(
            status=TurnRequestStatus.WITHDRAWN,
            refusal={"code": ACCESS_ENDED, "details": None},
            closed_at=at,
        )
    )
    await session.flush()


# ----------------------------------------------------------------- running a turn ---


@dataclass(frozen=True, slots=True)
class _Loaded:
    """Everything a started turn needs, read once before the provider is called."""

    request: TurnRequest
    generation: Generation
    opened: Opened
    thread: Thread
    author: User
    subscription: Subscription
    university: str | None
    major: str | None
    scope: Scope | None
    course: CourseContext | None
    skills: tuple[Skill, ...]
    situation: assembly.Situation | None
    label: Callable[[Message], str] | None


async def execute(runtime: ChatRuntime, generation_id: uuid.UUID) -> str:
    """The interactive worker's body for one started turn (§7.9). Idempotent.

    Claims the generation `queued → streaming` before anything else, so a redelivered job
    for a turn already running or already closed does nothing. The heartbeat is written
    first, so the sweeper can never catch a claimed turn without one — and is left where the
    claim is lost, because it is then the running worker's.
    """
    settings = runtime.settings
    control = TurnControl(
        runtime.redis,
        generation_id,
        heartbeat_seconds=settings.turn_heartbeat_seconds,
        stall_seconds=settings.turn_stall_seconds,
    )
    await control.beat()
    async with runtime.database.session() as session:
        claimed = await session.execute(
            update(Generation)
            .where(Generation.id == generation_id, Generation.status == GenerationStatus.QUEUED)
            .values(status=GenerationStatus.STREAMING)
            .returning(Generation.id)
        )
        if claimed.scalars().first() is None:
            return "not_queued"
        loaded = await _load(session, generation_id)
        refused = await kit_threads.refused(
            session, loaded.thread, loaded.subscription, started=False
        )
        session.expunge_all()
    if refused is not None:
        # Asked for with a key that has since been ended, ran out or is paused with its plan.
        await control.forget()
        await _close_failed(runtime, generation_id, refused)
        await conclude(runtime, generation_id)
        return "refused"

    reservation = None
    async with runtime.database.session() as session:
        if loaded.generation.reservation_id is not None:
            reservation = await reservation_for(session, loaded.generation.reservation_id)
    if reservation is None:
        await control.forget()
        await _close_failed(runtime, generation_id, errors.ErrorCode.PROVIDER_UNAVAILABLE)
        await conclude(runtime, generation_id)
        return "unreserved"

    budget = runtime.metered.credits.seconds_left(reservation, datetime.now(UTC))
    try:
        async with control:
            outcome = await _run_within(
                runtime, generation_id, loaded, reservation, control, budget
            )
    except asyncio.CancelledError:
        # The job itself was cancelled — its worker shutting down, or ARQ's own ceiling
        # firing. Nothing below this frame closes the turn then, and a turn left `streaming`
        # with no terminal event is one whose student waits for good. Closed here, shielded
        # so a second cancellation cannot interrupt the closing.
        await asyncio.shield(_abandon(runtime, generation_id))
        raise
    await conclude(runtime, generation_id)
    return outcome


async def _abandon(runtime: ChatRuntime, generation_id: uuid.UUID) -> None:
    """Close a turn whose job ended before the turn did: free, and told (§20.5)."""
    logger.info(
        "A turn's job was cancelled before the turn ended; closing it free",
        extra={"generation_id": str(generation_id)},
    )
    try:
        await _close_failed(runtime, generation_id, errors.ErrorCode.PROVIDER_UNAVAILABLE)
        await conclude(runtime, generation_id)
    except Exception:
        # The stalled-turn sweeper closes what this could not (`sweep`); the job's own
        # cancellation must still propagate.
        logger.exception(
            "A cancelled turn could not be closed; the sweeper will",
            extra={"generation_id": str(generation_id)},
        )


async def _run_within(
    runtime: ChatRuntime,
    generation_id: uuid.UUID,
    loaded: _Loaded,
    reservation: Reservation,
    control: TurnControl,
    budget: float,
) -> str:
    """Run a claimed turn to its end, within `budget` seconds (`admitted_work_ceiling`).

    Waiting for provider capacity is unbounded by design (§20.1), but no action may outlive
    its lease: one still working when `release_stranded` reaches it would be closed under
    itself. The budget is measured from when the turn was admitted, so a turn that
    waited for a worker first has correspondingly less, and one that runs out is closed as a
    provider failure — free, with its terminal event — rather than swept later.
    """
    deadline = asyncio.timeout(budget)
    try:
        async with deadline:
            await _await_attachments(runtime, loaded, control)
            prepared = await runtime.runner.compose(
                user=loaded.author,
                # The level the turn was admitted at, as `_start` recorded it: a chat turn's
                # effort is its level under its own name (§32.103, `TurnRunner.effort`), so
                # the row is the admission's own record of it — read back on every attempt
                # rather than re-derived from today's dial or plan.
                level=loaded.generation.reasoning_effort,
                thread=loaded.thread,
                opened=loaded.opened,
                content=loaded.request.content,
                university=loaded.university,
                major=loaded.major,
                scope=loaded.scope,
                skills=loaded.skills,
                situation=loaded.situation,
                label=loaded.label,
                reservation_id=reservation.id,
                course=loaded.course,
                instructions=loaded.request.instructions,
            )
            async for _ in runtime.runner.run(
                prepared,
                loaded.subscription,
                reservation=reservation,
                interrupt=control.interrupt,
            ):
                pass
    except assembly.ContextTooLargeError:
        await _close_failed(runtime, generation_id, errors.ErrorCode.CONTEXT_TOO_LARGE)
        return "context_too_large"
    except TimeoutError:
        if not deadline.expired():
            raise
        logger.warning(
            "A turn reached the end of its action's lifetime; closing it free",
            extra={"generation_id": str(generation_id)},
        )
        await _close_failed(runtime, generation_id, errors.ErrorCode.PROVIDER_UNAVAILABLE)
        return "out_of_time"
    except Exception:
        # A defect, not a provider failure — `run` handles those itself. The reservation
        # was already released by the metered block the error unwound through, so the
        # turn is closed free now rather than left for the sweeper to find, and the
        # thread's queue moves on.
        logger.exception("A turn failed unexpectedly", extra={"generation_id": str(generation_id)})
        await _close_failed(runtime, generation_id, errors.ErrorCode.PROVIDER_UNAVAILABLE)
        return "failed"
    return "ran"


async def _await_attachments(runtime: ChatRuntime, loaded: _Loaded, control: TurnControl) -> None:
    """Wait for the files this message carries to finish ingestion, telling the client why the
    answer has not started (§7.7).

    "A turn referencing a still-ingesting attachment waits on it with a visible state, and
    never silently answers without it." The state is an event on the generation's own stream, so
    a client attached to it renders the pause; the wait is bounded
    (`attachment_ready_wait_seconds`), and past the bound the turn answers with that file marked
    still-being-read.
    """
    async with runtime.database.session() as session:
        identifiers = await attachment_context.attached_ids(session, loaded.opened.user_message_id)
    if not identifiers:
        return

    live = streaming.AnswerStream(runtime.stream, loaded.generation.id)

    async def announce(count: int) -> None:
        await live.publish(streaming.attachments_pending(count))

    await attachment_context.wait_until_read(
        runtime.database,
        identifiers,
        seconds=runtime.settings.attachment_ready_wait_seconds,
        on_wait=announce,
        stop=lambda: control.interrupt.requested,
    )


async def _load(session: AsyncSession, generation_id: uuid.UUID) -> _Loaded:
    generation = await session.get(Generation, generation_id)
    request = (
        await session.execute(select(TurnRequest).where(TurnRequest.generation_id == generation_id))
    ).scalar_one()
    assistant = await session.get(Message, generation.message_id) if generation else None
    thread = await session.get(Thread, request.thread_id)
    author = await session.get(User, request.author_user_id)
    if generation is None or assistant is None or thread is None or author is None:
        raise RuntimeError("A started turn's rows are incomplete.")  # pragma: no cover
    assert assistant.parent_message_id is not None
    subscription = await resolve_subscription(session, author.id)
    # From here on `author` is who the answer may know it is for, and is charged by its id.
    author = kit_threads.reader_of(thread, author, request.content)
    university, major = await load_reference_names(
        session, author, arabic=author.preferred_language.value == "ar"
    )
    scope = _stored_scope(request.scope)
    if scope is not None and scope.course_id is not None and not catalogue.open_to(author):
        # Asked with before the person became someone Courses are not for (§5.5): the question is
        # still theirs to ask again, and is no longer about a course.
        scope = None
    if scope is None and thread.course_id is not None and catalogue.open_to(author):
        # A conversation filed under a course is about it: a turn that named nothing else is
        # scoped to it, as if the student had picked it in the composer.
        scope = Scope(kind=ScopeKind.COURSE, ids=(thread.course_id,))
    course = await course_of(session, scope, thread, author)
    # Read back leniently: a skill Eulen retired after this message was sent is skipped rather
    # than failing a turn the student already asked for (§15.6).
    requested = skill_library.recall(request.skills)
    situation, label = await _situation(
        session, thread, author, await _redirected_by(session, assistant.parent_message_id)
    )
    return _Loaded(
        request=request,
        generation=generation,
        opened=Opened(
            user_message_id=assistant.parent_message_id,
            assistant_message_id=assistant.id,
            generation_id=generation.id,
        ),
        thread=thread,
        author=author,
        subscription=subscription,
        university=university[1] if university is not None else None,
        major=major[1] if major is not None else None,
        scope=scope,
        course=course,
        skills=requested,
        situation=situation,
        label=label,
    )


async def _redirected_by(session: AsyncSession, user_message_id: uuid.UUID) -> uuid.UUID | None:
    """Who stopped the answer this turn follows, where one was stopped (§7.9).

    Read from the thread, not from the submission's mode: whatever was asked next — a
    steer, or an ordinary message after a Stop — the model should know the answer above it
    was cut short, and by whom, rather than take it for a finished one.
    """
    written = await session.get(Message, user_message_id)
    if written is None or written.parent_message_id is None:
        return None
    found = await session.execute(
        select(Generation.interrupted_by_user_id).where(
            Generation.message_id == written.parent_message_id,
            Generation.status == GenerationStatus.CANCELLED,
        )
    )
    by: uuid.UUID | None = found.scalars().first()
    return by


async def _situation(
    session: AsyncSession, thread: Thread, author: User, redirected_by: uuid.UUID | None
) -> tuple[assembly.Situation | None, Callable[[Message], str] | None]:
    """What the model is told about where it is (§16.5.1), and how it marks who said what."""
    view = (
        await group_view(session, thread.shared_thread_id)
        if thread.shared_thread_id is not None
        else None
    )
    if view is None:
        if redirected_by is None:
            return None, None
        return assembly.Situation(redirected_by="The student"), None

    authored = await session.execute(
        select(User.id, User.display_name).where(
            User.id.in_(
                select(func.coalesce(Message.author_user_id, thread.user_id))
                .where(Message.thread_id == thread.id)
                .distinct()
            )
        )
    )
    names: dict[uuid.UUID, str | None] = {row[0]: row[1] for row in authored.all()}
    names[author.id] = author.display_name

    def label(row: Message) -> str:
        who = service.author_of(row, thread)
        return view.label(who, names.get(who))

    asker = view.label(author.id, author.display_name)
    return (
        assembly.Situation(
            group=view.name,
            participants=tuple(
                assembly.Participant(
                    label=view.label(member.user_id, member.display_name),
                    role=member.role,
                    started_thread=member.user_id == thread.user_id,
                    asking=member.user_id == author.id,
                )
                for member in view.members
            ),
            asker=asker,
            redirected_by=(
                None
                if redirected_by is None
                else asker
                if redirected_by == author.id
                else view.label(redirected_by, names.get(redirected_by))
            ),
        ),
        label,
    )


async def _close_failed(
    runtime: ChatRuntime, generation_id: uuid.UUID, code: errors.ErrorCode
) -> None:
    """Close a started turn that cannot run, free (§20.5), and tell whoever is watching.

    Claimed like every other finaliser, so a turn that finished meanwhile keeps the outcome
    it reached — and, like them, under the thread's lock, so a member leaving now is given a
    copy of the thread from before the turn closed or from after it (§16.5.1).
    """
    async with runtime.database.session() as session:
        thread_id = await session.scalar(
            select(Message.thread_id)
            .join(Generation, Generation.message_id == Message.id)
            .where(Generation.id == generation_id)
        )
        if thread_id is None:
            return
        await service.hold(session, thread_id)
        claimed = (
            await session.execute(
                update(Generation)
                .where(
                    Generation.id == generation_id,
                    Generation.status.in_((GenerationStatus.QUEUED, GenerationStatus.STREAMING)),
                )
                .values(status=GenerationStatus.FAILED, error_code=code.value)
                .returning(Generation.message_id, Generation.user_id, Generation.reservation_id)
            )
        ).first()
        if claimed is None:
            return
        await service.hide_unanswered(session, claimed.message_id, datetime.now(UTC))
        subscription = await resolve_subscription(session, claimed.user_id)
        if claimed.reservation_id is not None:
            await runtime.metered.credits.release_by_id(
                session,
                subscription,
                reservation_id=claimed.reservation_id,
                at=datetime.now(UTC),
            )
    # Like every other end of a generation, with the budget it left (§18.8) — read once the
    # release above has committed.
    budget = await remaining_budget(runtime.database, runtime.metered.credits, subscription)
    error = streaming.error(code.value)
    await streaming.AnswerStream(runtime.stream, generation_id).publish_many(
        [error] if budget is None else [budget, error]
    )


async def conclude(runtime: ChatRuntime, generation_id: uuid.UUID, *, advance: bool = True) -> None:
    """Close the submission a turn belonged to, dispatch what follows the answer, and start
    what is next (§7.9, §11.3).

    Post-turn work runs only for a turn that answered — one that finished, or was stopped
    after its answer began. A turn that failed paid for nothing, and one stopped before its
    first word has no answer to remember, title from or count as "sent and answered"
    (§17.2), whatever the classification it had already paid for. Follow-up questions (§7.11)
    are written only beneath an answer that finished, and only while `follow_ups_enabled`.
    None of it runs for an answer given through the Eulen Kit: every one of these jobs writes
    something the app shows or remembers (§16.7).
    The worker and the sweeper can both arrive here, so only the call that closes the
    submission dispatches any of it.
    """
    follow_up: list[tuple[str, str]] = []
    started: Started | None = None
    async with runtime.database.session() as session:
        found = (
            (
                await session.execute(
                    select(TurnRequest.thread_id).where(TurnRequest.generation_id == generation_id)
                )
            )
            .scalars()
            .first()
        )
        if found is None:
            return
        await service.hold(session, found)
        request = (
            await session.execute(
                select(TurnRequest).where(TurnRequest.generation_id == generation_id)
            )
        ).scalar_one()
        closing = request.status is TurnRequestStatus.RUNNING
        if closing:
            request.status = TurnRequestStatus.DONE
            request.closed_at = datetime.now(UTC)
            await session.flush()
        generation = await session.get(Generation, generation_id)
        assistant = await session.get(Message, generation.message_id) if generation else None
        thread = await session.get_one(Thread, request.thread_id)
        if (
            closing
            and thread.kit_key_id is None
            and generation is not None
            and assistant is not None
            and was_answered(generation.status, assistant.content)
        ):
            follow_up = [
                ("extract_memory", str(assistant.parent_message_id)),
                ("maintain_work_record", str(assistant.id)),
                ("generate_title", str(assistant.id)),
                ("record_activity", str(generation_id)),
            ]
            # §7.11: only an answer delivered whole gets questions beneath it — never a stopped one.
            if (
                runtime.settings.follow_ups_enabled
                and generation.status in ANSWERED
                and generation.purpose == Purpose.CHAT
            ):
                follow_up.append(("generate_follow_ups", str(assistant.id)))
        if advance:
            started, _ = await _advance(runtime, session, thread)
        thread_id = request.thread_id

    await _follow_up(runtime, follow_up)
    if started is not None and not await _dispatch(runtime, started):
        await _close_failed(runtime, started.generation_id, errors.ErrorCode.PROVIDER_UNAVAILABLE)
        await conclude(runtime, started.generation_id, advance=False)
    await publish_turns(runtime.database, runtime.activity, thread_id)


async def _follow_up(runtime: ChatRuntime, jobs: list[tuple[str, str]]) -> None:
    """Enqueue what follows an answer. Never able to fail it (§11.3, §11.6)."""
    if not jobs:
        return
    if runtime.queue is None or runtime.queue_of is None:
        logger.info("Post-turn queue unavailable; memory and titling skipped for this turn")
        return
    try:
        for job, argument in jobs:
            await runtime.queue.enqueue_job(job, argument, _queue_name=runtime.queue_of(job))
    except BROKER_UNAVAILABLE:
        logger.warning("Post-turn work could not be enqueued", exc_info=True)


async def resume(runtime: ChatRuntime, thread_id: uuid.UUID) -> bool:
    """Start whatever a thread has waiting, where nothing is running and it may start now, and
    say whether that changed its queue — the sweeper's repair for a thread whose last turn ended
    in a process that died before starting the next. Whoever is watching is told of a change and
    of nothing else: a message can wait for days, and the sweep asks every minute."""
    async with runtime.database.session() as session:
        await service.hold(session, thread_id)
        thread = await session.get(Thread, thread_id)
        if thread is None:
            return False
        before = await turns_of(session, thread_id)
        started, _ = await _advance(runtime, session, thread)
        changed = await turns_of(session, thread_id) != before
    if started is not None and not await _dispatch(runtime, started):
        await _close_failed(runtime, started.generation_id, errors.ErrorCode.PROVIDER_UNAVAILABLE)
        await conclude(runtime, started.generation_id, advance=False)
    if changed:
        await publish_turns(runtime.database, runtime.activity, thread_id)
    return changed


async def sweep(runtime: ChatRuntime, now: datetime) -> int:
    """Repair every thread a dead worker left stuck (§7.9). Returns how many it repaired.

    Three states, each of which only a crash produces:

    - **a turn whose worker went silent** — running, with no heartbeat — or one whose
      dispatch the broker lost, still unclaimed after `turn_pickup_grace_seconds`: closed as
      failed, free (§20.5). A turn still unclaimed because every interactive worker is busy is
      *not* lost — its job is waiting in the broker, and closing it would turn a backlog after
      a burst into hundreds of hard failures (`_still_dispatched`);
    - **a turn that ended but whose submission was never closed**: closed, and what
      follows it dispatched;
    - **a thread with messages waiting and nothing running**: its next one started, where it may
      be — which is also how a submission waiting for its author's window, or for one of their
      other actions to end, starts once it can.

    A turn whose worker still beats is left to it even once it has ended: the worker closes the
    submission itself when the turn has settled. A thread that cannot be repaired now is left
    for the next sweep, never in the way of the others.
    """
    grace = now - timedelta(seconds=runtime.settings.turn_pickup_grace_seconds)
    async with runtime.database.session() as session:
        running = (
            await session.execute(
                select(
                    TurnRequest.thread_id,
                    Generation.id,
                    Generation.status,
                    Generation.created_at,
                )
                .join(TurnRequest, TurnRequest.generation_id == Generation.id)
                .where(TurnRequest.status == TurnRequestStatus.RUNNING)
            )
        ).all()
        busy = aliased(TurnRequest)
        waiting = (
            (
                await session.execute(
                    select(TurnRequest.thread_id)
                    .where(TurnRequest.status == TurnRequestStatus.PENDING)
                    .where(
                        ~select(busy.id)
                        .where(
                            busy.thread_id == TurnRequest.thread_id,
                            busy.status == TurnRequestStatus.RUNNING,
                        )
                        .exists()
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
    repairs = [
        *(
            (thread_id, partial(_close_abandoned, runtime, turn, status, dispatched, grace))
            for thread_id, turn, status, dispatched in running
        ),
        *((thread_id, partial(resume, runtime, thread_id)) for thread_id in waiting),
    ]
    repaired = 0
    for thread_id, repair in repairs:
        try:
            repaired += await repair()
        except Exception:
            logger.exception(
                "A stuck thread could not be repaired; the next sweep tries again",
                extra={"thread_id": str(thread_id)},
            )
    return repaired


async def _close_abandoned(
    runtime: ChatRuntime,
    generation_id: uuid.UUID,
    status: GenerationStatus,
    dispatched: datetime,
    grace: datetime,
) -> bool:
    """Close a turn no worker has any more, and start what waits behind it (`sweep`). False
    where one still has it, or may yet pick it up."""
    if await runtime.redis.client.exists(_heartbeat_key(generation_id)):
        return False
    if status in (GenerationStatus.QUEUED, GenerationStatus.STREAMING):
        if status is GenerationStatus.QUEUED and (
            dispatched > grace or await _still_dispatched(runtime, generation_id)
        ):
            return False
        logger.warning(
            "A turn's worker went silent; closing it free",
            extra={"generation_id": str(generation_id)},
        )
        await _close_failed(runtime, generation_id, errors.ErrorCode.PROVIDER_UNAVAILABLE)
    await conclude(runtime, generation_id)
    return True


async def _still_dispatched(runtime: ChatRuntime, generation_id: uuid.UUID) -> bool:
    """Whether a started turn's job is still with the broker — queued behind busy workers,
    or claimed by one about to run it.

    ARQ keeps a job's record until the job finishes, and the job id is derived from the
    generation (`_dispatch`), so the record's presence is exact: present means a worker will
    run it, and a worker that dies holding it lets its claim lapse so another does
    (`eulen/worker.py`, `claimed`). Absent means the dispatch was lost and only the sweeper
    can close the turn.
    """
    job = job_key_prefix + f"{RUN_TURN}:{generation_id}"
    return bool(await runtime.redis.client.exists(job))


async def sweep_and_reschedule(runtime: ChatRuntime, now: datetime) -> int:
    """`sweep`, having first scheduled the next one (§24.4's own ordering)."""
    async with runtime.database.session() as session:
        await DueWorkRepository(session).ensure_scheduled(
            SWEEP_STALLED_TURNS, now + SWEEP_INTERVAL, reference=SWEEP_STALLED_TURNS
        )
    return await sweep(runtime, now)


async def ensure_chat_schedules(database: Database, now: datetime) -> None:
    """Make sure the stalled-turn sweep has a pending row (§24.4). Due immediately, so a
    restart after an incident repairs what the incident left at once."""
    await ensure_system_schedule(database, SWEEP_STALLED_TURNS, now)


# ------------------------------------------------------------------- following ---


def _terminal(generation: Generation) -> Event:
    message_id = str(generation.message_id)
    if generation.status is GenerationStatus.COMPLETE:
        return streaming.done(message_id=message_id)
    if generation.status is GenerationStatus.TRUNCATED:
        # What the live stream ended on (`TurnRunner.run`), so a client reattaching after the
        # buffer expired is told the same: the answer is real and ran out of room.
        return streaming.error(errors.ErrorCode.OUTPUT_TRUNCATED.value)
    if generation.status is GenerationStatus.CANCELLED:
        by = generation.interrupted_by_user_id
        return streaming.stopped(message_id=message_id, by=str(by) if by else "")
    return streaming.error(generation.error_code or errors.ErrorCode.PROVIDER_UNAVAILABLE.value)


_ENDED: Final = frozenset({*ANSWERED, GenerationStatus.FAILED, GenerationStatus.CANCELLED})


async def _recorded(runtime: ChatRuntime, generation_id: uuid.UUID) -> Generation | None:
    """A generation as its row stands now."""
    async with runtime.database.session() as session:
        generation = await session.get(Generation, generation_id)
        if generation is not None:
            session.expunge(generation)
    return generation


async def generation_events(
    runtime: ChatRuntime,
    generation_id: uuid.UUID,
    *,
    after: str | None,
    reasoning: bool,
    budget: bool,
) -> AsyncGenerator[Event | None]:
    """A generation's events, live, from `after` to its end (§7.5); `None` is a silence.

    `reasoning` is whether this viewer may see the reasoning trace: always the turn's own
    author; in a shared thread, nobody else (§16.5.1). `budget` is whether this viewer is the
    turn's author, whose remaining budget the stream reports and nobody else's business
    (`EventKind.BUDGET`).

    **It ends however the turn did.** A turn's row is written before the event that ends its
    stream, and a worker can die in between; so a silent stream reads the row, and one that is
    still silent after its turn has ended is closed by the recorded outcome. So is a generation
    whose buffer has expired — either way after its author's budget as it stands now, as every
    end is.
    """
    generation = await _recorded(runtime, generation_id)
    if generation is None:
        return
    if generation.status not in _ENDED or await runtime.stream.exists(str(generation_id)):
        events = runtime.hub.follow(GenerationStream.key(str(generation_id)), after=after)
        try:
            async for event in events:
                if event is None:
                    if generation.status in _ENDED:
                        break
                    yield None
                    generation = await _recorded(runtime, generation_id) or generation
                    continue
                if event.kind is EventKind.REASONING and not reasoning:
                    continue
                if event.kind is EventKind.BUDGET and not budget:
                    continue
                yield event
                if event.kind in TERMINAL:
                    return
        finally:
            await events.aclose()
    if budget:
        async with runtime.database.session() as session:
            subscription = await resolve_subscription(session, generation.user_id)
        remaining = await remaining_budget(runtime.database, runtime.metered.credits, subscription)
        if remaining is not None:
            yield remaining
    yield _terminal(generation)


async def _described_to_author(session: AsyncSession, request: TurnRequest) -> TurnRequestResponse:
    """A submission as its author's own stream tells it.

    An author follows their own turn even after leaving the group, or losing the plan, that let
    them read its thread. The thread's messages are then no longer theirs to be named.
    """
    author = request.author_user_id
    described = await describe(session, request, await position_of(session, request), reader=author)
    thread = await session.get_one(Thread, request.thread_id)
    if described.answer_message_id is None or thread.kit_key_id is not None:
        return described
    plan = entitlements_for(await resolve_subscription(session, author))
    try:
        await service.readable(
            session, request.thread_id, author, entitled=plan.study_group_membership
        )
    except errors.ApiError:
        return described.model_copy(update={"question_message_id": None, "answer_message_id": None})
    return described


async def submission_events(
    runtime: ChatRuntime, request_id: uuid.UUID
) -> AsyncGenerator[Event | None]:
    """A submission's own events, for its author (§7.9): `accepted`, then — while it waits
    — its place in the queue and, when its turn starts, `accepted` again, now naming the turn's
    generation and messages; then its turn's events to their end. `None` is a silence.

    Waits on the thread's activity rather than polling: the latest activity id is read
    before the submission's state, so a change landing in between is never missed.
    """
    async with runtime.database.session() as session:
        request = await session.get(TurnRequest, request_id)
        if request is None:
            return
        described = await _described_to_author(session, request)
        thread_id = request.thread_id
    latest = await runtime.activity.latest(str(thread_id))
    yield streaming.accepted(described.model_dump(mode="json"))

    shown: tuple[int, datetime | None] | None = None
    activity = runtime.hub.follow(ThreadActivity.key(str(thread_id)), after=latest)
    try:
        while True:
            async with runtime.database.session() as session:
                current = await session.get(TurnRequest, request_id)
                assert current is not None
                position = await position_of(session, current)
                session.expunge(current)
            if current.status is not TurnRequestStatus.PENDING:
                break
            if position is not None and (position, current.resume_at) != shown:
                shown = (position, current.resume_at)
                yield streaming.waiting(position=position, resume_at=current.resume_at)
            if await anext(activity) is None:
                yield None
    finally:
        await activity.aclose()

    refusal: Mapping[str, Any] = current.refusal or {}
    if current.status is TurnRequestStatus.WITHDRAWN:
        yield streaming.withdrawn(code=str(refusal.get("code", WITHDRAWN_BY_AUTHOR)))
        return
    if current.status is TurnRequestStatus.REFUSED:
        yield streaming.error(
            str(refusal.get("code", errors.ErrorCode.NOT_FOUND.value)), refusal.get("details")
        )
        return
    assert current.generation_id is not None
    if described.generation_id is None:
        async with runtime.database.session() as session:
            described = await _described_to_author(session, current)
        yield streaming.accepted(described.model_dump(mode="json"))
    turn = generation_events(
        runtime, current.generation_id, after=None, reasoning=True, budget=True
    )
    async with contextlib.aclosing(turn):
        async for event in turn:
            yield event


def follow_generation(
    runtime: ChatRuntime,
    generation_id: uuid.UUID,
    *,
    after: str | None,
    reasoning: bool,
    budget: bool,
) -> AsyncGenerator[str]:
    """`generation_events` as the SSE frames the app's clients read."""
    return streaming.frames(
        generation_events(runtime, generation_id, after=after, reasoning=reasoning, budget=budget)
    )


def follow_submission(runtime: ChatRuntime, request_id: uuid.UUID) -> AsyncGenerator[str]:
    """`submission_events` as the SSE frames the app's clients read."""
    return streaming.frames(submission_events(runtime, request_id))


__all__ = [
    "ACCESS_ENDED",
    "RUN_TURN",
    "SWEEP_STALLED_TURNS",
    "WITHDRAWN_BY_AUTHOR",
    "WITHDRAWN_BY_MODERATOR",
    "GroupView",
    "Started",
    "Submitted",
    "TurnControl",
    "conclude",
    "depart",
    "describe",
    "edit",
    "ensure_chat_schedules",
    "execute",
    "follow_generation",
    "follow_submission",
    "generation_events",
    "group_view",
    "position_of",
    "publish_turns",
    "request_stop",
    "require_fit",
    "resume",
    "stop",
    "submission_events",
    "submit",
    "submit_from_kit",
    "sweep",
    "sweep_and_reschedule",
    "turns_of",
    "withdraw",
]
