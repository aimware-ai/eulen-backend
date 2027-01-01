"""The conversation tables of §4.2's `chat` domain: threads, the message DAG, and
generations (§7.1–§7.5).

**A thread is a DAG, not a list** (§7.1). Editing a past message forks the conversation
(`AIMWARE_CONCEPT.md` §4.7.2), so every message carries `parent_message_id`, a thread's
current view is one root-to-leaf path, and siblings under a shared parent are branches.
Nothing is ever overwritten and nothing is ever truncated — an edit inserts a new message
beside the old one, which is why "2 / 3" arrows can exist at all.

**`messages.content` is `not null`, and that is §9.3 enforced at the schema level.** A
`null` written into a durable session log bricks every later turn of that thread, and the
wire layer converts a provider's `None` to `""` exactly once so nothing ever reaches this
column with one to reject. The constraint is here as well as there because a schema
constraint survives a refactor of the code that currently protects it.

**Soft delete hides a message from the client *and* from context assembly** (§7.4, §4.6).
`deleted_at` is the only mechanism; the row itself is retained indefinitely for abuse
investigation, and no endpoint returns it. A deleted message that kept influencing
answers would be the failure the rule exists to prevent, so §8's assembler filters on
this column rather than trusting the caller to.

**Which §4.2 columns are here.** `threads.shared_thread_id` arrived with
Phase 10, which owns study groups (§16.5) and is the phase that populated it —
following the practice `users` already set. `messages.detected_language` arrived on
exactly those terms with §10.2's router, which is the thing that detects it (§7.8), and
`messages.author_user_id` with the shared thread, which is the first place a message's
author and its thread's creator can differ (§16.5).

**`message_citations` is here rather than in `knowledge`, and that is §4.2's grouping
rather than a convenience.** A citation hangs off a message and is read with one, so the
table belongs to the conversation domain; what a chunk *is*, and whether a quote is
really inside one, belongs to `eulen/knowledge/citations.py`. The two meet at a foreign
key declared by name, so this module still knows nothing about retrieval.

**`generations` carries a `user_id` and `messages` does not**, and the asymmetry is
deliberate. §4.2's convention puts an indexed `user_id` on every user-scoped table, and
both qualify — but a message is only ever read as "the messages of this thread", whose
ownership is checked once at the thread, while a generation is read by its own id on the
reattachment route (§7.5) and must be authorized there without a three-table walk. §32.21
puts every tenant filter in application code, so the cheapest correct filter on a
security-critical path is the one that is a single indexed predicate.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    and_,
    func,
    or_,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import ColumnElement

from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import FailureCause
from eulen.accounts.models import COURSE_LINKED
from eulen.data.base import Base, UnknownEnumValue, UserScopedMixin, native_enum, read_tolerant_enum


class MessageRole(StrEnum):
    """§4.2's `messages.role`.

    `system_note` is Eulen's own interjection in a thread — §5.6's context-change
    acknowledgement is the one that exists today — and it is deliberately not a wire
    role: `eulen/inference/wire.py` accepts the four the provider understands, and how a
    note reaches the model, if at all, is the assembler's decision rather than the
    schema's.
    """

    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"
    SYSTEM_NOTE = "system_note"


class GenerationStatus(StrEnum):
    """§4.2's `generations.status`, and the lifecycle §7.5 streams over.

    `queued` is §20.3's genuine queued state — distinct from latency and from a usage
    block — and it is a status here rather than only an event because a client that
    reattaches to a generation which is still waiting must be told the same truth the
    stream told it.
    """

    QUEUED = "queued"
    STREAMING = "streaming"
    COMPLETE = "complete"
    """The model stopped on its own terms, and what it wrote is the whole answer."""

    TRUNCATED = "truncated"
    """The model ran out of room against this turn's output bound (§18.5).

    **Terminal, and not a failure.** The answer is real and was released to the student
    before this state was written; what it says is that the model stopped because
    `finish_reason` was `length` rather than by choosing to. Kept apart from `complete`
    because the two were one value, so neither §25.3 nor an investigation could tell a turn
    that ended from a turn that was cut off — and a student told the difference can ask for
    the rest, where a student told nothing sees an answer that simply stops.
    """

    FAILED = "failed"
    CANCELLED = "cancelled"


ANSWERED: Final = frozenset({GenerationStatus.COMPLETE, GenerationStatus.TRUNCATED})
"""The ends of a generation whose answer reached the student (§7.5, §18.5).

