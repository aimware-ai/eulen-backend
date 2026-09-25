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
| Edit a past message | `fork` — a new message with the *same* `parent_message_id` |
| Resend the latest | `fork` on the same parent; the new subtree becomes active |
| Resend an earlier one | `fork` — identical to an edit whose content did not change |
| Alternative response | `fork` on the assistant side, with sampling varied (§7.3) |

So there is one `fork`, not four functions that would drift apart. What differs between
the rows is which message the caller passes, which is the client's decision rather than
the backend's.

**The active path resolves by most-recent sibling** (§7.1, §7.3). Where a parent has
several children, the newest is the live branch — that is what makes an edit's subtree
"become the active path" without a flag saying which branch is current, and it is why the
client's "2 / 3" indicator is a count over siblings rather than a stored pointer.

**Soft delete excludes a message from the client view *and* from context assembly**
(§7.4, §4.6). `active_path` filters deleted rows out, so the exclusion happens once, in
the function every reader goes through, rather than at each call site that might forget.
The row itself is retained indefinitely — there is no purge job anywhere in this backend.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Message,
    MessageCitation,
    MessageRole,
    Thread,
)
from eulen.knowledge.models import CorpusChunk, CorpusDocument

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Branch:
    """How many alternatives share this message's parent, and which one this is.

    What the client's "2 / 3" indicator renders from. §7.3 is explicit that the backend
    "does not model branch as a first-class entity beyond `parent_message_id` and
    `branch_root_id`", so this is computed on read rather than stored — a stored count is
    a count that can disagree with the rows.
    """

    position: int
    total: int


async def create_thread(session: AsyncSession, user_id: uuid.UUID) -> Thread:
    """Open a thread. Untitled until its first turn names it (§7.1)."""
    thread = Thread(user_id=user_id)
    session.add(thread)
    await session.flush()
    return thread


async def thread_for(
    session: AsyncSession, thread_id: uuid.UUID, user_id: uuid.UUID
) -> Thread | None:
    """One thread, scoped to its owner.

    The tenant filter is in the query rather than in a check after it, because §32.21 puts
    the security boundary in application code and a filter that runs is stronger than a
    comparison somebody has to remember to write.
    """
    found = await session.execute(
        select(Thread).where(Thread.id == thread_id, Thread.user_id == user_id)
    )
    return found.scalars().first()


_ROLE_RANK: dict[str, int] = {"reader": 0, "contributor": 1, "owner": 2}
"""§16.5's three study-group permissions, ordered by what each may do.

Plain strings rather than `eulen.agent`'s own enum: §1 makes the functional-area
dependency graph one-way, and agent (Phase 10) depends on chat (Phase 6), never the
reverse. `study_group_members.role` is a native Postgres enum storing exactly these
three values (`eulen/agent/models.py`), so the query casts it to text and compares strings
with strings — without an import that would invert the graph. The cast is not optional:
Postgres has no `=` between an enum and the `VARCHAR` a bound string arrives as, so the
uncast comparison failed on every call.
"""


async def thread_for_participant(
    session: AsyncSession, thread_id: uuid.UUID, user_id: uuid.UUID, *, min_role: str = "reader"
) -> Thread | None:
    """A thread its owner may always reach, or a shared one an active group member may
    reach at `min_role` or above (§16.5, §32.55).

    **Additive, and the only caller is `eulen/agent/router.py`.** `chat/router.py`'s own
    thread and message endpoints keep calling the owner-only `thread_for` above
    unchanged — this is Phase 10's own resolver for its own study-group-scoped
    endpoints, not a replacement for Phase 6's.

    Reads `study_group_members` **by table name**, the same reason
    `message_citations.chunk_id` references `corpus_chunks` by name rather than by
    import (§1): the row this function needs to read belongs to `eulen.agent`, which
    chat must not import without inverting the one-way dependency the functional areas
    are grouped by. "No package writes another's tables directly" (§4.2) is a rule
    about writes; this is a read, through a name rather than a foreign model.

    The thread's own creator always satisfies every role — §16.5's owner already has
    every permission a lesser role does — so an absent membership row never locks a
    creator out of their own thread.

    **This checks group membership only, not the acting participant's current
    entitlement.** §32.58 makes dormancy computed rather than materialised — a member
    who has since dropped to Idle keeps their `study_group_members` row exactly as it
    was — so a suspended participant is never represented as a stored status here. The
    caller (`eulen/agent/router.py`) additionally checks `principal.entitlements` before
    admitting the action, the same live check every other dormant capability in this
    backend is gated by.
    """
    members = sa.table(
        "study_group_members",
        sa.column("group_id", postgresql.UUID(as_uuid=True)),
        sa.column("user_id", postgresql.UUID(as_uuid=True)),
        sa.column("role", sa.Text()),
    )
    threshold = _ROLE_RANK.get(min_role, _ROLE_RANK["reader"])
    admitted_roles = tuple(role for role, rank in _ROLE_RANK.items() if rank >= threshold)

    found = await session.execute(
        select(Thread)
        .outerjoin(
            members,
            sa.and_(
                members.c.group_id == Thread.shared_thread_id,
                members.c.user_id == user_id,
            ),
        )
        .where(
            Thread.id == thread_id,
            sa.or_(
                Thread.user_id == user_id,
                sa.cast(members.c.role, sa.Text()).in_(admitted_roles),
            ),
        )
    )
    return found.scalars().first()


