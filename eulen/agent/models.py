"""The agentic-capability tables of §4.2: Deep Research, Council, agent tasks and study
groups (§12–§16.5). Skills have no table: Eulen's library is code (`services.skills`), and a
row records which skills it carries by identifier (§32.112).

**One package, five surfaces, one convention each already set by earlier phases.**
Every table here follows §4.2's two standing rules (`created_at` via `Base`, an indexed
`user_id` via `UserScopedMixin` on every genuinely user-scoped table) and the
expand-migrate-contract discipline the rest of the schema already keeps (§30.4).

**What is deliberately *not* a foreign key, and why.** `scheduled_tasks.thread_id` names a
row in another package's table by id without a `ForeignKeyConstraint`, because a task's
originating thread may be soft-deleted or belong to another phase's retention policy
without invalidating the task itself. `council_takes.provider_request_id` is the
provider's correlation id for one model call, not a row this package could join against
(§13.2). Every genuine
structural reference — `deep_research_runs.thread_id`, `council_sessions.user_id`,
`study_group_members.group_id` — is a real constraint.

**Dormancy is never a stored status** (§32.58). No table below carries a "paused" or
"suspended" flag a job would have to set and unset — `scheduled_tasks.status` is the
*task's own* lifecycle (a student pausing or cancelling it), never a projection of the
owner's subscription tier. Whether a dormant task or membership may currently act
is computed at the point of use from the live subscription, exactly as
`eulen/accounts/entitlements.py` already computes it for everything else.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from eulen.accounts.models import COURSE_LINKED
from eulen.chat.agent_reads import CouncilStatus, DeepResearchStatus, DeepResearchStopReason
from eulen.data.base import Base, UnknownEnumValue, UserScopedMixin, native_enum, read_tolerant_enum


def _credits() -> Numeric[Decimal]:
    """§4.2's credit-column precision, matching `eulen/accounts/metering.py` exactly —
    a run's reserved and settled credits must round the same way the ledger row they
    are reconciled against does."""
    return Numeric(18, 6)


# --------------------------------------------------------------------- Deep Research ---
#
# A run's status and stop reason are declared beneath `chat` (`chat.agent_reads`), because a
# thread's read describes the runs still working in it (§7.1) and `chat` may not import this
# block. This table stores them, and this module exports them as its own vocabulary.


class DeepResearchRun(Base, UserScopedMixin):
    """§12.3's `deep_research_runs`: a durable, resumable, cancellable job."""

    __tablename__ = "deep_research_runs"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_deep_research_runs_user_id_users"),
        ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_deep_research_runs_thread_id_threads"
        ),
        UniqueConstraint(
            "user_id", "idempotency_key", name="uq_deep_research_runs_user_id_idempotency_key"
        ),
        Index("ix_deep_research_runs_user_id_created_at", "user_id", "created_at"),
        # The recovery sweep's query: runs that are not finished.
        Index("ix_deep_research_runs_status", "status"),
        # A thread's runs that are not finished: its read (§7.1) and a departure's payers
        # (§16.5.1).
        Index("ix_deep_research_runs_thread_id_status", "thread_id", "status"),
        # The report a message is (§16.4): a thread's read asks for every message on its path,
        # an export for one.
        Index("ix_deep_research_runs_message_id", "message_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    idempotency_key: Mapped[str | None] = mapped_column(default=None)
    """The client's `Idempotency-Key`, or null (§26.3). Unique per student: a resend finds
    the run it already started rather than opening and holding for a second. Nullable and
    so unconstrained for the many deployments and clients that send none — Postgres treats
    nulls as distinct, exactly as `generations.idempotency_key` relies on."""

    thread_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The thread this run's progress streams into and its report is written to
    (§12.3). A real foreign key: unlike a scheduled task, a run has no life beyond the
    conversation that asked for it."""

    message_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The assistant message carrying the finished report, or null until it exists
    (§7.5's "streams progress into the thread's SSE channel" needs somewhere for the
    finished answer to land once the stream ends — the same role `generations.message_id`
    plays for an ordinary turn). Not a foreign key, for the reason `generations.
    reservation_id` is not one: the run must remain queryable after a retention policy
    or a soft-delete touches the message it produced."""

    status: Mapped[DeepResearchStatus] = mapped_column(
        native_enum(DeepResearchStatus, "deep_research_status"), nullable=False
    )

    query: Mapped[str] = mapped_column(nullable=False)
    """The student's original question, verbatim (§12.3)."""

    plan: Mapped[dict[str, object] | None] = mapped_column(JSONB, default=None)
    """The structured research plan the planning call produced, or null before it has
    run (§12.3). `jsonb` because a plan's shape is this module's own concern, not a set
    of columns another package would ever query against."""

    batches_completed: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )

    confidence: Mapped[Decimal | None] = mapped_column(Numeric(6, 5), default=None)
    """§12.3's stop-condition value at the last batch, or null before the first one."""

    stop_reason: Mapped[DeepResearchStopReason | None] = mapped_column(
        native_enum(DeepResearchStopReason, "deep_research_stop_reason"), default=None
    )

    reservation_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The credit reservation this run was admitted against (§18.5). Not a foreign key,
    for the reason `generations.reservation_id` is not one (§4.2)."""

    credits_reserved: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
    """What a run held before its work, before §32.155. Written by nothing now, because
    nothing is held; the column goes in the contract migration a release later (§30.4)."""

    credits_settled: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
    """What the run actually cost, settled against work performed on cancellation
    (§12.3, §18.5) — never the full reservation for a run stopped early."""

    started_at: Mapped[datetime | None] = mapped_column(default=None)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)

    checkpoint: Mapped[dict[str, object] | None] = mapped_column(JSONB, default=None)
    """What the run has done so far (`eulen/agent/checkpoint.py`): written in the transaction
    that records each finished round, so an interrupted run resumes from its last round. `jsonb`
    because its shape is this module's own concern."""

    cancel_requested_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the student asked for this to stop, or null. A request, not a status: the executor
    (or, with none alive, the cancel route) finalises it under the row lock, so a cancel and the
    delivery of a result are decided by whichever takes the lock first and can never both
    happen (`eulen/agent/runs.py`)."""

    lease_token: Mapped[uuid.UUID | None] = mapped_column(default=None)
    lease_expires_at: Mapped[datetime | None] = mapped_column(default=None)
    """The claim one executor holds on this row. Every write an executor makes about the run is
    fenced by `lease_token`, so one that stalled past `lease_expires_at` and was replaced can no
    longer change it. Null when nobody is working the run."""

    dispatches: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    """How many times the run has been handed to the queue; names the job
    (`run_deep_research:{id}:{n}`), so one dispatch retried is one job and a recovery sweep's is
    another."""

    trail_seq: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    """The last position given out on the run's activity trail (`eulen/agent/trail.py`).

    Kept here rather than read back as the trail's highest row, because a resumed run deletes the
    rows of the work it is about to redo, and a position must never be handed out twice: a client
    tells an item it holds, and the reset that drops it, apart by position alone."""


class DeepResearchTrailItem(Base):
    """`deep_research_trail_items`: one step of a run's activity trail, as its student is shown
    it (`eulen/agent/trail.py`, migration 0087).

    Written as the run works, one short transaction per item fenced by the run's lease, so a
    reopened page reads what a live one was shown. `seq` orders a run's items and is unique within
    it; `data` is the kind's own fields, exactly as a client receives them. `document_id` is the
    document a `source` item names, kept so a resumed run still names each source once, and never
    sent to a client. The rows go with their run.
    """

    __tablename__ = "deep_research_trail_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id"],
            ["deep_research_runs.id"],
            name="fk_deep_research_trail_items_run_id_deep_research_runs",
            ondelete="CASCADE",
        ),
        UniqueConstraint("run_id", "seq", name="uq_deep_research_trail_items_run_id_seq"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    """`trail.TrailKind`'s value. Text rather than a native enum: the kinds may grow, and a
    release rolled back past a new one skips those rows rather than failing the whole read."""

    sub_question: Mapped[int | None] = mapped_column(Integer, default=None)
    """The sub-question the step served, numbered from 1 as the plan lists them, or null for the
    question as a whole and for a step that serves no one sub-question."""

    document_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    data: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)


# ----------------------------------------------------------------------------- Council ---
#
# A session's status is declared beneath `chat` (`chat.agent_reads`), for the reason a Deep
# Research run's is: a thread's read lists the sessions still working in it.


class CouncilStage(StrEnum):
    """Which of §13.2's three steps one row records."""

    TAKE = "take"
    """An independent agent's first-pass answer, before seeing any other take."""

    REVIEW = "review"
    """One agent's review of the *others'* takes (§13.2 step 3)."""

    SYNTHESIS = "synthesis"
    """The single final pass, in Eulen's own first-person voice (§13.2 step 4)."""


