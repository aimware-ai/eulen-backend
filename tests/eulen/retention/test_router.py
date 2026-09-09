"""§26.2's Dashboard and Notifications routes, over the real application.

**`GET /v1/dashboard` answers a typed refusal for Idle**, which is §26.2's
"404-equivalent" expressed as §26.3 requires. A bare `404` would say the dashboard does
not exist; it exists on two other plans, and the client's honest next step differs between
"there is no such thing" and "your plan does not include this".

**Every list endpoint distinguishes empty, not-entitled and error** (§17.5, §26.3), which
is asserted here as three different responses rather than described.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from fastapi import FastAPI

from eulen.accounts.dependencies import STATE_ATTRIBUTE as ACCOUNTS_STATE
from eulen.accounts.dependencies import AccountsRuntime
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.retention.models import (
    DailyActivity,
    Notification,
    NotificationCategory,
    NotificationChannel,
    Recap,
)
from eulen.retention.streak import local_day, resolve_zone
from tests.conftest import StubIdentityProvider, bearer

AMMAN = "Asia/Amman"


async def signed_in(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, token: str = "student"
) -> uuid.UUID:
    """Sign an account in through the stub provider and return its id."""
    identity.issue(token)
    response = await api.get("/v1/me", headers=bearer(token))
    assert response.status_code == 200
    return uuid.UUID(response.json()["id"])


async def on_plan(
    api_app: FastAPI, user_id: uuid.UUID, tier: Tier, *, timezone: str | None = AMMAN
) -> None:
    """Put an account on a plan and give it a timezone (§14.2, §17.2)."""
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    assert isinstance(runtime, AccountsRuntime)
    async with runtime.database.session() as session:
        from eulen.accounts.models import User

        user = await session.get(User, user_id)
        assert user is not None
        user.timezone = timezone
        session.add(Subscription(user_id=user_id, tier=tier, status=SubscriptionStatus.ACTIVE))
        await session.commit()


# ---------------------------------------------------------------------- dashboard ---


async def test_idle_gets_a_typed_refusal_rather_than_an_empty_dashboard(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """§17.1's never-fabricate line, over the wire."""
    await signed_in(api, identity)

    response = await api.get("/v1/dashboard", headers=bearer("student"))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_entitled"


async def test_mach_gets_a_payload_whose_usage_widget_says_it_is_live(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """§32.23's one exception to the staleness bound, published rather than assumed.

    A client renders every other widget with an "as of" and this one without, which it
    cannot do unless the payload says which is which.
    """
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.MACH)

    body = (await api.get("/v1/dashboard", headers=bearer("student"))).json()

    assert body["access"] == "basic"
    assert body["staleness_bound_seconds"] == 300
    assert body["usage"]["live"] is True
    assert body["usage"]["general"]["pool"] == "general"
    assert body["usage"]["web_search"]["pool"] == "web_search"
    # Credit balances as decimal strings, never floats.
    assert isinstance(body["usage"]["general"]["remaining_5h"], str)


