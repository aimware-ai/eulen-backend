"""The conversations of the Eulen Kit (§16.7): opening one, continuing one, and who may answer as.

A Kit request is a chat turn, a Deep Research run or a Council session like any other, so it needs
a thread like any other. What is different about the thread is `threads.kit_key_id`: the app never
shows it, and `Thread.draws_on_its_owner` says whether its work may know whose key it is.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import errors
from eulen.accounts.kit_keys import KitKey, stranger
from eulen.accounts.models import User
from eulen.chat import attachment_context, service
from eulen.chat.models import Message, MessageRole, Thread


@dataclass(frozen=True, slots=True)
class HistoryMessage:
    """One earlier message a caller sent with its request."""

    role: MessageRole
    content: str
    attachment_ids: Sequence[uuid.UUID] = ()


async def open_kit_thread(
    session: AsyncSession,
    *,
    key: KitKey,
    history: Sequence[HistoryMessage] = (),
) -> Thread:
    """A new thread of `key`'s, holding the conversation the caller already had.

    `history` is every message before the one being asked, oldest first. The roles are kept as
    given, so two in a row from one side are two messages. A file in it must be the account's own:
    another's, or none at all, is `not_found` (§21.2). The caller commits.
    """
    thread = Thread(user_id=key.user_id, kit_key_id=key.id, kit_knows_me=key.knows_me)
    session.add(thread)
    await session.flush()
    parent: Message | None = None
    for said in history:
        parent = await service.append(
            session,
            thread,
            role=said.role,
            content=said.content,
            parent=parent,
            author=key.user_id,
        )
        carried = tuple(dict.fromkeys(said.attachment_ids))
        if carried and not await attachment_context.owned(session, key.user_id, carried):
            raise errors.not_found()
        if carried:
            await attachment_context.attach(session, parent.id, carried)
    await session.flush()
    return thread


async def thread_of(session: AsyncSession, thread_id: uuid.UUID, kit_key_id: uuid.UUID) -> Thread:
    """One thread of one key's, or `not_found`: the Kit's `service.thread_for`."""
    thread = await session.scalar(
        select(Thread).where(Thread.id == thread_id, Thread.kit_key_id == kit_key_id)
    )
    if thread is None:
        raise errors.not_found()
    return thread


async def continue_kit_thread(
    session: AsyncSession, *, key: KitKey, thread_id: uuid.UUID
) -> Thread:
    """`key`'s own thread, held, and set to what the key may know now; or `not_found`.

    **A thread that knew its owner is not continued by a key that no longer does.** What was said
    in it may already hold something personal, so turning the switch off closes it, and it is as
    absent to the caller as another key's.
    """
    await service.hold(session, thread_id)
    thread = await thread_of(session, thread_id, key.id)
    if thread.kit_knows_me and not key.knows_me:
        raise errors.not_found()
    thread.kit_knows_me = key.knows_me
    await session.flush()
    return thread


def reader_of(thread: Thread | None, user: User, asked: str) -> User:
    """`user` as work in `thread` may know them: a `stranger` in a Kit thread whose key does not
    have **Knows me**, and themselves everywhere else. What a shared thread leaves out is decided
    where each thing is read, as it always was (§16.5.1). Work whose thread is gone is stopped by
    the row that names it, before anything is sent."""
    if thread is not None and thread.kit_key_id is not None and not thread.draws_on_its_owner:
        return stranger(user, asked)
    return user


__all__ = [
    "HistoryMessage",
    "continue_kit_thread",
    "open_kit_thread",
    "reader_of",
    "thread_of",
]
