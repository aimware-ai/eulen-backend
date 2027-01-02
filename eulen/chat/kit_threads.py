"""The conversations of the Eulen Kit (§16.7): opening one, and who may work and answer in it.

A Kit request is a chat turn, a Deep Research run or a Council session like any other, so it needs
a thread like any other. What is different about the thread is `threads.kit_key_id`: the app never
shows it, and `Thread.draws_on_its_owner` says whether its work may know whose key it is.

**One thread a request.** A request that continues an earlier answer gets a thread of its own,
holding a copy of what led to exactly that answer. So two requests may continue one answer at the
same time and neither waits for the other, sees it or is seen by it.

**A thread is opened in the transaction that admits its work**, by whoever submits that
(`conductor.submit_from_kit`, `agent.asking`): a request that is refused leaves nothing behind.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.entitlements import entitlements_for
from eulen.accounts.kit_keys import KitKey, KitKeyStatus, status_of, stranger
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription
from eulen.chat import attachment_context, service
from eulen.chat.attachments import Attachment, MessageAttachment
from eulen.chat.models import Message, MessageRole, Thread
from eulen.chat.schemas import MAX_MESSAGE_CHARACTERS

MAX_HISTORY_MESSAGES: Final = 1_000
"""The most earlier messages one request may bring or continue. More than any conversation a person
has, and few enough to be stored in a moment."""

MAX_HISTORY_CHARACTERS: Final = MAX_MESSAGE_CHARACTERS
"""The most text those messages may hold in all, and the question with them. The same bound as one
message's, for the same reason: it is above anything an answer's budget of tokens can hold."""


@dataclass(frozen=True, slots=True)
class HistoryMessage:
    """One earlier message a caller sent with its request."""

    role: MessageRole
    content: str
    attachment_ids: Sequence[uuid.UUID] = ()


Linked = Callable[[AsyncSession, uuid.UUID, uuid.UUID], Awaitable[None]]
"""Told the thread and the work it was opened for, in the transaction that opens both."""


@dataclass(frozen=True, slots=True)
class Opening:
    """How one request's thread begins."""

    key: KitKey
    """Detached, as the request was let in with it."""

    history: Sequence[HistoryMessage] = ()
    """Every message before the one being asked, oldest first, where the caller sent them."""

    continues: uuid.UUID | None = None
    """The answer being continued, where it named one instead."""

    begun: bool = False
    """Whether the work is already done and is only being kept, which a key that has run out since
    it was asked for may still have."""


