"""Request and response bodies for Phase 10's `/v1` surface (§26.2, §26.3)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from eulen.accounts.models import PresenceMode
from eulen.accounts.schemas import PictureResponse
from eulen.agent.models import (
    CouncilStatus,
    GroupRole,
    ReportResolution,
    ScheduleKind,
    TaskKind,
    TaskRunFailure,
    TaskStatus,
)
from eulen.agent.presence import PresenceState
from eulen.agent.scheduling import MAX_RULE_CHARACTERS
from eulen.chat.schemas import MAX_MESSAGE_CHARACTERS, DeepResearchResponse, TurnText
from eulen.services.diagrams import InlineDiagram
from eulen.services.skills import SkillCategory, SkillChoice

MAX_REQUEST_CHARACTERS: Final = 12_000
"""The bound on a research query, a Council question or a task instruction (§26.2).

These strings are tokenised to predict a cost, and that tokenisation runs on the API event
loop before any admission — so an unbounded one is a request that can spend the loop's
time on a body nobody would read. Twelve thousand characters is a long essay's worth,
comfortably past any question a student types, and small enough that the estimate it feeds
is cheap."""

RequestText = Annotated[TurnText, Field(max_length=MAX_REQUEST_CHARACTERS)]
"""One of those: written as a message is, with something in it to see, and shorter."""

# --------------------------------------------------------------------- Deep Research ---


class DeepResearchRequest(BaseModel):
    """`POST /v1/threads/{id}/deep-research` (§12.2).

    `confirmed` is a server-enforced precondition, not client courtesy: a request
    without it is refused outright, before any reservation.
    """

    model_config = ConfigDict(extra="forbid")

    query: RequestText
    confirmed: bool = False

    skills: SkillChoice = ()
    """Eulen's skills for this run, by identifier, at most one per category (§15.6). The plan may
    add one for a category left empty, and the research may load one while it runs; neither
    replaces one chosen here."""


# ----------------------------------------------------------------------------- Council ---


class CouncilRequest(BaseModel):
    """`POST /v1/threads/{id}/council` (§13.2): Council as a mode of Chat (founder, 2026-12-15).

    The thread is the path's: the student asks in it, its recent messages travel with the
    question (`eulen/agent/context`) under the same boundaries Deep Research's own context has —
    no memory, no private profile, and no personal-material passage a shared thread would not
    already have shown — and the answer is delivered into it. The question itself is not posted as
    a message: the answer's message names it to its student (`MessageResponse.council_question`).
    """

    model_config = ConfigDict(extra="forbid")

    question: RequestText

    skills: SkillChoice = ()
    """Eulen's skills for this deliberation, by identifier, at most one per category (§15.6).
    Eulen may add one for a category left empty before the first take; every take, review and
    the synthesis follow the same set."""


class CouncilTakeResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    stage: str
    position: int
    """This row's panelist within its stage, 0-based, and `0` for the synthesis.
    `council_takes.position` itself (§13.2): the order a deliberation is read in, what the
    `Take N` a review names refers to, and the `perspective_id` its trail steps carry. Not a
    model identity and not the panelist's role prompt — `agent_role` is the posture's own label.
    The read route returns rows in this order rather than by `created_at`, because every row one
    transaction writes shares its instant."""

    agent_role: str | None
    content: str
    diagrams: tuple[InlineDiagram, ...] = ()
    """This take's diagram blocks, judged exactly as a chat answer's are (§16.4.1) — see
    `MessageResponse.diagrams` for how a client shows them."""


class CouncilResponse(BaseModel):
    """`GET /v1/council/sessions/{id}`: one session, its student's alone, with every take and
    review in full — what a client shows behind a trail step's "read this perspective"."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    thread_id: uuid.UUID | None
    """The thread the answer is in: where the session was asked — for a session posed before
    Council became a mode of Chat, the thread migration 0088 gave it — or, where its student has
    since lost access to that thread, their own copy of it (§16.5.1). A link to the session leads
    to its conversation through this. Null on a session posed before then that ended with no
    answer (failed or cancelled) — a link to it falls back to Chat — and, until it starts, on one
    that was still waiting then or that the previous release opened since."""

    user_id: uuid.UUID
    question: str
    status: CouncilStatus
    message_id: uuid.UUID | None
    """The answer's message in `thread_id`, once delivered; null until then and for a session
    that ended without one."""

    takes: list[CouncilTakeResponse] = Field(default_factory=list)
    created_at: datetime
    finished_at: datetime | None
    skills: tuple[str, ...] = ()
    """The skills the deliberation follows, by identifier (§15.6) — the student's alone until
    Eulen has made its own choice before the first take."""

    cancel_requested: bool = False


