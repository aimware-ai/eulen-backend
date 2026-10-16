"""The agentic-capability tables of §4.2: Deep Research, Council, agent tasks, skills
and study groups (§12–§16.5).

**One package, five surfaces, one convention each already set by earlier phases.**
Every table here follows §4.2's two standing rules (`created_at` via `Base`, an indexed
`user_id` via `UserScopedMixin` on every genuinely user-scoped table) and the
expand-migrate-contract discipline the rest of the schema already keeps (§30.4).

**What is deliberately *not* a foreign key, and why.** `council_takes.generation_id` and
`scheduled_tasks.thread_id` both name a row in another package's table by id without a
`ForeignKeyConstraint` — the first because it is a correlation id for one model call
rather than a row this package could ever need to join against structurally (the same
reason `credit_ledger.reservation_id` is not a foreign key: append-only history must not
become undeletable through a constraint enforced by a row nobody is entitled to touch),
and the second because a task's originating thread may be soft-deleted or belong to
another phase's retention policy without invalidating the task itself. Every genuine
structural reference — `deep_research_runs.thread_id`, `council_sessions.user_id`,
`scheduled_tasks.skill_id`, `study_group_members.group_id` — is a real constraint.

**Dormancy is never a stored status** (§32.58). No table below carries a "paused" or
"suspended" flag a job would have to set and unset — `scheduled_tasks.status` is the
*task's own* lifecycle (a student pausing or cancelling it), never a projection of the
owner's subscription tier. Whether a dormant task, skill or membership may currently act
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
    Enum,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base, UserScopedMixin


def _enum(python_type: type[StrEnum], name: str) -> Enum:
    """A native Postgres enum storing the members' values, not their names."""
    return Enum(
        python_type,
        name=name,
        native_enum=True,
        values_callable=lambda enum_type: [member.value for member in enum_type],
    )


def _credits() -> Numeric[Decimal]:
    """§4.2's credit-column precision, matching `eulen/accounts/metering.py` exactly —
    a run's reserved and settled credits must round the same way the ledger row they
    are reconciled against does."""
    return Numeric(18, 6)


# --------------------------------------------------------------------- Deep Research ---


class DeepResearchStatus(StrEnum):
    """A run's lifecycle (§12.3). Durable, resumable, cancellable — one status column
    is the whole of what a client or a reattaching dispatcher needs to know."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class DeepResearchStopReason(StrEnum):
    """Why a run stopped (§12.3, §32.47). Recorded so a saturating query and a
    ceiling-bound one are distinguishable after the fact rather than both just "done"."""

    SATURATED = "saturated"
    """The confidence signal crossed the threshold — the ordinary, successful stop."""

    BATCH_CEILING = "batch_ceiling"
    CREDIT_CEILING = "credit_ceiling"
    SEARCH_CEILING = "search_ceiling"
    """The run's search allowance — its queries or its results — was spent. Distinct from
    `SATURATED`: a run that could not search any more has not shown that there is nothing
    more to find."""

    CANCELLED = "cancelled"
    FAILED = "failed"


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
        _enum(DeepResearchStatus, "deep_research_status"), nullable=False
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
        _enum(DeepResearchStopReason, "deep_research_stop_reason"), default=None
    )

    reservation_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The credit reservation this run was admitted against (§18.5). Not a foreign key,
    for the reason `generations.reservation_id` is not one (§4.2)."""

    credits_reserved: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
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


# ----------------------------------------------------------------------------- Council ---


class CouncilStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class CouncilStage(StrEnum):
    """Which of §13.2's three steps one row records."""

    TAKE = "take"
    """An independent agent's first-pass answer, before seeing any other take."""

    REVIEW = "review"
    """One agent's review of the *others'* takes (§13.2 step 3)."""

    SYNTHESIS = "synthesis"
    """The single final pass, in Eulen's own first-person voice (§13.2 step 4)."""


