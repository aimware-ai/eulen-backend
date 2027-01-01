"""The message DAG: appending, forking, the active path, and soft delete (§7.1–§7.4).

**A thread is a DAG and the active view is one root-to-leaf path** (§7.1). Every operation
here is one of three things: extend the path, start a sibling beside an existing message,
or hide a message from it. Nothing rewrites a row, because §4.7.2's fork-on-edit means
the old text is still part of the conversation's history even when it is no longer part
of its present.

**The three actions of §7.3 are one mechanism seen from three angles**, and the table
there says so:

| Action | What happens here |
|---|---|
| Edit a past message | `append` under the edited message's *own* parent |
| Resend the latest | `append` under the same parent; the new subtree becomes active |
| Resend an earlier one | `append` — identical to an edit whose content did not change |
| Alternative response | `append` under the same parent, with sampling varied (§7.3) |

So a fork is not a function of its own: it is `append` given a parent that already has a
child, which is exactly what `chat/turn.py::prepare` does for all four rows. What differs
between them is which parent the caller passes, which is the client's decision rather
than the backend's.

**A shared thread is an ordinary thread with more than one participant** (§16.5, §32.55).
Nothing here models a second kind of conversation: `threads.shared_thread_id` names the
study group a thread is shared through, `messages.author_user_id` names who wrote each
message, and the participant lookups below decide who may reach a thread at which of
§16.5's three roles. **Appends to one thread are serialised** (`hold`), because two
participants sending at once would otherwise both read the same tip of the active path
and fork the conversation silently — a hazard a thread with one author could only hit by
racing themselves.

**The active path resolves by most-recent activity** (§7.1, §7.3). Where a parent has
several children, the live branch is the one holding the thread's newest message — that is
what makes an edit's subtree "become the active path" without a flag saying which branch is
current, what makes a reply sent on an older branch bring that branch back, and why the
client's "2 / 3" indicator is a count over siblings rather than a stored pointer. A reader
may view any other branch (`Tree.through`); viewing one changes nothing anyone else sees.

**Soft delete excludes a message from the client view *and* from context assembly**
(§7.4, §4.6). `active_path` filters deleted rows out, so the exclusion happens once, in
the function every reader goes through, rather than at each call site that might forget.
The row itself is retained indefinitely — there is no purge job anywhere in this backend.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import sqlalchemy as sa
from sqlalchemy import Select, and_, func, or_, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from eulen.accounts import errors
from eulen.chat import search, titles
from eulen.chat.agent_reads import ReportSource, agent_reads
from eulen.chat.attachments import Attachment, MessageAttachment
from eulen.chat.models import (
    AnswerFeedback,
    Generation,
    GenerationStatus,
    Message,
    MessageCitation,
    MessageRole,
    Thread,
    TurnRequest,
    TurnRequestStatus,
)
from eulen.inference import context as assembly
from eulen.inference.wire import Attachment as WireAttachment
from eulen.inference.wire import Message as WireMessage
from eulen.knowledge import citations as citation_rules
from eulen.knowledge.models import CorpusChunk, CorpusDocument, CorpusPageImage
from eulen.services import pagination

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Branch:
    """How many alternatives share this message's parent, which one this is, and its
    neighbours.

    What the client's "2 / 3" indicator and its arrows render from. §7.3 is explicit that the
    backend "does not model branch as a first-class entity beyond `parent_message_id` and
    `branch_root_id`", so this is computed on read rather than stored — a stored count is
    a count that can disagree with the rows.

    **Counted over the alternatives a reader can be shown**: a hidden message (§7.4) is never
    offered, because switching to it would show a branch whose first message is missing — the
    visible messages it had beneath it are offered in its place (`Tree`). Ordered oldest
    first, so position 1 is the original.
    """

    position: int
    total: int
    previous_id: uuid.UUID | None
    """The sibling one step older — what the "previous" arrow switches to — or null."""

    next_id: uuid.UUID | None
    """The sibling one step newer, or null."""


async def create_thread(
    session: AsyncSession, user_id: uuid.UUID, *, course_id: uuid.UUID | None = None
) -> Thread:
    """Open a thread. Untitled until its first turn names it (§7.1); filed under `course_id`, a
    catalogue course the caller has checked, where one is given."""
    thread = Thread(user_id=user_id, course_id=course_id)
    session.add(thread)
    await session.flush()
    return thread


async def create_named_thread(session: AsyncSession, user_id: uuid.UUID, name: str) -> Thread:
    """Open a thread on the student's behalf, already named (§7.1).

    For a surface that needs somewhere to put what it will write before the student has said
    anything in it — a standing task created without a thread (§14.1). `create_thread` opens it,
    as `POST /v1/threads` does; the name goes through the rule every title does (`titles.safe`)
    and is bounded as a generated title is (`titles.MAX_TITLE_LENGTH`), ending in an ellipsis
    where it was cut. It is recorded as Eulen's title, so a student may rename it and the
    automatic pass never renames it. A name with nothing visible leaves the thread untitled,
    which is honest, rather than named after nothing.
    """
    thread = await create_thread(session, user_id)
    title = titles.safe(name)
    if len(title) > titles.MAX_TITLE_LENGTH:
        title = title[: titles.MAX_TITLE_LENGTH - 1].rstrip() + "…"
    if title:
        await record_generated_title(session, thread, title)
    return thread


def in_app() -> ColumnElement[bool]:
    """A thread the app may show: any but one opened through an Eulen Kit key (§16.7).

    Every query here that finds threads by their owner carries it, and so does every other
    package's. `chat.kit_threads` is the one way to a thread it leaves out."""
    return Thread.kit_key_id.is_(None)


async def thread_for(
    session: AsyncSession, thread_id: uuid.UUID, user_id: uuid.UUID
) -> Thread | None:
    """One thread, scoped to its creator.

    The tenant filter is in the query rather than in a check after it, because §32.21 puts
    the security boundary in application code and a filter that runs is stronger than a
    comparison somebody has to remember to write.

    What only a thread's creator may do goes through this — renaming, archiving, sharing,
    and pointing a scheduled task at it. What any participant may do goes through
    `thread_for_participant` below.
    """
    found = await session.execute(
        select(Thread).where(Thread.id == thread_id, Thread.user_id == user_id, in_app())
    )
    return found.scalars().first()


READER: Final = "reader"
CONTRIBUTOR: Final = "contributor"
OWNER: Final = "owner"

_ROLE_RANK: Final[dict[str, int]] = {READER: 0, CONTRIBUTOR: 1, OWNER: 2}
"""§16.5's three study-group permissions, ordered by what each may do.

Plain strings rather than `eulen.agent`'s own enum: §1 makes the functional-area
dependency graph one-way, and agent (Phase 10) depends on chat (Phase 6), never the
reverse. `study_group_members.role` is a native Postgres enum storing exactly these
three values (`eulen/agent/models.py`), so the query casts it to text and compares strings
with strings — without an import that would invert the graph. The cast is not optional:
Postgres has no `=` between an enum and the `VARCHAR` a bound string arrives as, so the
uncast comparison failed on every call.
"""

_MEMBERS = sa.table(
    "study_group_members",
    sa.column("group_id", postgresql.UUID(as_uuid=True)),
    sa.column("user_id", postgresql.UUID(as_uuid=True)),
    sa.column("role", sa.Text()),
)
"""`study_group_members`, read **by table name**.

The same reason `message_citations.chunk_id` references `corpus_chunks` by name rather
than by import (§1): the row the participant lookups read belongs to `eulen.agent`, which
chat must not import without inverting the one-way dependency the functional areas are
grouped by. "No package writes another's tables directly" (§4.2) is a rule about writes;
these are reads, through a name rather than a foreign model.
"""


def _participant(statement: Select[Any], user_id: uuid.UUID, min_role: str) -> Select[Any]:
    """Narrow `statement` (which selects from `threads`) to threads `user_id` may reach at
    `min_role` or above.

    The thread's own creator always satisfies every role — §16.5's owner already has every
    permission a lesser role does — so an absent membership row never locks a creator out
    of their own thread. Anyone else reaches it only through a membership row in the group
    the thread is shared into, so a private thread (`shared_thread_id` null) joins nothing
    and admits its creator alone.
    """
    admitted = tuple(role for role, rank in _ROLE_RANK.items() if rank >= _ROLE_RANK[min_role])
    return statement.outerjoin(
        _MEMBERS,
        sa.and_(
            _MEMBERS.c.group_id == Thread.shared_thread_id,
            _MEMBERS.c.user_id == user_id,
        ),
    ).where(
        sa.or_(
            Thread.user_id == user_id,
            sa.cast(_MEMBERS.c.role, sa.Text()).in_(admitted),
        ),
        in_app(),
    )


