"""What a Kit request was, kept: opening it, tying it to its work, closing it and reading it back.

One row a request (`models.KitRequest`), with no content. It is what the usage page counts, what
makes a resent request the same request, and what a Responses id names. Everything here takes the
caller's session, and the caller commits.

**Read by the key that made it, never by another of the same account.** A key that may know its
owner and a key placed in a shared tool belong to one person, and the second must not read what the
first was answered. Nor does one key read what it was answered while it knew its owner, once it no
longer does.

**An `Idempotency-Key` names a request while it runs and once it has succeeded.** One that failed,
was refused or was stopped gives its name up (`_close`), so sending it again is asking again.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.models import KitKey
from eulen.agent.models import CouncilSession, DeepResearchRun
from eulen.chat.agent_reads import CouncilStatus, DeepResearchStatus
from eulen.chat.models import ANSWERED, Generation, GenerationStatus, Thread, TurnRequest
from eulen.data.locks import lock_content_address
from eulen.kit.counting import Usage
from eulen.kit.envelopes import RefusedError
from eulen.kit.models import KitRequest, KitRequestStatus

UNFINISHED_AFTER: Final = timedelta(minutes=30)
"""How long a request with no work of its own (a draft, a card set) may say it is running before it
is read as failed: the process that was answering it has gone."""


async def opened(
    session: AsyncSession,
    *,
    key: KitKey,
    experience: str,
    reference: str | None = None,
    background: bool = False,
    idempotency_key: str | None = None,
    seal: bytes | None = None,
    sent_tokens: int | None = None,
    previous: KitRequest | None = None,
) -> tuple[KitRequest, bool]:
    """A new request, and `True`; or the one `idempotency_key` already opened, and `False`.

    A key is its Kit key's own, and a blank one is no key. `seal` is what was asked
    (`KitPrincipal.seal`): a key sent again with something else is refused. Two resends arriving
    together are serialised, so the second finds the first's row once that has committed. Commit
    straight after this, before the work starts, or the second waits for the work.
    """
    idempotency_key = idempotency_key or None
    if idempotency_key is not None:
        await lock_content_address(session, str(key.id), idempotency_key)
        existing = await session.scalar(
            select(KitRequest).where(
                KitRequest.kit_key_id == key.id, KitRequest.idempotency_key == idempotency_key
            )
        )
        if existing is not None:
            await settle(session, [existing])
            if await _closed_to(session, existing, key):
                existing.idempotency_key = None
            await session.flush()
        if existing is not None and existing.idempotency_key is not None:
            if existing.request_seal != seal:
                raise RefusedError(
                    "This `Idempotency-Key` was already used for another request. Send a new one.",
                    code="idempotency_key_reused",
                    status_code=409,
                )
            return existing, False
    request = KitRequest(
        user_id=key.user_id,
        kit_key_id=key.id,
        experience=experience,
        status=KitRequestStatus.RUNNING,
        reference=reference,
        background=background,
        idempotency_key=idempotency_key,
        request_seal=seal,
        sent_tokens=sent_tokens,
        previous_request_id=previous.id if previous is not None else None,
    )
    session.add(request)
    await session.flush()
    return request, True


async def attached(
    session: AsyncSession,
    request_id: uuid.UUID,
    *,
    thread_id: uuid.UUID | None = None,
    turn_request_id: uuid.UUID | None = None,
    deep_research_run_id: uuid.UUID | None = None,
    council_session_id: uuid.UUID | None = None,
    reservation_id: uuid.UUID | None = None,
) -> None:
    """Record the thread and the work a request caused. What is not given is left as it was.

    Refused where the request has ended meanwhile, which takes the work back with it: both are in
    the caller's transaction, and work that nothing names could be neither found nor stopped."""
    request = await session.get_one(
        KitRequest, request_id, with_for_update=True, populate_existing=True
    )
    if request.status != KitRequestStatus.RUNNING:
        raise errors.provider_unavailable()
    for column, value in (
        ("thread_id", thread_id),
        ("turn_request_id", turn_request_id),
        ("deep_research_run_id", deep_research_run_id),
        ("council_session_id", council_session_id),
        ("reservation_id", reservation_id),
    ):
        if value is not None:
            setattr(request, column, value)
    await session.flush()


