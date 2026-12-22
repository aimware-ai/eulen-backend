"""§26.2's Dashboard and Notifications routes (§17.1, §17.4, §26.3), and the announcements an
account is shown and closes (D28, `eulen.retention.announcements`).

**`GET /v1/dashboard` answers a 404-equivalent for Idle**, exactly as §26.2 says and for
§17.1's reason: there is nothing genuine to put on an Idle dashboard, and an empty payload
would be the fabrication the whole of §17 is built to avoid. It is a `not_entitled`
refusal rather than a bare `404`, because the two are different facts with different
remedies (§26.3, §18.8) — the dashboard is not missing, it is not part of this plan.

**Every list endpoint distinguishes empty, not-entitled and error** (§17.5, §26.3). A
Dashboard with no recent threads returns `recent_threads: []`, one with nothing to review
`cards_due: 0` and one who has not studied lately `activity.days: []`; a student with no
dashboard gets the typed refusal; a failure is a typed error. All three are distinguishable
without reading prose.

**Nothing here re-derives a tier rule.** `dashboard.build` reads `entitlements_for`, which
is the same resolver every other gate in the product reads (§5.3).

**Each handler owns its transaction explicitly**, following every other router: FastAPI
closes a `yield` dependency after the response has been produced, so a commit that failed
there would fail after the client had already been told it succeeded.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from email.parser import BytesParser
from email.policy import HTTP
from typing import Final
from urllib.parse import parse_qsl

from fastapi import APIRouter, Query, Request, Response, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import content_language, errors
from eulen.accounts.catalogue import open_to
from eulen.accounts.copy import language_from_accept
from eulen.accounts.dependencies import Principal, PrincipalDep
from eulen.accounts.dependencies import runtime_of as accounts_runtime_of
from eulen.accounts.entitlements import DashboardAccess
from eulen.accounts.models import Course, Language, User
from eulen.chat import service as chat_service
from eulen.retention import activity as activities
from eulen.retention import announcements, exams
from eulen.retention import dashboard as dashboards
from eulen.retention.models import CourseExam
from eulen.retention.runtime import runtime_of
from eulen.security.abuse import attributable_address
from eulen.services import notifications as notifier_service
from eulen.services import pagination
from eulen.services.models import (
    Notification,
    NotificationCategory,
    NotificationChannel,
    Recap,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["retention"])


# ----------------------------------------------------------------------- dashboard ---


class StreakResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    days: int
    last_active_day: date | None
    active_today: bool


class BudgetResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    pool: str
    remaining_5h: str
    remaining_5d: str
    capacity_5h: str
    capacity_5d: str
    """Credit balances as decimal **strings**, never floats.

    The same discipline §25.2's cost rows follow: these are exact quantities a student is
    shown and a block is computed from, and a binary float is the one representation that
    can make a balance render as `2.9999999999999996`.
    """


class UsageResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    general: BudgetResponse
    web_search: BudgetResponse
    overage_credits: str
    live: bool = True
    """Always true, and published rather than assumed (§17.1, §32.23).

    This widget is the one exception to the dashboard's staleness bound. Saying so in the
    payload is what lets a client render every other widget with an "as of" and this one
    without, instead of applying one honesty rule to data with two different guarantees.
    """


class ThreadCardResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    title: str | None
    created_at: datetime
    last_activity_at: datetime
    """The conversation's latest activity. `recent_threads` is ordered by it, newest first, as
    `GET /v1/threads` is."""


class CourseRefResponse(BaseModel):
    """A catalogue course as a Dashboard or course-activity row names it: enough to say which
    course and to link to its page (`GET /v1/courses/{id}` has the rest). Both names are always
    set, a course published in one language named in it for both readers, as `GET /v1/courses`
    names it."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    code: str | None
    name_en: str
    name_ar: str


def _course_ref(course: Course) -> CourseRefResponse:
    return CourseRefResponse(
        id=course.id,
        code=course.code,
        name_en=course.name(arabic=False),
        name_ar=course.name(arabic=True),
    )


class DeadlineCardResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: uuid.UUID
    instruction: str
    due_at: datetime
    course: CourseRefResponse | None
    """The course the task prepares for, where it is filed under one (§32.127); null otherwise."""