# ---------------------------------------------------------------- agent tasks ---


class PreparationLead(StrEnum):
    """How far ahead of a one-shot deadline preparation starts (§14.1, §14.2).

    A `deadline_prep` task then runs again at each of 3 days and 1 day before the deadline that
    its lead has not already reached (`tasks.PREPARATION_RUNGS`, §32.134); a `parallel_research`
    task runs once, at the lead.

    A whole-deadline vocabulary rather than a raw minute count, so the value a client sends
    is one a student would recognise and a typo cannot schedule a preparation that is late by
    an arbitrary amount. `AT_DEADLINE` is the explicit zero: prepare at the deadline itself,
    preserved for a student who wants the task to run on the day and not before.
    """

    AT_DEADLINE = "at_deadline"
    ONE_HOUR = "one_hour"
    ONE_DAY = "one_day"
    THREE_DAYS = "three_days"
    ONE_WEEK = "one_week"


PREPARATION_LEAD_MINUTES: Final[dict[PreparationLead, int]] = {
    PreparationLead.AT_DEADLINE: 0,
    PreparationLead.ONE_HOUR: 60,
    PreparationLead.ONE_DAY: 24 * 60,
    PreparationLead.THREE_DAYS: 3 * 24 * 60,
    PreparationLead.ONE_WEEK: 7 * 24 * 60,
}
"""Each preset's lead in minutes, the single place a preset and a stored figure meet.

The stored column is the minute count, so a schedule's own computation (`tasks._next_for`)
needs no knowledge of this vocabulary; the enum is only the API's spelling of it."""


class _TaskSchedule(BaseModel):
    """What a student sets on a standing task and may later edit (§14.1, §14.2): shared by
    `TaskRequest` and `TaskUpdate`, which are validated by the same rules
    (`tasks._validated`)."""

    model_config = ConfigDict(extra="forbid")

    instruction: RequestText
    schedule_kind: ScheduleKind
    timezone: str
    rrule: str | None = Field(default=None, max_length=MAX_RULE_CHARACTERS)
    deadline_at: datetime | None = None
    prepare_before: PreparationLead | None = None
    """How far ahead of `deadline_at` a one-shot deadline task starts preparing (§14.1).

    Meaningful only for `schedule_kind=deadline` without a rule, where the first occurrence is
    `deadline_at - lead` rather than `deadline_at` — or at once, for a `deadline_prep` task
    created later than that; ignored for a recurring task, whose
    occurrences come from its rule. Left out, a `deadline_prep` task starts a week before and
    runs three times, and any other runs once, a day before (`lead_minutes`), so a student who
    says nothing gets work they can still act on rather than work that arrives with the
    deadline."""

    def lead_minutes(self, kind: TaskKind) -> int:
        """The lead a task of `kind` is stored with: the one named, or the kind's default."""
        default = (
            PreparationLead.ONE_WEEK if kind is TaskKind.DEADLINE_PREP else PreparationLead.ONE_DAY
        )
        return PREPARATION_LEAD_MINUTES[self.prepare_before or default]

    monitoring_target_url: str | None = None
    skills: SkillChoice = ()
    """Eulen's skills for every run of this task, by identifier, at most one per category
    (§15.6). Each run may add one of Eulen's own for a category left empty."""