async def thread_for_participant(
    session: AsyncSession, thread_id: uuid.UUID, user_id: uuid.UUID, *, min_role: str = READER
) -> Thread | None:
    """A thread its creator may always reach, or a shared one a group member may reach at
    `min_role` or above (§16.5, §32.55).

    Every thread-scoped route a participant may use resolves its thread here: reading at
    `reader`, sending a turn or starting Deep Research at `contributor`, and moderating at
    `owner`. A private thread answers exactly as `thread_for` does.

    **This checks group membership only, not the acting participant's current
    entitlement.** §32.58 makes dormancy computed rather than materialised — a member who
    has since dropped to Idle keeps their `study_group_members` row exactly as it was — so
    a suspended participant is never represented as a stored status here. The routes
    additionally check `principal.entitlements` before admitting the action, the same live
    check every other dormant capability in this backend is gated by.
    """
    found = await session.execute(
        _participant(select(Thread).where(Thread.id == thread_id), user_id, min_role)
    )
    return found.scalars().first()


async def message_for_participant(
    session: AsyncSession, message_id: uuid.UUID, user_id: uuid.UUID, *, min_role: str = READER
) -> tuple[Message, Thread] | None:
    """One message and its thread, where `user_id` may reach the thread at `min_role`.

    Returns both because every caller needs both: the message to act on and the thread to
    prove the caller may. One query rather than two reads, so there is no window in which
    the access answered is not the access acted on. Whether the caller may act on *this
    message* — only its author edits it, for one — is the route's question, answered from
    `author_of`.
    """
    found = await session.execute(
        _participant(
            select(Message, Thread)
            .join(Thread, Thread.id == Message.thread_id)
            .where(Message.id == message_id),
            user_id,
            min_role,
        )
    )
    row = found.first()
    if row is None:
        return None
    return row[0], row[1]


def _admits(thread: Thread, user_id: uuid.UUID, *, entitled: bool, acting: bool) -> bool:
    """Whether a participant's **current** plan lets them into this thread (§16.5, §19.5).

    `entitled` is the caller's live `study_group_membership`. A private thread needs none
    of it. A shared thread does, from everyone — including its creator, whenever they
    `act` in it, because posting where a whole group reads is group participation, and a
    participant who has dropped to Idle is suspended from the group until they return
    (§16.5, computed rather than stored per §32.58). The one thing that never needs it is
    a creator *reading* their own thread: nothing they wrote becomes unreadable to them.
    """
    if thread.shared_thread_id is None:
        return True
    if thread.user_id == user_id and not acting:
        return True
    return entitled


async def readable(
    session: AsyncSession, thread_id: uuid.UUID, user_id: uuid.UUID, *, entitled: bool
) -> Thread:
    """The thread, if this participant may read it right now; otherwise the typed refusal.

    `not_found` where they are no participant at all (§21.2 — the thread does not exist to
    them), and `not_entitled` where they are one whose plan no longer admits them, because
    that thread visibly exists to them and the remedy is theirs to take (§16.5).
    """
    thread = await thread_for_participant(session, thread_id, user_id)
    if thread is None:
        raise errors.not_found()
    if not _admits(thread, user_id, entitled=entitled, acting=False):
        raise errors.not_entitled()
    return thread


async def readable_messages(
    session: AsyncSession, message_ids: Sequence[uuid.UUID], user_id: uuid.UUID, *, entitled: bool
) -> dict[uuid.UUID, tuple[Message, Thread]]:
    """The messages among `message_ids` whose thread this participant may read right now, each
    with its thread — `readable`'s rule, for many messages in one query, answering by absence
    rather than by refusal.

    A hidden message (§7.4) is returned like any other: whether its thread may be read and
    whether its words are shown are two questions, and the second is the caller's.
    """
    if not message_ids:
        return {}
    found = await session.execute(
        _participant(
            select(Message, Thread)
            .join(Thread, Thread.id == Message.thread_id)
            .where(Message.id.in_(message_ids)),
            user_id,
            READER,
        )
    )
    return {
        message.id: (message, thread)
        for message, thread in found.tuples().all()
        if _admits(thread, user_id, entitled=entitled, acting=False)
    }


async def openable_threads(
    session: AsyncSession, message_ids: Collection[uuid.UUID], user_id: uuid.UUID, *, entitled: bool
) -> dict[uuid.UUID, uuid.UUID]:
    """The thread each of `message_ids` may be opened at by this participant right now,
    keyed by message — one query however many are asked about, answering by absence.

    What a pointer to a message needs: `readable`'s rule for the thread (participant, and
    admitted by the current plan), and a message that is still shown. **A hidden message
    (§7.4) is absent**, because the thread would open without it — a pointer to something the
    student deleted leads nowhere; restoring the message brings it back. **An archived thread
    is not absent**: archiving hides a thread from the list and keeps it readable by id
    (`DELETE /v1/threads/{id}`), so it still opens. Only the ids are read, never a message's
    words.
    """
    if not message_ids:
        return {}
    found = await session.execute(
        _participant(
            select(Message.id, Thread)
            .join(Thread, Thread.id == Message.thread_id)
            .where(Message.id.in_(message_ids), Message.deleted_at.is_(None)),
            user_id,
            READER,
        )
    )
    return {
        message_id: thread.id
        for message_id, thread in found.tuples().all()
        if _admits(thread, user_id, entitled=entitled, acting=False)
    }


async def postable(
    session: AsyncSession, thread_id: uuid.UUID, user_id: uuid.UUID, *, entitled: bool
) -> Thread:
    """The thread, if this participant may post in it right now; otherwise the typed refusal.

    Posting is a turn, an edit, an alternative answer, or a Deep Research run. The creator
    and any `contributor` or `owner` of the thread's group may (§16.5). Three refusals, each
    telling the participant the truth they need: `not_found` for someone who cannot read
    the thread at all, `read_only` for a `reader`, and `not_entitled` for anyone whose plan
    no longer admits them.
    """
    thread = await thread_for_participant(session, thread_id, user_id, min_role=CONTRIBUTOR)
    if thread is None:
        if await thread_for_participant(session, thread_id, user_id) is None:
            raise errors.not_found()
        raise errors.read_only()
    if not _admits(thread, user_id, entitled=entitled, acting=True):
        raise errors.not_entitled()
    return thread


def author_of(message: Message, thread: Thread) -> uuid.UUID:
    """Who wrote `message` (§16.5).

    The one place `messages.author_user_id`'s null is read: a row written before a thread
    could be shared was necessarily written by, or for, the thread's creator.
    """
    return message.author_user_id if message.author_user_id is not None else thread.user_id


async def hold(session: AsyncSession, thread_id: uuid.UUID) -> None:
    """Lock the thread's row until this transaction ends, serialising appends to it.

    Every writer that extends a thread takes this before reading where to append, so the
    read and the write are one decision. Without it, two participants of a shared thread
    sending at once both read the same tip and each appends beneath it — a silent fork
    that hides one of the two turns on a branch (§7.3) nobody asked for.
    """
    await session.execute(select(Thread.id).where(Thread.id == thread_id).with_for_update())


def tip(path: Sequence[Message]) -> Message | None:
    """Where a new turn attaches: the last message on the active path, or `None`."""
    return path[-1] if path else None


async def extend(
    session: AsyncSession,
    thread: Thread,
    *,
    role: MessageRole,
    content: str,
    author: uuid.UUID,
) -> Message:
    """Append at the tip of the active path, under the thread's lock.

    For a message that continues the conversation rather than answering a particular
    message — a Deep Research report or a task's result arriving in the thread it was
    started from. Appending at the tip is what "the thread's next message" means; a
    message with no parent would instead be a second root, and because the newest root
    wins the active path (§7.3), it would hide the whole conversation behind a branch.
    """
    await hold(session, thread.id)
    parent = tip(await active_path(session, thread.id))
    return await append(session, thread, role=role, content=content, parent=parent, author=author)


def question_title(question: str) -> str | None:
    """A thread titled with the question that opened it — a Deep Research run's or a Council
    session's, where the work lands in a thread of its own (`deliver`, `agent.council`): one
    line (`titles.safe`), cut to `titles.MAX_TITLE_LENGTH` with an ellipsis, or `None` where
    nothing is left."""
    line = titles.safe(question)
    if len(line) > titles.MAX_TITLE_LENGTH:
        line = f"{line[: titles.MAX_TITLE_LENGTH - 1]}…"
    return line or None