`truncated` is one of them: the provider stopped at the bound, and the answer that arrived was
delivered, stored and charged (founder, 2026-10-17). So it counts wherever *a message sent and
answered* is the question — the follow-up jobs (§11.3), the streak (§17.2), §25.3's usage
ratios. One set, so a reader cannot forget the second member as each of them once did.
"""


def was_answered(status: GenerationStatus, content: str) -> bool:
    """Whether a turn that ended in `status` with `content` stored was sent and answered (§17.2).

    An answer that finished, or one the student stopped after its first words: they were shown
    something and read it. One stopped before its first word has no answer, and a failed one never
    counts. The one rule for the work that follows a turn and for the streak (§32.142);
    `answered_turn` is the same rule for a query."""
    return status in ANSWERED or (status is GenerationStatus.CANCELLED and content != "")


def answered_turn() -> ColumnElement[bool]:
    """`was_answered` as a condition on `Generation` joined to its own `Message`."""
    return or_(
        Generation.status.in_(ANSWERED),
        and_(Generation.status == GenerationStatus.CANCELLED, Message.content != ""),
    )


class Thread(Base, UserScopedMixin):
    """§4.2's `threads`: one conversation."""

    __tablename__ = "threads"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_threads_user_id_users"),
        ForeignKeyConstraint(["course_id"], ["courses.id"], name="fk_threads_course_id_courses"),
        ForeignKeyConstraint(
            ["kit_key_id"], ["kit_keys.id"], name="fk_threads_kit_key_id_kit_keys"
        ),
        # What a key was used for, and what every list of the app's own leaves out. Partial,
        # because nearly every thread is the app's.
        Index(
            "ix_threads_kit_key_id", "kit_key_id", postgresql_where=text("kit_key_id IS NOT NULL")
        ),
        # A course page's listing of one student's threads (`course_id`).
        Index(
            "ix_threads_user_id_course_id",
            "user_id",
            "course_id",
            postgresql_where=text(COURSE_LINKED),
        ),
        # "Mine, by when they were opened" — kept for every reader that still walks a student's
        # threads in that order, and for the application version before 0067 (§30.4).
        Index("ix_threads_user_id_created_at", "user_id", "created_at"),
        # The thread list: "mine, most recently active first" (§26.2), walked by cursor in
        # exactly that order — `(last_activity_at, id)` — so a page is one index range (§26.3).
        Index("ix_threads_user_id_last_activity_at_id", "user_id", "last_activity_at", "id"),
        # A study group's shared threads, newest first — the same walk for a group's list
        # (§16.5), and what unsharing a group's threads in bulk scans. Partial, because
        # nearly every thread is private and indexing the null side would cost a write on
        # every thread opened to serve a predicate nothing asks.
        Index(
            "ix_threads_shared_thread_id_created_at",
            "shared_thread_id",
            "created_at",
            postgresql_where=text("shared_thread_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    title: Mapped[str | None] = mapped_column(default=None)
    """What the thread is called, or null until the first turn names it.

    Null is a real state rather than a placeholder: a thread exists from its first
    message, and the title is generated afterwards off the response path. A client
    renders the absence rather than a fabricated stand-in.
    """

    course_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The catalogue course this belongs to (`accounts.models.Course`), or null. Set by the
    student, from a course's page or a picker; it changes what a course page lists and, for a
    conversation, what its turns are about. Never anyone else's to read."""

    title_generated: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    """Whether Eulen has already titled this thread.

    Separate from `title is not null` because a student may rename a thread themselves,
    and a rename must not invite the generator to overwrite it on the next turn. This
    flag says "the automatic pass has run", which is the question the generator asks.
    """

    archived_at: Mapped[datetime | None] = mapped_column(default=None)

    last_activity_at: Mapped[datetime] = mapped_column(server_default=func.now(), nullable=False)
    """When a message was last written into this thread — what the student's thread list orders
    by, newest first (§26.2; founder decision, 2026-12-05).

    Activity is a message: a student's turn and the answer it opens, an edit, an alternative
    answer, a Deep Research report or a task's result arriving — by any participant, so a
    member's turn in a shared thread moves it in its creator's list (§16.5.1). Nothing else is:
    a rename, archiving or restoring, a hidden message, or a submission still waiting in the
    queue (§7.9 — not yet a message). Written by `service.append`, the one writer of a new
    message, as the later of its current value and the transaction's instant, so it never moves
    backwards. A thread with no messages yet was last active when it was opened."""

    shared_thread_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The study group this thread is shared through, or null for an ordinary private
    thread (§16.5, §32.55).

    Not a foreign key to `study_groups` by constraint: the column lives here so a shared
    thread is an ordinary `Thread` row with one extra fact, never a second conversation
    model, but `eulen/agent` owns what the id means and validates it at the point a
    membership check is made — the same direction-of-dependency reason
    `message_citations.chunk_id` references `corpus_chunks` by name rather than by
    import (§1).

    `user_id` on this row stays the thread's **creator**. §16.5's usage-attribution rule
    — each participant's own turns draw against their own windows and entitlements — is
    enforced at the *turn*, by whichever participant is acting, never by reassigning
    ownership of the thread itself.

    Written only through `eulen/chat/service.py`'s `share` and `unshare`: the column is
    this package's, so `eulen/agent` decides *whether* a thread may be shared and this
    package performs the write (§4.2: no package writes another's tables directly).
    """

    snapshot_of_thread_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The shared thread this one is a snapshot of, or null (§16.5.1).

    A participant who loses access to a shared thread they took part in — removed, left,
    unshared, or the group deleted — keeps an exact private copy of it as it stood at that
    moment, and their own work still in flight is delivered into it. Not a foreign key,
    for `shared_thread_id`'s reason: the original stays its creator's, and a snapshot
    must not become undeletable because of a row it no longer depends on.
    """

    snapshot_at: Mapped[datetime | None] = mapped_column(default=None)
    """The instant access ended — the moment the snapshot is exact to. Null with
    `snapshot_of_thread_id`, set with it."""

    kit_key_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The Eulen Kit key this conversation was opened through, or null for the app's own (§16.7).

    **A Kit thread is never shown in the app.** Its words are another program's, asked with the
    owner's key, so no list, search, count, streak, recap, title, notification, memory or work
    record reads it (`service.in_app`), and no route of the app reaches it by id. The account's
    export and erasure do include it: it is held, and it is the owner's."""

    kit_knows_me: Mapped[bool | None] = mapped_column(Boolean, default=None)
    """Whether work in this Kit thread may draw on its owner (the key's **Knows me** switch), as
    the key stood when the work was asked for. Null with `kit_key_id`, and read through
    `draws_on_its_owner`, where a null on a Kit thread means no."""

    @property
    def draws_on_its_owner(self) -> bool:
        """Whether what is private to the thread's owner may reach a model answering here: in the
        app's own private threads always, in a shared one never (§16.5.1), and in a Kit thread
        only where its key's **Knows me** is on."""
        if self.kit_key_id is not None:
            return self.kit_knows_me is True
        return self.shared_thread_id is None


class Message(Base):
    """§4.2's `messages`: an append-only node in the thread's DAG (§7.1).

    Append-only in the sense that matters: no row is ever deleted and no row's `content`
    is ever rewritten. An edit inserts a sibling (§7.3), a delete sets `deleted_at`
    (§7.4), and both leave the original exactly where it was.
    """

    __tablename__ = "messages"
    __table_args__ = (
        ForeignKeyConstraint(["thread_id"], ["threads.id"], name="fk_messages_thread_id_threads"),
        ForeignKeyConstraint(
            ["parent_message_id"], ["messages.id"], name="fk_messages_parent_message_id_messages"
        ),
        ForeignKeyConstraint(
            ["author_user_id"], ["users.id"], name="fk_messages_author_user_id_users"
        ),
        # The active-path read walks a thread in order; the sibling count that renders
        # "2 / 3" groups by parent. Both run on every turn.
        Index("ix_messages_thread_id_sequence", "thread_id", "sequence"),
        Index("ix_messages_parent_message_id", "parent_message_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    thread_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    parent_message_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The message this one answers or replaces. Null on a thread's root.

    The whole of §7.1's branching lives in this column. Siblings sharing a parent are
    alternatives; the client's branch indicator is a count over them, and the backend
    models no "branch" entity beyond this and `branch_root_id` (§7.3).
    """

    role: Mapped[MessageRole] = mapped_column(
        native_enum(MessageRole, "message_role"), nullable=False
    )

    author_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The participant whose action wrote this message (§16.5).

    On a student turn, the student who sent it; on an assistant message, the student whose
    turn, Deep Research run or task produced it — the one who was charged for it. In a
    private thread that is always the thread's creator; in a shared one it is what makes
    "who said this" answerable, what lets only a message's own author edit or regenerate
    it, and what sends §11.3's memory extraction to the right student's store rather than
    to the thread creator's.

    **Null on every row written before study groups could share a thread**, and null means
    the thread's creator — which is not an approximation: until then no thread could hold
    anyone else's words. `author_of` in `eulen/chat/service.py` is the one place that
    reading is made, so no caller interprets the null on its own.
    """

    content: Mapped[str] = mapped_column(nullable=False)
    """The message text. **Never null** (§9.3, §4.2) — see this module's docstring."""

    reasoning_content: Mapped[str | None] = mapped_column(default=None)
    """The model's reasoning trace on an assistant turn, or null.

    Persisted because §9.3 requires it round-tripped on every reasoning-carrying turn,
    and a trace that only lived in the stream could not be replayed on the next one.
    """

    deleted_at: Mapped[datetime | None] = mapped_column(default=None)
    """§7.4's soft delete: hidden from the client **and** from context assembly."""

    branch_root_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The message that started this branch — the first sibling under its parent.

    §4.2 names the column and §7.3 explains what it is for: the client renders branches
    without the backend modelling one as an entity. Every alternative under a parent
    shares the root, so "which branch is this" is a column read rather than a walk.
    """

    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    """Position along this message's own path, from the thread's root.

    Depth rather than a global counter: two siblings are at the same depth, which is what
    makes them alternatives rather than an ordering. It is what the active-path read
    orders by and what the assembler's oldest-first eviction walks (§8.4).
    """

    memory_extracted_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the memory lifecycle finished considering this turn, or null (§11.3).

    **This column is what makes the lifecycle idempotent per `source_turn_id`.** The job
    claims a turn by setting it in the same statement that tests it, so a retried job —
    §24.3 assumes at-least-once execution — finds nothing to claim and does nothing.
    Recording it here rather than in a table of its own keeps the provenance on the turn
    that has it, and means a NOOP outcome is remembered as decisively as an ADD: without
    it, the cheapest possible extraction result would be the one that re-ran forever.
    """

    copied_from_message_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The shared thread's message this row copies, on a departure snapshot; else null.

    What lets a departed participant's own turn — still being answered when their access
    ended — complete into their copy too, and lets a copied Deep Research report still be
    recognised as the report it is (§16.4's export). Not a foreign key: the original may
    be hidden or its thread's retention may change without invalidating the copy.
    """

    detected_language: Mapped[str | None] = mapped_column(default=None)
    """The language this message was written in, as §10.2's router detected it (§7.8).

    §7.8: input language is stored per message and feeds exactly two things —
    language-specific retrieval behaviour (§10.5) and the per-language split of §10.12's
    citation-failure rate. Dialect mirroring (§22.2) reads the student's own words, not this
    value. **It never restricts input and it never switches the UI language**, which is
    an explicit user preference and lives on `users.preferred_language`.

    A BCP-47 primary subtag as text, not the `Language` enum of `accounts`, and the
    difference is the point: that enum is the two languages Eulen's *interface* exists in,
    while `AIMWARE_CONCEPT.md` §4.7.1 accepts **any** language for input. A student
    writing in French produces `fr` here and a French answer, and no column has to refuse
    them to say so.

    Null on every message written before the router ran, and on any turn the classifier
    could not answer for — §10.2's classification degrades rather than failing a turn, and
    an absent detection ranks on the account's own language instead.
    """

    skills: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), nullable=False
    )
    """Eulen's skills on this message, by identifier (§15.6).

    On a student's message, the skills they attached to it — what an edit or a regenerated answer
    carries again, as it carries the message's attachments. On an answer, the skills it followed:
    the student's and any the model picked, one per category, which the next turn's router is
    told about so a student working in one style is not made to ask for it again, and which a
    client shows beside the answer. Empty on Eulen's own notes and on everything written before
    skills existed. Identifiers, not keys: the library is code (`services.skills`), and a skill
    Eulen later retires leaves this record of what was followed intact.
    """

    memory_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), server_default=text("'{}'"), nullable=False
    )
    """The student's memory facts this answer drew on, by id (`EULEN_UX_BLUEPRINT.md` §6.6:
    memory "referenced inline where relevant").

    Written once, when the answer is finished (`turn.referenced_memories`): the facts that were in
    its context and that its question touched. Ids, not words, and no foreign key: memory is
    another block's table, and a fact the student deletes is a real `DELETE` that must not be
    held back by an answer that once used it. A read resolves them through
    `memory.service.referenced`, so a corrected fact reads as corrected and a deleted one is no
    longer named. Empty on a student's message, on every answer in a shared thread (which draws on
    no memory, §16.5.1), and on everything written before references existed.
    """

    follow_ups: Mapped[list[str]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), nullable=False
    )
    """Up to three questions the student might ask next, written beneath a finished answer
    (§7.11, `chat.follow_ups`), in the order a client shows them.

    Written once, after the answer was delivered, by `generate_follow_ups`; an answer that was
    stopped, failed or is a report never gets any. Made of the answered question and the answer
    alone, so every reader of the thread sees the same ones (§16.5.1). Empty on a student's
    message, on an answer none would help, and on everything written before follow-ups existed.
    """


class MessageCitation(Base):
    """§4.2's `message_citations`: one quoted span, and whether it verified (§10.12).

    **This table is where `EULEN_UX_BLUEPRINT.md` §6.2's promise stops being a prompt and
    becomes a record.** Every quoted span in a generated answer is checked in code before
    the answer is finalised — the quote must be a literal substring of the chunk it cites,
    and the cited page must fall within that chunk's recorded span — and `verified`
    records the outcome per span. §25.3 monitors the failure rate across this column,
    because a rising rate is an early signal of a retrieval or prompt regression.

    **A row exists for a span that failed, too.** The offending citation is stripped from
    what the student sees (§10.12), but the attempt is what the monitored metric counts:
    a table holding only successes would report a verification failure rate of zero
    forever, which is the one number that must never be fabricated here.

    In the `chat` domain because §4.2 puts it there — it hangs off a message and is read
    with one — while the verification itself lives in `eulen/knowledge/citations.py`,
    which is the package that knows what a chunk is. `chunk_id` references
    `corpus_chunks` by name rather than by import, so the direction of the dependency
    between the two packages stays the one §1 draws.
    """

    __tablename__ = "message_citations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name="fk_message_citations_message_id_messages"
        ),
        ForeignKeyConstraint(
            ["chunk_id"],
            ["corpus_chunks.id"],
            name="fk_message_citations_chunk_id_corpus_chunks",
        ),
        # Every read is "the citations of this message", rendered beneath the answer.
        Index("ix_message_citations_message_id", "message_id"),
        # Deleting a passage makes Postgres look here for what cites it (§10.3.6).
        Index("ix_message_citations_chunk_id", "chunk_id"),
        # §25.3's verification failure rate, which is a scan over time rather than a
        # per-message read.
        Index("ix_message_citations_verified_created_at", "verified", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    message_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    chunk_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The chunk this span claims to come from.

    A real foreign key, unlike `generations.reservation_id`: a citation whose chunk has
    been deleted is a citation that can no longer be verified or rendered, and the
    constraint is what stops one existing. So a document whose text changes keeps the chunks
    it had, superseded, and one that is erased takes its citations with it (§10.3.6).
    """

    quote: Mapped[str] = mapped_column(nullable=False)
    """The span as the answer stated it — what was checked, not what the chunk says."""

    char_start: Mapped[int] = mapped_column(Integer, nullable=False)
    char_end: Mapped[int] = mapped_column(Integer, nullable=False)
    """Where `quote` sits inside the chunk's text in the form the check compares
    (`knowledge.text.comparable`), or `(-1, -1)` where it does not.

    Offsets into the chunk rather than into the answer, because what a reader needs from
    a citation is the passage: §6.2 promises "exactly where the claim came from", and an
    offset into the answer would locate the claim rather than its source. The sentinel is
    what an unverified span carries — a failed citation has no position in the chunk, and
    a fabricated zero would read as the first character of it.
    """

    page: Mapped[int | None] = mapped_column(Integer, default=None)
    """The page the quotation is on, or null where the answer cited none (§10.12 check 2).

    For a span that passed, the chunk's own page, which is the one a cited range such as
    `pp. 14–15` really means; for one that did not, the page the answer claimed.
    """

    verified: Mapped[bool] = mapped_column(Boolean, nullable=False)
    """Whether both of §10.12's checks passed for this span."""

    ordinal: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    """Where this span sits in the answer's own citation sequence, from `0`.

    **`created_at` could not give this order.** Every citation of one answer is written in
    one transaction, and `now()` is the transaction instant, so the whole set shares a
    timestamp — leaving `id`, a random uuid, as the only tie-break. Two spans quoting the
    same passage (two ingested copies of one paper) were therefore in an arbitrary order,
    and a reader that hands one row to each `[n]` marker by position could credit the
    wrong source: the sources list a student sees and an export of the same answer need
    not agree, and need not agree with themselves twice over.

    The writers number the rows as they write them, in the order `knowledge.citations.verify`
    returned them — the order the answer's markers appear in, not an approximation of it. A
    span whose passage number names no retrieved passage is not written at all, so it
    spends no ordinal and the stored rows stay contiguous. `0` is the value a row written
    by the previous application version carries (§30.4), which is why the reads order by
    `ordinal` and then by `(created_at, id)`: a row numbered by a writer that predates this
    column falls back to exactly the order it had before.
    """


class Generation(Base, UserScopedMixin):
    """§4.2's `generations`: one model invocation, reattachable (§7.5).

    Created **before** the provider call (§7.2), so a client that dropped its connection
    can find the generation it has already been admitted for, and so a
    process that died mid-turn leaves a row saying what was in flight.
    """

    __tablename__ = "generations"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_generations_user_id_users"),
        ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name="fk_generations_message_id_messages"
        ),
        # §26.3: idempotency keys are accepted on every mutating, cost-incurring
        # endpoint. Billing delegates its own to Stripe, which dedupes natively; a turn
        # has no external deduper, so the uniqueness is Eulen's to hold. Scoped by user
        # because a key is a client's own string and two clients may pick the same one.
        UniqueConstraint("user_id", "idempotency_key", name="uq_generations_user_id_idempotency"),
        ForeignKeyConstraint(
            ["interrupted_by_user_id"],
            ["users.id"],
            name="fk_generations_interrupted_by_user_id_users",
        ),
        Index("ix_generations_message_id", "message_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    message_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The assistant message this generation produces.

    Created alongside the row, empty, because §9.3 makes `content` non-null and §7.2
    makes the row exist before the work: an assistant message with `""` is a turn that
    has not answered yet, which is a state the schema can hold honestly.
    """

    status: Mapped[GenerationStatus] = mapped_column(
        native_enum(GenerationStatus, "generation_status"), nullable=False
    )

    purpose: Mapped[Purpose | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(Purpose, "model_purpose"), nullable=False
    )
    """§9.4's closed enum, stored so a generation is classifiable without the ledger.

    The same value reaches §25.2's cost ledger through the reservation. Keeping it here
    too is what lets "show me every Council take that failed" be a query over this table
    rather than a join against a metering record that answers a different question.
    """

    reasoning_effort: Mapped[str] = mapped_column(nullable=False)
    """The wire effort actually sent (§9.5), as the literal string.

    Stored as text rather than as an enum on purpose: it records what went on the wire on
    the day it went, and §32.34's ladder has already been corrected once against the
    route's real vocabulary. A native enum would turn the next such correction into a
    migration over historical rows that were accurate when written.

    **Written when the turn is admitted, and what it then runs at.** A chat turn's effort is
    its level under its own name (§32.103), so for a turn the product runs this is the level
    it was admitted at, and the worker reads it back rather than the student's dial or
    plan (`chat.conductor._run_within`) — `council_sessions.reasoning_effort`'s rule. An
    evaluation harness that pins the wire effort (`tools/thinking_effort.py`) records its pin
    here and runs its turns in-process, never through the worker.
    """

    usage_input_tokens: Mapped[int | None] = mapped_column(default=None)
    usage_cached_input_tokens: Mapped[int | None] = mapped_column(default=None)
    usage_output_tokens: Mapped[int | None] = mapped_column(default=None)

    usage_reasoning_tokens: Mapped[int | None] = mapped_column(default=None)
    """How much of `usage_output_tokens` the model spent thinking (§9.3, §25.2).

    **Contained in the output count, never added to it.** The route reports reasoning
    inside `completion_tokens`, so this is a breakdown of the column above rather than a
    fourth quantity, and no cost is derived from it.

    It exists because `reasoning_effort` on this row records what Eulen *asked* for and
    nothing recorded what that request *cost*. Those are the two halves of the same
    question, and §25.3 cannot watch a reasoning setting for drift while it holds only
    one of them — which is exactly what `eval/thinking/` had to measure out of band.

    **Null means the route did not report it**, which is a real state: the same endpoint
    omits `completion_tokens_details` on some responses. Null is not zero, and a query
    that averaged the two together would understate every turn the route was quiet about.
    """

    estimated_input_tokens: Mapped[int | None] = mapped_column(default=None)
    """What the assembler thought the prompt would cost, before it was sent (§8.7).

    Kept beside the provider's own count so the two can be compared. §8.7 requires the
    estimate be reconciled against the returned `usage` on **every** generation, because
    a drifting estimator silently corrupts both the context budget and the credit model —
    and a divergence nobody stored is a divergence nobody can notice.
    """

    context_hash: Mapped[str | None] = mapped_column(default=None)
    """A digest of region B as this turn emitted it (§8.2).

    Region B is recomputed per turn from deterministic inputs rather than stored, so this
    is what makes "was it byte-identical to last turn" answerable after the fact — which
    is the property the provider's prefix cache actually depends on. A change here
    between consecutive turns of one thread explains an uncached input bill that would
    otherwise look like a provider regression.
    """

    dropped_history_messages: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )
    dropped_memories: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    dropped_passages: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    """What §8.4's truncation removed, recorded on the generation row as §8.4 requires.

    Three counters rather than a blob, because they answer three different questions:
    history dropped means the thread outgrew its budget, memory dropped means the top-k cap
    bound before the budget did, and **passages dropped means retrieval found more than the
    turn could afford to read** — the one of the three that changes what a student was told
    rather than only how much context the model had. A quality investigation asks which, and
    a `jsonb` column that could hold anything would be a column nobody could query.
    """

    provider_request_id: Mapped[str | None] = mapped_column(default=None)
    error_code: Mapped[str | None] = mapped_column(default=None)
    """The typed failure this generation ended on, or null (§26.3, §20.5).

    A code rather than a message: the copy a student reads is authored and bilingual
    (§22.1), and a provider's own error text is exactly what §21.1 keeps out of durable
    storage.
    """

    reservation_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The credit reservation this turn was admitted against (§18.5, §18.6).

    **What lets an auxiliary call be attributed to the turn that triggered it after that
    turn has settled** (§9.4 rule 2, §18.9). The memory judge and the titler run
    asynchronously off the response path (§11.3), by which point the reservation is
    settled — so they charge their exact cost to the turn as they land,
    carrying *this* id, rather than opening a second action a student would see as a
    second charge (§18.6).

    Not a foreign key: `credit_ledger` is append-only and a generation must not become
    undeletable because its metering record is enforced by a constraint.
    """

    idempotency_key: Mapped[str | None] = mapped_column(default=None)
    """§26.3's key, as the client supplied it, or null where none was.

    A retried `POST` carrying a key that already exists returns the existing generation
    rather than opening a second one — so a flaky connection costs a reattachment, never
    a second charge against the student's window (§18.5).
    """

    interrupted_by_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """Who stopped or steered this generation, or null where nobody did (§7.9).

    Set with `status = cancelled`. The author themselves, or — in a shared thread whose
    owner allows it — another participant; recorded so the group can see who redirected
    whose answer, and so the stop is attributable rather than anonymous.
    """

    finish_reason: Mapped[str | None] = mapped_column(default=None)
    """The provider's own terminal reason for this call, or null (§9.3).

    Text rather than an enum, for `reasoning_effort`'s reason: it records what the route
    said on the day it said it, and the route's vocabulary is the provider's to change.
    Read at settle time to choose the status — `length` is what makes a turn `truncated`
    rather than `complete` — and kept afterwards, because it is the only record of *why* a
    generation ended. Without it, a turn cut off at the output bound and a turn that
    finished were the same row.
    """

    failure_cause: Mapped[FailureCause | UnknownEnumValue | None] = mapped_column(
        read_tolerant_enum(FailureCause, "failure_cause"), default=None
    )
    """Why this generation failed, in Eulen's own vocabulary, or null (§20.5, §25.3).

    **Null on a generation that did not fail, and never the provider's own text.** §21.1
    keeps a provider's message out of durable storage and §4.6 would then retain it
    forever, so what is written is the class `inference.client.failure_of` reads off
    Eulen's own exception taxonomy — a closed set, so a query over this column cannot meet
    a value somebody interpolated.

    It exists because `error_code` alone could not answer the question an investigation
    asks. Every failed generation recorded `provider_unavailable`: a rejected request, a
    timeout, a `5xx` and a dead connection were one value, which is why the 109 failed
    turns of `eval/thinking/runs` had to be explained from a prose report rather than from
    the rows that recorded them.
    """

    queued_at: Mapped[datetime | None] = mapped_column(default=None)
    classified_at: Mapped[datetime | None] = mapped_column(default=None)
    retrieved_at: Mapped[datetime | None] = mapped_column(default=None)
    generation_started_at: Mapped[datetime | None] = mapped_column(default=None)
    admitted_at: Mapped[datetime | None] = mapped_column(default=None)
    first_reasoning_at: Mapped[datetime | None] = mapped_column(default=None)
    first_content_at: Mapped[datetime | None] = mapped_column(default=None)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)
    """Where one turn spent its time, marked at each phase boundary (§25.3).

    **Recorded because nothing recorded any of it.** §25.3 gates quality on "queue depth
    and wait time by priority class", and the only latency this product held was the
    rung-level `retrieval_events.latency_ms`; a turn's own phases lived nowhere but in a
    log line carrying no duration. Measured from `eval/thinking/runs` over 981 turns, p50
    time to the first answer delta was **93.2 s** and p95 **386.9 s**, against
    `OPERATIONS.md`'s 256K TTFT p50 of about 12 s — and no production code wrote either
    number down.

    Nullable throughout, and null is a state rather than a zero: a turn that failed before
    a phase never reached it, an interrupted turn has no `finished_at`, and reading a
    missing mark as `0` would sort a turn that never got there to the top of a latency
    report.

    | Column | Marked |
    |---|---|
    | `queued_at` | `TurnRunner.run` began, after the queue |
    | `classified_at` | §10.2's routing call returned |
    | `retrieved_at` | §10.1.1's descent returned and the context was assembled |
    | `generation_started_at` | The generation request was about to be issued |
    | `admitted_at` | §20.2 admitted it to the provider |
    | `first_reasoning_at` | The first `reasoning_content` delta arrived |
    | `first_content_at` | The first answer delta arrived |
    | `finished_at` | The stream ended and the answer was persisted |

    **`created_at` is the turn's arrival**, so `queued_at - created_at` is how long a
    student's message waited before its turn started and `admitted_at -
    generation_started_at` is §20.2's queue — the two figures §25.3's row asks for.
    `first_reasoning_at` is marked apart from `first_content_at` because they answer
    different questions: a model that thinks for four minutes before writing is not slow to
    start, and the harnesses could only ever measure the second.
    """


class TurnRequestKind(StrEnum):
    """What a submission asks a thread to do (§7.3, §7.9)."""

    SEND = "send"
    """A new turn, attached at the tip of the active path — or of the branch it names — as it
    stands when it starts."""

    EDIT = "edit"
    """§7.3's edit: new words beneath the edited message's own parent."""

    REGENERATE = "regenerate"
    """§7.3's alternative response: the same words again, sampling varied."""


class TurnRequestMode(StrEnum):
    """How a submission meets a turn already running (§7.9)."""

    QUEUE = "queue"
    """"Do this next, after you finish." The default. The running turn is untouched."""

    STEER = "steer"
    """"Stop and handle this now." The running turn is interrupted, keeps what it already
    produced, and this runs next, ahead of everything queued."""


class TurnRequestStatus(StrEnum):
    """Where a submission is in its life (§7.9). Three terminal states, one live one each
    side of the start."""

    PENDING = "pending"
    """Waiting its turn. Not yet a message — the model cannot see it — and its author may
    still edit or withdraw it."""

    RUNNING = "running"
    """Started: its messages and its generation exist. At most one per thread."""

    DONE = "done"
    """Its generation reached a terminal state — complete, failed or stopped."""

    WITHDRAWN = "withdrawn"
    """Pulled back before it started — by its author, by moderation, or because its author
    lost access to the thread. Never charged."""

    REFUSED = "refused"
    """Could not be started when its turn came — the author's plan, role or window did
    not admit it then. Carries the typed reason. Never charged."""


class TurnRequest(Base):
    """One submission to a thread — the queue of §7.9, and the record of every turn.

    **A queued message is not a message.** It lives here until it starts, so nothing that
    reads the conversation — the model, a title, a memory judge — can see it early, and so
    its author can still change their mind. Starting it is what writes the `messages` rows
    and opens the generation, in one transaction under the thread's lock.

    **At most one running per thread, and the database says so** (`uq_turn_requests_running`).
    Every start takes the thread's lock and checks, and the partial unique index is what
    makes a race between two starts impossible rather than merely unlikely.

    **Everything a turn needs that a student chose is stored here, and nothing derived.**
    Their words, the scope, the skill, the kind. Their profile, memory, the thread's
    history and the dial are read when the turn starts or runs, because a queued turn
    should answer the conversation as it is when its turn comes, not as it was when it was
    typed.
    """

    __tablename__ = "turn_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_turn_requests_thread_id_threads"
        ),
        ForeignKeyConstraint(
            ["author_user_id"], ["users.id"], name="fk_turn_requests_author_user_id_users"
        ),
        ForeignKeyConstraint(
            ["generation_id"],
            ["generations.id"],
            name="fk_turn_requests_generation_id_generations",
        ),
        UniqueConstraint("generation_id", name="uq_turn_requests_generation_id"),
        # §26.3: a retried submission is the same submission.
        UniqueConstraint(
            "author_user_id",
            "idempotency_key",
            name="uq_turn_requests_author_user_id_idempotency_key",
        ),
        # The queue's own read: this thread's live requests, in order.
        Index("ix_turn_requests_thread_id_status_created_at", "thread_id", "status", "created_at"),
        Index(
            "uq_turn_requests_running",
            "thread_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    thread_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    author_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """Who submitted it — who the turn is authored by, metered against, and whose plan
    admits it when it starts (§16.5's no pooling)."""

    kind: Mapped[TurnRequestKind] = mapped_column(
        native_enum(TurnRequestKind, "turn_request_kind"), nullable=False
    )
    mode: Mapped[TurnRequestMode] = mapped_column(
        native_enum(TurnRequestMode, "turn_request_mode"), nullable=False
    )
    status: Mapped[TurnRequestStatus] = mapped_column(
        native_enum(TurnRequestStatus, "turn_request_status"), nullable=False
    )

    content: Mapped[str] = mapped_column(nullable=False)
    """The student's words. For a regeneration, the words of the message re-asked."""

    source_message_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The message an edit or a regeneration stands beside; null for a send."""

    parent_message_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """Where an edit or a regeneration attaches: the source message's own parent, null at
    a thread's root.

    For a send, the message whose branch it continues (`TurnRequest.through_message_id` on the
    wire, §7.3), or null for the active path. Either way a send attaches at its branch's tip *as
    it stands when the turn starts*, never at this message itself — so two sends queued on one
    branch follow each other rather than forking it."""

    scope: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)
    """§10.6's explicit scope as the request carried it — `{"kind", "ids"}` — or null."""

    attachment_ids: Mapped[list[str] | None] = mapped_column(JSONB, default=None)
    """The attachments this message carries, as ids in the order the student attached them, or
    null (§7.6, §7.7). Becomes `message_attachments` rows when the request becomes a message;
    kept here because the message does not exist until the turn starts (§7.9)."""

    skills: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), nullable=False
    )
    """The skills the student attached to this message, by identifier, in the order the library
    lists them (§15.6). Checked against the library when submitted; read back leniently when the
    turn starts (`services.skills.recall`), so a skill Eulen retired in between is skipped rather
    than failing a turn the student already sent. Becomes the user message's own `skills`."""

    instructions: Mapped[str | None] = mapped_column(default=None)
    """What the program calling through the Eulen Kit asked of this answer (§16.7), or null. Shown
    to the model below Eulen's own rules (`inference.caller`), never stored as a message."""

    reasoning_level: Mapped[str | None] = mapped_column(default=None)
    """The reasoning level a Kit caller chose for this answer, or null for the author's own. Held
    to the plan when the turn starts, as the author's own is (`TurnRunner.level_of`)."""

    idempotency_key: Mapped[str | None] = mapped_column(default=None)

    generation_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The generation this request started, once it has."""

    refusal: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)
    """Why a request was refused or withdrawn: `{"code", "details"}` in §26.3's typed
    vocabulary, never prose — the client words it in the student's language."""

    started_at: Mapped[datetime | None] = mapped_column(default=None)
    closed_at: Mapped[datetime | None] = mapped_column(default=None)
    """When it left `pending` for a terminal state other than running's own end."""

    resume_at: Mapped[datetime | None] = mapped_column(default=None)
    """When a pending submission its author's spent usage window refused may start, or null
    (`users.auto_resume`, founder decision 2026-12-13).

    Set when the request's turn came and a window was spent, to the instant the window has
    something left again (`Admission.reset_at`). The queue passes over it while the window is
    spent, and the stalled-turn sweep starts it within a minute of there being room: at that
    instant, or sooner where a new plan or bought credits make it. Its author's later submissions
    wait behind it, so their order holds; other participants' turns in a shared thread go ahead.
    Still `pending`: its author may reword or withdraw it while it waits, never charged."""

    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), nullable=False
    )