class TaskRequest(_TaskSchedule):
    """`POST /v1/tasks` (§14.1, §14.2). `Idempotency-Key` is honoured: a resend creates one task.

    A refusal is `422 invalid_scope` with `details.code` one of `tasks.TaskRefusal`'s values —
    what a client words — and `details.reason`, the same refusal in English for a developer."""

    thread_id: uuid.UUID | None = None
    """The caller's own thread the task's results are delivered to, or absent — and then a
    private thread is opened for the task, named after its instruction, and the response's
    `thread_id` names it, so every result has a place to be read (frontend-driven enhancement,
    2026-12-09)."""

    kind: TaskKind

    run_now: bool = False
    """Run the task's one occurrence at once rather than on a schedule (frontend-driven
    enhancement, 2026-12-09). Only for a `deadline_prep` or `parallel_research` task with
    `schedule_kind=deadline` and neither `deadline_at` nor `rrule`: its occurrence is due the
    moment it is created, and the task completes after it. Anything else is refused with
    `run_now_not_allowed`."""

    course_id: uuid.UUID | None = None
    """The catalogue course a `deadline_prep` task prepares for — preparation for that course's
    exam. Every run is about it, and the cards it makes are filed under it. Fixed once created;
    on any other kind it is refused with `course_not_allowed`."""


class TaskUpdate(_TaskSchedule):
    """`PUT /v1/tasks/{id}`: the whole of what a student may change on an active or paused task,
    validated exactly as a create is (frontend-driven enhancement, 2026-12-09). A task's `kind`
    and thread are fixed. A task that is completed or cancelled is refused with
    `task_not_editable`."""


class TaskResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    kind: TaskKind
    instruction: str
    status: TaskStatus
    thread_id: uuid.UUID | None
    """The thread this task's results are delivered to — the caller's own, or the one opened for
    the task when none was given. Null only for a task created before every task had one."""

    course_id: uuid.UUID | None = None
    """The catalogue course a deadline-prep task prepares for, or null."""

    schedule_kind: ScheduleKind
    timezone: str
    rrule: str | None
    next_run_at: datetime
    """When the task's next occurrence is due — or, for a task no longer active, when the last
    one booked was due."""

    upcoming_runs: tuple[datetime, ...]
    """Every occurrence still to come, soonest first (§32.134): what is left of a one-shot
    `deadline_prep` task's preparations, the next one alone for a recurring task, and empty for a
    task that is not active. The first is `next_run_at`, until that run has ended."""

    deadline_at: datetime | None
    prepare_before_minutes: int
    """How far ahead of `deadline_at` this task starts preparing, in minutes — the stored figure a
    `PreparationLead` preset maps to (§14.1). `0` is `at_deadline`."""

    monitoring_target_url: str | None
    """The page a `recurring_monitoring` task watches, as it was stored (normalised); null for
    any other kind."""

    skills: tuple[str, ...] = ()
    """The skills the student chose for this task, by identifier (§15.6)."""
    consecutive_failures: int
    check_credits: Decimal | None
    """The most one check of an ordinary page costs a student, in credits — set for a monitoring
    task, null for any other kind (§18.8: a standing charge names its cost before it is
    committed). It is a ceiling: a page a plain request can read costs nothing, and the figure
    is what a page that needs the hosted fetch costs, `0` where this deployment has none. A PDF
    costs this much again for every page read, up to the deployment's cap. Charged only when a
    check completes, and a check that finds nothing new completes."""

    created_at: datetime
    last_run_at: datetime | None
    """When an occurrence of this task last ran, whatever it found; null for a task none of
    whose occurrences has run. A dormant skip is not a run."""


class TaskRunResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    scheduled_instant: datetime
    started_at: datetime | None
    finished_at: datetime | None
    status: str
    result_ref: str | None
    """Kept as it was for existing readers. A client reads the typed fields below instead."""

    surfaced: bool
    failure_reason: str | None
    """Why the run degraded, in English, for a developer. A client words `failure_code`."""

    failure_code: TaskRunFailure | None
    """Why the run degraded or failed, as a stable code a client words; null for a run that did
    not, and for a run recorded before codes existed (frontend-driven enhancement,
    2026-12-09)."""

    result_message_id: uuid.UUID | None
    """The message this run's result was delivered as: a deadline-prep increment, a monitoring
    digest posted to the task's thread, or a parallel-research report once its run completes."""

    research_run_id: uuid.UUID | None
    """The Deep Research run a parallel-research occurrence launched (`GET /v1/deep-research/
    {id}`), kept after it completes."""

    result_excerpt: str | None
    """The result's text, only where it was not delivered as a message — a monitoring change on
    a task with no thread, or whose digest could not be posted."""

    credits_settled: Decimal | None
    """What this run charged the student, in credits — `0` for a check that could not read its
    page and for one that was skipped, so a run that cost nothing says so."""


class TaskCapabilities(BaseModel):
    """`GET /v1/capabilities/tasks`: what a student can see before creating a task
    (frontend-driven enhancement, 2026-12-09). Whether their plan includes tasks at all is
    `GET /v1/capabilities`' entitlement; this answers every account the same way."""

    model_config = ConfigDict(frozen=True)

    max_standing: int
    """The most active and paused tasks one account may hold (`agent_tasks_max_per_user`)."""

    standing: int
    """How many the caller holds now — the same count a create is refused against."""

    monitoring_check_credits: Decimal
    """The most one check of a monitoring task costs, in credits — the figure every monitoring
    task's `check_credits` carries, here before one exists (§18.8)."""


# --------------------------------------------------------------------------- skills ---


class SkillResponse(BaseModel):
    """One of Eulen's skills, as a student chooses it (§15.6). Never its instruction."""

    model_config = ConfigDict(frozen=True)

    id: str
    """The identifier a request names it by, and the slash command a client offers (`/apa`)."""

    name: str
    description: str
    """In the student's own language (`users.preferred_language`)."""


class SkillCategoryResponse(BaseModel):
    """One category: at most one of its skills is active on any piece of work (§15.6)."""

    model_config = ConfigDict(frozen=True)

    id: SkillCategory
    name: str
    chat_only: bool
    """Whether these skills apply to a conversation and to nothing else: every other route
    answers one of them with `unknown_skill`."""

    skills: list[SkillResponse]


class SkillLibraryResponse(BaseModel):
    """`GET /v1/skills` — every skill Eulen offers, by category, the same on every plan."""

    model_config = ConfigDict(frozen=True)

    categories: list[SkillCategoryResponse]


class SkillMatchRequest(BaseModel):
    """`POST /v1/skills/match` — what a student has typed so far.

    Bounded as a chat message is (`chat.schemas.MAX_MESSAGE_CHARACTERS`), not as a request this
    block tokenises: a composer sends its draft as it stands, and a draft a student may send must
    not be refused the suggestions for it. What matching costs is bounded where it is done
    (`services.skills.MATCH_WINDOW_CHARACTERS`), not by refusing the text.
    """

    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=MAX_MESSAGE_CHARACTERS)


class SkillMatchResponse(BaseModel):
    """The skills the text names, by identifier, at most one per category and in the order the
    student mentioned them — what a composer offers to attach before the message is sent."""

    model_config = ConfigDict(frozen=True)

    skills: list[str]


MAX_NOTE_CHARACTERS: Final = 1_000
"""The ceiling on a note attached to a report: one person's sentence of context beside a row
someone else reads — a student reporting a message to a group's owner (`ReportRequest.note`)."""


# ---------------------------------------------------------------------- study groups ---