async def deliver(
    session: AsyncSession,
    thread_id: uuid.UUID,
    *,
    author: uuid.UUID,
    content: str,
    title: str | None,
    private: bool = False,
    skills: Sequence[str] = (),
) -> Message:
    """Deliver work a student paid for into the thread they asked for it in — or, where
    they can no longer reach that thread, into their own copy of it (§16.5.1).

    `skills` are the identifiers of the skills the work followed, recorded on the message as
    a chat answer records its own (§15.6).

    **Paid work belongs to the payer.** A Deep Research run takes minutes, and in that
    time its student may have left the group, been removed from it, or seen the thread
    unshared. Their access ending is not a reason for the report to land where they can no
    longer read it, and not a reason for it to land in front of a group they are no longer
    part of either. It goes to the snapshot their departure left them; where none exists —
    a departure that raced the run's start — to a new private thread of their own, empty
    but for the report, because a copy made now would include what the group said after
    they left. Where it goes is decided under the thread's lock, which a departure takes too, so
    a report finishing while its payer leaves is never left behind them.

    **`private` forces that private destination even though the author can still read the
    thread.** A run that began before its thread was shared may have read the student's own
    uploads, which a shared thread would not; landing its result in the now-shared thread
    would put that private material in front of the group (`RunCheckpoint.read_private`,
    `eulen.agent.deep_research`). The same applies to a standing task whose output derives
    from the student's own material (`eulen.agent.tasks`).
    """
    await hold(session, thread_id)
    thread = None if private else await thread_for_participant(session, thread_id, author)
    if thread is None:
        # Asked for through the Eulen Kit, in a thread of the key's owner that nobody else can
        # ever reach, so there is nowhere else for it to go.
        thread = await session.scalar(
            select(Thread).where(
                Thread.id == thread_id, Thread.user_id == author, Thread.kit_key_id.is_not(None)
            )
        )
    if thread is None:
        thread = await _latest_snapshot(session, thread_id, author)
    if thread is None:
        thread = Thread(
            user_id=author,
            title=question_title(title) if title is not None else None,
            snapshot_of_thread_id=thread_id,
            snapshot_at=datetime.now(UTC),
        )
        session.add(thread)
        await session.flush()
    message = await extend(
        session, thread, role=MessageRole.ASSISTANT, content=content, author=author
    )
    if skills:
        message.skills = list(skills)
        await session.flush()
    return message


async def _latest_snapshot(
    session: AsyncSession, thread_id: uuid.UUID, user_id: uuid.UUID
) -> Thread | None:
    """`user_id`'s newest copy of a thread that is still theirs alone — one they have since
    shared with another group is not."""
    found = await session.execute(
        select(Thread)
        .where(
            Thread.snapshot_of_thread_id == thread_id,
            Thread.user_id == user_id,
            Thread.shared_thread_id.is_(None),
        )
        .order_by(Thread.snapshot_at.desc())
        .limit(1)
    )
    return found.scalars().first()


async def participants(session: AsyncSession, thread: Thread) -> set[uuid.UUID]:
    """Who has taken part in a thread: written in it, or has a turn running in it now.

    What decides who a departure snapshot is made for (§16.5.1). Reading a thread is not
    taking part in it — a group's readers are not handed a copy of every conversation
    they could once see — while anything a student wrote, or is paying for right now, is
    theirs to keep.
    """
    authors = await session.execute(
        select(func.coalesce(Message.author_user_id, thread.user_id))
        .where(Message.thread_id == thread.id, Message.deleted_at.is_(None))
        .distinct()
    )
    running = await session.execute(
        select(TurnRequest.author_user_id).where(
            TurnRequest.thread_id == thread.id, TurnRequest.status == TurnRequestStatus.RUNNING
        )
    )
    return set(authors.scalars().all()) | set(running.scalars().all())


async def snapshot(
    session: AsyncSession, thread: Thread, member: uuid.UUID, at: datetime
) -> Thread:
    """`member`'s private copy of a shared thread, exact to the instant `at` (§16.5.1).

    **Exactly what they could see, and nothing they could not.** Every message visible at
    that instant is copied with its author, its words, its skills and its verified sources. A
    message hidden by then keeps its place and nothing else — copied without its words, and hidden
    in the copy too — so the conversation has the same shape, the same branches and the
    same active path as the original, without a hidden word leaving it. Another
    participant's answer still being written is kept the same way, hidden as of `at`: its
    words postdate the departure. `member`'s own is copied empty and completed when it
    finishes (`complete_copies`), because it is their paid work. A reasoning trace is
    copied only on `member`'s own messages: it is shown to its author alone (§16.5.1), and
    a copy must not show more than the original did. `member`'s own ratings of the answers
    they could see are copied onto those answers' copies (§7.10); nobody else's are.

    Timestamps are the originals', which is what keeps branch order — the newest sibling
    is the active one (§7.3) — the same in the copy as it was in the thread. Rows are
    written shallowest first, so every parent exists before its children.

    The caller holds the thread's lock, so the copy is of one consistent state.
    """
    rows = list(
        (
            await session.execute(
                select(Message)
                .where(Message.thread_id == thread.id)
                .order_by(Message.sequence, Message.created_at, Message.id)
            )
        )
        .scalars()
        .all()
    )
    in_flight = set(
        (
            await session.execute(
                select(Generation.message_id).where(
                    Generation.message_id.in_([row.id for row in rows]),
                    Generation.status.in_((GenerationStatus.QUEUED, GenerationStatus.STREAMING)),
                )
            )
        )
        .scalars()
        .all()
    )

    copy = Thread(
        user_id=member,
        title=thread.title,
        title_generated=thread.title_generated,
        snapshot_of_thread_id=thread.id,
        snapshot_at=at,
        # The conversation was last active when its newest message was written, not when the
        # copy was taken: the copy sits in `member`'s list where the conversation was.
        last_activity_at=max((row.created_at for row in rows), default=at),
    )
    session.add(copy)
    await session.flush()

    new_ids = {row.id: uuid.uuid4() for row in rows}
    shown: list[uuid.UUID] = []
    for row in rows:
        author = author_of(row, thread)
        hidden_at = row.deleted_at or (at if row.id in in_flight and author != member else None)
        if hidden_at is None:
            shown.append(row.id)
        worded = hidden_at is None and row.id not in in_flight
        session.add(
            Message(
                id=new_ids[row.id],
                thread_id=copy.id,
                parent_message_id=new_ids[row.parent_message_id]
                if row.parent_message_id is not None
                else None,
                role=row.role,
                author_user_id=author,
                content=row.content if worded else "",
                # The skills travel with the words (§15.6): what a copied request is re-asked
                # with on an edit or a regeneration, and what a copied answer says it followed.
                # A message copied without its words carries none either.
                skills=list(row.skills) if worded else [],
                # The questions beneath an answer travel with its words too (§7.11).
                follow_ups=list(row.follow_ups) if worded else [],
                reasoning_content=row.reasoning_content
                if hidden_at is None and author == member
                else None,
                sequence=row.sequence,
                branch_root_id=new_ids.get(row.branch_root_id, new_ids[row.id]),
                detected_language=row.detected_language,
                copied_from_message_id=row.id,
                created_at=row.created_at,
                deleted_at=hidden_at,
            )
        )
    await session.flush()

    # An answer's sources are recorded before its words are (`turn`), so one still being written
    # may have them already: `complete_copies` brings both, once.
    cited = await session.execute(
        select(MessageCitation).where(MessageCitation.message_id.in_(set(shown) - in_flight))
    )
    for citation in cited.scalars().all():
        session.add(_copied_citation(citation, new_ids[citation.message_id]))
    # `member`'s own files stay on their own messages, referenced and never copied (§4.3), so
    # the copy is read to the model with them and an edit there still carries them (§7.3).
    # Another participant's file is theirs: the copy shows what it was called (the read's
    # `copied_from_message_id`), but its text never enters `member`'s private thread.
    own = [row.id for row in rows if row.id in shown and author_of(row, thread) == member]
    carried = await session.execute(
        select(MessageAttachment).where(MessageAttachment.message_id.in_(own))
    )
    for attached in carried.scalars().all():
        session.add(
            MessageAttachment(
                message_id=new_ids[attached.message_id], attachment_id=attached.attachment_id
            )
        )
    # `member`'s own ratings of the answers they could see go with them (§7.10): their copy shows
    # what they said of each answer, as the thread did. Nobody else's rating is theirs to carry.
    rated = await session.execute(
        select(AnswerFeedback).where(
            AnswerFeedback.user_id == member, AnswerFeedback.message_id.in_(shown)
        )
    )
    for feedback in rated.scalars().all():
        session.add(
            AnswerFeedback(
                message_id=new_ids[feedback.message_id],
                user_id=member,
                rating=feedback.rating,
                reasons=list(feedback.reasons),
                note=feedback.note,
                created_at=feedback.created_at,
                updated_at=feedback.updated_at,
            )
        )
    await session.flush()
    return copy