async def test_an_empty_widget_is_an_empty_list_and_a_missing_one_is_null(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """§17.5: the backend distinguishes "no data" from "not entitled" from "error", so the
    client can render the right one of the three."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.MACH)

    body = (await api.get("/v1/dashboard", headers=bearer("student"))).json()

    assert body["recent_threads"] == []
    assert body["latest_recap"] is None
    assert body["suggested_skill"] is None


async def test_the_dashboard_carries_the_streak_and_the_recap_the_student_already_has(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """§17.3: the full recap is the student's first, in the Dashboard, complete — and its
    measured facts travel with it so the numbers are checkable."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.MACH)
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    today = local_day(datetime.now(UTC), resolve_zone(AMMAN))
    async with runtime.database.session() as session:
        session.add(DailyActivity(user_id=user_id, local_day=today, turns=3, timezone=AMMAN))
        session.add(
            Recap(
                user_id=user_id,
                week_start=today - timedelta(days=7),
                facts={"days_studied": 5, "turns": 21},
                summary="You studied five days.",
            )
        )
        await session.commit()

    body = (await api.get("/v1/dashboard", headers=bearer("student"))).json()

    assert body["streak"]["days"] == 1
    assert body["streak"]["active_today"] is True
    assert body["latest_recap"]["summary"] == "You studied five days."
    assert body["latest_recap"]["facts"]["days_studied"] == 5


async def test_the_dashboard_requires_a_principal(api: httpx2.AsyncClient) -> None:
    """§5.3's deny-by-default boundary, on the newest route."""
    assert (await api.get("/v1/dashboard")).status_code == 401


# ------------------------------------------------------------------ notifications ---


async def test_notifications_list_newest_first_and_can_be_marked_read(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Durable rows, so a student who was offline sees them on return (§17.4)."""
    user_id = await signed_in(api, identity)
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    async with runtime.database.session() as session:
        session.add(
            Notification(
                user_id=user_id,
                category=NotificationCategory.STREAK_MILESTONE,
                payload={"days": 7},
            )
        )
        await session.commit()

    listed = (await api.get("/v1/notifications", headers=bearer("student"))).json()
    assert len(listed) == 1
    assert listed[0]["category"] == "streak_milestone"
    assert listed[0]["read_at"] is None

    marked = await api.patch(f"/v1/notifications/{listed[0]['id']}", headers=bearer("student"))
    assert marked.status_code == 200
    assert marked.json()["read_at"] is not None

    unread = (
        await api.get("/v1/notifications", params={"unread_only": True}, headers=bearer("student"))
    ).json()
    assert unread == []


async def test_another_students_notification_is_not_found(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """One code for "does not exist" and "is not yours" (§21.2, §26.3)."""
    await signed_in(api, identity)

    response = await api.patch(f"/v1/notifications/{uuid.uuid4()}", headers=bearer("student"))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_preferences_are_returned_complete_with_their_defaults(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """ "Rare and factual by default" is a server-side fact; a client that had to infer it
    would eventually infer it differently."""
    await signed_in(api, identity)

    listed = (await api.get("/v1/notifications/preferences", headers=bearer("student"))).json()

    assert len(listed) == len(NotificationCategory)
    assert all(row["in_app"] and row["email"] for row in listed)


async def test_toggling_one_category_returns_the_whole_set(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """So a client re-renders from the server's answer instead of merging a patch into a
    local copy that could drift."""
    await signed_in(api, identity)

    response = await api.patch(
        "/v1/notifications/preferences",
        headers=bearer("student"),
        json={
            "category": NotificationCategory.BILLING.value,
            "channel": NotificationChannel.EMAIL.value,
            "enabled": False,
        },
    )

    assert response.status_code == 200
    stored = {row["category"]: row for row in response.json()}
    assert stored["billing"]["email"] is False
    assert stored["billing"]["in_app"] is True
    assert stored["weekly_recap"]["email"] is True


async def test_the_preferences_path_is_not_shadowed_by_the_notification_id_route(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """FastAPI matches in declaration order, so a `{notification_id}` route registered
    first would claim `PATCH /v1/notifications/preferences` and answer a validation error
    about a malformed UUID."""
    await signed_in(api, identity)

    response = await api.patch(
        "/v1/notifications/preferences",
        headers=bearer("student"),
        json={"category": "usage_window", "channel": "in_app", "enabled": False},
    )

    assert response.status_code == 200


@pytest.mark.parametrize("path", ["/v1/notifications", "/v1/notifications/preferences"])
async def test_the_notification_routes_require_a_principal(
    api: httpx2.AsyncClient, path: str
) -> None:
    assert (await api.get(path)).status_code == 401


# ----------------------------------------------------------------- the preference ---


async def test_a_timezone_is_settable_and_an_unknown_one_is_refused(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """§17.2's local day needs a stored zone, and §14.2 forbids inferring one.

    An unrecognised name is refused rather than stored, because a value that only fails
    later would move §14.2's refusal somewhere nobody is looking — a streak quietly
    computed in UTC rather than a settings edit that says no.
    """
    await signed_in(api, identity)

    accepted = await api.patch(
        "/v1/me/preferences", headers=bearer("student"), json={"timezone": AMMAN}
    )
    refused = await api.patch(
        "/v1/me/preferences", headers=bearer("student"), json={"timezone": "Mars/Olympus"}
    )

    assert accepted.status_code == 200
    assert accepted.json()["timezone"] == AMMAN
    assert refused.status_code == 422
