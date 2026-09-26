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

**Which §4.2 columns are here, and which wait.** `threads.shared_thread_id` arrives with
Phase 10, which owns study groups (§16.5) and is the phase that can populate it —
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

from sqlalchemy import (
    Boolean,
    Enum,
    ForeignKeyConstraint,
    Index,
    Integer,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from eulen.accounts.ledger import Purpose
from eulen.data.base import Base, UserScopedMixin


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
    FAILED = "failed"
    CANCELLED = "cancelled"


def _enum(python_type: type[StrEnum], name: str) -> Enum:
    """A native Postgres enum storing the members' values, not their names."""
    return Enum(
        python_type,
        name=name,
        native_enum=True,
        values_callable=lambda enum_type: [member.value for member in enum_type],
    )


class Thread(Base, UserScopedMixin):
    """§4.2's `threads`: one conversation."""

    __tablename__ = "threads"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_threads_user_id_users"),
        # The thread list is "mine, newest first" and nothing else (§26.2), and cursor
        # pagination walks it in exactly that order (§26.3).
        Index("ix_threads_user_id_created_at", "user_id", "created_at"),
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

    title_generated: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    """Whether Eulen has already titled this thread.

    Separate from `title is not null` because a student may rename a thread themselves,
    and a rename must not invite the generator to overwrite it on the next turn. This
    flag says "the automatic pass has run", which is the question the generator asks.
    """

    archived_at: Mapped[datetime | None] = mapped_column(default=None)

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

    role: Mapped[MessageRole] = mapped_column(_enum(MessageRole, "message_role"), nullable=False)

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

    detected_language: Mapped[str | None] = mapped_column(default=None)
    """The language this message was written in, as §10.2's router detected it (§7.8).

    §7.8: input language is stored per message and feeds exactly two things — dialect
    mirroring in the system prompt (§22.2) and language-specific retrieval behaviour
    (§10.5). **It never restricts input and it never switches the UI language**, which is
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
    constraint is what stops one existing.

    **This paragraph used to end "corpus chunks are replaced by re-ingestion rather than
    deleted, so this constrains nothing the product actually does." That was false, and it
    was measured false** during the reasoning-effort sweep (`eval/thinking/REPORT.md`
    §3.6). Three paths delete chunks outright, and every one of them can reach a chunk a
    released answer already cites:

    - `eulen/knowledge/external/materialise.py` deletes and rewrites a document's chunks
      when the source's body changes, deliberately, so superseded text cannot stay citable;
    - `eulen/chat/ingestion.py` and `eulen/workspace/ingestion.py` do the same when an
      attachment or a library item is re-ingested.

    When the constraint fires there, Postgres raises `ForeignKeyViolationError` and the
    external rung swallows it as "an external result could not be materialised" — so the
    student silently loses that source, and loses it again on every later turn, because the
    body will still differ.

    **The repair is a founder decision and is open**, because the two guarantees in tension
    are both real: a citation must stay resolvable, and superseded text must not stay
    retrievable. Superseding rather than deleting satisfies both and needs a column and a
    retrieval predicate; nothing here should be changed without that decision.
    """

    quote: Mapped[str] = mapped_column(nullable=False)
    """The span as the answer stated it — what was checked, not what the chunk says."""

    char_start: Mapped[int] = mapped_column(Integer, nullable=False)
    char_end: Mapped[int] = mapped_column(Integer, nullable=False)
    """Where `quote` sits inside the chunk's own `text`, or `(-1, -1)` where it does not.

    Offsets into the chunk rather than into the answer, because what a reader needs from
    a citation is the passage: §6.2 promises "exactly where the claim came from", and an
    offset into the answer would locate the claim rather than its source. The sentinel is
    what an unverified span carries — a failed citation has no position in the chunk, and
    a fabricated zero would read as the first character of it.
    """

    page: Mapped[int | None] = mapped_column(Integer, default=None)
    """The page the answer cited, or null where it cited none (§10.12 check 2).

    Stored as claimed rather than as corrected: the check is that the *cited* page falls
    within the chunk's span, and a column holding the chunk's own page would make that
    check compare a value against itself.
    """

    verified: Mapped[bool] = mapped_column(Boolean, nullable=False)
    """Whether both of §10.12's checks passed for this span."""


class Generation(Base, UserScopedMixin):
    """§4.2's `generations`: one model invocation, reattachable (§7.5).

    Created **before** the provider call (§7.2), so a client that dropped its connection
    can find the generation it has already been charged a reservation for, and so a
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
        _enum(GenerationStatus, "generation_status"), nullable=False
    )

    purpose: Mapped[Purpose] = mapped_column(_enum(Purpose, "model_purpose"), nullable=False)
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
    closed — so they record their cost to §25.2's per-call stream carrying *this* id,
    which is how `w_aux` stays measurable (§33.1 item 2) without a second debit against a
    student who already paid for the turn through it.

    Not a foreign key: `credit_ledger` is append-only and a generation must not become
    undeletable because its metering record is enforced by a constraint.
    """

    idempotency_key: Mapped[str | None] = mapped_column(default=None)
    """§26.3's key, as the client supplied it, or null where none was.

    A retried `POST` carrying a key that already exists returns the existing generation
    rather than opening a second one — so a flaky connection costs a reattachment, never
    a second reservation against the student's window (§18.5).
    """
