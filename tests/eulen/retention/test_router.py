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
from datetime import UTC, date, datetime, timedelta

import httpx2
import pytest
from fastapi import FastAPI

from eulen.accounts.dependencies import STATE_ATTRIBUTE as ACCOUNTS_STATE
from eulen.accounts.dependencies import AccountsRuntime
from eulen.accounts.models import Language
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.chat.models import Message, MessageRole, Thread
from eulen.retention.streak import local_day, resolve_zone
from eulen.services.models import (
    DailyActivity,
    Notification,
    NotificationCategory,
    NotificationChannel,
    Recap,
)
from eulen.workspace.models import CardSchedule, CardScheduleState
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


async def test_plus_gets_a_payload_whose_usage_widget_says_it_is_live(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """§32.23's one exception to the staleness bound, published rather than assumed.

    A client renders every other widget with an "as of" and this one without, which it
    cannot do unless the payload says which is which.
    """
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)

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
    await on_plan(api_app, user_id, Tier.PLUS)

    body = (await api.get("/v1/dashboard", headers=bearer("student"))).json()

    assert body["recent_threads"] == []
    assert body["latest_recap"] is None
    assert "suggested_skill" not in body
    # A zero and an empty list that are true, rather than absent widgets.
    assert body["cards_due"] == 0
    assert body["activity"]["days"] == []