async def append(
    session: AsyncSession,
    thread: Thread,
    *,
    role: MessageRole,
    content: str,
    parent: Message | None,
    reasoning_content: str | None = None,
) -> Message:
    """Add a message as a child of `parent`, extending the active path (§7.1).

    `sequence` is depth from the root, so two siblings share a number — which is what
    makes them alternatives rather than an ordering (see `Message.sequence`).
    """
    identifier = uuid.uuid4()
    message = Message(
        id=identifier,
        thread_id=thread.id,
        parent_message_id=parent.id if parent is not None else None,
        role=role,
        content=content,
        reasoning_content=reasoning_content,
        sequence=(parent.sequence + 1) if parent is not None else 0,
        branch_root_id=await _branch_root(session, thread, parent, identifier),
    )
    session.add(message)
    await session.flush()
    return message


async def _branch_root(
    session: AsyncSession, thread: Thread, parent: Message | None, identifier: uuid.UUID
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


async def fork(
    session: AsyncSession, thread: Thread, original: Message, *, content: str
) -> Message:
    """Insert a sibling beside `original` — §7.3's edit, resend and alternative.

    **Nothing is overwritten and nothing is truncated** (§7.3). The new message takes the
    *same* `parent_message_id` as the one it stands beside, so both subtrees survive and
    the newest becomes the active path. That single property is what makes an edit
    non-destructive and what the branch indicator counts.
    """
    parent = await _parent_of(session, original)
    forked = await append(
        session,
        thread,
        role=original.role,
        content=content,
        parent=parent,
    )
    logger.info(
        "Thread forked",
        extra={"thread_id": str(thread.id), "forked_from_sequence": original.sequence},
    )
    return forked


async def _parent_of(session: AsyncSession, message: Message) -> Message | None:
    if message.parent_message_id is None:
        return None
    found = await session.execute(select(Message).where(Message.id == message.parent_message_id))
    return found.scalars().first()


async def active_path(session: AsyncSession, thread_id: uuid.UUID) -> list[Message]:
    """The thread's current view: one root-to-leaf path, deleted messages excluded.

    Walks from the root taking the **newest** child at each step, which is how an edit's
    subtree becomes active without a stored "current branch" pointer (§7.3).

    Deleted messages are dropped from the result rather than terminating the walk: a
    student who deleted one message in the middle of a conversation still has the rest of
    it, and §7.4 hides the message rather than everything after it. One query loads the
    thread and the walk happens in memory, because a recursive CTE would be a second
    place the branch rule lives.
    """
    found = await session.execute(
        select(Message).where(Message.thread_id == thread_id).order_by(Message.created_at)
    )
    rows = list(found.scalars().all())
    children: dict[uuid.UUID | None, list[Message]] = {}
    for row in rows:
        children.setdefault(row.parent_message_id, []).append(row)

    path: list[Message] = []
    cursor: uuid.UUID | None = None
    while True:
        options = children.get(cursor)
        if not options:
            break
        chosen = options[-1]
        if chosen.deleted_at is None:
            path.append(chosen)
        cursor = chosen.id
    return path


async def branch_of(session: AsyncSession, message: Message) -> Branch:
    """Where this message sits among its siblings (§7.3)."""
    found = await session.execute(
        select(Message)
        .where(
            Message.thread_id == message.thread_id,
            Message.parent_message_id.is_(message.parent_message_id)
            if message.parent_message_id is None
            else Message.parent_message_id == message.parent_message_id,
        )
        .order_by(Message.created_at)
    )
    siblings = list(found.scalars().all())
    position = next(
        (index for index, sibling in enumerate(siblings, start=1) if sibling.id == message.id),
        1,
    )
    return Branch(position=position, total=len(siblings))


async def message_for(
    session: AsyncSession, message_id: uuid.UUID, user_id: uuid.UUID
) -> tuple[Message, Thread] | None:
    """One message and its thread, scoped to the owner.

    Returns both because every caller needs both: the message to act on and the thread to
    prove the caller may. A join rather than two reads, so there is no window in which the
    ownership answered is not the ownership acted on.
    """
    found = await session.execute(
        select(Message, Thread)
        .join(Thread, Thread.id == Message.thread_id)
        .where(Message.id == message_id, Thread.user_id == user_id)
    )
    row = found.first()
    if row is None:
        return None
    return row[0], row[1]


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
    charged a reservation for.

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


async def generation_for(
    session: AsyncSession, generation_id: uuid.UUID, user_id: uuid.UUID
) -> Generation | None:
    """One generation, scoped to its owner — the reattachment route's whole check (§7.5).

    A single indexed predicate rather than a walk through `messages` and `threads`, which
    is the reason `generations` carries a `user_id` at all (see `models.py`).
    """
    found = await session.execute(
        select(Generation).where(Generation.id == generation_id, Generation.user_id == user_id)
    )
    return found.scalars().first()


async def existing_generation(
    session: AsyncSession, user_id: uuid.UUID, idempotency_key: str
) -> Generation | None:
    """The generation a previous request with this key already opened (§26.3).

    A retried `POST` finds it and reattaches rather than opening a second turn — so a
    flaky connection costs a reattachment, never a second reservation against the
    student's window (§18.5).
    """
    found = await session.execute(
        select(Generation).where(
            Generation.user_id == user_id, Generation.idempotency_key == idempotency_key
        )
    )
    return found.scalars().first()


async def threads_for(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    limit: int,
    before: datetime | None = None,
) -> list[Thread]:
    """A page of the student's threads, newest first (§26.2, §26.3).

    **Cursor-based, never offset** (§26.3). The cursor is the previous page's oldest
    `created_at`: offset pagination over a list that grows at the head skips rows whenever
    a thread is created between two page loads, which on this surface means a student
    scrolling their own history sees gaps.
    """
    query = select(Thread).where(Thread.user_id == user_id)
    if before is not None:
        query = query.where(Thread.created_at < before)
    found = await session.execute(query.order_by(Thread.created_at.desc()).limit(limit))
    return list(found.scalars().all())


async def rename(session: AsyncSession, thread: Thread, title: str) -> Thread:
    """Set a title the student chose.

    `title_generated` is set too, so the automatic pass never overwrites a name a student
    typed — which is the question that flag exists to answer (see `Thread.title_generated`).
    """
    thread.title = title
    thread.title_generated = True
    await session.flush()
    return thread


async def record_generated_title(session: AsyncSession, thread: Thread, title: str) -> Thread:
    """Set a title Eulen produced, unless the student has already named the thread."""
    if thread.title_generated:
        return thread
    thread.title = title
    thread.title_generated = True
    await session.flush()
    return thread


async def count_turns(session: AsyncSession, thread_id: uuid.UUID) -> int:
    """How many student turns this thread holds.

    Read to decide whether the thread still needs a title: §18.3 bills title generation
    through `w_aux` on a thread's first turn, so the question is "is this the first" and
    the answer is a count rather than a flag that could drift from the rows.
    """
    found = await session.execute(
        select(func.count())
        .select_from(Message)
        .where(Message.thread_id == thread_id, Message.role == MessageRole.USER)
    )
    return int(found.scalar_one())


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
    document_title: str
    page: int | None
    bbox: dict[str, float] | None
    char_start: int
    char_end: int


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
            CorpusChunk.bbox,
            CorpusDocument.title,
        )
        .join(CorpusChunk, CorpusChunk.id == MessageCitation.chunk_id)
        .join(CorpusDocument, CorpusDocument.id == CorpusChunk.document_id)
        .where(
            MessageCitation.message_id.in_(tuple(message_ids)),
            MessageCitation.verified.is_(True),
        )
        .order_by(MessageCitation.created_at, MessageCitation.id)
    )
    grouped: dict[uuid.UUID, list[CitedPassage]] = {}
    for row in found:
        grouped.setdefault(row.message_id, []).append(
            CitedPassage(
                id=row.id,
                message_id=row.message_id,
                quote=row.quote,
                document_title=row.title,
                page=row.page,
                bbox=dict(row.bbox) if row.bbox is not None else None,
                char_start=row.char_start,
                char_end=row.char_end,
            )
        )
    return {message_id: tuple(rows) for message_id, rows in grouped.items()}


def latest_of(path: Sequence[Message], role: MessageRole) -> Message | None:
    """The most recent message on the path with this role."""
    for message in reversed(path):
        if message.role is role:
            return message
    return None