class CouncilSession(Base, UserScopedMixin):
    """§13.2's `council_sessions`: one per question, asked in a thread.

    Council is a mode of Chat (founder, 2026-12-15, superseding §13.1's earlier "independent,
    top-level surface... not a mode inside Chat"): a session is started from a thread, its
    progress is that thread's student's to follow on the session's own stream, keyed by this
    row's id through the same `GenerationStream` mechanism a generation's is (§7.5), and its
    answer is delivered into the thread as an assistant message (`message_id`).
    """

    __tablename__ = "council_sessions"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_council_sessions_user_id_users"),
        ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_council_sessions_thread_id_threads"
        ),
        UniqueConstraint(
            "user_id", "idempotency_key", name="uq_council_sessions_user_id_idempotency_key"
        ),
        Index("ix_council_sessions_user_id_created_at", "user_id", "created_at"),
        Index("ix_council_sessions_status", "status"),
        # A thread's sessions that are not finished: its read (§7.1) and a departure's payers
        # (§16.5.1).
        Index("ix_council_sessions_thread_id_status", "thread_id", "status"),
        # The answer a message is: a thread's read asks for every message on its path.
        Index("ix_council_sessions_message_id", "message_id"),
        # A completed session whose answer is not yet in Chat: what the recovery sweep looks for
        # each minute (`council.deliver_undelivered`). Partial, because nearly every completed
        # session has its message.
        Index(
            "ix_council_sessions_undelivered",
            "id",
            postgresql_where=text("status = 'completed' AND message_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    idempotency_key: Mapped[str | None] = mapped_column(default=None)
    """The client's `Idempotency-Key`, or null (§26.3). Unique per student, so a resend
    convenes one Council rather than two, for the reason `deep_research_runs`' identical
    column records."""

    thread_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The thread the session was asked in, where its answer is delivered (§13.2; founder,
    2026-12-15). A real foreign key, as `deep_research_runs.thread_id` is: a session has no life
    beyond the conversation that asked for it. A completed session posed before Council became a
    mode of Chat was given a thread of its own by migration 0088 (founder, 2026-12-15).

    Null on a session posed before then that ended with no answer (failed or cancelled), which
    has no conversation to show; and on one still waiting or running then, or opened by the
    previous application version since (expand-only, §30.4), until it first starts and is given a
    thread of its own (`council._own_thread`) — or, completed by that version, until the
    recovery sweep delivers its answer (`council.deliver_undelivered`). Every session this
    version opens names its thread."""

    message_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The assistant message carrying the answer, or null until it is delivered — written in the
    transaction that completes the session. Not a foreign key, for `deep_research_runs.
    message_id`'s reason."""

    question: Mapped[str] = mapped_column(nullable=False)

    context: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB, default=None)
    """The recent messages of the session's thread, as region C, or null where it had none
    (§13.2, founder 2026-10-13).

    What the thread said when the session was admitted — read once under the boundaries
    `eulen/agent/context.py` keeps (no memory, no private profile), and
    replayed by every call and every resumed attempt. Stored rather than re-read so a message
    posted while the session waits cannot change what it sends. `jsonb`
    in `eulen/agent/checkpoint.py`'s message form."""

    status: Mapped[CouncilStatus] = mapped_column(
        native_enum(CouncilStatus, "council_status"), nullable=False
    )

    reasoning_effort: Mapped[str] = mapped_column(nullable=False)
    """The wire effort this session ran at (§13.4), stored as text for the reason
    `generations.reasoning_effort` is (§9.5's ladder has already been corrected once
    against the route's real vocabulary)."""

    skills: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), nullable=False
    )
    """The skills the student asked this session to follow, by identifier (§15.6)."""

    applied_skills: Mapped[list[str] | None] = mapped_column(ARRAY(Text), default=None)
    """The skills the deliberation follows — the student's, then any Eulen picked for a
    category they left empty — or null until that choice has been made (§15.6).

    Written once, by the first executor to reach the takes, and read back by any that resumes the
    session, so a resumed deliberation follows the skills its first takes followed and the
    selection call is paid for once."""

    reservation_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    credits_reserved: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
    credits_settled: Mapped[Decimal | None] = mapped_column(_credits(), default=None)

    finished_at: Mapped[datetime | None] = mapped_column(default=None)

    cancel_requested_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the student asked for this to stop, or null. A request, not a status: the executor
    (or, with none alive, the cancel route) finalises it under the row lock, so a cancel and the
    delivery of a result are decided by whichever takes the lock first and can never both
    happen (`eulen/agent/runs.py`)."""

    lease_token: Mapped[uuid.UUID | None] = mapped_column(default=None)
    lease_expires_at: Mapped[datetime | None] = mapped_column(default=None)
    """The claim one executor holds on this row. Every write an executor makes about the run is
    fenced by `lease_token`, so one that stalled past `lease_expires_at` and was replaced can no
    longer change it. Null when nobody is working the run."""

    dispatches: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    """How many times the run has been handed to the queue; names the job
    (`run_deep_research:{id}:{n}`), so one dispatch retried is one job and a recovery sweep's is
    another."""

    trail_seq: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    """The last position given out on the session's activity trail
    (`eulen/agent/council_trail.py`), as `deep_research_runs.trail_seq` is for a run's."""