def _copied_citation(citation: MessageCitation, message_id: uuid.UUID) -> MessageCitation:
    """A copy's citation carries its original's `ordinal`: the copy is of the *same answer*,
    so its sources are in the same order the student who wrote it saw them in."""
    return MessageCitation(
        message_id=message_id,
        chunk_id=citation.chunk_id,
        quote=citation.quote,
        char_start=citation.char_start,
        char_end=citation.char_end,
        page=citation.page,
        verified=citation.verified,
        ordinal=citation.ordinal,
    )


def record_citations(
    session: AsyncSession, message_id: uuid.UUID, checked: Sequence[citation_rules.Citation]
) -> None:
    """Add a row for every span checked for `message_id`, verified or not (§10.12, §25.3).

    `ordinal` is the span's position in `checked`, the order the answer reads its sources
    back in. A span that cited a number in no passage has no chunk to reference, so it gets
    no row and spends no ordinal — its failure is counted in the verification's log line,
    and a row with a null chunk is one nothing could render or verify later.
    """
    written = [citation for citation in checked if citation.chunk_id is not None]
    for ordinal, citation in enumerate(written):
        session.add(
            MessageCitation(
                message_id=message_id,
                chunk_id=citation.chunk_id,
                quote=citation.quote,
                char_start=citation.char_start,
                char_end=citation.char_end,
                page=citation.page,
                verified=citation.verified,
                ordinal=ordinal,
            )
        )


