"""§26.2's Dashboard and Notifications routes (§17.1, §17.4, §26.3), and the announcements an
account is shown and closes (D28, `eulen.retention.announcements`).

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

import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from email.parser import BytesParser
from email.policy import HTTP
from typing import Final
from urllib.parse import parse_qsl

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict

from eulen.accounts import content_language, errors
from eulen.accounts.copy import language_from_accept
from eulen.accounts.dependencies import PrincipalDep
from eulen.accounts.dependencies import runtime_of as accounts_runtime_of
from eulen.accounts.entitlements import DashboardAccess
from eulen.accounts.models import Language, User
from eulen.retention import announcements
from eulen.retention import dashboard as dashboards
from eulen.retention.runtime import runtime_of
from eulen.security.abuse import attributable_address
from eulen.services import notifications as notifier_service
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
        response = _notification(row)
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