class CouncilTrailItem(Base):
    """`council_trail_items`: one step of a session's activity trail, as its student is shown it
    (`eulen/agent/council_trail.py`, migration 0088).

    Written in the transaction that keeps the work it reports — a take or a review with its row
    in `council_takes` — fenced by the session's lease, so a reopened page reads what a live one
    was shown and a resumed session never shows a step twice. `seq` orders a session's items and
    is unique within it; `perspective` is the panelist's `council_takes.position`, or null for a
    step about the whole deliberation; `data` is the kind's own fields, exactly as a client
    receives them. The rows go with their session.
    """

    __tablename__ = "council_trail_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id"],
            ["council_sessions.id"],
            name="fk_council_trail_items_session_id_council_sessions",
            ondelete="CASCADE",
        ),
        UniqueConstraint("session_id", "seq", name="uq_council_trail_items_session_id_seq"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    """`council_trail.CouncilTrailKind`'s value. Text rather than a native enum, for
    `deep_research_trail_items.kind`'s reason."""

    perspective: Mapped[int | None] = mapped_column(Integer, default=None)
    data: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)


class CouncilTake(Base):
    """§13.2's `council_takes`: one row per agent take and per cross-review, plus the
    synthesis (§13.2, §13.3).

    Not user-scoped: every row is read through its session, whose ownership is checked
    once (the same asymmetry `messages` and `generations` already carry, §4.2).
    """

    __tablename__ = "council_takes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id"],
            ["council_sessions.id"],
            name="fk_council_takes_session_id_council_sessions",
        ),
        Index("ix_council_takes_session_id_created_at", "session_id", "created_at"),
        # One take per panelist per stage: what lets a take be stored the moment it completes,
        # and a resumed session find which it still owes.
        UniqueConstraint(
            "session_id", "stage", "position", name="uq_council_takes_session_id_stage_position"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    session_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    stage: Mapped[CouncilStage] = mapped_column(
        native_enum(CouncilStage, "council_stage"), nullable=False
    )

    position: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    """Which panelist this take or review belongs to (0-based), and `0` for the synthesis.
    The order a deliberation is read in; `created_at` cannot give one, because every row a
    transaction writes shares its instant."""

    agent_role: Mapped[str | None] = mapped_column(default=None)
    """The panelist's short label for a take or review (§13.3) — `council.PANELIST_LABELS`
    — or null for the synthesis pass, which speaks in Eulen's own voice rather than as a
    panelist. **The label, never the role prompt**: a take's prompt is Eulen's internal
    instruction to the model and is not returned to a student (§26.3)."""

    content: Mapped[str] = mapped_column(nullable=False)

    provider_request_id: Mapped[str | None] = mapped_column(default=None)
    """The provider's own request id for the one model call that produced this row, or null
    where the provider returned none (§13.2).

    The provider's id rather than a locally-minted one: a correlation id nothing else can be
    matched against names no call at all. This is the same identifier the ledger's cost row
    carries for the call (`ModelCall.provider_request_id`), so a take can be traced to what
    it cost. Not a foreign key: a Council take is not a chat turn and creates no `messages`
    row, so there is no `generations` row to reference. It supersedes `generation_id`, a locally
    minted id that named no call, dropped by migration 0039."""


# ----------------------------------------------------------- Agent tasks & scheduler ---


class TaskKind(StrEnum):
    """§14.1's three genuinely distinct shapes under one umbrella."""

    RECURRING_MONITORING = "recurring_monitoring"
    DEADLINE_PREP = "deadline_prep"
    PARALLEL_RESEARCH = "parallel_research"


class ScheduleKind(StrEnum):
    RECURRING = "recurring"
    DEADLINE = "deadline"


class TaskStatus(StrEnum):
    """A task's own lifecycle — never a projection of its owner's subscription
    (§32.58). A paused-by-downgrade task is still `active`; the dispatcher re-checks
    entitlement at dispatch time instead (§14.5)."""

    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class ScheduledTask(Base, UserScopedMixin):
    """§14.2's `scheduled_tasks`, layered on `eulen/data/scheduling.py`'s generic
    due-work mechanism rather than replacing it."""

    __tablename__ = "scheduled_tasks"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_scheduled_tasks_user_id_users"),
        ForeignKeyConstraint(
            ["course_id"], ["courses.id"], name="fk_scheduled_tasks_course_id_courses"
        ),
        # A course page's listing of one student's scheduled tasks (`course_id`).
        Index(
            "ix_scheduled_tasks_user_id_course_id",
            "user_id",
            "course_id",
            postgresql_where=text(COURSE_LINKED),
        ),
        UniqueConstraint(
            "user_id", "idempotency_key", name="uq_scheduled_tasks_user_id_idempotency_key"
        ),
        Index("ix_scheduled_tasks_user_id_status", "user_id", "status"),
        Index("ix_scheduled_tasks_next_run_at", "next_run_at"),
        # The task list: "mine, newest first", walked by cursor in `(created_at, id)` order
        # (§26.3).
        Index("ix_scheduled_tasks_user_id_created_at", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    idempotency_key: Mapped[str | None] = mapped_column(default=None)
    """The client's `Idempotency-Key` on `POST /v1/tasks`, or null (§26.3). Unique per student,
    so a resend creates one task — and opens one thread for it — rather than two, for the reason
    `council_sessions`' identical column records."""

    thread_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The session a task was handed off from, where one exists (§14.1 item 3). Not a
    foreign key: a task must survive that thread being soft-deleted or, for a recurring
    task created outside any conversation, never having had one at all."""

    kind: Mapped[TaskKind] = mapped_column(native_enum(TaskKind, "task_kind"), nullable=False)

    course_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The catalogue course this belongs to (`accounts.models.Course`), or null. Set by the
    student, from a course's page or a picker; it changes what a course page lists and, for a
    conversation, what its turns are about. Never anyone else's to read."""

    instruction: Mapped[str] = mapped_column(nullable=False)
    """The standing instruction, in the student's own words."""

    skills: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), nullable=False
    )
    """The skills the student chose for this task, by identifier (§15.6). Every run follows them,
    plus any Eulen picks for a category they left empty; read back leniently, so a skill Eulen
    retires later is skipped rather than failing the task."""

    schedule_kind: Mapped[ScheduleKind] = mapped_column(
        native_enum(ScheduleKind, "task_schedule_kind"), nullable=False
    )

    rrule: Mapped[str | None] = mapped_column(default=None)
    """The recurrence rule for a `recurring` task, or null for a one-shot `deadline`
    task (§14.2)."""

    timezone: Mapped[str] = mapped_column(nullable=False)
    """The IANA timezone every instant on this row is evaluated in (§14.2). **Explicit
    and required, never inferred** — an inferred timezone silently misfires for a
    travelling student."""

    next_run_at: Mapped[datetime] = mapped_column(nullable=False)
    deadline_at: Mapped[datetime | None] = mapped_column(default=None)

    prepare_before_minutes: Mapped[int] = mapped_column(
        Integer, server_default=text("1440"), nullable=False
    )
    """How far ahead of `deadline_at` this task starts preparing, in minutes (§14.1).

    A one-shot `deadline` task's first occurrence is `deadline_at - prepare_before_minutes`, not
    `deadline_at` — the preparation is meant to be read and acted on *before* the date, not
    on it. A deadline-prep task runs again at each later rung (`tasks.PREPARATION_RUNGS`), which
    is computed and never stored. `0` prepares at the deadline. Ignored for a recurring task,
    whose occurrences come from its rule. The subtraction is an absolute offset from an aware
    instant, so a DST transition between now and the deadline moves nothing.

    The column's default is one day — the API's own is its caller's (`schemas.lead_minutes`) —
    and it is a `server_default` so a task created before this column
    existed carries it too — **its already-scheduled occurrence is left where it was**, since
    moving a pending deadline task could fire it immediately; only occurrences computed after
    the migration apply the lead."""

    status: Mapped[TaskStatus] = mapped_column(
        native_enum(TaskStatus, "task_status"), nullable=False
    )

    last_run_at: Mapped[datetime | None] = mapped_column(default=None)
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )

    monitoring_target_url: Mapped[str | None] = mapped_column(default=None)
    """The pinned URL a `recurring_monitoring` task watches, or null for the other two
    kinds (§14.3)."""

    monitoring_fingerprint: Mapped[str | None] = mapped_column(default=None)
    """The last known structural fingerprint of the watched region, for §14.3's
    adaptive element relocation. "Eulen's version persists the structural fingerprint
    on the task row" rather than in a local file, which is the wrong shape for an
    ephemeral container (§14.3, §32.48)."""

    rescheduled_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the student last changed when this task runs (`PUT /v1/tasks/{id}`) — its rule or
    timezone, or a one-shot task's deadline or lead — or null for a task whose schedule is the
    one it was created with.

    The instant its recurrence is walked from (`anchor`). A rule's `DTSTART` fills in whatever
    the rule leaves unsaid and is where `COUNT` starts counting (`scheduling._anchor`), so an
    edited rule is anchored at the edit: "weekly, five times" then means five from the edit,
    not five from the day the task was first made. An edit that leaves the rule and zone alone
    leaves this alone too."""

    @property
    def anchor(self) -> datetime:
        """The fixed `DTSTART` this task's recurrence is walked from (`scheduling._anchor`): the
        last schedule edit, or the task's creation where it was never edited."""
        return self.rescheduled_at if self.rescheduled_at is not None else self.created_at


class TaskRunStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    """The entitlement re-check at dispatch time found the owner could not currently
    run this task (§14.5) — recorded rather than silently dropped, so a dormant
    student's history says why nothing ran."""


class TaskRunFailure(StrEnum):
    """Why one occurrence degraded or failed, as a stable code (frontend-driven enhancement,
    2026-12-09).

    `task_runs.failure_reason` is English prose a developer reads; this is what a client words
    in the student's language, so it never parses the prose. Every site that writes a
    `failure_reason` writes one of these beside it, in the same transaction. Stored as text, as
    `exports.error_reason`'s codes are (0071): a value added later is one more string, never an
    enum migration, and a previous release reads it as an opaque string.
    """

    TARGET_LOST = "target_lost"
    """A monitoring check could not read its page: behind a login, not a public page, could
    not be fetched, a block page, too large to read, or restyled to nothing (§14.3). The
    watched thing's own failure, so it advances the self-pause."""

    TARGET_REMOVED = "target_removed"
    """The site says the watched page is gone — a `404`/`410`, or the hosted rung's `removed`
    verdict (§14.3). Also the watched thing's own failure."""

    NOT_ATTEMPTED = "not_attempted"
    """The check did not happen: the host asked Eulen to slow down, or the one rung that could
    read the page was unavailable (§14.3). A fact about Eulen, never about the page."""

    WINDOW_FULL = "window_full"
    """The student's usage could not cover this occurrence, so it was skipped: a window with
    nothing left (§18.8), or no room under the 31-day cost ceiling (§32.107)."""

    ALLOWANCE_EXHAUSTED = "allowance_exhausted"
    """A monitoring check skipped because what Eulen absorbs for this account's unfinished work
    is used up for now; it recovers within days (§18.9, §32.78)."""

    INTERNAL_ERROR = "internal_error"
    """Eulen's own fault stopped this occurrence. Never advances the self-pause."""

    ACCOUNT_SHUT_OUT = "account_shut_out"
    """An operator has suspended or closed the account (§5.8), so the occurrence was skipped."""

    ACCOUNT_DELETED = "account_deleted"
    """The account was deleted; the task ended with it (§4.6)."""

    NOT_ENTITLED = "not_entitled"
    """The dormant skip: the owner's plan does not currently include agent tasks (§14.5)."""

    CONSENT_REQUIRED = "consent_required"
    """The account has not accepted the Terms and the Privacy Policy in force (§5.7)."""

    RESEARCH_NOT_STARTED = "research_not_started"
    """A parallel-research occurrence could not start its research run: the account's plan or
    usage could not run one right now (§14.1 item 3)."""

    RESEARCH_FAILED = "research_failed"
    """The research run a parallel-research occurrence launched ended without a report
    (`deep_research._report_origin`)."""

    WRITING_FAILED = "writing_failed"
    """A deadline-prep increment's writing call did not come back (§14.1 item 2)."""

    NO_THREAD = "no_thread"
    """A parallel-research occurrence of a task with no thread to research into."""

    SCHEDULE_INVALID = "schedule_invalid"
    """The task's stored schedule cannot continue safely, so it paused after this occurrence
    (`tasks._advance`, §14.2)."""