class WorkRecordRow(Base):
    """One version of a thread's work record (`eulen/chat/work.py`, §8.6.1, §32.123).

    **A version per refresh, never an update in place.** Each row covers the thread through one
    message (`through_message_id`); a turn reads the newest whose message is on its own lineage,
    so a fork never reads a record of a branch it does not have (§7.3), and the rows of a thread
    are the history of how its work went.

    **Claimed before it is written** (§24.3): the maintenance job inserts the row with no record
    first, under the unique `(thread_id, through_message_id)`, and spends nothing unless the insert
    was its own. A row whose record stayed null is a claim whose call failed, and is never read.

    Derived from the thread's own messages — never memory or the profile — so it carries nothing
    one participant of a shared thread could not already read (§16.5.1). Retained with the thread
    under §4.6's indefinite posture, and exported with the account that owns the thread (§25.4).
    """

    __tablename__ = "work_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_work_records_thread_id_threads"
        ),
        ForeignKeyConstraint(
            ["through_message_id"],
            ["messages.id"],
            name="fk_work_records_through_message_id_messages",
        ),
        UniqueConstraint(
            "thread_id",
            "through_message_id",
            name="uq_work_records_thread_id_through_message_id",
        ),
        # A turn's read: this thread's newest record, deepest first.
        Index("ix_work_records_thread_id_through_sequence", "thread_id", "through_sequence"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    thread_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    through_message_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    through_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    """The covered message's `sequence`: the depth a turn orders its candidates by."""

    record: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), default=None)
    """The record (`work.Record`), or null for a claim whose call has not landed or failed — SQL's
    `NULL`, by which `work.latest_on` passes a claim over, never the JSON value `null`."""