class CourseDueResponse(BaseModel):
    """The cards due now in one course's sets (§32.130). `due` is at least one."""

    model_config = ConfigDict(frozen=True)

    course: CourseRefResponse
    due: int
    """`GET /v1/card-reviews/due?course_id=`'s `total_due` at the same instant."""


class ExamCardResponse(BaseModel):
    """One upcoming exam date the student recorded (§32.130)."""

    model_config = ConfigDict(frozen=True)

    exam_id: uuid.UUID
    course: CourseRefResponse
    exam_on: date
    """The day of the exam, in the student's own calendar — counted down from `activity.today`."""


class MonitoringCardResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: uuid.UUID
    instruction: str
    finished_at: datetime
    result_ref: str | None
    thread_id: uuid.UUID | None
    message_id: uuid.UUID | None
    """Where the result leads: the message it was posted as and the thread it is in, both set
    only where the student may open that message right now — the rule a notification's
    `thread_id` follows (`chat.service.openable_threads`), an archived thread included. Both null
    for a result delivered as no message, and for one the student has since deleted or may no
    longer read."""


class ActivityResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    today: date
    """The student's own date now, in the zone their streak is counted in (`users.timezone`,
    UTC where none is set)."""

    since: date
    """The first day covered: `today` minus 62 days, so the window holds the week in progress
    and the eight whole weeks before it, whichever day a client's week starts on. A client may
    chart fewer."""

    days: list[date]
    """The days in `[since, today]` with a study interaction, oldest first; `[]` for none. Days
    only, never how much was studied on them."""


class RecapResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    week_start: date
    summary: str
    language: Language | None
    """The language `summary` is written in — the account's when the recap was phrased, which
    may not be the interface's now — so a client can mark the paragraph's language and
    direction. Null only for a recap phrased before this was recorded."""

    facts: dict[str, object]
    """The measured facts beside the phrasing (§17.3).

    Returned rather than kept server-side, because §17.3's guarantee is that everything in
    a recap actually happened — and a client that can render the numbers is a client that
    is showing the student the same thing the summary was written from.
    """


class DashboardResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    access: DashboardAccess
    generated_at: datetime
    staleness_bound_seconds: int
    streak: StreakResponse
    usage: UsageResponse
    recent_threads: list[ThreadCardResponse]
    latest_recap: RecapResponse | None
    cards_due: int
    """Flashcard and quiz cards due now across every set: `GET /v1/card-reviews/due`'s
    `total_due` at the same instant. `0` when nothing is due."""

    activity: ActivityResponse
    courses_due: list[CourseDueResponse]
    """The courses whose filed sets have cards due now, the most due first (§32.130). Their `due`
    sum to at most `cards_due`: a set filed under no course is counted there and in no course
    here. `[]` where nothing filed under a course is due, and for someone Courses are not for."""

    upcoming_exams: list[ExamCardResponse]
    """The exam dates the student recorded, from their today on, soonest first, at most five
    (§32.130). Every plan with a dashboard."""

    upcoming_deadlines: list[DeadlineCardResponse]
    monitoring_results: list[MonitoringCardResponse]


def _recap(recap: Recap | None) -> RecapResponse | None:
    if recap is None:
        return None
    return RecapResponse(
        id=recap.id,
        week_start=recap.week_start,
        summary=recap.summary,
        language=recap.language,
        facts=dict(recap.facts),
    )