GroupName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
"""A study group's name, as its owner gives it at creation and at a rename."""


class StudyGroupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: GroupName


class StudyGroupResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    name: str
    owner_user_id: uuid.UUID
    role: GroupRole
    """The caller's own role in this group (§16.5)."""

    open_reports: int | None
    """Reports awaiting the owner's decision — for the owner only, `null` for everyone
    else. How an owner learns a report is waiting (§16.5), since §17.4's notification
    categories are decided and none of them is this."""

    members_may_steer_others: bool
    """Whether participants may stop or steer each other's running turns (§7.9). Binds the
    owner too; anyone may always stop or steer their own."""


class StudyGroupPatch(BaseModel):
    """`PATCH /v1/study-groups/{id}` — the owner's settings: the group's name, and whether
    participants may stop or steer each other's turns (§7.9). A field left out, or null, is
    left as it is; at least one is required, because an edit that changes nothing is a request
    that misunderstood the route."""

    model_config = ConfigDict(extra="forbid")

    name: GroupName | None = None
    members_may_steer_others: bool | None = None

    @model_validator(mode="after")
    def _names_something_to_change(self) -> StudyGroupPatch:
        if self.name is None and self.members_may_steer_others is None:
            raise ValueError(
                "A group edit changes its name, whether members may steer each other, or both."
            )
        return self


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

    token: str = Field(min_length=1, max_length=128)
    """Headroom over what the mints produce, not a format: `secrets.token_urlsafe` over
    `study_groups.TOKEN_BYTES` is 43 characters at the current 32 bytes. Nothing about
    parsing a token needs the bound; it is here so a redeem cannot hash and look up an
    unbounded string."""


class InvitePreviewRequest(RedeemInviteRequest):
    """`POST /v1/study-groups/invites/preview` — the token in a body, as a redeem carries it,
    never in a URL, so it stays out of every access log between the client and here."""


class InvitePreviewResponse(BaseModel):
    """What an invite is an invite to, before joining (§16.5). Never the group's id: the
    holder is not in it yet — and a member who joins with it is told the id by the
    `already_member` refusal."""

    model_config = ConfigDict(frozen=True)

    group_name: str
    owner_display_name: str | None
    """The name the owner chose for themselves, or null where they set none (§5.4)."""

    role: GroupRole
    """The role the invite admits its holder at."""

    expires_at: datetime
    member_count: int
    """How many people are in the group now, the owner included."""

    already_member: bool
    """Whether the caller is already in the group. A member is shown an invite into it in
    whatever state the invite is in; joining with it answers `already_member`, naming the
    group."""


class PresenceResponse(BaseModel):
    """One person's presence as last shown (§16.6). `version` only grows: a client keeps, for each
    person, the state with the highest version it has seen, from here or from the stream."""

    model_config = ConfigDict(frozen=True)

    state: PresenceState
    version: int = Field(ge=0)


class PersonPresenceResponse(PresenceResponse):
    user_id: uuid.UUID


class PresenceSnapshotResponse(BaseModel):
    """`GET /v1/presence`, and the data of the stream's `presence_snapshot` event (§16.6):
    everyone the caller may see — themselves, and while their plan includes study groups, everyone
    they share a live group with — and the caller's own mode."""

    model_config = ConfigDict(frozen=True)

    mode: PresenceMode
    people: list[PersonPresenceResponse]
    activity_interval_seconds: int
    """How often, at most, a client reports activity with `POST /v1/presence/activity` while the
    student is active. Far below the away threshold, so a missed report changes nothing."""


class PresenceModeRequest(BaseModel):
    """`PUT /v1/me/presence` (§16.6): how the student's presence is shown."""

    model_config = ConfigDict(extra="forbid")

    mode: PresenceMode


class OwnPresenceResponse(PresenceResponse):
    """`PUT /v1/me/presence`'s answer: the mode now stored, and what the people the student
    studies with now see."""

    mode: PresenceMode


class MemberResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    group_id: uuid.UUID
    user_id: uuid.UUID
    role: GroupRole
    display_name: str | None
    """The name the member chose for themselves, or null where they set none (§5.4's
    optional profile). What a client renders a shared thread's authors by."""

    picture: PictureResponse | None
    """The member's picture (§16.6), or null where they have none — and the client draws their
    initials from `display_name`. Every other response names a person by id only, and a client
    shows them by this list, as it already does for their name."""

    presence: PresenceResponse
    """The member's presence as last shown (§16.6). Kept current afterwards by
    `GET /v1/presence/stream`, whose changes carry a higher `version`."""


class GroupCardSetResponse(BaseModel):
    """One card set shared with a group (§16.5.2)."""

    model_config = ConfigDict(frozen=True)

    card_set_id: uuid.UUID
    title: str
    kind: str
    """`flashcards`, `quiz` or `terms`, as the set's owner is told it."""

    card_count: int
    shared_by_user_id: uuid.UUID
    shared_at: datetime


class GroupCardSetPage(BaseModel):
    model_config = ConfigDict(frozen=True)

    card_sets: tuple[GroupCardSetResponse, ...]
    next_cursor: str | None
    """Where the next page starts, sent back unchanged as `cursor`, or null on the last page. Any
    other value is `422`."""


class GroupCardResponse(BaseModel):
    """One card of a shared set: what it asks and answers, and nothing of where its owner got it."""

    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: uuid.UUID
    kind: str
    prompt: str
    answer: str
    choices: tuple[str, ...] | None
    explanation: str | None


class CopiedCardSetResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    card_set_id: uuid.UUID
    """The caller's own new set, read and studied through the card-set routes like any other."""


class ReportRequest(BaseModel):
    """`POST /v1/study-groups/{id}/reports` (§16.5)."""

    model_config = ConfigDict(extra="forbid")

    message_id: uuid.UUID
    note: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_NOTE_CHARACTERS)]
        | None
    ) = None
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
    message_text: str | None
    """The reported message's words, as the reader of this response can read them now through
    the thread routes — the owner, or on the reporter's own `POST`, the reporter — or null where
    they cannot: the message has been hidden (§7.4), its thread is no longer one they may read
    (unshared, or their plan no longer admits them to a shared thread), or both. The plain text
    as written, exactly what `MessageResponse.content` carries."""

    thread_title: str | None
    """The title of the thread the message is in, on the same terms as `message_text`, and null
    while the thread is untitled."""

    resolution: ReportResolution | Literal["unknown"] | None
    """How the owner closed the report, null while it is open, or `unknown` for a resolution
    this release does not know (one a later release recorded, read after a rollback);
    `unknown_resolution` then says what was stored."""

    unknown_resolution: str | None
    """The stored resolution exactly as it is, when `resolution` is `unknown`; null otherwise."""

    resolved_at: datetime | None
    created_at: datetime


__all__ = [
    "MAX_REQUEST_CHARACTERS",
    "CopiedCardSetResponse",
    "CouncilRequest",
    "CouncilResponse",
    "CouncilTakeResponse",
    "DeepResearchRequest",
    "DeepResearchResponse",
    "GroupCardResponse",
    "GroupCardSetPage",
    "GroupCardSetResponse",
    "InvitePreviewRequest",
    "InvitePreviewResponse",
    "InviteRequest",
    "InviteResponse",
    "MemberResponse",
    "OpenInviteResponse",
    "RedeemInviteRequest",
    "ReportRequest",
    "ReportResponse",
    "SkillCategoryResponse",
    "SkillLibraryResponse",
    "SkillMatchRequest",
    "SkillMatchResponse",
    "SkillResponse",
    "StudyGroupPatch",
    "StudyGroupRequest",
    "StudyGroupResponse",
    "TaskRequest",
    "TaskResponse",
    "TaskRunResponse",
]