class AnswerRating(StrEnum):
    """Whether a reader found an answer helpful (§7.10)."""

    HELPFUL = "helpful"
    NOT_HELPFUL = "not_helpful"


class FeedbackReason(StrEnum):
    """Why an answer was not helpful, as the reader chose from a short list (§7.10).

    **The list may grow**, and a client must show an identifier it does not know as nothing
    rather than fail: a reason added later is a new chip, not a new shape. Stored as text
    (`answer_feedback.reasons`) rather than as a native enum for that reason, so adding one is a
    code change and never a migration.
    """

    INCORRECT = "incorrect"
    NOT_WHAT_I_ASKED = "not_what_i_asked"
    HARD_TO_FOLLOW = "hard_to_follow"
    SOURCES_DONT_SUPPORT = "sources_dont_support"
    TOO_LONG = "too_long"
    UNSAFE = "unsafe"
    """Unsafe or harmful (founder decision, 2026-12-14)."""


class AnswerFeedback(Base, UserScopedMixin):
    """`answer_feedback`: one reader's rating of one answer (§7.10, migration 0086).

    **One row per answer per account** — the primary key — so a second rating replaces the
    first (`chat.feedback.record`) and removing it deletes the row. Any participant who can read
    the answer may rate it, and each reads back their own only: a rating is used to judge answer
    quality inside Eulen and is never shown to another member of a group (founder decision,
    2026-12-14).

    `reasons` only with `not_helpful` and `note` at most 1,000 characters are checked here as well
    as at the route, for `messages.content`'s reason: a constraint outlives the code that
    currently protects it. Both keys cascade on delete; neither row is ever hard-deleted today
    (§4.6, §7.4). Retained with the account, exported with it (§25.4), and copied onto a departed
    member's snapshot with the answer it rates (`service.snapshot`).
    """

    __tablename__ = "answer_feedback"
    __table_args__ = (
        PrimaryKeyConstraint("message_id", "user_id", name="pk_answer_feedback"),
        ForeignKeyConstraint(
            ["message_id"],
            ["messages.id"],
            name="fk_answer_feedback_message_id_messages",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_answer_feedback_user_id_users",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "rating = 'not_helpful' OR cardinality(reasons) = 0",
            name="reasons_only_when_not_helpful",
        ),
        CheckConstraint("note IS NULL OR char_length(note) <= 1000", name="note_is_bounded"),
    )

    message_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The answer rated — always an assistant message."""

    rating: Mapped[AnswerRating] = mapped_column(
        native_enum(AnswerRating, "answer_rating"), nullable=False
    )

    reasons: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), nullable=False
    )
    """`FeedbackReason` values, in the order chosen, without repeats; empty unless `not_helpful`."""

    note: Mapped[str | None] = mapped_column(default=None)
    """The reader's own words, trimmed, or null. Untrusted text: never logged, never sent to a
    model."""

    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now(), nullable=False
    )
    """When the rating was last set."""
