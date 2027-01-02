"""The conversation context an agentic surface carries into its own call (§12.2, §13.2).

**Deep Research and Council are not chat turns, but they are often asked in a conversation.**
A student who has been discussing a topic and then asks for a deep research pass meant the
conversation to travel with the request; a report written against the bare question alone
loses what the last ten minutes established (founder, 2026-10-13).

**What this carries, and — more importantly — what it does not.** It is the thread's own active
path (`chat.service.active_path`), recent-first and bounded: the words already visible to everyone
who can read the thread. It is region C, and it carries no memory, name or residence. **In a
private thread it ends with who the work is for** (`inference.audience.brief`): what the person
does, and where, and, for a conversation filed under a course, what its university publishes of
that course (`course_lines`, as a chat turn there is told). A report on the same question should
differ for a student sitting the exam, the lecturer writing it and a researcher, and without this
only the chat could tell them apart. In a shared thread that is left out, because the answer is
read by the whole group and one member's role and university are private to them (§16.5.1). Nor
does it widen retrieval: the run's searches enforce the shared-thread rule themselves
(`SearchContext.shared`), and no personal upload is read that an ordinary shared turn would not
have read.

**Authorship is kept where it matters.** In a shared thread, a prior message is labelled with
its author — the name the group already sees them by (§16.5.1's conversation block) — so the
model reading `[from Nour]` does not attribute one participant's words to the asker. A private
thread carries no labels, exactly as an ordinary turn in it does not.

**The conversation's work record travels with it** (§8.6.1, §32.123). Where the thread keeps a
record of a piece of work, its block — objective, requirements, stages, decisions and what was set
aside — follows the recent messages, with guidance that the run serve the objective and the
requirements still open rather than repeat what was delivered. A run reads only the last
`agent_context_max_messages` of a conversation; the record is how the goal set forty messages
earlier still reaches it. It is made of the thread's own words, so it crosses none of the
boundaries above.

**Tenant and entitlement boundaries belong to the caller.** This reads a thread by id and
checks nothing itself: every caller has already proved the run's owner may read that thread
before it asks — Deep Research and Council both through `chat.service.postable`, since each
delivers its answer there — so what is returned is only ever what that owner may read. It is
read **once, at admission**, and kept with the run, so every call and every resumed attempt
sends exactly it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue
from eulen.accounts.models import Language, User
from eulen.chat import kit_threads, work
from eulen.chat.models import Message, Thread
from eulen.chat.service import active_path, author_of, wire_history
from eulen.inference import caller
from eulen.inference.audience import audience_of, brief, course_lines
from eulen.inference.wire import Message as WireMessage

UNNAMED_PARTICIPANT: Final = "a participant"
"""How a participant with no display name is labelled in a shared thread's context. The same
fallback the conversation block of a shared turn carries — never an internal id, which would
put a value the group has never seen in front of the model (§26.3)."""


async def conversation(
    session: AsyncSession,
    thread_id: uuid.UUID,
    *,
    user: User,
    limit: int,
) -> tuple[WireMessage, ...]:
    """The thread's most recent `limit` messages as region C, and its work record behind them where
    it keeps one, then who `user` is and the course it is about where the thread is private.

    Reads the thread's current active path (its present, not a fork's past) and returns the
    tail of it, already rendered as wire messages: user turns (labelled by author in a shared
    thread) and assistant turns, with deleted rows and empty answers dropped by
    `chat.service.wire_history`, exactly as an ordinary turn's history is. The current request is
    **not** part of this — the caller appends its own question after it.
    """
    thread = await session.get(Thread, thread_id)
    if thread is None:
        return ()
    path = await active_path(session, thread_id)
    window = path[-limit:]
    record = await work.for_agents(session, thread_id, path) if path else None
    trailing: tuple[WireMessage, ...] = (WireMessage.user(record),) if record is not None else ()
    if thread.shared_thread_id is None:
        told = brief(await audience_of(session, user), await _course(session, thread, user))
        if told is not None:
            trailing = (*trailing, WireMessage.user(told))
        # A private thread: one author's own words, no attribution to add (`wire_history`'s
        # own rule for a thread with one writer).
        return (*wire_history(window), *trailing)
    names = await _display_names(session, thread, window)

    def label(row: Message) -> str:
        return names.get(author_of(row, thread)) or UNNAMED_PARTICIPANT

    return (*wire_history(window, label=label), *trailing)


@dataclass(frozen=True, slots=True)
class Prepared:
    """What the Eulen Kit asks for (§16.7), read and sized before the transaction that admits it:
    a program's conversation can take seconds to count, and that transaction holds its key."""

    reader: User
    """The owner as the work may know them (`kit_keys.stranger`)."""

    context: tuple[WireMessage, ...]
    dial: str
    """The reasoning level: the one this request asked for, or the owner's."""

    room: Decimal
    """What the work needs under the ceiling, as `start` would have counted it."""


async def brought(
    session: AsyncSession,
    opening: kit_threads.Opening,
    *,
    reader: User,
    limit: int,
    material: str | None,
    instructions: str | None,
) -> tuple[WireMessage, ...]:
    """`conversation` for a request of the Eulen Kit, whose thread is not open yet: its last
    `limit` messages, who the owner is where its key may know them, then the words of the files it
    sent, which the conversation holds only by name, and last its own instructions
    (`inference.caller`), so they stand beside the question they are about."""
    window = (await kit_threads.before(session, opening))[-limit:]
    known = brief(await audience_of(session, reader), ()) if opening.key.knows_me else None
    return (
        *wire_history(window),
        *(WireMessage.user(text) for text in (known, material, caller.told(instructions)) if text),
    )


async def _course(session: AsyncSession, thread: Thread, user: User) -> tuple[str, ...]:
    """What a chat turn in `thread` is told of its course (`chat.turn.course_of`), or nothing."""
    if thread.course_id is None or not catalogue.open_to(user):
        return ()
    arabic = user.preferred_language is Language.AR
    course = await catalogue.context_of(session, thread.course_id, arabic=arabic)
    return course_lines(course, user.role, arabic=arabic) if course is not None else ()


async def _display_names(
    session: AsyncSession, thread: Thread, window: list[Message]
) -> dict[uuid.UUID, str]:
    """The display name of each author whose words appear in `window` (§16.5.1).

    One query for the whole window rather than one per message. A message written before the
    thread could be shared has a null author, which `author_of` resolves to the thread's
    creator, so the creator is always included."""
    authors = {author_of(row, thread) for row in window}
    found = await session.execute(
        select(User.id, User.display_name).where(User.id.in_(tuple(authors)))
    )
    return {user_id: name for user_id, name in found.all() if name is not None}


__all__ = ["UNNAMED_PARTICIPANT", "Prepared", "brought", "conversation"]
