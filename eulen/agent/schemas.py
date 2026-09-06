"""Request and response bodies for Phase 10's `/v1` surface (§26.2, §26.3)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from eulen.agent.models import (
    CouncilStatus,
    DeepResearchStatus,
    DeepResearchStopReason,
    GroupRole,
    ScheduleKind,
    SkillProvenance,
    TaskKind,
    TaskStatus,
)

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


# ----------------------------------------------------------------------------- Council ---


class CouncilRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1)


class CouncilTakeResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    stage: str
    agent_role: str | None
    content: str


class CouncilResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    question: str
    status: CouncilStatus
    takes: list[CouncilTakeResponse] = Field(default_factory=list)
    finished_at: datetime | None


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

    name: str = Field(min_length=1, max_length=200)


class StudyGroupResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    name: str
    owner_user_id: uuid.UUID


class InviteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: GroupRole = GroupRole.CONTRIBUTOR


class InviteResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    token: str
    """Plaintext, returned once — the invite row stores only its hash (§16.5, §19.6's
    pattern)."""

    expires_at: datetime


class RedeemInviteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1)


class MemberResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    user_id: uuid.UUID
    role: GroupRole


__all__ = [
    "CouncilRequest",
    "CouncilResponse",
    "CouncilTakeResponse",
    "DeepResearchRequest",
    "DeepResearchResponse",
    "InviteRequest",
    "InviteResponse",
    "MemberResponse",
    "PublicationDecisionRequest",
    "RedeemInviteRequest",
    "SkillPatch",
    "SkillRequest",
    "SkillResponse",
    "StudyGroupRequest",
    "StudyGroupResponse",
    "TaskRequest",
    "TaskResponse",
    "TaskRunResponse",
]