async def complete_copies(session: AsyncSession, message: Message) -> None:
    """Finish a departed participant's copy of their own answer as the original finishes
    (§16.5.1): its words, its skills, its reasoning and its sources — or, for an answer that never
    came and was hidden for it, hidden the same way. An answer that did come stays theirs, even
    where someone still in the group has hidden the original.

    Only a copy still shown is touched. The placeholder a snapshot keeps for another
    participant's answer in flight is hidden for good: those words postdate its owner's
    departure and never reach their copy."""
    copies = list(
        (
            await session.execute(
                select(Message).where(
                    Message.copied_from_message_id == message.id, Message.deleted_at.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )
    if not copies:
        return
    cited = list(
        (
            await session.execute(
                select(MessageCitation).where(MessageCitation.message_id == message.id)
            )
        )
        .scalars()
        .all()
    )
    for copy in copies:
        copy.content = message.content
        copy.skills = list(message.skills)
        copy.follow_ups = list(message.follow_ups)
        copy.reasoning_content = message.reasoning_content
        if not message.content:
            copy.deleted_at = message.deleted_at
        for citation in cited:
            session.add(_copied_citation(citation, copy.id))
    await session.flush()


async def hide_unanswered(session: AsyncSession, message_id: uuid.UUID, at: datetime) -> None:
    """Hide an answer whose turn ended before a word of it was kept, here and in a departed
    member's copy (§16.5.1): shown, it would read as an answer that said nothing. One that has
    words is left as it is."""
    message = await session.get(Message, message_id)
    if message is not None and not message.content:
        await soft_delete(session, message, at)
        await complete_copies(session, message)


async def record_follow_ups(
    session: AsyncSession, message_id: uuid.UUID, questions: Sequence[str]
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Store an answer's follow-up questions on it and on every copy of it still shown (§7.11).

    A departed member's copy of the answer is the same answer (§16.5.1), so it carries the same
    questions; one hidden in the copy — another participant's answer that was still being written
    when they left — gets none, as it got no words. Returns each `(thread_id, message_id)` written,
    the original first, for the activity streams to be told.
    """
    rows = list(
        (
            await session.execute(
                select(Message).where(
                    or_(
                        Message.id == message_id,
                        and_(
                            Message.copied_from_message_id == message_id,
                            Message.deleted_at.is_(None),
                        ),
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    rows.sort(key=lambda row: row.id != message_id)
    for row in rows:
        row.follow_ups = list(questions)
    await session.flush()
    return [(row.thread_id, row.id) for row in rows]


def origin(message: Message) -> uuid.UUID:
    """The message a copy was made from, or the message itself — what identifies a copied
    Deep Research report as the report it is (§16.4)."""
    return message.copied_from_message_id or message.id


async def reports_among(
    session: AsyncSession, messages: Sequence[Message]
) -> dict[uuid.UUID, ReportSource]:
    """Which of these messages are reports, by message id (§16.4).

    **The one rule for what a report is**: an answer — never a student's message — that a Deep
    Research run wrote, a Council session delivered or an agent task's run posted, or a copy of
    one (`origin`). The export
    accepts exactly these (`workspace.exports.report`) and a thread's read marks exactly these
    (`MessageResponse.report`), so a client never offers an export the server would refuse. One
    batch through `agent_reads()` (B6) for the whole list, so a long thread is not a query per
    message.
    """
    answers = [message for message in messages if message.role is MessageRole.ASSISTANT]
    if not answers:
        return {}
    found = await agent_reads().reports(session, origins={origin(answer) for answer in answers})
    return {answer.id: found[origin(answer)] for answer in answers if origin(answer) in found}


async def share(session: AsyncSession, thread: Thread, group_id: uuid.UUID) -> Thread:
    """Share `thread` through a study group (§16.5).

    The caller has already decided the thread may be shared — `eulen/agent` owns what a
    group is and who may share into one. This package owns the column, so this is where it
    is written (§4.2).
    """
    thread.shared_thread_id = group_id
    await session.flush()
    return thread


async def unshare(session: AsyncSession, thread: Thread) -> Thread:
    """Make a shared thread private again. Idempotent."""
    thread.shared_thread_id = None
    await session.flush()
    return thread


async def unshare_group(
    session: AsyncSession, group_id: uuid.UUID, *, created_by: uuid.UUID | None = None
) -> None:
    """Unshare every thread shared through `group_id`, or only those `created_by` made.

    The whole group when it is deleted; one participant's threads when they leave or are
    removed, because a thread its creator can still post in would otherwise keep a removed
    member speaking to the group.
    """
    statement = (
        sa.update(Thread).where(Thread.shared_thread_id == group_id).values(shared_thread_id=None)
    )
    if created_by is not None:
        statement = statement.where(Thread.user_id == created_by)
    await session.execute(statement)
    await session.flush()


async def shared_threads(
    session: AsyncSession,
    group_id: uuid.UUID,
    *,
    limit: int,
    after: pagination.Cursor | None = None,
) -> list[Thread]:
    """A page of the threads shared through a group, newest first (§16.5, §26.3): a keyset on
    `(created_at, id)`, for the reasons `threads_for` gives."""
    found = await session.execute(
        select(Thread)
        .where(
            Thread.shared_thread_id == group_id,
            *pagination.after(Thread.created_at, Thread.id, after),
        )
        .order_by(Thread.created_at.desc(), Thread.id.desc())
        .limit(limit)
    )
    return list(found.scalars().all())


async def append(
    session: AsyncSession,
    thread: Thread,
    *,
    role: MessageRole,
    content: str,
    parent: Message | None,
    author: uuid.UUID,
    reasoning_content: str | None = None,
) -> Message:
    """Add a message as a child of `parent`, extending the active path (§7.1).

    `sequence` is depth from the root, so two siblings share a number — which is what
    makes them alternatives rather than an ordering (see `Message.sequence`).

    `author` is required rather than defaulted to the thread's creator, so that no writer
    can record a shared thread's message as somebody else's by omission (§16.5).
    """
    identifier = uuid.uuid4()
    message = Message(
        id=identifier,
        thread_id=thread.id,
        parent_message_id=parent.id if parent is not None else None,
        role=role,
        author_user_id=author,
        content=content,
        reasoning_content=reasoning_content,
        sequence=(parent.sequence + 1) if parent is not None else 0,
        branch_root_id=await _branch_root(session, parent, identifier),
    )
    session.add(message)
    await session.flush()
    # A message is the thread's activity (`Thread.last_activity_at`): never moved backwards, so
    # a transaction that began earlier and commits later cannot sink a thread below a newer one.
    await session.execute(
        sa.update(Thread)
        .where(Thread.id == thread.id)
        .values(last_activity_at=func.greatest(Thread.last_activity_at, func.now()))
        .execution_options(synchronize_session="fetch")
    )
    return message


async def _branch_root(
    session: AsyncSession, parent: Message | None, identifier: uuid.UUID
) -> uuid.UUID:
    """Which branch this new message belongs to (§4.2's `branch_root_id`, §7.3).

    A message that is the **first** child of its parent continues the branch its parent
    was on, so it inherits that root. A message added beside an existing sibling — an
    edit, a resend, an alternative — **starts a branch of its own**, and its root is
    itself.

    That is what makes the column answer "which branch is this" as a single read rather
    than a walk: everything descended from one fork carries the fork's id, so the client
    can group a subtree without the backend modelling a branch as an entity (§7.3).
    """
    if parent is None:
        # A thread's root starts the only branch there is, and a second root — which a
        # fork of the first message produces — starts another. Either way it is its own.
        return identifier
    siblings = await session.execute(select(Message).where(Message.parent_message_id == parent.id))
    if siblings.scalars().first() is not None:
        return identifier
    return parent.branch_root_id


class Tree:
    """One thread's messages, read once, and every walk §7.1's view and §7.3's branches take.

    **One query loads the thread and every walk happens in memory**, because a recursive CTE
    would be a second place the branch rule lives — and because the thread read needs a path
    *and* every message's siblings, which per-message queries would turn into a round trip per
    message on the most-read endpoint in the product.

    **At a fork, the branch taken is the one holding the most recent message** (§7.3). An
    edit, a resend or an alternative is the newest message there is, so its subtree wins — the
    rule §7.3 states for them. A reply sent while viewing an older branch is newer still, so
    that branch becomes the thread's present again: the conversation continues where the
    student continued it. Siblings whose subtrees are equally recent fall back to the newest
    sibling.

    **A hidden message is spliced out of the tree, and its visible children take its place**
    (§7.4; founder decision, 2026-12-05). Every walk and every count runs over the *visible*
    tree, in which a visible message's parent is its nearest visible ancestor. So at a fork a
    deleted sibling is passed over — an older visible branch beside it keeps its arrows instead
    of becoming unreachable behind a message nobody can see — while nothing visible is lost:
    whatever a hidden message had beneath it is still in the thread, an alternative at the fork
    the hidden message stood at. A student who deleted one message in the middle of a
    conversation still has the rest of it, exactly where it was. A hidden message's own
    instant does not count as activity: what nobody can see does not decide what everyone sees.
    """

    def __init__(self, rows: Sequence[Message]) -> None:
        by_id = {row.id: row for row in rows}
        visible = [row for row in rows if row.deleted_at is None]
        self._by_id = {row.id: row for row in visible}
        self._parent: dict[uuid.UUID, uuid.UUID | None] = {}
        for row in visible:
            parent = row.parent_message_id
            while parent is not None and (above := by_id.get(parent)) is not None:
                if above.deleted_at is None:
                    break
                parent = above.parent_message_id
            self._parent[row.id] = parent
        # Oldest first within each fork, as `rows` are.
        self._children: dict[uuid.UUID | None, list[Message]] = {}
        for row in visible:
            self._children.setdefault(self._parent[row.id], []).append(row)
        # Newest instant anywhere beneath each message. `sequence` is depth (§7.1) and a visible
        # parent is always shallower than its child, so deepest-first visits every child before
        # its parent.
        self._latest = {row.id: row.created_at for row in visible}
        for row in sorted(visible, key=lambda row: row.sequence, reverse=True):
            parent = self._parent[row.id]
            if parent is not None:
                self._latest[parent] = max(self._latest[parent], self._latest[row.id])

    def active(self) -> list[Message]:
        """The thread's present: root to leaf along the most recent activity."""
        return self._descend(None)

    def through(self, message_id: uuid.UUID) -> list[Message] | None:
        """The branch a reader chose: root → `message_id` → its most recent descendants.

        `None` where the message is not in this thread or is hidden — a reader is never shown
        a path to something §7.4 removed from their view.
        """
        named = self._by_id.get(message_id)
        if named is None:
            return None
        ancestry: list[Message] = []
        cursor: uuid.UUID | None = named.id
        while cursor is not None:
            ancestry.append(self._by_id[cursor])
            cursor = self._parent[cursor]
        ancestry.reverse()
        return ancestry + self._descend(named.id)

    def branch(self, message: Message) -> Branch:
        """Where `message` — a visible message of this thread — sits among the alternatives at
        its fork (§7.3)."""
        siblings = self._children[self._parent[message.id]]
        index = [sibling.id for sibling in siblings].index(message.id)
        return Branch(
            position=index + 1,
            total=len(siblings),
            previous_id=siblings[index - 1].id if index > 0 else None,
            next_id=siblings[index + 1].id if index + 1 < len(siblings) else None,
        )

    def _descend(self, start: uuid.UUID | None) -> list[Message]:
        chain: list[Message] = []
        cursor = start
        while options := self._children.get(cursor):
            _, chosen = max(
                enumerate(options), key=lambda option: (self._latest[option[1].id], option[0])
            )
            chain.append(chosen)
            cursor = chosen.id
        return chain


async def tree_of(session: AsyncSession, thread_id: uuid.UUID) -> Tree:
    """Every message of one thread, oldest first, as a `Tree`."""
    found = await session.execute(
        select(Message).where(Message.thread_id == thread_id).order_by(Message.created_at)
    )
    return Tree(list(found.scalars().all()))


async def active_path(session: AsyncSession, thread_id: uuid.UUID) -> list[Message]:
    """The thread's current view: one root-to-leaf path, deleted messages excluded (§7.1).

    What context assembly and every other reader of "the conversation" go through, so §7.4's
    exclusion happens here once rather than at each call site that might forget.
    """
    return (await tree_of(session, thread_id)).active()


async def branch_tip(
    session: AsyncSession, thread_id: uuid.UUID, through: uuid.UUID | None
) -> Message | None:
    """Where a new turn attaches: the last visible message of the active path, or — where the
    student continued another branch — of root → `through` → its newest descendants.

    Read under the thread's lock when the turn starts, never when it was submitted, so two
    messages queued on one branch extend it one after the other instead of forking it. The
    caller has already established, under the same lock, that `through` is a visible message
    of this thread; a turn attached anywhere else would be a fork nobody asked for, so that
    precondition failing is an error rather than a fallback.
    """
    tree = await tree_of(session, thread_id)
    path = tree.active() if through is None else tree.through(through)
    if path is None:
        raise LookupError("A turn was started on a branch that is not visible in its thread.")
    return tip(path)


def wire_history(
    path: Sequence[Message],
    *,
    label: Callable[[Message], str] | None = None,
    attachments: Mapping[uuid.UUID, tuple[WireAttachment, ...]] | None = None,
) -> tuple[WireMessage, ...]:
    """The active path as wire messages — §8.2's region C.

    `system_note` rows are dropped rather than translated: they are Eulen's own
    interjections to the student (§5.6), not turns the model produced or was given, and
    §9.3's wire vocabulary has no role for one. Assistant rows carry their
    `reasoning_content` back, which is §9.3's round-trip rule met from storage.

    **An assistant row with no content is dropped too.** It is an answer that never came —
    a provider failure, or a turn stopped before its first word (§7.9) — and handing the
    model an empty turn of its own would tell it that it once said nothing.

    `label`, given for a shared thread, marks each student message with who sent it
    (`assembly.attributed`, §16.5.1). `attachments` are the files each student message carried,
    rendered in place inside it (§9.3) — so a thread about a file keeps the file in view, and the
    prefix stays stable while the thread's attachments do.
    """
    wire: list[WireMessage] = []
    for row in path:
        if row.role is MessageRole.USER:
            content = row.content if label is None else assembly.attributed(row.content, label(row))
            wire.append(WireMessage.user(content, (attachments or {}).get(row.id, ())))
        elif row.role is MessageRole.ASSISTANT and row.content:
            wire.append(
                WireMessage.assistant_from_provider(
                    row.content, reasoning_content=row.reasoning_content
                )
            )
    return tuple(wire)


async def lineage(session: AsyncSession, message: Message) -> list[Message]:
    """The root-to-`message` chain `message` was written at the end of, deleted rows
    excluded — the conversation exactly as its author saw it (§7.1, §7.4).

    Not the active path: the active path is the thread's *present*, and once anyone forks
    the thread above a message, that message is no longer on it. §11.3's judge asks about
    "the student's most recent message", and in a shared thread the present's most recent
    message can be another participant's — so a job asking about one message reads that
    message's own ancestry. One query, and the walk in memory, for `active_path`'s reason.
    """
    found = await session.execute(select(Message).where(Message.thread_id == message.thread_id))
    by_id = {row.id: row for row in found.scalars().all()}
    chain: list[Message] = []
    cursor: Message | None = by_id.get(message.id, message)
    while cursor is not None:
        if cursor.deleted_at is None:
            chain.append(cursor)
        parent_id = cursor.parent_message_id
        cursor = by_id.get(parent_id) if parent_id is not None else None
    chain.reverse()
    return chain


async def attachments_on(
    session: AsyncSession, message_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[Attachment, ...]]:
    """The attachment rows each of these messages carries, in the order they were first
    attached (§7.7) — what a thread read shows beside each message, never what a model reads
    (that is `attachment_context`'s). One query for a whole path, for `citations_for`'s reason.
    A message that carries none is absent."""
    if not message_ids:
        return {}
    found = await session.execute(
        select(MessageAttachment.message_id, Attachment)
        .join(Attachment, Attachment.id == MessageAttachment.attachment_id)
        .where(MessageAttachment.message_id.in_(tuple(message_ids)))
        .order_by(Attachment.created_at, Attachment.id)
    )
    grouped: dict[uuid.UUID, list[Attachment]] = {}
    for message_id, attachment in found.all():
        grouped.setdefault(message_id, []).append(attachment)
    return {message_id: tuple(rows) for message_id, rows in grouped.items()}


async def soft_delete(session: AsyncSession, message: Message, at: datetime) -> Message:
    """§7.4's delete: hidden from the view and from assembly, retained in storage.

    Idempotent, for the reason account deletion is (§4.6): `deleted_at` records when the
    student asked, and a retry is the same request rather than a second decision.
    """
    if message.deleted_at is None:
        message.deleted_at = at
        await session.flush()
        logger.info("Message soft-deleted", extra={"message_id": str(message.id)})
    return message


async def _answers_to(session: AsyncSession, message: Message) -> list[Message]:
    """Every answer written directly beneath a student's message, hidden or not. A turn writes
    one (`turn.open_turn`); an alternative answer is a new sibling of the student's message with
    its own answer (§7.3), so it is an exchange of its own."""
    found = await session.execute(
        select(Message).where(
            Message.thread_id == message.thread_id,
            Message.parent_message_id == message.id,
            Message.role == MessageRole.ASSISTANT,
        )
    )
    return list(found.scalars().all())


async def delete_exchange(session: AsyncSession, message: Message, at: datetime) -> None:
    """A student's delete (§7.4; founder decision, 2026-12-07).

    **A student's message is hidden with its answers** — every assistant message directly
    beneath it — all at the one instant `at`, which is what lets
    `restore` bring back exactly what this hid. What lies beyond the exchange stays visible and
    takes its place (`Tree`). An answer is hidden alone, as it always was.

    **Refused while an answer to the message is still coming** (`answer_in_progress`): one
    queued or streaming, or a regeneration or edit of the message waiting or running. A
    streaming answer would otherwise keep arriving into an exchange already gone, and a waiting
    one would be refused when its turn came (§7.9). Read under the thread's lock
    (`hold`), which every turn's start takes, so no answer can start between the check and the
    write.

    Idempotent: a message already hidden is left exactly as it is, answers included.
    """
    if message.role is not MessageRole.USER:
        await soft_delete(session, message, at)
        return
    await hold(session, message.thread_id)
    await session.refresh(message, ["deleted_at"])
    if message.deleted_at is not None:
        return
    answers = await _answers_to(session, message)
    if await _answer_coming(session, message, answers):
        raise errors.answer_in_progress()
    await soft_delete(session, message, at)
    for answer in answers:
        await soft_delete(session, answer, at)


async def _answer_coming(session: AsyncSession, message: Message, answers: list[Message]) -> bool:
    """Whether an answer to `message` is still being written or waiting its turn (§7.9)."""
    if answers:
        generating = await session.scalar(
            select(func.count())
            .select_from(Generation)
            .where(
                Generation.message_id.in_([answer.id for answer in answers]),
                Generation.status.in_((GenerationStatus.QUEUED, GenerationStatus.STREAMING)),
            )
        )
        if generating:
            return True
    waiting = await session.scalar(
        select(func.count())
        .select_from(TurnRequest)
        .where(
            TurnRequest.source_message_id == message.id,
            TurnRequest.status.in_((TurnRequestStatus.PENDING, TurnRequestStatus.RUNNING)),
        )
    )
    return bool(waiting)


async def restore(session: AsyncSession, message: Message) -> None:
    """Undo a student's delete (§7.4; founder decision, 2026-12-07).

    The message is shown again and, for a student's message, exactly the answers its delete hid
    with it: those hidden at the same instant (`delete_exchange`). An answer hidden earlier, on
    its own, stays hidden. **An answer with nothing in it stays hidden**: Eulen hid it because
    the answer never came (§7.9), and showing it would show an answer that said nothing.

    Not activity (§7.3): `threads.last_activity_at` is not moved, as a rename, an archive or a
    hide does not move it. Idempotent: a message that is not hidden is left as it is.
    """
    hidden_at = message.deleted_at
    if hidden_at is None or not message.content:
        return
    shown = [message]
    if message.role is MessageRole.USER:
        shown += [
            answer
            for answer in await _answers_to(session, message)
            if answer.deleted_at == hidden_at and answer.content
        ]
    for row in shown:
        row.deleted_at = None
    await session.flush()
    logger.info("Message restored", extra={"message_ids": [str(row.id) for row in shown]})


async def open_generation(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    message: Message,
    purpose: str,
    reasoning_effort: str,
    idempotency_key: str | None,
) -> Generation:
    """Create the `generations` row **before** the provider call (§7.2).

    §7.2's durability ordering, and the reason Track A applies the same rule to webhook
    envelopes: if the expensive step fails or the process dies, the received input must
    survive, and the client must be able to reattach to a generation it has already been
    admitted for.

    It opens `queued` rather than `streaming` because that is what is true at this
    instant — admission has not been asked yet (§20.2), and a row that claimed to be
    streaming before anything streamed would lie to a client that reattached in between.
    """
    generation = Generation(
        user_id=user_id,
        message_id=message.id,
        status=GenerationStatus.QUEUED,
        purpose=purpose,
        reasoning_effort=reasoning_effort,
        idempotency_key=idempotency_key,
    )
    session.add(generation)
    await session.flush()
    return generation


async def stopped_by(
    session: AsyncSession, message_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """Who stopped each of these answers, for the ones somebody stopped (§7.9).

    One query for a whole thread's read, for `citations_for`'s reason.
    """
    if not message_ids:
        return {}
    found = await session.execute(
        select(Generation.message_id, Generation.interrupted_by_user_id).where(
            Generation.message_id.in_(tuple(message_ids)),
            Generation.status == GenerationStatus.CANCELLED,
            Generation.interrupted_by_user_id.is_not(None),
        )
    )
    return {message_id: by for message_id, by in found.all() if by is not None}


async def threads_for(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    limit: int,
    after: pagination.Cursor | None = None,
    archived: bool = False,
    course_id: uuid.UUID | None = None,
) -> list[Thread]:
    """A page of the student's threads, most recently active first (§26.2, §26.3; founder
    decision, 2026-12-05), archived ones left out.

    **Keyset on `(last_activity_at, id)`, never offset** (§26.3): the pair is a total order, so a
    page boundary never falls between two threads active at the same instant. Activity only
    ever moves a thread towards the head, so a reader paging forward never meets a thread twice;
    one that becomes active while they page moves above their cursor, to the head.

    **An archived thread is not listed**: archiving is how a student hides a thread from this
    list (`DELETE /v1/threads/{id}`). The row is retained, so it stays readable by id, and
    restoring it returns it to the place its last activity gives it.

    **`archived` lists the other side instead**: only the archived threads, in the same order and
    on the same cursor, so a student can find one they put away and restore it
    (`POST /v1/threads/{id}/restore`). Ordered by last activity rather than by when it was
    archived, because that is the order the student knew it in, and because archiving moves
    nothing a reader orders by.
    """
    found = await session.execute(
        select(Thread)
        .where(
            Thread.user_id == user_id,
            in_app(),
            Thread.archived_at.is_not(None) if archived else Thread.archived_at.is_(None),
            *(() if course_id is None else (Thread.course_id == course_id,)),
            *pagination.after(Thread.last_activity_at, Thread.id, after),
        )
        .order_by(Thread.last_activity_at.desc(), Thread.id.desc())
        .limit(limit)
    )
    return list(found.scalars().all())


@dataclass(frozen=True, slots=True)
class ThreadHit:
    """One thread a search found, and its latest visible message that holds every term, if one
    does (`eulen/chat/search.py`)."""

    thread: Thread
    message_id: uuid.UUID | None
    message_content: str | None


def _folded(column: Any) -> Any:
    return func.translate(func.lower(column), search.FOLD_FROM, search.FOLD_TO)


async def search_threads(
    session: AsyncSession,
    user_id: uuid.UUID,
    terms: Sequence[str],
    *,
    limit: int,
    after: pagination.Cursor | None = None,
) -> list[ThreadHit]:
    """A page of the student's own threads whose title, or one visible message, holds every term,
    most recently active first (`eulen/chat/search.py`).

    The same threads the list and the archive list hold — `user_id` is the creator, archived
    ones included — on the same `(last_activity_at, id)` keyset, so a page boundary never falls
    between two threads and the cursor is the list's. Each thread is one result, carrying the
    latest of its visible messages that matches (`deleted_at` null: §7.4's hidden messages are
    never found), or none where only the title does.
    """
    patterns = [search.like_pattern(term) for term in terms]

    def holds_every_term(column: Any) -> Any:
        return sa.and_(*(_folded(column).like(pattern, escape="\\") for pattern in patterns))

    hit = (
        select(Message.id.label("message_id"), Message.content.label("content"))
        .where(
            Message.thread_id == Thread.id,
            Message.deleted_at.is_(None),
            holds_every_term(Message.content),
        )
        # Latest first; `sequence` breaks the tie between messages one transaction wrote.
        .order_by(Message.created_at.desc(), Message.sequence.desc(), Message.id.desc())
        .limit(1)
        .lateral("hit")
    )
    found = await session.execute(
        select(Thread, hit.c.message_id, hit.c.content)
        .select_from(Thread)
        .outerjoin(hit, sa.true())
        .where(
            Thread.user_id == user_id,
            in_app(),
            sa.or_(
                holds_every_term(func.coalesce(Thread.title, "")),
                hit.c.message_id.is_not(None),
            ),
            *pagination.after(Thread.last_activity_at, Thread.id, after),
        )
        .order_by(Thread.last_activity_at.desc(), Thread.id.desc())
        .limit(limit)
    )
    return [
        ThreadHit(thread=thread, message_id=message_id, message_content=content)
        for thread, message_id, content in found.all()
    ]


@dataclass(frozen=True, slots=True)
class Earlier:
    """One of a student's earlier conversations, as far as its opening turn reads it back."""

    thread: Thread
    path: list[Message]
    """The latest visible messages of its present path, oldest first."""


async def earlier_conversations(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    excluding: uuid.UUID,
    threads: int,
    messages: int,
) -> list[Earlier]:
    """The student's `threads` most recently active other conversations, newest first, each with
    the latest `messages` of its present path (`chat.recall.across`).

    **Only conversations that are the student's own words and Eulen's answers to them.** Their
    own threads, by creator; never one shared through a study group, never a snapshot of one (it
    holds other members' words), never one they archived — archiving is how a student puts a
    conversation away (`DELETE /v1/threads/{id}`) — and never one in which a message on the path
    read is anyone else's, which a thread once shared and since made private can hold (§16.5.1).
    Hidden messages are never read (§7.4).

    **Bounded by construction.** The present path ends at the thread's newest visible message
    (`Tree`: at every fork the branch holding the most recent message is taken), so its tail is
    that message's ancestry. It is walked up from a window of each thread's latest rows rather
    than from the whole thread, so what an opening turn reads does not grow with how long a
    conversation has run; a path whose tail leaves the window is returned shorter, never wrong.
    """
    found = await session.execute(
        select(Thread)
        .where(
            Thread.user_id == user_id,
            Thread.id != excluding,
            in_app(),
            Thread.shared_thread_id.is_(None),
            Thread.snapshot_of_thread_id.is_(None),
            Thread.archived_at.is_(None),
        )
        .order_by(Thread.last_activity_at.desc(), Thread.id.desc())
        .limit(threads)
    )
    chosen = list(found.scalars().all())
    if not chosen:
        return []
    # Hidden rows are in the window because a visible message's parent may be one: the walk
    # passes through them as `Tree` splices them out. Three times the tail leaves room for the
    # alternatives, edits and hidden rows a busy thread holds beside its path.
    recent = (
        select(
            Message,
            func.row_number()
            .over(
                partition_by=Message.thread_id,
                order_by=(Message.created_at.desc(), Message.sequence.desc(), Message.id.desc()),
            )
            .label("recent"),
        )
        .where(Message.thread_id.in_([thread.id for thread in chosen]))
        .subquery()
    )
    windowed = aliased(Message, recent)
    rows = await session.execute(select(windowed).where(recent.c.recent <= messages * 3))
    by_thread: dict[uuid.UUID, list[Message]] = {}
    for row in rows.scalars().all():
        by_thread.setdefault(row.thread_id, []).append(row)
    earlier: list[Earlier] = []
    for thread in chosen:
        path = _present_tail(by_thread.get(thread.id, []), messages)
        if not path:
            continue
        if any(author_of(row, thread) != user_id for row in path):
            continue
        earlier.append(Earlier(thread=thread, path=path))
    return earlier


def _present_tail(rows: Sequence[Message], limit: int) -> list[Message]:
    """The last `limit` visible messages of the present path among `rows`, oldest first.

    The path ends at the newest visible message — the order `search_threads` takes for "latest",
    `sequence` breaking the tie between messages one transaction wrote — and runs up its parents,
    passing over hidden ones as `Tree` does, until `limit` are found or the window ends."""
    by_id = {row.id: row for row in rows}
    visible = [row for row in rows if row.deleted_at is None]
    if not visible:
        return []
    cursor: Message | None = max(
        visible, key=lambda row: (row.created_at, row.sequence, str(row.id))
    )
    tail: list[Message] = []
    while cursor is not None and len(tail) < limit:
        if cursor.deleted_at is None:
            tail.append(cursor)
        parent = cursor.parent_message_id
        cursor = by_id.get(parent) if parent is not None else None
    tail.reverse()
    return tail


async def rename(session: AsyncSession, thread: Thread, title: str) -> Thread:
    """Set a title the student chose.

    `title_generated` is set too, so the automatic pass never overwrites a name a student
    typed — which is the question that flag exists to answer (see `Thread.title_generated`).
    """
    thread.title = title
    thread.title_generated = True
    await session.flush()
    return thread


async def file_under(session: AsyncSession, thread: Thread, course_id: uuid.UUID | None) -> Thread:
    """File a conversation under a catalogue course the caller has checked, or under none. Its
    later turns are about that course unless one names something else (`conductor`)."""
    thread.course_id = course_id
    await session.flush()
    return thread


async def record_generated_title(session: AsyncSession, thread: Thread, title: str) -> Thread:
    """Set a title Eulen produced, unless the student has already named the thread — asked and
    written in one statement, so a name they give in the same moment stands."""
    await session.execute(
        update(Thread)
        .where(Thread.id == thread.id, Thread.title_generated.is_(False))
        .values(title=title, title_generated=True)
    )
    await session.refresh(thread)
    return thread


@dataclass(frozen=True, slots=True)
class CitedPassage:
    """One verified citation, joined to the passage it names (§10.12, §6.2).

    A read model rather than the ORM row, because rendering a citation needs three tables
    — the citation, its chunk, and the chunk's document — and handing a route a detached
    `MessageCitation` would make the document's title a lazy load on a closed session.
    """

    id: uuid.UUID
    message_id: uuid.UUID
    quote: str
    document_id: uuid.UUID
    document_title: str
    page: int | None
    bbox: dict[str, float] | None
    char_start: int
    char_end: int
    ordinal: int
    """`MessageCitation.ordinal`: its place in the answer's own citation sequence, which is
    what `citation_markers` resolves a marker against."""


async def citations_for(
    session: AsyncSession, message_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[CitedPassage, ...]]:
    """Every **verified** citation on these messages, grouped by message (§10.12).

    **Verified only.** `message_citations` holds failures too, because §25.3 monitors the
    rate — but a span that failed verification was stripped from the answer before the
    student saw it, and returning it here would put back exactly what §10.12 removed.

    One query for a whole thread rather than one per message: the thread read renders every
    message's sources at once, and a per-message query would be a page of round trips on
    the most-read endpoint in the product.

    **Ordered by the answer's own sequence** (`MessageCitation.ordinal`, §10.12): the
    sources beneath an answer appear in the order its markers do. `created_at` cannot say
    that — every citation of one answer shares its transaction instant — so `(created_at,
    id)` remains as the tie-break for rows numbered by a writer that predates the column,
    which reproduces exactly the order they had before.
    """
    if not message_ids:
        return {}
    found = await session.execute(
        select(
            MessageCitation.id,
            MessageCitation.message_id,
            MessageCitation.quote,
            MessageCitation.char_start,
            MessageCitation.char_end,
            MessageCitation.page,
            MessageCitation.ordinal,
            CorpusChunk.bbox,
            CorpusChunk.document_id,
            CorpusDocument.title,
        )
        .join(CorpusChunk, CorpusChunk.id == MessageCitation.chunk_id)
        .join(CorpusDocument, CorpusDocument.id == CorpusChunk.document_id)
        .where(
            MessageCitation.message_id.in_(tuple(message_ids)),
            MessageCitation.verified.is_(True),
        )
        .order_by(MessageCitation.ordinal, MessageCitation.created_at, MessageCitation.id)
    )
    grouped: dict[uuid.UUID, list[CitedPassage]] = {}
    for row in found:
        grouped.setdefault(row.message_id, []).append(
            CitedPassage(
                id=row.id,
                message_id=row.message_id,
                quote=row.quote,
                document_id=row.document_id,
                document_title=row.title,
                page=row.page,
                bbox=dict(row.bbox) if row.bbox is not None else None,
                char_start=row.char_start,
                char_end=row.char_end,
                ordinal=row.ordinal,
            )
        )
    return {message_id: tuple(rows) for message_id, rows in grouped.items()}


async def cited_chunks(
    session: AsyncSession, message_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[uuid.UUID, ...]]:
    """The chunks each of these answers cited and proved it quoted, in the answer's own order and
    once each — what a later turn may need in front of it again (`chat.recall`). An answer that
    cited nothing is absent."""
    if not message_ids:
        return {}
    found = await session.execute(
        select(MessageCitation.message_id, MessageCitation.chunk_id)
        .where(
            MessageCitation.message_id.in_(tuple(message_ids)),
            MessageCitation.verified.is_(True),
            MessageCitation.chunk_id.is_not(None),
        )
        .order_by(MessageCitation.ordinal, MessageCitation.created_at, MessageCitation.id)
    )
    grouped: dict[uuid.UUID, dict[uuid.UUID, None]] = {}
    for message_id, chunk_id in found.all():
        grouped.setdefault(message_id, {})[chunk_id] = None
    return {message_id: tuple(chunks) for message_id, chunks in grouped.items()}


@dataclass(frozen=True, slots=True)
class CitedMarker:
    """One citation marker in an answer, resolved to the verified citations it names.

    `start` and `end` are the bracket's half-open range in UTF-16 code units (see
    `schemas.CitationMarker`); `citation_ids` are `CitedPassage.id`s in the marker's own order.
    """

    start: int
    end: int
    citation_ids: tuple[uuid.UUID, ...]


def citation_markers(content: str, cited: Sequence[CitedPassage]) -> tuple[CitedMarker, ...]:
    """Each citation marker in an answer's `content`, tied to its verified rows (§10.12).

    **The rows are matched to the answer by the order they were written in, never by guessing.**
    Every writer numbers an answer's rows (`ordinal`) in `citations.extract` order over the answer
    whose every quotation verified — the answer that was released, before `strip_bare`, which
    removes only numbers no quotation carries and so leaves `extract` reading what it read then.
    They differ in one thing:

    - a chat turn (`turn.TurnRunner._enforce`) writes a span once (`turn._span`), so a quotation
      cited twice to the same passage is one row, numbered where it first appeared;
    - a Deep Research report (`agent.deep_research`) and a task's result (`agent.tasks`) write one
      row per citation, repeats included.

    Each passage in a turn's material is a different chunk (retrieval keeps one passage per
    document; a report's material is keyed by chunk), so two citations are the same span exactly
    when their quotation and passage number are the same. The verified rows therefore line up
    with either every citation `extract` reads, or with its distinct (quotation, number) pairs in
    first-seen order — and since a repeat makes the second list shorter than the first, the row
    count says which. The verified rows are numbered `0..n-1`: a released answer's spans come
    before any failure from an earlier attempt, and an answer released uncited keeps no verified
    row.

    **Anything that does not line up exactly resolves nothing.** A count that fits neither
    reading, a row whose quotation is not the one in that place, or rows written before `ordinal`
    existed (each numbered `0`, so their order among themselves is arbitrary) mean the order
    cannot be trusted, and a marker pointed at the wrong source is worse than a marker shown as
    text. So none is returned for that answer, and its `citations` are unaffected.
    """
    if not cited:
        return ()
    if len(cited) > 1 and [row.ordinal for row in cited] != list(range(len(cited))):
        return ()
    found = citation_rules.markers(content)
    keys = [(citation.quote, citation.index) for marker in found for citation in marker.citations]
    distinct = list(dict.fromkeys(keys))
    if len(cited) == len(keys):
        rows = list(cited)
    elif len(cited) == len(distinct):
        row_of = dict(zip(distinct, cited, strict=True))
        rows = [row_of[key] for key in keys]
    else:
        return ()
    if any(row.quote != quote for row, (quote, _) in zip(rows, keys, strict=True)):
        return ()
    resolved: list[CitedMarker] = []
    position = 0
    for marker in found:
        ids = tuple(row.id for row in rows[position : position + len(marker.citations)])
        position += len(marker.citations)
        resolved.append(CitedMarker(start=marker.start, end=marker.end, citation_ids=ids))
    return _in_utf16(content, resolved)


def _in_utf16(content: str, found: Sequence[CitedMarker]) -> tuple[CitedMarker, ...]:
    """`found`, with code-point offsets into `content` counted in UTF-16 code units instead.

    A JavaScript string is indexed in UTF-16 units and a Python one in code points; the two
    agree until a character outside the Basic Multilingual Plane, which is two units. Arabic is
    inside it, an emoji is not. One pass over the text, because the markers are in order.
    """
    if content.isascii() or max(content) <= "\uffff":
        return tuple(found)
    converted: list[CitedMarker] = []
    astral, counted = 0, 0
    for marker in found:
        offsets: list[int] = []
        for offset in (marker.start, marker.end):
            astral += sum(1 for character in content[counted:offset] if character > "\uffff")
            counted = offset
            offsets.append(offset + astral)
        converted.append(
            CitedMarker(start=offsets[0], end=offsets[1], citation_ids=marker.citation_ids)
        )
    return tuple(converted)


@dataclass(frozen=True, slots=True)
class CitedPageImage:
    """Where the page a verified citation points at is stored, and how big it is."""

    storage_key: str
    page: int
    width: int
    height: int


async def cited_page_image(
    session: AsyncSession, citation_id: uuid.UUID, viewer_id: uuid.UUID, *, entitled: bool
) -> CitedPageImage:
    """The rendered page behind one verified citation, for the viewer who may read its answer.

    **Reachable only through a citation, never by page number.** A book's source PDF is never
    served to a student (§10.3.1's licence gate is about *use*), so this image is the one
    place a book's page leaves the system — and handing out arbitrary pages by address would
    be handing out the book. A citation is a specific quoted page in an answer the viewer can
    already read, which is exactly the use §6.2 promises ("exactly where the claim came from").

    Three refusals, all `not_found` so a prober learns nothing from which they got (§21.2): a
    citation that does not exist or did not verify, an answer the viewer cannot read, and a
    page that belongs to another student's own upload — a shared answer may quote a
    participant's private file the group saw a span of, and the span is not the page.
    """
    found = await session.execute(
        select(
            MessageCitation.message_id,
            CorpusChunk.document_id,
            CorpusChunk.page,
            CorpusDocument.owner_user_id,
        )
        .join(CorpusChunk, CorpusChunk.id == MessageCitation.chunk_id)
        .join(CorpusDocument, CorpusDocument.id == CorpusChunk.document_id)
        .where(MessageCitation.id == citation_id, MessageCitation.verified.is_(True))
    )
    row = found.first()
    if row is None or row.page is None:
        raise errors.not_found()
    message = await session.get(Message, row.message_id)
    if message is None or message.deleted_at is not None:
        raise errors.not_found()
    await readable(session, message.thread_id, viewer_id, entitled=entitled)
    if row.owner_user_id is not None and row.owner_user_id != viewer_id:
        raise errors.not_found()
    image = await session.get(CorpusPageImage, (row.document_id, row.page))
    if image is None:
        raise errors.not_found()
    return CitedPageImage(
        storage_key=image.storage_key, page=image.page, width=image.width, height=image.height
    )