class TaskRun(Base):
    """§14.2's `task_runs`, idempotent per `(task_id, scheduled_instant)`."""

    __tablename__ = "task_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["task_id"], ["scheduled_tasks.id"], name="fk_task_runs_task_id_scheduled_tasks"
        ),
        UniqueConstraint(
            "task_id", "scheduled_instant", name="uq_task_runs_task_id_scheduled_instant"
        ),
        Index("ix_task_runs_task_id_started_at", "task_id", "started_at"),
        # The task result a message is (§16.4), asked for as `deep_research_runs.message_id` is.
        Index("ix_task_runs_result_ref", "result_ref"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    task_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    scheduled_instant: Mapped[datetime] = mapped_column(nullable=False)
    """The RFC-3339 UTC instant this run was due at (§14.2) — the idempotency key's
    other half, alongside `task_id`. A dispatcher retry names the same instant, so the
    unique constraint above is what makes a redelivered dispatch a no-op rather than a
    second run."""

    started_at: Mapped[datetime | None] = mapped_column(default=None)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)

    status: Mapped[TaskRunStatus] = mapped_column(
        native_enum(TaskRunStatus, "task_run_status"), nullable=False
    )

    result_ref: Mapped[str | None] = mapped_column(default=None)
    """Where this run's result lives — a thread/message id, an export key — or null for
    a run that surfaced nothing (§14.2)."""

    surfaced: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), nullable=False)
    """Whether this run produced something worth showing the student (§14.1). Silence
    is the default; a result is the exception — this is the column that distinction is
    read from."""

    credits_settled: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
    """What the student was charged for this run, in credits (§18.9).

    A recurring-monitoring run always records a figure: what its check cost when it
    completed — a check that found nothing new included, because verified silence is the
    service (§32.78) — and `0` for one that could not read its target or was skipped. Null
    where no figure was recorded: a run skipped for dormancy or stopped by an internal error,
    and a parallel-research run, which is charged as the Deep Research run it launches."""

    failure_reason: Mapped[str | None] = mapped_column(default=None)
    """Why this run could not locate its target or otherwise degraded (§14.3), or null.

    Set for every run that did not complete its check, so a run with a reason is never
    read as "nothing new" — the two are different facts, and §14.3 forbids reporting the
    first when the truth is the second. Null with `surfaced` false is a completed check
    that found nothing, which is charged."""

    failure_code: Mapped[str | None] = mapped_column(default=None)
    """`failure_reason` as a stable code (`TaskRunFailure`), or null — written beside it, in the
    same transaction, wherever a reason is written. Null on a run recorded before the code
    existed (migration 0076 backfills only what is unambiguous)."""

    result_message_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The message this run's result was delivered as, or null: a deadline-prep increment, a
    monitoring digest delivered to a thread, and a parallel-research report once its run
    completes.

    `result_ref` overloads three meanings — a message id, a research-run id, raw text — and
    stays as it was for the notifications that read it; this and the two columns below are the
    same facts, typed. Not a foreign key, for the reason `deep_research_runs.message_id` is not
    one: a run's history must survive what a retention policy does to the message."""

    research_run_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The Deep Research run a parallel-research occurrence launched, or null — kept after the
    run completes, when `result_ref` moves on to the report's message. Not a foreign key: the
    occurrence's history outlives anything that happens to the run's row."""

    result_excerpt: Mapped[str | None] = mapped_column(default=None)
    """The result's text, only where it was not delivered as a message — a monitoring change
    on a task with no thread, or whose digest could not be posted — or null."""


# ---------------------------------------------------------------------- Study groups ---


class GroupRole(StrEnum):
    """§16.5's three permissions — the minimum the blueprint names, and no more."""

    OWNER = "owner"
    CONTRIBUTOR = "contributor"
    READER = "reader"