@router.get("/dashboard", summary="The Dashboard")
async def read_dashboard(request: Request, principal: PrincipalDep) -> DashboardResponse:
    """§17.1's widget set, by tier — and nothing at all on Idle.

    The Idle refusal is `not_entitled`, which is §26.2's "404-equivalent" expressed as the
    typed error §26.3 requires. A bare `404` would say the dashboard does not exist, which
    is false: it exists on two other plans, and the client's honest next step is different
    for "there is no such thing" than for "your plan does not include this".
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        built = await dashboards.build(
            session,
            runtime.credits,
            runtime.cards,
            user=principal.user,
            subscription=principal.entitlements.subscription,
            now=datetime.now(UTC),
        )
        if built is None:
            raise errors.not_entitled()
        latest = _recap(built.latest_recap)
        session.expunge_all()

    return DashboardResponse(
        access=built.access,
        generated_at=built.generated_at,
        staleness_bound_seconds=built.staleness_bound_seconds,
        streak=StreakResponse(
            days=built.streak.days,
            last_active_day=built.streak.last_active_day,
            active_today=built.streak.active_today,
        ),
        usage=UsageResponse(
            general=BudgetResponse(
                pool=built.usage.general.pool.value,
                remaining_5h=str(built.usage.general.remaining_5h),
                remaining_5d=str(built.usage.general.remaining_5d),
                capacity_5h=str(built.usage.general.capacity_5h),
                capacity_5d=str(built.usage.general.capacity_5d),
            ),
            web_search=BudgetResponse(
                pool=built.usage.web_search.pool.value,
                remaining_5h=str(built.usage.web_search.remaining_5h),
                remaining_5d=str(built.usage.web_search.remaining_5d),
                capacity_5h=str(built.usage.web_search.capacity_5h),
                capacity_5d=str(built.usage.web_search.capacity_5d),
            ),
            overage_credits=str(built.usage.overage_credits),
        ),
        recent_threads=[
            ThreadCardResponse(
                id=card.id,
                title=card.title,
                created_at=card.created_at,
                last_activity_at=card.last_activity_at,
            )
            for card in built.recent_threads
        ],
        latest_recap=latest,
        cards_due=built.cards_due,
        activity=ActivityResponse(
            today=built.activity.today,
            since=built.activity.since,
            days=list(built.activity.days),
        ),
        courses_due=[
            CourseDueResponse(course=_course_ref(entry.course), due=entry.due)
            for entry in built.courses_due
        ],
        upcoming_exams=[
            ExamCardResponse(
                exam_id=entry.exam.id, course=_course_ref(entry.course), exam_on=entry.exam.exam_on
            )
            for entry in built.upcoming_exams
        ],
        upcoming_deadlines=[
            DeadlineCardResponse(
                task_id=card.task_id,
                instruction=card.instruction,
                due_at=card.due_at,
                course=_course_ref(card.course) if card.course is not None else None,
            )
            for card in built.upcoming_deadlines
        ],
        monitoring_results=[
            MonitoringCardResponse(
                task_id=card.task_id,
                instruction=card.instruction,
                finished_at=card.finished_at,
                result_ref=card.result_ref,
                thread_id=card.thread_id,
                message_id=card.message_id,
            )
            for card in built.monitoring_results
        ],
    )


# --------------------------------------------------------------- courses: exams ---


class ExamResponse(BaseModel):
    """One exam date the student recorded for a course (§32.130)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    course_id: uuid.UUID
    exam_on: date
    """The day of the exam, in the student's own calendar."""


class RecordExamRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exam_on: date
    """The day of the exam, in the student's own calendar: from their today, at most two years
    ahead (`exams.HORIZON`)."""


def _exam(exam: CourseExam) -> ExamResponse:
    return ExamResponse(id=exam.id, course_id=exam.course_id, exam_on=exam.exam_on)


async def _course_for(session: AsyncSession, principal: Principal, course_id: uuid.UUID) -> Course:
    """The catalogue course a route names, for someone Courses are for; `404` otherwise — the
    same answer `GET /v1/courses/{id}` gives a researcher and an id the catalogue does not hold."""
    course = await session.get(Course, course_id) if open_to(principal.user) else None
    if course is None:
        raise errors.not_found()
    return course


@router.get("/courses/{course_id}/exams", summary="The exam dates recorded for one course")
async def list_course_exams(
    request: Request, principal: PrincipalDep, course_id: uuid.UUID
) -> list[ExamResponse]:
    """Every date the student recorded for the course, earliest first, past ones included (§32.130).

    Not gated by plan: a date a student recorded is theirs to see and clear on any plan."""
    async with runtime_of(request).database.session() as session:
        await _course_for(session, principal, course_id)
        held = await exams.of_course(session, principal.user_id, course_id)
        return [_exam(exam) for exam in held]