async def finished(
    session: AsyncSession,
    request_id: uuid.UUID,
    status: KitRequestStatus,
    *,
    error_code: str | None = None,
    message_id: uuid.UUID | None = None,
    used: Usage | None = None,
    cut_at: int | None = None,
) -> None:
    """Record how a request ended, and what its caller was told it used. The first ending stands;
    where that came from the work itself (`settle`), what the caller was told still joins it."""
    request = await session.get_one(
        KitRequest, request_id, with_for_update=True, populate_existing=True
    )
    if request.status == KitRequestStatus.RUNNING:
        _close(request, status, error_code, message_id, datetime.now(UTC))
        request.cut_at = cut_at
    if used is not None and request.status == status and request.answer_tokens is None:
        request.answer_tokens, request.thought_tokens = used.answer, used.thought
    await session.flush()


async def read(session: AsyncSession, request_id: uuid.UUID, *, key: KitKey) -> KitRequest:
    """`key`'s own request as it stands now (`settle`), or `not_found`. What a Responses id reads,
    and what `previous_response_id` names."""
    request = await session.scalar(
        select(KitRequest).where(KitRequest.id == request_id, KitRequest.kit_key_id == key.id)
    )
    if request is None or await _closed_to(session, request, key):
        raise errors.not_found()
    await settle(session, [request])
    return request


async def _closed_to(session: AsyncSession, request: KitRequest, key: KitKey) -> bool:
    """Whether `request` was answered while `key` knew its owner, and it no longer does: the
    answer may hold something personal, so it is as absent as another key's."""
    if key.knows_me or request.thread_id is None:
        return False
    return bool(
        await session.scalar(select(Thread.kit_knows_me).where(Thread.id == request.thread_id))
    )


async def settle(session: AsyncSession, requests: Sequence[KitRequest]) -> None:
    """Bring rows that still say `running` up to date with the work they caused.

    Work can end with nobody connected: a background request, or one whose process died. Its own
    row knows how it ended, so this one asks it rather than being told. Each row is held and read
    again first, so an ending recorded meanwhile by whoever was answering stands.
    """
    now = datetime.now(UTC)
    running = [row for row in requests if row.status == KitRequestStatus.RUNNING]
    if running:
        await session.execute(
            select(KitRequest)
            .where(KitRequest.id.in_([row.id for row in running]))
            .order_by(KitRequest.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        running = [row for row in running if row.status == KitRequestStatus.RUNNING]
    for row in running:
        if row.turn_request_id is not None:
            await _settle_turn(session, row, row.turn_request_id, now)
        elif row.deep_research_run_id is not None:
            run = await session.get_one(DeepResearchRun, row.deep_research_run_id)
            _settle_run(row, run.status, run.message_id, run.finished_at or now)
        elif row.council_session_id is not None:
            council = await session.get_one(CouncilSession, row.council_session_id)
            _settle_run(row, council.status, council.message_id, council.finished_at or now)
        elif row.created_at < now - UNFINISHED_AFTER:
            _close(row, KitRequestStatus.FAILED, _UNAVAILABLE, None, now)
    if running:
        await session.flush()


_UNAVAILABLE: Final = errors.ErrorCode.PROVIDER_UNAVAILABLE.value


def _close(
    row: KitRequest,
    status: KitRequestStatus,
    error_code: str | None,
    message_id: uuid.UUID | None,
    at: datetime,
) -> None:
    row.status = status
    row.error_code = error_code
    row.message_id = message_id
    row.finished_at = at
    if status is not KitRequestStatus.SUCCEEDED:
        row.idempotency_key = None


async def _settle_turn(
    session: AsyncSession, row: KitRequest, turn_request_id: uuid.UUID, now: datetime
) -> None:
    turn = await session.get_one(TurnRequest, turn_request_id)
    generation = await session.get_one(Generation, turn.generation_id)
    ended = turn.closed_at or now
    if generation.status in ANSWERED:
        _close(row, KitRequestStatus.SUCCEEDED, None, generation.message_id, ended)
    elif generation.status is GenerationStatus.CANCELLED:
        _close(row, KitRequestStatus.CANCELLED, None, generation.message_id, ended)
    elif generation.status is GenerationStatus.FAILED:
        _close(row, KitRequestStatus.FAILED, generation.error_code or _UNAVAILABLE, None, ended)


def _settle_run(
    row: KitRequest,
    status: DeepResearchStatus | CouncilStatus,
    message_id: uuid.UUID | None,
    at: datetime,
) -> None:
    # Two lifecycles with the same five words (`chat.agent_reads`), so one reading of both.
    if status.value == "completed":
        _close(row, KitRequestStatus.SUCCEEDED, None, message_id, at)
    elif status.value == "cancelled":
        _close(row, KitRequestStatus.CANCELLED, None, None, at)
    elif status.value == "failed":
        _close(row, KitRequestStatus.FAILED, _UNAVAILABLE, None, at)


__all__ = [
    "UNFINISHED_AFTER",
    "attached",
    "finished",
    "opened",
    "read",
    "settle",
]