class StudyGroup(Base):
    """§16.5's `study_groups`. Not user-scoped: a group belongs to no single account
    once it has more than one member, and `owner_user_id` names the creator rather than
    claiming exclusive ownership the way §4.2's convention would imply."""

    __tablename__ = "study_groups"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_user_id"], ["users.id"], name="fk_study_groups_owner_user_id_users"
        ),
        # How many live groups an owner holds (`study_group_max_owned`).
        Index("ix_study_groups_owner_user_id", "owner_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    owner_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The Max student who created this group (§16.5). Ownership never transfers —
    the blueprint's minimum permission set gives an owner "manage, remove, delete" and
    names no succession mechanism."""

    name: Mapped[str] = mapped_column(nullable=False)

    members_may_steer_others: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    """Whether a participant may stop or steer *another* participant's running turn (§7.9).

    Off by default, and it binds the owner exactly as it binds everyone else: a running
    turn is work its author asked for and is paying for, and cutting it short is not a
    moderation act — the owner moderates by hiding what was said and removing who said it.
    Anyone may always stop or steer their own turn, whatever this says.
    """

    deleted_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the owner deleted the group (§16.5's "delete"), or null while it exists.

    **A flag, not a row deletion**, for the reason `threads.archived_at` is one: retention
    is indefinite and nothing in this schema is destroyed by a student's action (§4.6).
    Deleting a group unshares every thread shared into it and leaves every membership,
    invite and report exactly as it was — the reports especially, because a record that a
    member reported content is what an abuse investigation needs, and it must not vanish
    because the group it was filed in did. A deleted group is invisible to every route and
    no invite into it redeems.
    """


class StudyGroupMember(Base):
    """§16.5's `study_group_members`. **Carries no status column** (§32.58) — whether a
    member may currently act is computed from their live subscription at the point of
    use, never stored here, so a downgrade never requires a write to this table."""

    __tablename__ = "study_group_members"
    __table_args__ = (
        ForeignKeyConstraint(
            ["group_id"], ["study_groups.id"], name="fk_study_group_members_group_id_study_groups"
        ),
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_study_group_members_user_id_users"
        ),
        UniqueConstraint("group_id", "user_id", name="uq_study_group_members_group_id_user_id"),
        Index("ix_study_group_members_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    group_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    role: Mapped[GroupRole] = mapped_column(
        native_enum(GroupRole, "study_group_role"), nullable=False
    )


class StudyGroupInvite(Base):
    """§16.5's single-use, expiring signed invite — never an open link, because one
    leak would make a private study thread world-readable."""

    __tablename__ = "study_group_invites"
    __table_args__ = (
        ForeignKeyConstraint(
            ["group_id"], ["study_groups.id"], name="fk_study_group_invites_group_id_study_groups"
        ),
        ForeignKeyConstraint(
            ["created_by"], ["users.id"], name="fk_study_group_invites_created_by_users"
        ),
        ForeignKeyConstraint(
            ["redeemed_by"], ["users.id"], name="fk_study_group_invites_redeemed_by_users"
        ),
        UniqueConstraint("token_hash", name="uq_study_group_invites_token_hash"),
        # A group's seats: its members plus its invites still waiting to be redeemed.
        Index("ix_study_group_invites_group_id", "group_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    group_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    token_hash: Mapped[str] = mapped_column(nullable=False)
    """A hash of the invite token, never the token itself (§19.6's activation-key
    pattern, reused here) — a leaked database row must not be a leaked invite."""

    role: Mapped[GroupRole] = mapped_column(
        native_enum(GroupRole, "study_group_invite_role"), nullable=False
    )
    """Which role this invite admits the redeemer at. Never `owner`: an invite creates
    a member, and ownership has no succession mechanism (see `StudyGroup`)."""

    created_by: Mapped[uuid.UUID] = mapped_column(nullable=False)

    expires_at: Mapped[datetime] = mapped_column(nullable=False)

    redeemed_at: Mapped[datetime | None] = mapped_column(default=None)
    redeemed_by: Mapped[uuid.UUID | None] = mapped_column(default=None)

    revoked_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the owner withdrew this invite before anyone redeemed it, or null. A revoked
    invite is a row like any other (§4.6) — it stops redeeming and stops holding a seat
    (`study_groups.create_invite`), and the record that it was issued stays."""


class ReportResolution(StrEnum):
    """How the owner closed a report (§16.5's report → owner removal)."""

    MEMBER_REMOVED = "member_removed"
    """The owner removed the reported member — the remedy §16.5 names."""

    DISMISSED = "dismissed"
    """The owner read the report and kept the member."""


class StudyGroupReport(Base):
    """§16.5's "report": a member flags a message in a shared thread to the group's owner.

    The owner is the group's only moderator, so a report is a durable row the owner reads
    from `GET /v1/study-groups/{id}/reports` and resolves by removing the member or
    dismissing it. **It raises no notification**: §17.4's categories are decided, and
    none of them is this — the owner learns of an open report from the count their own
    group listing carries.

    `reported_user_id` is the message's author *as it was when reported*. It is stored
    rather than joined because it is the fact the owner's decision is about, and because
    removing that member resolves every open report against them in one predicate.
    """

    __tablename__ = "study_group_reports"
    __table_args__ = (
        ForeignKeyConstraint(
            ["group_id"], ["study_groups.id"], name="fk_study_group_reports_group_id_study_groups"
        ),
        ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name="fk_study_group_reports_message_id_messages"
        ),
        ForeignKeyConstraint(
            ["reporter_user_id"], ["users.id"], name="fk_study_group_reports_reporter_user_id_users"
        ),
        ForeignKeyConstraint(
            ["reported_user_id"], ["users.id"], name="fk_study_group_reports_reported_user_id_users"
        ),
        # One report per member per message: a repeated report is the same report, so a
        # member cannot flood the owner by pressing the button twice.
        UniqueConstraint(
            "message_id",
            "reporter_user_id",
            name="uq_study_group_reports_message_id_reporter_user_id",
        ),
        # The owner's list is "this group's reports, newest first".
        Index("ix_study_group_reports_group_id_created_at", "group_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    group_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    message_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    reporter_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    reported_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    note: Mapped[str | None] = mapped_column(default=None)
    """What the reporter chose to add, or null. Shown to the owner and to nobody else."""

    resolution: Mapped[ReportResolution | UnknownEnumValue | None] = mapped_column(
        read_tolerant_enum(ReportResolution, "study_group_report_resolution"), default=None
    )
    resolved_at: Mapped[datetime | None] = mapped_column(default=None)
    """Both null while the report is open; both set, together, when the owner closes it."""


class StudyGroupCardSet(Base):
    """One card set shared with one group (§16.5.2).

    A row beside the set, where a thread carries its group on itself: a set stays its owner's alone
    to study and change, so it may be shared with several groups, and nothing about the set changes
    when it is. Deleting the set takes the row with it (`ON DELETE CASCADE`), since the block that
    owns card sets does not know of groups.
    """

    __tablename__ = "study_group_card_sets"
    __table_args__ = (
        PrimaryKeyConstraint("group_id", "card_set_id", name="pk_study_group_card_sets"),
        ForeignKeyConstraint(
            ["group_id"],
            ["study_groups.id"],
            name="fk_study_group_card_sets_group_id_study_groups",
        ),
        ForeignKeyConstraint(
            ["card_set_id"],
            ["card_sets.id"],
            name="fk_study_group_card_sets_card_set_id_card_sets",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["shared_by"], ["users.id"], name="fk_study_group_card_sets_shared_by_users"
        ),
        Index("ix_study_group_card_sets_card_set_id", "card_set_id"),
        Index("ix_study_group_card_sets_shared_by", "shared_by"),
    )

    group_id: Mapped[uuid.UUID] = mapped_column()
    card_set_id: Mapped[uuid.UUID] = mapped_column()
    shared_by: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The set's owner, who shared it: only they can."""


class StudyGroupEventKind(StrEnum):
    """What happened to a group (§16.5): the changes to who is in it and what is shared
    into it. Nothing here is a notification (§17.4's categories are decided)."""

    CREATED = "created"
    INVITED = "invited"
    INVITE_REVOKED = "invite_revoked"
    JOINED = "joined"
    LEFT = "left"
    REMOVED = "removed"
    THREAD_SHARED = "thread_shared"
    THREAD_UNSHARED = "thread_unshared"
    CARD_SET_SHARED = "card_set_shared"
    CARD_SET_UNSHARED = "card_set_unshared"
    DELETED = "deleted"


class StudyGroupEvent(Base):
    """One entry in a group's append-only history (§16.5).

    **Why a log and not the membership row.** A member who leaves or is removed has their
    `study_group_members` row deleted — access is decided by that row's presence, in
    queries in two packages, and a row that stayed behind flagged "ended" would be one more
    predicate every one of them must remember. What is lost with the row is *who was in the
    group, when, and who took them out*, which is exactly what an abuse investigation asks
    (§25.4) and what a report's `reported_user_id` cannot answer alone. This table keeps it,
    written in the same transaction as the change, so the history and the state never
    disagree.

    Never updated, never deleted. Leaving a group by deleting the account (`§4.6`) and an
    owner's deletion of the group are events like the rest.
    """

    __tablename__ = "study_group_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["group_id"], ["study_groups.id"], name="fk_study_group_events_group_id_study_groups"
        ),
        ForeignKeyConstraint(
            ["actor_user_id"], ["users.id"], name="fk_study_group_events_actor_user_id_users"
        ),
        ForeignKeyConstraint(
            ["subject_user_id"], ["users.id"], name="fk_study_group_events_subject_user_id_users"
        ),
        ForeignKeyConstraint(
            ["thread_id"], ["threads.id"], name="fk_study_group_events_thread_id_threads"
        ),
        # A group's history, oldest first.
        Index("ix_study_group_events_group_id_created_at", "group_id", "created_at"),
        # One account's part in any group — what the platform export reads.
        Index("ix_study_group_events_actor_user_id", "actor_user_id"),
        Index("ix_study_group_events_subject_user_id", "subject_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    group_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    kind: Mapped[StudyGroupEventKind | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(StudyGroupEventKind, "study_group_event_kind"), nullable=False
    )

    actor_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """Who did it. Equal to `subject_user_id` for a member who joined or left."""

    subject_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """Whom it was done to — the member who joined, left or was removed — or null where it
    concerned no one in particular (an invite issued, the group created or deleted)."""

    thread_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The thread a share or unshare concerned."""

    card_set_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The card set a share or unshare concerned. Not a foreign key: a student may delete a set, and
    the history of its having been shared stays."""

    role: Mapped[GroupRole | UnknownEnumValue | None] = mapped_column(
        read_tolerant_enum(GroupRole, "study_group_role"), default=None
    )
    """The role an invite offered or a member joined at."""


__all__ = [
    "CouncilSession",
    "CouncilStage",
    "CouncilStatus",
    "CouncilTake",
    "CouncilTrailItem",
    "DeepResearchRun",
    "DeepResearchStatus",
    "DeepResearchStopReason",
    "DeepResearchTrailItem",
    "GroupRole",
    "ReportResolution",
    "ScheduleKind",
    "ScheduledTask",
    "StudyGroup",
    "StudyGroupCardSet",
    "StudyGroupEvent",
    "StudyGroupEventKind",
    "StudyGroupInvite",
    "StudyGroupMember",
    "StudyGroupReport",
    "TaskKind",
    "TaskRun",
    "TaskRunStatus",
    "TaskStatus",
]