@router.post(
    "/courses/{course_id}/exams",
    status_code=status.HTTP_201_CREATED,
    summary="Record an exam date for one course",
)
async def record_course_exam(
    request: Request,
    principal: PrincipalDep,
    course_id: uuid.UUID,
    body: RecordExamRequest,
    response: Response,
) -> ExamResponse:
    """Record the day the student sits an exam in the course (§32.130; Plus, Pro and Max).

    **The same day twice is one exam**: a repeat answers `200` with the date already held rather
    than a second row or a conflict, so a retried request is safe. A day before the student's
    today, one more than two years ahead, or an eleventh date for one course is `422
    invalid_scope` with `details.code` naming which (`exams.ExamRefusal`). Idle is
    `not_entitled`."""
    if not principal.entitlements.capabilities.exam_dates:
        raise errors.not_entitled()
    async with runtime_of(request).database.session() as session:
        await _course_for(session, principal, course_id)
        today = exams.today_of(principal.user, datetime.now(UTC))
        existing = {
            exam.id for exam in await exams.of_course(session, principal.user_id, course_id)
        }
        try:
            recorded = await exams.record(
                session, principal.user_id, course_id, body.exam_on, today=today
            )
        except exams.ExamDateError as refused:
            raise errors.invalid_scope(str(refused), code=refused.refusal.value) from refused
        if recorded.id in existing:
            response.status_code = status.HTTP_200_OK
        return _exam(recorded)


@router.delete(
    "/courses/{course_id}/exams/{exam_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove an exam date",
)
async def remove_course_exam(
    request: Request, principal: PrincipalDep, course_id: uuid.UUID, exam_id: uuid.UUID
) -> Response:
    """Remove one of the student's dates for the course, on any plan (§32.130). `404` for a date
    that is not theirs, or not this course's."""
    async with runtime_of(request).database.session() as session:
        await _course_for(session, principal, course_id)
        if not await exams.remove(session, principal.user_id, course_id, exam_id):
            raise errors.not_found()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ------------------------------------------------------------- courses: activity ---


class CourseActivityResponse(BaseModel):
    """One course the student has worked on, and when they last did (§32.127)."""

    model_config = ConfigDict(frozen=True)

    course: CourseRefResponse
    last_activity_at: datetime
    """The latest of: a conversation filed under it last active, a file added to it, a card set
    made in it, a review of one of its sets."""


@router.get("/course-activity", summary="The courses the student has worked on, latest first")
async def list_course_activity(
    request: Request, principal: PrincipalDep
) -> list[CourseActivityResponse]:
    """Every course the student has filed work under or talked about, the most recently worked on
    first, at most 50 (§32.127). Any course, the study plan's or not; a course with no work in it
    is not listed, so a client puts these first and the rest of the plan after them. Every plan;
    `404` for someone Courses are not for, as `GET /v1/courses/mine` answers them."""
    if not open_to(principal.user):
        raise errors.not_found()
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        worked = await activities.courses_worked_on(session, runtime.filed_work, principal.user_id)
    return [
        CourseActivityResponse(
            course=_course_ref(entry.course), last_activity_at=entry.last_activity_at
        )
        for entry in worked
    ]


# ------------------------------------------------------------------- notifications ---

NOTIFICATION_PAGE_MAX: Final = 200
"""The largest `limit` one notifications page accepts.

Above the platform's `pagination.MAX_PAGE_SIZE` (100) because this list took up to 200 before
it could be paged, and a client that asks for that must keep receiving it rather than a `422`.
Larger is still refused, not clamped, for `pagination`'s reason."""


class NotificationResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    category: NotificationCategory
    payload: dict[str, object]
    read_at: datetime | None
    created_at: datetime
    thread_id: uuid.UUID | None
    """Where opening this notification leads: the thread its result was posted in, or null.

    Set for an `agent_task_result` whose `result_ref` is a message, and for a `council_ready`
    whose `message_id` is the answer delivered into the thread the question was asked in
    (founder, 2026-12-15) — where that message is one the caller may open right now
    (`chat.service.openable_threads`): still shown, in a thread they may still read — an
    archived thread included, since it stays readable by id. Null for every other category,
    for a run that posted nothing, and for a result the student has since deleted. Resolved
    when read rather than stored, so it follows deletion, restoring and access as they
    change."""


class UnreadCountResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    count: int
    """Unread in-app notifications: the number a badge shows."""


class ReadThroughResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    count: int
    """Unread in-app notifications left: the badge's new number."""

    read_at: datetime | None
    """The one instant this request wrote to every row it marked, or null where it marked
    none. A row whose `read_at` equals it was marked by this request; a row read earlier
    keeps its own."""


class MarkReadThrough(BaseModel):
    """Mark read everything at or before one notification, in the list's order."""

    model_config = ConfigDict(extra="forbid")

    through: uuid.UUID
    """The newest notification the client showed. It and every in-app notification below it
    in `GET /v1/notifications` become read; any recorded after it stay unread."""


def _result_message(row: Notification) -> uuid.UUID | None:
    """The message a notification names as its result, if it names one: an
    `agent_task_result`'s `result_ref`, or a `council_ready`'s `message_id`.

    Read by the rule the Dashboard's monitoring cards read a `result_ref` by
    (`dashboard.result_message`): only an id can name a message, so a run that posted nothing,
    recorded its result as text, or — a session that finished before its answer was a message —
    names none, is no pointer rather than an error."""
    if row.category is NotificationCategory.AGENT_TASK_RESULT:
        return dashboards.result_message(row.payload.get("result_ref"))
    if row.category is NotificationCategory.COUNCIL_READY:
        return dashboards.result_message(row.payload.get("message_id"))
    return None


async def _notifications(
    session: AsyncSession, principal: Principal, rows: Sequence[Notification]
) -> list[NotificationResponse]:
    """Each row as the client reads it, with where it leads — one query for the whole page."""
    pointers = {row.id: _result_message(row) for row in rows}
    threads = await chat_service.openable_threads(
        session,
        {message_id for message_id in pointers.values() if message_id is not None},
        principal.user_id,
        entitled=principal.entitlements.capabilities.study_group_membership,
    )
    return [
        NotificationResponse(
            id=row.id,
            category=row.category,
            payload=dict(row.payload),
            read_at=row.read_at,
            created_at=row.created_at,
            thread_id=threads.get(message_id) if (message_id := pointers[row.id]) else None,
        )
        for row in rows
    ]


@router.get("/notifications", summary="Notifications")
async def list_notifications(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    unread_only: bool = False,
    limit: int = Query(default=pagination.DEFAULT_PAGE_SIZE, ge=1, le=NOTIFICATION_PAGE_MAX),
    cursor: pagination.CursorParameter = None,
) -> list[NotificationResponse]:
    """A page of §17.4's durable notifications, newest first.

    Durable is the point: a student who was offline when their agent task finished sees it
    here on return, which is why the row exists rather than only the stream event.

    **Paged by the platform's keyset** (`services/pagination.py`): the body is a bare array,
    and the next page, if there is one, is announced on `Link: <…>; rel="next"` and
    `X-Next-Cursor`; neither header on the last page. `unread_only` pages the same order
    narrowed to unread rows.
    """
    position = pagination.parse(cursor)
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        page = await notifier_service.listing(
            session, principal.user_id, limit=limit, unread_only=unread_only, cursor=position
        )
        responses = await _notifications(session, principal, page.items)
    pagination.announce(request, response, page.next)
    return responses


@router.get("/notifications/unread-count", summary="Unread notification count")
async def count_unread_notifications(
    request: Request, principal: PrincipalDep
) -> UnreadCountResponse:
    """How many in-app notifications are unread — the badge, without fetching the list."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        count = await notifier_service.unread_count(session, principal.user_id)
    return UnreadCountResponse(count=count)


@router.post("/notifications/read", summary="Mark notifications read through one")
async def read_notifications_through(
    request: Request, principal: PrincipalDep, body: MarkReadThrough
) -> ReadThroughResponse:
    """Mark read `through` and every in-app notification below it in the list.

    A point rather than "all", so a notification recorded after the client last looked stays
    unread. Idempotent, and it never un-reads. `404` where `through` is not one of the
    caller's in-app notifications, the same answer for "does not exist" and "is not yours"
    (§21.2). Answers the unread count that remains, so the badge updates from the server, and
    the one `read_at` written to every row this request marked (null where it marked none).
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        done = await notifier_service.mark_read_through(
            session, principal.user_id, body.through, at=datetime.now(UTC)
        )
    if done is None:
        raise errors.not_found()
    return ReadThroughResponse(count=done.remaining, read_at=done.read_at)


class PreferenceResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    category: NotificationCategory
    in_app: bool
    email: bool


class PreferencePatch(BaseModel):
    """One switch. Both fields required, because a partial toggle has no meaning."""

    model_config = ConfigDict(extra="forbid")

    category: NotificationCategory
    channel: NotificationChannel
    enabled: bool


@router.get("/notifications/preferences", summary="Notification preferences")
async def read_preferences(request: Request, principal: PrincipalDep) -> list[PreferenceResponse]:
    """Every category's setting, defaults included (§17.4).

    A complete list rather than only the stored overrides: notifications are "rare and
    factual by default", so the default is a server-side fact and a client that had to
    infer it would eventually infer it differently.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        stored = await notifier_service.preferences(session, principal.user_id)
    return [
        PreferenceResponse(category=row.category, in_app=row.in_app, email=row.email)
        for row in stored
    ]


@router.patch("/notifications/preferences", summary="Toggle one notification category")
async def update_preference(
    request: Request, principal: PrincipalDep, patch: PreferencePatch
) -> list[PreferenceResponse]:
    """§17.4's "each category independently toggleable", one switch per request.

    Returns the whole set rather than the one row that changed, so a client re-renders its
    settings surface from the server's answer instead of merging a patch into a local copy
    that could drift.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        await notifier_service.set_preference(
            session,
            principal.user_id,
            category=patch.category,
            channel=patch.channel,
            enabled=patch.enabled,
        )
        stored = await notifier_service.preferences(session, principal.user_id)
    return [
        PreferenceResponse(category=row.category, in_app=row.in_app, email=row.email)
        for row in stored
    ]


# ---------------------------------------------------- one-click unsubscribe (§32.117) ---

UNSUBSCRIBE_LIMIT_PER_MINUTE: Final = 30
UNSUBSCRIBE_WINDOW: Final = timedelta(minutes=1)
"""Links that do not verify one address may present in a minute, both methods counted.

**Only failures are counted.** A mail provider's one-click requests and a link scanner's
prefetches come from a few shared addresses on behalf of every one of their users — after a
weekly recap, many genuine unsubscribes a minute from one address — so a limit on every request
would refuse the very client RFC 8058 is for. A valid token costs one HMAC and turns one switch
off, idempotently, so it needs no allowance; what a limit is for is probing, which is all
failures. Thirty a minute is far above a person mistyping a link and far below what probing a
256-bit signature would need. An address the proxy chain cannot attribute is not limited, as
§19.6's redeem limit is not, and that is logged as the deployment defect it is."""


async def _one_click_requested(request: Request) -> bool:
    """Whether the body is RFC 8058's `List-Unsubscribe=One-Click`, as
    `application/x-www-form-urlencoded` or `multipart/form-data` (the two the RFC allows).

    Read with the standard library: the body is capped small at the transport
    (`security.body_limit`), and a multipart form is a MIME message, which `email` parses."""
    body = await request.body()
    content_type = request.headers.get("content-type", "")
    media = content_type.split(";")[0].strip().lower()
    if media == "application/x-www-form-urlencoded":
        fields = parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True)
        return (notifier_service.ONE_CLICK_FIELD, notifier_service.ONE_CLICK_VALUE) in fields
    if media == "multipart/form-data":
        message = BytesParser(policy=HTTP).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode("latin-1", errors="replace") + body
        )
        if not message.is_multipart():
            return False
        for part in message.iter_parts():
            if (
                part.get_param("name", header="content-disposition")
                == notifier_service.ONE_CLICK_FIELD
            ):
                content = part.get_payload(decode=True)
                if (
                    isinstance(content, bytes)
                    and content.strip() == notifier_service.ONE_CLICK_VALUE.encode()
                ):
                    return True
        return False
    return False