class CouncilSession(Base, UserScopedMixin):
    """§13.2's `council_sessions`: one per question.

    Deliberately carries no `thread_id`. Council is "an independent, top-level
    surface... not a mode inside Chat" (§13.1), and its own reattachment channel is
    keyed by this row's own id through the same `GenerationStream` mechanism a
    generation's is (§7.5) — a second Redis role for one more id-keyed stream would be
    the same mechanism under a second name.
    """

    __tablename__ = "council_sessions"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_council_sessions_user_id_users"),
        UniqueConstraint(
            "user_id", "idempotency_key", name="uq_council_sessions_user_id_idempotency_key"
        ),
        Index("ix_council_sessions_user_id_created_at", "user_id", "created_at"),
        Index("ix_council_sessions_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    idempotency_key: Mapped[str | None] = mapped_column(default=None)
    """The client's `Idempotency-Key`, or null (§26.3). Unique per student, so a resend
    convenes one Council rather than two, for the reason `deep_research_runs`' identical
    column records."""

    question: Mapped[str] = mapped_column(nullable=False)

    context: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB, default=None)
    """The recent messages of the thread the student grounded this session in, as region C, or
    null for a session posed as a bare question (§13.2, founder 2026-10-13).

    Council remains "an independent, top-level surface... not a mode inside Chat" (§13.1): the
    session carries no thread, only what that thread said when the session was admitted — read
    once under the boundaries `eulen/agent/context.py` keeps (no memory, no private profile),
    sized into the hold, and replayed by every call and every resumed attempt. Stored rather than
    re-read so a message posted while the session waits cannot change what it sends or what its
    hold covers. `jsonb` in `eulen/agent/checkpoint.py`'s message form."""

    status: Mapped[CouncilStatus] = mapped_column(
        _enum(CouncilStatus, "council_status"), nullable=False
    )

    reasoning_effort: Mapped[str] = mapped_column(nullable=False)
    """The wire effort this session ran at (§13.4), stored as text for the reason
    `generations.reasoning_effort` is (§9.5's ladder has already been corrected once
    against the route's real vocabulary)."""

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
        _enum(CouncilStage, "council_stage"), nullable=False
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
    row, so there is no `generations` row to reference."""

    generation_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """Superseded by `provider_request_id`, and no longer written or read: it held a locally
    minted id that named no call. Kept because the previous release still writes it during a
    rolling deploy — §30.4's expand-then-contract — and dropped by a migration in a later
    release, once no running version writes it."""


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
            ["skill_id"], ["skills.id"], name="fk_scheduled_tasks_skill_id_skills"
        ),
        Index("ix_scheduled_tasks_user_id_status", "user_id", "status"),
        Index("ix_scheduled_tasks_next_run_at", "next_run_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    thread_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The session a task was handed off from, where one exists (§14.1 item 3). Not a
    foreign key: a task must survive that thread being soft-deleted or, for a recurring
    task created outside any conversation, never having had one at all."""

    kind: Mapped[TaskKind] = mapped_column(_enum(TaskKind, "task_kind"), nullable=False)

    instruction: Mapped[str] = mapped_column(nullable=False)
    """The standing instruction, in the student's own words."""

    skill_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """A skill this task runs under, or null (§14.2)."""

    schedule_kind: Mapped[ScheduleKind] = mapped_column(
        _enum(ScheduleKind, "task_schedule_kind"), nullable=False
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
    """How far ahead of `deadline_at` this task prepares, in minutes (§14.1).

    A one-shot `deadline` task's occurrence is `deadline_at - prepare_before_minutes`, not
    `deadline_at` — the preparation is meant to be read and acted on *before* the date, not
    on it. `0` prepares at the deadline. Ignored for a recurring task, whose occurrences come
    from its rule. The subtraction is an absolute offset from an aware instant, so a DST
    transition between now and the deadline moves nothing.

    The default is one day, and it is a `server_default` so a task created before this column
    existed carries it too — **its already-scheduled occurrence is left where it was**, since
    moving a pending deadline task could fire it immediately; only occurrences computed after
    the migration apply the lead."""

    status: Mapped[TaskStatus] = mapped_column(_enum(TaskStatus, "task_status"), nullable=False)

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


class TaskRunStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    """The entitlement re-check at dispatch time found the owner could not currently
    run this task (§14.5) — recorded rather than silently dropped, so a dormant
    student's history says why nothing ran."""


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
        _enum(TaskRunStatus, "task_run_status"), nullable=False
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


# --------------------------------------------------------------------------- Skills ---


class SkillProvenance(StrEnum):
    """§15.1's three-tier matrix, matching the tier matrix exactly."""

    PLATFORM = "platform"
    AGENT_CREATED = "agent_created"
    USER_CREATED = "user_created"


class SkillStatus(StrEnum):
    ACTIVE = "active"
    DORMANT = "dormant"
    """A user-created or shareable skill on a downgraded account (§15.5, §32.58).
    Invisible in the catalog and un-invokable; restored intact on re-upgrade. Set by
    the same computed-at-use-time check every other dormancy state is, never
    materialised by a background sweep — this column exists only because, unlike a
    subscription tier, a skill genuinely can be user-toggled off independent of any
    downgrade, and the two states must not be conflated at the schema level either."""


class Skill(Base):
    """§15's `skills`. Not user-scoped in §4.2's sense: a platform skill has no owner,
    and `owner_user_id` (nullable) is where an agent-created or user-created one's does
    live — the same `owner_user_id`-not-`user_id` naming `attachments` uses for exactly
    the same reason (§4.2, §32.22): the column is not "whose data is this" but "who may
    author it," and a platform skill answers "nobody."""

    __tablename__ = "skills"
    __table_args__ = (
        ForeignKeyConstraint(["owner_user_id"], ["users.id"], name="fk_skills_owner_user_id_users"),
        ForeignKeyConstraint(
            ["adopted_from_skill_id"], ["skills.id"], name="fk_skills_adopted_from_skill_id_skills"
        ),
        Index("ix_skills_owner_user_id", "owner_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)

    provenance: Mapped[SkillProvenance] = mapped_column(
        _enum(SkillProvenance, "skill_provenance"), nullable=False
    )

    name: Mapped[str] = mapped_column(nullable=False)

    description: Mapped[str] = mapped_column(nullable=False)
    """The bounded, catalog-facing description (§15.3) — region A's stable text.
    Bounded at the application layer by `SKILL_DESCRIPTION_MAX_CHARACTERS`, so the
    catalog's per-skill cost stays the ~30 tokens §15.3 costs it at."""

    body: Mapped[str] = mapped_column(nullable=False)
    """The full instruction, loaded only on invocation (§15.3) and entering context in
    region B as ordinary user-role content (§15.2, §32.50)."""

    status: Mapped[SkillStatus] = mapped_column(_enum(SkillStatus, "skill_status"), nullable=False)

    adopted_from_skill_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The published skill this one was adopted from, or null (§15.4). **Provenance
    only — adoption copies the body at adoption time**, so this column never changes
    what an adopter's own row means; a later edit by the original author leaves every
    adopter's copy exactly as it was."""

    updated_at: Mapped[datetime | None] = mapped_column(default=None)
    """When a user-created skill's own author last edited it, or null. Distinct from
    `created_at`, which never changes and is what an adoption's own timestamp is."""


class SkillPublicationStatus(StrEnum):
    PENDING = "pending"
    LISTED = "listed"
    REJECTED = "rejected"


class SkillPublication(Base):
    """§15.4's `skill_publications`: the lightweight content review a skill passes
    before public listing — never a re-litigation of whether it can do anything
    dangerous, which it structurally cannot (§15.2)."""

    __tablename__ = "skill_publications"
    __table_args__ = (
        ForeignKeyConstraint(
            ["skill_id"], ["skills.id"], name="fk_skill_publications_skill_id_skills"
        ),
        ForeignKeyConstraint(
            ["reviewer_id"], ["users.id"], name="fk_skill_publications_reviewer_id_users"
        ),
        Index("ix_skill_publications_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    skill_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    status: Mapped[SkillPublicationStatus] = mapped_column(
        _enum(SkillPublicationStatus, "skill_publication_status"), nullable=False
    )

    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The staff account that decided this, or null while `pending` (§15.4)."""

    decision_note: Mapped[str | None] = mapped_column(default=None)

    decided_at: Mapped[datetime | None] = mapped_column(default=None)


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
    """The Escape student who created this group (§16.5). Ownership never transfers —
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

    role: Mapped[GroupRole] = mapped_column(_enum(GroupRole, "study_group_role"), nullable=False)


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
        _enum(GroupRole, "study_group_invite_role"), nullable=False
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
    dismissing it. **It raises no notification**: §17.4's six categories are decided, and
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

    resolution: Mapped[ReportResolution | None] = mapped_column(
        _enum(ReportResolution, "study_group_report_resolution"), default=None
    )
    resolved_at: Mapped[datetime | None] = mapped_column(default=None)
    """Both null while the report is open; both set, together, when the owner closes it."""


class StudyGroupEventKind(StrEnum):
    """What happened to a group (§16.5): the changes to who is in it and what is shared
    into it. Nothing here is a notification (§17.4's six categories are decided)."""

    CREATED = "created"
    INVITED = "invited"
    INVITE_REVOKED = "invite_revoked"
    JOINED = "joined"
    LEFT = "left"
    REMOVED = "removed"
    THREAD_SHARED = "thread_shared"
    THREAD_UNSHARED = "thread_unshared"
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
    kind: Mapped[StudyGroupEventKind] = mapped_column(
        _enum(StudyGroupEventKind, "study_group_event_kind"), nullable=False
    )

    actor_user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """Who did it. Equal to `subject_user_id` for a member who joined or left."""

    subject_user_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """Whom it was done to — the member who joined, left or was removed — or null where it
    concerned no one in particular (an invite issued, the group created or deleted)."""

    thread_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The thread a share or unshare concerned."""

    role: Mapped[GroupRole | None] = mapped_column(
        _enum(GroupRole, "study_group_role"), default=None
    )
    """The role an invite offered or a member joined at."""


__all__ = [
    "CouncilSession",
    "CouncilStage",
    "CouncilStatus",
    "CouncilTake",
    "DeepResearchRun",
    "DeepResearchStatus",
    "DeepResearchStopReason",
    "GroupRole",
    "ReportResolution",
    "ScheduleKind",
    "ScheduledTask",
    "Skill",
    "SkillProvenance",
    "SkillPublication",
    "SkillPublicationStatus",
    "SkillStatus",
    "StudyGroup",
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