async def test_the_dashboard_carries_the_streak_and_the_recap_the_student_already_has(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """§17.3: the full recap is the student's first, in the Dashboard, complete — and its
    measured facts travel with it so the numbers are checkable."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    today = local_day(datetime.now(UTC), resolve_zone(AMMAN))
    async with runtime.database.session() as session:
        session.add(DailyActivity(user_id=user_id, local_day=today, turns=3, timezone=AMMAN))
        session.add(
            Recap(
                user_id=user_id,
                week_start=today - timedelta(days=7),
                facts={"days_studied": 5, "turns": 21},
                summary="درست خمسة أيام.",
                language=Language.AR,
            )
        )
        await session.commit()

    body = (await api.get("/v1/dashboard", headers=bearer("student"))).json()

    assert body["streak"]["days"] == 1
    assert body["streak"]["active_today"] is True
    assert body["latest_recap"]["summary"] == "درست خمسة أيام."
    assert body["latest_recap"]["language"] == "ar"
    assert body["latest_recap"]["facts"]["days_studied"] == 5
    assert body["activity"] == {
        "today": today.isoformat(),
        "since": (today - timedelta(days=62)).isoformat(),
        "days": [today.isoformat()],
    }
    assert body["study_record"] == {"longest_streak": 1, "study_days": 1, "milestones": []}


async def test_the_dashboard_says_when_each_milestone_was_first_reached(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    async with runtime.database.session() as session:
        for day in (1, 2, 3, 10):
            session.add(DailyActivity(user_id=user_id, local_day=date(2026, 9, day), pages_read=3))
        await session.commit()

    body = (await api.get("/v1/dashboard", headers=bearer("student"))).json()

    assert body["streak"]["days"] == 0
    assert body["study_record"] == {
        "longest_streak": 3,
        "study_days": 4,
        "milestones": [{"days": 3, "reached_on": "2026-09-03"}],
    }


async def test_every_recap_is_listed_latest_week_first_a_page_at_a_time(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    user_id = await signed_in(api, identity)
    stranger = await signed_in(api, identity, token="stranger")
    await on_plan(api_app, user_id, Tier.PLUS)
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    weeks = [date(2026, 9, 7) + timedelta(weeks=number) for number in range(3)]
    async with runtime.database.session() as session:
        for owner in (user_id, stranger):
            for week in weeks:
                session.add(
                    Recap(user_id=owner, week_start=week, facts={"turns": 1}, summary=f"{owner}")
                )
        await session.commit()

    first = await api.get("/v1/recaps", params={"limit": 2}, headers=bearer("student"))
    second = await api.get(
        "/v1/recaps",
        params={"limit": 2, "cursor": first.headers["X-Next-Cursor"]},
        headers=bearer("student"),
    )

    listed = [*first.json(), *second.json()]
    assert [row["week_start"] for row in listed] == [w.isoformat() for w in reversed(weeks)]
    assert {row["summary"] for row in listed} == {str(user_id)}
    assert "X-Next-Cursor" not in second.headers


async def test_recaps_are_refused_where_the_dashboard_is(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    await signed_in(api, identity)

    response = await api.get("/v1/recaps", headers=bearer("student"))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_entitled"


async def test_a_recap_from_before_its_language_was_recorded_says_null(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """A language that was never recorded is not guessed from the account's language today."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    async with runtime.database.session() as session:
        session.add(
            Recap(
                user_id=user_id,
                week_start=datetime.now(UTC).date() - timedelta(days=7),
                facts={"days_studied": 2},
                summary="You studied two days.",
            )
        )
        await session.commit()

    body = (await api.get("/v1/dashboard", headers=bearer("student"))).json()

    assert body["latest_recap"]["language"] is None


async def test_cards_due_is_what_the_review_queue_reports(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """The Dashboard's `cards_due` and `GET /v1/card-reviews/due`'s `total_due` are one number."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    created = await api.post(
        "/v1/card-sets",
        json={
            "title": "Cells",
            "kind": "flashcards",
            "cards": [
                {"kind": "flashcard", "prompt": f"Prompt {index}", "answer": "Answer"}
                for index in range(3)
            ],
        },
        headers=bearer("student"),
    )
    assert created.status_code == 201, created.text
    listed = await api.get(f"/v1/card-sets/{created.json()['id']}/cards", headers=bearer("student"))
    now = datetime.now(UTC)
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    async with runtime.database.session() as session:
        for card, due_at in zip(
            listed.json(), (now - timedelta(days=1), now - timedelta(minutes=1)), strict=False
        ):
            session.add(
                CardSchedule(
                    card_id=uuid.UUID(card["id"]),
                    user_id=user_id,
                    state=CardScheduleState.REVIEW,
                    due_at=due_at,
                    last_reviewed_at=now - timedelta(days=5),
                    reps=1,
                    lapses=0,
                )
            )
        await session.commit()

    dashboard = (await api.get("/v1/dashboard", headers=bearer("student"))).json()
    queue = (await api.get("/v1/card-reviews/due", headers=bearer("student"))).json()

    assert queue["total_due"] == 2
    assert dashboard["cards_due"] == queue["total_due"]


async def test_recent_threads_carry_when_they_were_last_active(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """The order's key travels with each card, so a client can say when."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
    active = datetime.now(UTC) - timedelta(hours=2)
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    async with runtime.database.session() as session:
        session.add(Thread(user_id=user_id, title="Organic chemistry", last_activity_at=active))
        await session.commit()

    body = (await api.get("/v1/dashboard", headers=bearer("student"))).json()

    [card] = body["recent_threads"]
    assert card["title"] == "Organic chemistry"
    assert datetime.fromisoformat(card["last_activity_at"]) == active


async def test_the_dashboard_requires_a_principal(api: httpx2.AsyncClient) -> None:
    """§5.3's deny-by-default boundary, on the newest route."""
    assert (await api.get("/v1/dashboard")).status_code == 401


# ------------------------------------------------------------------ notifications ---


async def test_notifications_list_newest_first_and_can_be_marked_read(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Durable rows, so a student who was offline sees them on return (§17.4)."""
    user_id = await signed_in(api, identity)
    await on_plan(api_app, user_id, Tier.PLUS)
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


async def test_a_plan_without_a_dashboard_never_shows_a_milestone_it_kept(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """§32.142: a milestone from an earlier plan is in neither the list nor the badge, and is back
    with the plan: hidden, never removed."""
    user_id = await signed_in(api, identity)
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    billing = Notification(user_id=user_id, category=NotificationCategory.BILLING, payload={})
    async with runtime.database.session() as session:
        session.add(
            Notification(
                user_id=user_id, category=NotificationCategory.STREAK_MILESTONE, payload={"days": 7}
            )
        )
        session.add(billing)
        await session.commit()
        through = str(billing.id)

    async def shown() -> tuple[list[str], int]:
        listed = (await api.get("/v1/notifications", headers=bearer("student"))).json()
        count = (await api.get("/v1/notifications/unread-count", headers=bearer("student"))).json()
        return sorted(row["category"] for row in listed), count["count"]

    assert await shown() == (["billing"], 1)
    read = await api.post(
        "/v1/notifications/read", json={"through": through}, headers=bearer("student")
    )
    assert read.json()["count"] == 0

    await on_plan(api_app, user_id, Tier.PLUS)
    assert (await shown())[0] == ["billing", "streak_milestone"]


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


@pytest.mark.parametrize(
    "path",
    ["/v1/notifications", "/v1/notifications/preferences", "/v1/notifications/unread-count"],
)
async def test_the_notification_routes_require_a_principal(
    api: httpx2.AsyncClient, path: str
) -> None:
    assert (await api.get(path)).status_code == 401


async def test_marking_read_through_requires_a_principal(api: httpx2.AsyncClient) -> None:
    response = await api.post("/v1/notifications/read", json={"through": str(uuid.uuid4())})

    assert response.status_code == 401


# ------------------------------------------------------------ the notification centre ---


async def _recorded(api_app: FastAPI, *rows: Notification) -> None:
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    async with runtime.database.session() as session:
        session.add_all(rows)
        await session.commit()


def _minute(minutes: int) -> datetime:
    return datetime(2026, 12, 1, 9, 0, tzinfo=UTC) + timedelta(minutes=minutes)


async def test_the_list_pages_on_the_platforms_headers_and_keeps_a_bare_array(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """`Link: <…>; rel="next"` and `X-Next-Cursor` announce the next page; the last page
    announces neither (`services/pagination.py`)."""
    user_id = await signed_in(api, identity)
    await _recorded(
        api_app,
        *(
            Notification(
                user_id=user_id,
                category=NotificationCategory.BILLING,
                payload={},
                created_at=_minute(minute),
            )
            for minute in range(3)
        ),
    )

    first = await api.get("/v1/notifications", params={"limit": 2}, headers=bearer("student"))
    cursor = first.headers["X-Next-Cursor"]
    assert 'rel="next"' in first.headers["Link"]
    assert f"cursor={cursor}" in first.headers["Link"]
    second = await api.get(
        "/v1/notifications", params={"limit": 2, "cursor": cursor}, headers=bearer("student")
    )

    assert isinstance(first.json(), list)
    assert [row["created_at"] for row in first.json()] == sorted(
        (row["created_at"] for row in first.json()), reverse=True
    )
    assert len(first.json()) == 2
    assert len(second.json()) == 1
    assert "X-Next-Cursor" not in second.headers
    assert "Link" not in second.headers
    every = {row["id"] for row in (*first.json(), *second.json())}
    assert len(every) == 3


async def test_a_malformed_cursor_is_refused_rather_than_restarting_the_list(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await signed_in(api, identity)

    response = await api.get(
        "/v1/notifications", params={"cursor": "not-a-cursor"}, headers=bearer("student")
    )

    assert response.status_code == 422


@pytest.mark.parametrize(("limit", "status"), [(200, 200), (201, 422), (0, 422)])
async def test_the_list_still_accepts_up_to_200(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, limit: int, status: int
) -> None:
    """What it accepted before it could be paged; larger is refused, not clamped."""
    await signed_in(api, identity)

    response = await api.get(
        "/v1/notifications", params={"limit": limit}, headers=bearer("student")
    )

    assert response.status_code == status


async def test_the_unread_count_is_the_badge(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    user_id = await signed_in(api, identity)
    await _recorded(
        api_app,
        Notification(user_id=user_id, category=NotificationCategory.BILLING, payload={}),
        Notification(
            user_id=user_id,
            category=NotificationCategory.BILLING,
            payload={},
            read_at=datetime.now(UTC),
        ),
        Notification(
            user_id=user_id, category=NotificationCategory.BILLING, payload={}, in_app=False
        ),
    )

    response = await api.get("/v1/notifications/unread-count", headers=bearer("student"))

    assert response.status_code == 200
    assert response.json() == {"count": 1}


async def test_marking_read_through_a_point_keeps_a_newer_one_unread(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """The client names the newest row it showed; what arrived after it stays unread, and
    the answer is the count that remains."""
    user_id = await signed_in(api, identity)
    rows = [
        Notification(
            user_id=user_id,
            category=NotificationCategory.BILLING,
            payload={},
            created_at=_minute(minute),
        )
        for minute in range(3)
    ]
    await _recorded(api_app, *rows)

    marked = await api.post(
        "/v1/notifications/read", json={"through": str(rows[1].id)}, headers=bearer("student")
    )
    again = await api.post(
        "/v1/notifications/read", json={"through": str(rows[1].id)}, headers=bearer("student")
    )

    assert marked.status_code == 200
    assert marked.json()["count"] == 1
    stamp = marked.json()["read_at"]
    assert stamp is not None
    # A second request finds nothing left to mark, so it claims no instant.
    assert again.json() == {"count": 1, "read_at": None}
    listed = {
        row["id"]: row["read_at"]
        for row in (await api.get("/v1/notifications", headers=bearer("student"))).json()
    }
    assert listed == {str(rows[0].id): stamp, str(rows[1].id): stamp, str(rows[2].id): None}


async def test_one_request_stamps_every_row_it_marks_with_one_instant(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """The client tells which rows this visit marked — including ones on pages it has not
    loaded — by comparing each row's `read_at` with the one the request answered, as
    serialized, to the microsecond. A row read earlier keeps its own instant."""
    user_id = await signed_in(api, identity)
    earlier = _minute(-60)
    rows = [
        Notification(
            user_id=user_id,
            category=NotificationCategory.BILLING,
            payload={},
            created_at=_minute(minute),
            read_at=earlier if minute == 3 else None,
        )
        for minute in range(120)
    ]
    await _recorded(api_app, *rows)

    marked = await api.post(
        "/v1/notifications/read", json={"through": str(rows[-1].id)}, headers=bearer("student")
    )
    stamp = marked.json()["read_at"]

    assert marked.json()["count"] == 0
    seen: dict[str, str | None] = {}
    cursor: str | None = None
    while True:
        params: dict[str, str | int] = {"limit": 50}
        if cursor is not None:
            params["cursor"] = cursor
        page = await api.get("/v1/notifications", params=params, headers=bearer("student"))
        seen.update({row["id"]: row["read_at"] for row in page.json()})
        cursor = page.headers.get("X-Next-Cursor")
        if cursor is None:
            break
    assert len(seen) == 120
    assert datetime.fromisoformat(seen.pop(str(rows[3].id)) or "") == earlier
    assert set(seen.values()) == {stamp}


async def test_marking_read_through_someone_elses_row_is_not_found(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    await signed_in(api, identity)
    stranger = await signed_in(api, identity, token="stranger")
    theirs = Notification(user_id=stranger, category=NotificationCategory.BILLING, payload={})
    await _recorded(api_app, theirs)

    for through in (theirs.id, uuid.uuid4()):
        response = await api.post(
            "/v1/notifications/read", json={"through": str(through)}, headers=bearer("student")
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize("body", [{}, {"through": "nope"}, {"through": None, "all": True}])
async def test_marking_read_through_needs_exactly_a_point(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, body: dict[str, object]
) -> None:
    await signed_in(api, identity)

    response = await api.post("/v1/notifications/read", json=body, headers=bearer("student"))

    assert response.status_code == 422


async def _task_result(
    api_app: FastAPI, user_id: uuid.UUID, *, archived: bool = False
) -> tuple[uuid.UUID, uuid.UUID]:
    """A thread with a task's result posted in it: the thread's id and the message's."""
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    async with runtime.database.session() as session:
        thread = Thread(user_id=user_id, archived_at=datetime.now(UTC) if archived else None)
        session.add(thread)
        await session.flush()
        message = Message(
            thread_id=thread.id,
            role=MessageRole.ASSISTANT,
            author_user_id=user_id,
            content="What changed on the page",
            branch_root_id=uuid.uuid4(),
            sequence=0,
        )
        session.add(message)
        await session.commit()
        return thread.id, message.id


def _result_notice(user_id: uuid.UUID, result_ref: str | None, minute: int) -> Notification:
    return Notification(
        user_id=user_id,
        category=NotificationCategory.AGENT_TASK_RESULT,
        payload={
            "task_id": str(uuid.uuid4()),
            "task": "Watch the syllabus page",
            "result_ref": result_ref,
            "degraded": False,
            "paused": False,
        },
        created_at=_minute(minute),
    )


async def test_a_task_result_leads_to_the_thread_it_was_posted_in(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """`thread_id` is set where the result is a message the student may open — an archived
    thread included — and null for everything else."""
    user_id = await signed_in(api, identity)
    stranger = await signed_in(api, identity, token="stranger")
    thread_id, message_id = await _task_result(api_app, user_id)
    archived_thread, archived_message = await _task_result(api_app, user_id, archived=True)
    _, deleted_message = await _task_result(api_app, user_id)
    _, their_message = await _task_result(api_app, stranger)
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    async with runtime.database.session() as session:
        deleted = await session.get(Message, deleted_message)
        assert deleted is not None
        deleted.deleted_at = datetime.now(UTC)
        await session.commit()
    notices = [
        _result_notice(user_id, str(message_id), 0),
        _result_notice(user_id, str(archived_message), 1),
        _result_notice(user_id, str(deleted_message), 2),
        _result_notice(user_id, str(their_message), 3),
        _result_notice(user_id, None, 4),
        _result_notice(user_id, "The page now lists the exam date.", 5),
        Notification(
            user_id=user_id,
            category=NotificationCategory.COUNCIL_READY,
            payload={"result_ref": str(message_id)},
            created_at=_minute(6),
        ),
    ]
    await _recorded(api_app, *notices)

    listed = (await api.get("/v1/notifications", headers=bearer("student"))).json()
    leads = {row["id"]: row["thread_id"] for row in listed}

    assert leads == {
        str(notices[0].id): str(thread_id),
        str(notices[1].id): str(archived_thread),
        str(notices[2].id): None,
        str(notices[3].id): None,
        str(notices[4].id): None,
        str(notices[5].id): None,
        str(notices[6].id): None,
    }
    marked = await api.patch(f"/v1/notifications/{notices[0].id}", headers=bearer("student"))
    assert marked.json()["thread_id"] == str(thread_id)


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