def _unsubscribe_page(
    request: Request,
    page: notifier_service.UnsubscribePage,
    language: Language,
    *,
    status_code: int,
    token: str | None = None,
    category: NotificationCategory | None = None,
) -> HTMLResponse:
    """The page, under its own content policy, never cached: its address carries a token, and
    its answer is about one student. Its language is named, as every resolved text's is."""
    response = HTMLResponse(
        notifier_service.unsubscribe_page(
            page,
            language,
            token=token,
            category=category,
            client_origin=accounts_runtime_of(request).settings.client_origin,
        ),
        status_code=status_code,
        headers={
            "Content-Security-Policy": notifier_service.UNSUBSCRIBE_PAGE_POLICY,
            "Cache-Control": "no-store",
        },
    )
    content_language.mark(response.headers, [language])
    return response


async def _unsubscribe_request(
    request: Request, token: str
) -> tuple[Language, notifier_service.Unsubscription | None] | HTMLResponse:
    """What every unsubscribe request does first: verify the token, and count a failure
    against its address.

    Returns the reader's language and what the token grants — `None` for a token that does not
    verify — or the refusal page when the address has presented too many that do not."""
    accounts = accounts_runtime_of(request)
    fallback = language_from_accept(request.headers.get("accept-language"))
    tokens = notifier_service.UnsubscribeTokens.from_settings(accounts.settings)
    if tokens is None:
        # Links are signed by whichever process sends the email; an `api` without the key
        # refuses every one of them, and nothing else would say so.
        logger.error("An unsubscribe link arrived and no NOTIFICATION_UNSUBSCRIBE_SECRETS is set")
    granted = (
        tokens.verify(token, today=datetime.now(UTC).date())
        if tokens is not None and len(token) <= notifier_service.UNSUBSCRIBE_TOKEN_MAX_LENGTH
        else None
    )
    if granted is None:
        address = attributable_address(
            dict(request.headers),
            request.client.host if request.client else None,
            trusted_networks=accounts.settings.trusted_proxy_networks,
        )
        if address is None:
            logger.error(
                "No client address could be attributed; unsubscribe failures are not limited"
            )
        else:
            decision = await accounts.limiter.check(
                "unsubscribe",
                "address",
                address,
                limit=UNSUBSCRIBE_LIMIT_PER_MINUTE,
                window=UNSUBSCRIBE_WINDOW,
                label="notification_unsubscribe_address",
            )
            if not decision.allowed:
                response = _unsubscribe_page(
                    request, notifier_service.UnsubscribePage.BUSY, fallback, status_code=429
                )
                response.headers["Retry-After"] = str(max(1, round(decision.retry_after_seconds)))
                return response
        return fallback, None
    async with accounts.database.session() as session:
        user = await session.get(User, granted.user_id)
        language = user.preferred_language if user is not None else fallback
    return language, granted


