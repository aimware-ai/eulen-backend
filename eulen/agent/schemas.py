"""Request and response bodies for Phase 10's `/v1` surface (§26.2, §26.3)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from eulen.agent.models import (
    CouncilStatus,
    DeepResearchStatus,
    DeepResearchStopReason,
    GroupRole,
    ReportResolution,
    ScheduleKind,
    SkillProvenance,
    TaskKind,
    TaskStatus,
)
from eulen.workspace.diagrams import InlineDiagram

# --------------------------------------------------------------------- Deep Research ---


class DeepResearchRequest(BaseModel):
    """`POST /v1/threads/{id}/deep-research` (§12.2).

    `confirmed` is a server-enforced precondition, not client courtesy: a request
    without it is refused outright, before any reservation.
    """

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    confirmed: bool = False


class DeepResearchResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    thread_id: uuid.UUID
    status: DeepResearchStatus
    query: str
    batches_completed: int
    confidence: Decimal | None
    stop_reason: DeepResearchStopReason | None
    message_id: uuid.UUID | None
    started_at: datetime | None
    finished_at: datetime | None
    cancel_requested: bool = False
    """The student asked for this to stop and it has not finished stopping: the run is still
    `running` until the worker that holds it closes it, which it does before its next provider
    call."""


# ----------------------------------------------------------------------------- Council ---


class CouncilRequest(BaseModel):
    """`POST /v1/council/sessions` (§13.2).

    `thread_id` is optional context, not an attachment to a conversation: Council stays a
    top-level surface keyed by its own id (§13.1), and a session posed as a bare question
    carries none. Where one is given, the caller must be able to read that thread and its
    recent messages travel with the question (`eulen/agent/context`), under the same
    boundaries Deep Research's own context has — no memory, no private profile, and no
    personal-material passage a shared thread would not already have shown.
    """

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1)
    thread_id: uuid.UUID | None = None


class CouncilTakeResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    stage: str
    agent_role: str | None
    content: str
    diagrams: tuple[InlineDiagram, ...] = ()
    """This take's diagram blocks, judged exactly as a chat answer's are (§16.4.1) — see
    `MessageResponse.diagrams` for how a client draws them."""


class CouncilResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    question: str
    status: CouncilStatus
    takes: list[CouncilTakeResponse] = Field(default_factory=list)
    finished_at: datetime | None
    cancel_requested: bool = False


# ---------------------------------------------------------------- agent tasks ---


class TaskRequest(BaseModel):
    """`POST /v1/tasks` (§14.1, §14.2)."""

    model_config = ConfigDict(extra="forbid")

    thread_id: uuid.UUID
    kind: TaskKind
    instruction: str = Field(min_length=1)
    schedule_kind: ScheduleKind
    timezone: str
    rrule: str | None = None
    deadline_at: datetime | None = None
    monitoring_target_url: str | None = None
    skill_id: uuid.UUID | None = None


class TaskResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: TaskKind
    instruction: str
    status: TaskStatus
    schedule_kind: ScheduleKind
    timezone: str
    rrule: str | None
    next_run_at: datetime
    deadline_at: datetime | None
    consecutive_failures: int
    check_credits: Decimal | None
    """The most one check of an ordinary page costs a student, in credits — set for a monitoring
    task, null for any other kind (§18.8: a standing charge names its cost before it is
    committed). It is a ceiling: a page a plain request can read costs nothing, and the figure
    is what a page that needs the hosted fetch costs, `0` where this deployment has none. A PDF
    costs this much again for every page read, up to the deployment's cap. Charged only when a
    check completes, and a check that finds nothing new completes."""


class TaskRunResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    scheduled_instant: datetime
    started_at: datetime | None
    finished_at: datetime | None
    status: str
    result_ref: str | None
    surfaced: bool
    failure_reason: str | None
    credits_settled: Decimal | None
    """What this run charged the student, in credits — `0` for a check that could not read its
    page and for one that was skipped, so a run that cost nothing says so."""


# --------------------------------------------------------------------------- skills ---


class SkillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1)
    body: str = Field(min_length=1)


class SkillPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    body: str | None = None


class SkillResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    provenance: SkillProvenance
    name: str
    description: str
    owned_by_me: bool


class PublicationDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    listed: bool
    note: str | None = None


# ---------------------------------------------------------------------- study groups ---


class StudyGroupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class StudyGroupResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    name: str
    owner_user_id: uuid.UUID
    role: GroupRole
    """The caller's own role in this group (§16.5)."""

    open_reports: int | None
    """Reports awaiting the owner's decision — for the owner only, `null` for everyone
    else. How an owner learns a report is waiting (§16.5), since §17.4's six notification
    categories are decided and none of them is this."""

    members_may_steer_others: bool
    """Whether participants may stop or steer each other's running turns (§7.9). Binds the
    owner too; anyone may always stop or steer their own."""


class StudyGroupPatch(BaseModel):
    """`PATCH /v1/study-groups/{id}` — the owner's settings (§7.9)."""

    model_config = ConfigDict(extra="forbid")

    members_may_steer_others: bool


class InviteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: GroupRole = GroupRole.CONTRIBUTOR


class InviteResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    token: str
    """Plaintext, returned once — the invite row stores only its hash (§16.5, §19.6's
    pattern)."""

    expires_at: datetime


class OpenInviteResponse(BaseModel):
    """One invite still able to admit someone (§16.5): a seat the owner has spoken for.
    Never the token, which was shown once and is stored only as a hash."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    role: GroupRole
    created_at: datetime
    expires_at: datetime


class RedeemInviteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1)


class MemberResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    group_id: uuid.UUID
    user_id: uuid.UUID
    role: GroupRole
    display_name: str | None
    """The name the member chose for themselves, or null where they set none (§5.4's
    optional profile). What a client renders a shared thread's authors by."""


class ReportRequest(BaseModel):
    """`POST /v1/study-groups/{id}/reports` (§16.5)."""

    model_config = ConfigDict(extra="forbid")

    message_id: uuid.UUID
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] | None = None
    """What the reporter wants the owner to know. Read by the owner and nobody else."""


class ReportResponse(BaseModel):
    """One report, as the owner reads it — and as the reporter is told it was filed."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    group_id: uuid.UUID
    thread_id: uuid.UUID
    message_id: uuid.UUID
    reporter_user_id: uuid.UUID
    reported_user_id: uuid.UUID
    note: str | None
    resolution: ReportResolution | None
    resolved_at: datetime | None
    created_at: datetime


__all__ = [
    "CouncilRequest",
    "CouncilResponse",
    "CouncilTakeResponse",
    "DeepResearchRequest",
    "DeepResearchResponse",
    "InviteRequest",
    "InviteResponse",
    "MemberResponse",
    "OpenInviteResponse",
    "PublicationDecisionRequest",
    "RedeemInviteRequest",
    "ReportRequest",
    "ReportResponse",
    "SkillPatch",
    "SkillRequest",
    "SkillResponse",
    "StudyGroupPatch",
    "StudyGroupRequest",
    "StudyGroupResponse",
    "TaskRequest",
    "TaskResponse",
    "TaskRunResponse",
]