async def open_kit_thread(session: AsyncSession, opening: Opening) -> Thread:
    """A new thread of the key's, holding the conversation so far. The caller commits.

    The roles are kept as given, so two messages in a row from one side are two messages. A file in
    the conversation must be one the key itself brought: any other, or none at all, is `not_found`
    (§21.2), and so is an answer to continue that this key may not read (`earlier`).

    The key is read again and held until the transaction ends: ending it waits for this, and then
    finds the work to stop.
    """
    key = await session.scalar(
        select(KitKey)
        .where(KitKey.id == opening.key.id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    status = status_of(key, entitled=True, now=datetime.now(UTC)) if key is not None else None
    if key is None or status is KitKeyStatus.REVOKED:
        raise errors.kit_key_invalid()
    if status is KitKeyStatus.EXPIRED and not opening.begun:
        raise errors.kit_key_expired()
    if opening.begun and opening.key.knows_me and not key.knows_me:
        # Written for someone the key may no longer know.
        raise errors.provider_unavailable()
    thread = Thread(
        user_id=key.user_id,
        kit_key_id=key.id,
        # Off where either says so: the switch may have been turned since the request was let in.
        kit_knows_me=key.knows_me and opening.key.knows_me,
    )
    session.add(thread)
    await session.flush()
    if opening.continues is not None:
        await _copy(session, thread, await earlier(session, key, opening.continues))
    elif opening.history:
        await _bring(session, thread, opening.history)
    return thread


async def earlier(session: AsyncSession, key: KitKey, answer_id: uuid.UUID) -> list[Message]:
    """The conversation up to and including one answer `key` was given, oldest first, or
    `not_found`.

    **An answer given while the key knew its owner is not continued once it no longer does.** What
    was said in it may already hold something personal, so turning the switch off closes it, and it
    is as absent to the caller as another key's.
    """
    found = (
        await session.execute(
            select(Message, Thread)
            .join(Thread, Thread.id == Message.thread_id)
            .where(Message.id == answer_id, Thread.kit_key_id == key.id)
        )
    ).first()
    if found is None or (found.Thread.kit_knows_me and not key.knows_me):
        raise errors.not_found()
    path = await service.lineage(session, found.Message)
    if (
        len(path) > MAX_HISTORY_MESSAGES
        or sum(len(message.content) for message in path) > MAX_HISTORY_CHARACTERS
    ):
        raise errors.context_too_large()
    return path


async def ask(
    session: AsyncSession, thread: Thread, content: str, attachment_ids: Sequence[uuid.UUID]
) -> Message:
    """The caller's question, added to its thread with the files it came with."""
    await require_own(session, thread, attachment_ids)
    message = await service.extend(
        session, thread, role=MessageRole.USER, content=content, author=thread.user_id
    )
    await attachment_context.attach(session, message.id, attachment_ids)
    return message


async def _bring(session: AsyncSession, thread: Thread, history: Sequence[HistoryMessage]) -> None:
    await require_own(session, thread, [file for said in history for file in said.attachment_ids])
    rows = _unsaved(history)
    await _write(session, thread, rows)
    session.add_all(
        MessageAttachment(message_id=row.id, attachment_id=file)
        for row, said in zip(rows, history, strict=True)
        for file in dict.fromkeys(said.attachment_ids)
    )
    await session.flush()


def _unsaved(history: Sequence[HistoryMessage]) -> list[Message]:
    return [Message(id=uuid.uuid4(), role=said.role, content=said.content) for said in history]


async def before(session: AsyncSession, opening: Opening) -> Sequence[Message]:
    """The messages a thread opened with `opening` will begin with, for reading and not for
    keeping: work is sized on them before its thread is opened."""
    if opening.continues is not None:
        return await earlier(session, opening.key, opening.continues)
    return _unsaved(opening.history)


async def _copy(session: AsyncSession, thread: Thread, path: Sequence[Message]) -> None:
    """`path` written again in `thread`: its words, what was behind them that a later answer reads
    (the reasoning, the skills) and its files, which are referenced and never copied (§4.3)."""
    rows = [
        Message(
            id=uuid.uuid4(),
            role=message.role,
            content=message.content,
            skills=list(message.skills),
            reasoning_content=message.reasoning_content,
            detected_language=message.detected_language,
            copied_from_message_id=message.id,
            created_at=message.created_at,
        )
        for message in path
    ]
    await _write(session, thread, rows)
    copies = {row.copied_from_message_id: row.id for row in rows}
    # Held until this commits, and only those that are still there: one deleted meanwhile is left
    # out of the copy, as it is out of the conversation.
    carried = await session.scalars(
        select(MessageAttachment)
        .join(Attachment, Attachment.id == MessageAttachment.attachment_id)
        .where(MessageAttachment.message_id.in_(copies))
        .order_by(Attachment.id)
        .with_for_update(read=True, key_share=True, of=Attachment)
    )
    session.add_all(
        [
            MessageAttachment(message_id=copies[one.message_id], attachment_id=one.attachment_id)
            for one in carried
        ]
    )
    await session.flush()


WRITTEN_AT_ONCE: Final = 50
"""How many messages one statement writes. Building the statement holds the event loop, and for a
thousand messages it did so for a third of a second."""


async def _write(session: AsyncSession, thread: Thread, rows: Sequence[Message]) -> None:
    """`rows` written as one unbroken branch of `thread`, as `service.append` would have placed
    them one at a time."""
    for place, row in enumerate(rows):
        row.thread_id = thread.id
        row.author_user_id = thread.user_id
        row.parent_message_id = rows[place - 1].id if place else None
        row.sequence = place
        row.branch_root_id = rows[0].id
    for some in batched(rows, WRITTEN_AT_ONCE, strict=False):
        session.add_all(some)
        await session.flush()


async def require_own(
    session: AsyncSession, thread: Thread, attachment_ids: Sequence[uuid.UUID]
) -> None:
    """Refuse files the thread's key did not bring, and hold those it did until the transaction
    ends: deleting one waits until the message that carries it is there to be taken from."""
    wanted = set(attachment_ids)
    if not wanted:
        return
    held = await session.scalars(
        select(Attachment.id)
        .where(
            Attachment.id.in_(wanted),
            Attachment.owner_user_id == thread.user_id,
            Attachment.kit_key_id == thread.kit_key_id,
        )
        .order_by(Attachment.id)
        .with_for_update(read=True, key_share=True)
    )
    if set(held) != wanted:
        raise errors.not_found()


async def refused(
    session: AsyncSession, thread: Thread, subscription: Subscription, *, started: bool
) -> errors.ErrorCode | None:
    """Why work in `thread` may not go on, or `None` where it may, which is always so in the app.

    Asked by whoever claims the work, because time passes between asking for it and that. Work of a
    key that was ended, or that may no longer know its owner when it was asked knowing them, stops
    wherever it is. A key that only ran out, or is paused with its plan, starts nothing new, and
    what had `started` finishes."""
    if thread.kit_key_id is None:
        return None
    key = await session.get_one(KitKey, thread.kit_key_id)
    status = status_of(key, entitled=entitlements_for(subscription).kit, now=datetime.now(UTC))
    if status is KitKeyStatus.REVOKED:
        return errors.ErrorCode.KIT_KEY_INVALID
    if thread.kit_knows_me and not key.knows_me:
        return errors.ErrorCode.PROVIDER_UNAVAILABLE
    if started or status is KitKeyStatus.ACTIVE:
        return None
    if status is KitKeyStatus.EXPIRED:
        return errors.ErrorCode.KIT_KEY_EXPIRED
    return errors.ErrorCode.KIT_KEY_PAUSED


def reader_of(thread: Thread | None, user: User, asked: str) -> User:
    """`user` as work in `thread` may know them: a `stranger` in a Kit thread whose key does not
    have **Knows me**, and themselves everywhere else. What a shared thread leaves out is decided
    where each thing is read, as it always was (§16.5.1). Work whose thread is gone is stopped by
    the row that names it, before anything is sent."""
    if thread is not None and thread.kit_key_id is not None and not thread.draws_on_its_owner:
        return stranger(user, asked)
    return user


__all__ = [
    "MAX_HISTORY_CHARACTERS",
    "MAX_HISTORY_MESSAGES",
    "HistoryMessage",
    "Linked",
    "Opening",
    "ask",
    "before",
    "earlier",
    "open_kit_thread",
    "reader_of",
    "refused",
    "require_own",
]