@router.get(
    "/notifications/unsubscribe",
    summary="The page an email's unsubscribe link opens",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def unsubscribe_page(request: Request, token: str = Query(default="")) -> HTMLResponse:
    """§32.117's landing page: what the link would turn off, and a button to do it.

    **A `GET` changes nothing.** Mail scanners and link previews open every link in a message,
    so the page only asks; the button posts RFC 8058's body back to the same address, which is
    the one request that turns the category off."""
    checked = await _unsubscribe_request(request, token)
    if isinstance(checked, HTMLResponse):
        return checked
    language, granted = checked
    if granted is None:
        return _unsubscribe_page(
            request, notifier_service.UnsubscribePage.INVALID, language, status_code=400
        )
    return _unsubscribe_page(
        request,
        notifier_service.UnsubscribePage.CONFIRM,
        language,
        status_code=200,
        token=token,
        category=granted.category,
    )


@router.post(
    "/notifications/unsubscribe",
    summary="Turn one category of email off, from its unsubscribe link",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def unsubscribe_one_click(request: Request, token: str = Query(default="")) -> HTMLResponse:
    """RFC 8058's one-click unsubscribe, and the landing page's button (§32.117).

    **The token is the whole credential**, so there is no session to ride and nothing for a
    cross-site request to borrow: a forged `POST` needs the token, and whoever has the token
    can already do exactly this. **A replay changes nothing**: the switch is already off, and
    the answer is the same. A body other than `List-Unsubscribe=One-Click` is refused with the
    page that asks, so nothing but that request turns email off."""
    checked = await _unsubscribe_request(request, token)
    if isinstance(checked, HTMLResponse):
        return checked
    language, granted = checked
    if granted is None:
        return _unsubscribe_page(
            request, notifier_service.UnsubscribePage.INVALID, language, status_code=400
        )
    if not await _one_click_requested(request):
        return _unsubscribe_page(
            request,
            notifier_service.UnsubscribePage.CONFIRM,
            language,
            status_code=400,
            token=token,
            category=granted.category,
        )
    async with accounts_runtime_of(request).database.session() as session:
        await notifier_service.unsubscribe(session, granted)
    logger.info(
        "Notification email category turned off from an unsubscribe link",
        extra={"notification_category": granted.category.value, "user_id": str(granted.user_id)},
    )
    return _unsubscribe_page(
        request,
        notifier_service.UnsubscribePage.DONE,
        language,
        status_code=200,
        category=granted.category,
    )


# The parameterised route is declared **after** `/notifications/preferences`, and that
# ordering is load-bearing rather than stylistic: FastAPI matches in declaration order, so
# a `{notification_id}` route registered first would claim `PATCH
# /v1/notifications/preferences` and answer a validation error about a malformed UUID.
@router.patch("/notifications/{notification_id}", summary="Mark a notification read")
async def read_notification(
    request: Request, principal: PrincipalDep, notification_id: uuid.UUID
) -> NotificationResponse:
    """Idempotent, and it never un-reads: when a student read something is a fact about
    the past."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        row = await notifier_service.mark_read(
            session, principal.user_id, notification_id, at=datetime.now(UTC)
        )
        if row is None:
            raise errors.not_found()
        [response] = await _notifications(session, principal, [row])
    return response


# ------------------------------------------------------------------- announcements ---


class AnnouncementResponse(BaseModel):
    """One open announcement, in the account's language (D28, §22.1)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    """The stable identifier a dismissal names (`PUT /v1/announcements/{id}/dismissal`)."""

    language: Language
    """The language `title` and `body` are in: the account's own (`users.preferred_language`),
    which may differ from the interface's, so a client can mark the text's language."""

    title: str
    body: str | None
    published_at: datetime


class DismissalResponse(BaseModel):
    """The account's dismissal of one announcement, as stored."""

    model_config = ConfigDict(frozen=True)

    announcement_id: uuid.UUID
    dismissed_at: datetime
    """When the account first closed it. A repeated close returns the same instant."""


@router.get("/announcements", summary="Open announcements")
async def list_announcements(
    request: Request, response: Response, principal: PrincipalDep
) -> list[AnnouncementResponse]:
    """The announcements this account is shown, newest first: published, not withdrawn, and
    not dismissed by this account on any device (D28).

    The whole answer to "what should be on screen": a client draws exactly this list and keeps
    no record of its own, so a notice closed elsewhere is never drawn here, not even while
    loading. Empty is `[]`. Each announcement is written in both languages, so a non-empty list
    is wholly in the account's language, which `Content-Language` names; `[]` names none.
    """
    language = principal.user.preferred_language
    async with runtime_of(request).database.session() as session:
        rows = await announcements.open_for(session, principal.user_id)
        responses = [
            AnnouncementResponse(
                id=row.id,
                language=language,
                title=announcements.title_in(row, language),
                body=announcements.body_in(row, language),
                published_at=row.created_at,
            )
            for row in rows
        ]
    if responses:
        content_language.mark(response.headers, [language])
    return responses


@router.put(
    "/announcements/{announcement_id}/dismissal",
    summary="Dismiss an announcement",
)
async def dismiss_announcement(
    request: Request, principal: PrincipalDep, announcement_id: uuid.UUID
) -> DismissalResponse:
    """Close an announcement for this account, on every device and for good (D28).

    Idempotent, as `PUT` is: closing it again, from any device, or twice at once, leaves one
    dismissal and answers `200` with the first close's instant. A withdrawn announcement can
    still be dismissed. An id that names no announcement is `not_found`, which a client must not
    retry.
    """
    async with runtime_of(request).database.session() as session:
        row = await announcements.dismiss(session, principal.user_id, announcement_id)
        if row is None:
            raise errors.not_found()
        response = DismissalResponse(
            announcement_id=row.announcement_id, dismissed_at=row.created_at
        )
    return response


__all__ = ["router"]
