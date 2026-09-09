"""§26.2's Dashboard and Notifications routes (§17.1, §17.4, §26.3).

**`GET /v1/dashboard` answers a 404-equivalent for Idle**, exactly as §26.2 says and for
§17.1's reason: there is nothing genuine to put on an Idle dashboard, and an empty payload
would be the fabrication the whole of §17 is built to avoid. It is a `not_entitled`
refusal rather than a bare `404`, because the two are different facts with different
remedies (§26.3, §18.8) — the dashboard is not missing, it is not part of this plan.

**Every list endpoint distinguishes empty, not-entitled and error** (§17.5, §26.3). A
Dashboard with no recent threads returns `recent_threads: []`; a student with no dashboard
gets the typed refusal; a failure is a typed error. All three are distinguishable without
reading prose.

**Nothing here re-derives a tier rule.** `dashboard.build` reads `entitlements_for`, which
is the same resolver every other gate in the product reads (§5.3).

**Each handler owns its transaction explicitly**, following every other router: FastAPI
closes a `yield` dependency after the response has been produced, so a commit that failed
there would fail after the client had already been told it succeeded.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict

from eulen.accounts import errors
from eulen.accounts.dependencies import PrincipalDep
from eulen.accounts.entitlements import DashboardAccess
from eulen.retention import dashboard as dashboards
from eulen.retention import notifications as notifier_service
from eulen.retention.models import (
    Notification,
    NotificationCategory,
    NotificationChannel,
    Recap,
)
from eulen.retention.runtime import runtime_of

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


class DeadlineCardResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: uuid.UUID
    instruction: str
    due_at: datetime


class MonitoringCardResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: uuid.UUID
    instruction: str
    finished_at: datetime
    result_ref: str | None


class SkillCardResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    skill_id: uuid.UUID
    name: str
    description: str


class RecapResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    week_start: date
    summary: str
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
    suggested_skill: SkillCardResponse | None
    upcoming_deadlines: list[DeadlineCardResponse]
    monitoring_results: list[MonitoringCardResponse]


def _recap(recap: Recap | None) -> RecapResponse | None:
    if recap is None:
        return None
    return RecapResponse(
        id=recap.id, week_start=recap.week_start, summary=recap.summary, facts=dict(recap.facts)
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
            ThreadCardResponse(id=card.id, title=card.title, created_at=card.created_at)
            for card in built.recent_threads
        ],
        latest_recap=latest,
        suggested_skill=(
            None
            if built.suggested_skill is None
            else SkillCardResponse(
                skill_id=built.suggested_skill.skill_id,
                name=built.suggested_skill.name,
                description=built.suggested_skill.description,
            )
        ),
        upcoming_deadlines=[
            DeadlineCardResponse(
                task_id=card.task_id, instruction=card.instruction, due_at=card.due_at
            )
            for card in built.upcoming_deadlines
        ],
        monitoring_results=[
            MonitoringCardResponse(
                task_id=card.task_id,
                instruction=card.instruction,
                finished_at=card.finished_at,
                result_ref=card.result_ref,
            )
            for card in built.monitoring_results
        ],
    )


# ------------------------------------------------------------------- notifications ---


class NotificationResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    category: NotificationCategory
    payload: dict[str, object]
    read_at: datetime | None
    created_at: datetime


def _notification(row: Notification) -> NotificationResponse:
    return NotificationResponse(
        id=row.id,
        category=row.category,
        payload=dict(row.payload),
        read_at=row.read_at,
        created_at=row.created_at,
    )


@router.get("/notifications", summary="Notifications")
async def list_notifications(
    request: Request,
    principal: PrincipalDep,
    unread_only: bool = False,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[NotificationResponse]:
    """§17.4's durable notifications, newest first.

    Durable is the point: a student who was offline when their agent task finished sees it
    here on return, which is why the row exists rather than only the stream event.
    """
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        rows = await notifier_service.listing(
            session, principal.user_id, limit=limit, unread_only=unread_only
        )
        responses = [_notification(row) for row in rows]
    return responses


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
        response = _notification(row)
    return response


__all__ = ["router"]
