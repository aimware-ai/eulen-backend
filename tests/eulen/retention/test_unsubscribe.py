"""§32.117's one-click unsubscribe, through the real application (RFC 8058, RFC 2369).

The link a notification email carries opens a page that asks and changes nothing; a `POST` of
RFC 8058's body to the same address — a mail provider's one-click request, or the page's button
— turns exactly that category's email off, idempotently. The token is the whole credential: no
session, nothing for a forged cross-site request to borrow, and an altered or expired one
verifies to nothing. The page is public, so it is limited per address before the token is read,
answers under its own content policy, and is never cached.
"""

from __future__ import annotations

import base64
import hashlib
import re
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from fastapi import FastAPI

from config.base import AppSettings
from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.email_layout import PAGE_CONTENT_SECURITY_POLICY
from eulen.accounts.models import Language, User
from eulen.data.engine import Database
from eulen.retention.router import UNSUBSCRIBE_LIMIT_PER_MINUTE
from eulen.security.body_limit import UNSUBSCRIBE_BODY_BYTES
from eulen.services import notifications
from eulen.services.models import NotificationCategory, NotificationChannel
from tests.conftest import StubIdentityProvider, bearer, unreachable_limiter

KEY = bytes(range(32))
SIGNER = notifications.UnsubscribeTokens([KEY])
PATH = notifications.UNSUBSCRIBE_PATH
ONE_CLICK = {"List-Unsubscribe": "One-Click"}


@pytest.fixture
def api_settings(api_settings: AppSettings) -> AppSettings:
    """The suite's settings with this deployment's unsubscribe key and origins."""
    return api_settings.model_copy(
        update={
            "notification_unsubscribe_secrets": base64.b64encode(KEY).decode(),
            "api_origin": "https://api.eulen.test",
            "client_origin": "https://eulen.test",
        }
    )


def _from() -> dict[str, str]:
    """A client address of this test's own, so the per-address limit is never shared."""
    octets = uuid.uuid4().bytes
    return {"X-Forwarded-For": f"198.19.{octets[0]}.{octets[1]}"}


async def _student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    token = f"student-{uuid.uuid4().hex}"
    identity.issue(token, subject=token)
    response = await api.get("/v1/me", headers=bearer(token))
    assert response.status_code == 200
    return uuid.UUID(response.json()["id"])


async def _email_switches(database: Database, user_id: uuid.UUID) -> dict[str, bool]:
    async with database.session() as session:
        stored = await notifications.preferences(session, user_id)
    return {row.category.value: row.email for row in stored}


async def _in_app_switches(database: Database, user_id: uuid.UUID) -> dict[str, bool]:
    async with database.session() as session:
        stored = await notifications.preferences(session, user_id)
    return {row.category.value: row.in_app for row in stored}


def _token(user_id: uuid.UUID, category: NotificationCategory, days_ago: int = 0) -> str:
    return SIGNER.issue(
        user_id, category, today=datetime.now(UTC).date() - timedelta(days=days_ago)
    )


# ------------------------------------------------------------------- the page (GET) ---


async def test_the_link_opens_a_page_that_asks_and_changes_nothing(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    """Mail scanners and link previews open every link in a message: a `GET` must never be
    the unsubscribe."""
    student = await _student(api, identity)
    token = _token(student, NotificationCategory.AGENT_TASK_RESULT)

    scans = [await api.get(PATH, params={"token": token}, headers=_from()) for _scan in range(3)]
    page = scans[-1]

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert '<html lang="en" dir="ltr">' in page.text
    assert "<h1>Turn off emails for Task results?</h1>" in page.text
    assert re.search(
        r'<form method="post" action="/v1/notifications/unsubscribe\?token=[^"]+">'
        r'<input type="hidden" name="List-Unsubscribe" value="One-Click">'
        r'<button type="submit">Turn off emails</button></form>',
        page.text,
    )
    assert '<a href="https://eulen.test/">Open <bdi dir="ltr">Eulen</bdi></a>' in page.text
    assert all((await _email_switches(database, student)).values())


async def test_the_page_answers_under_its_own_policy_and_is_never_cached(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """The API's `default-src 'none'` would leave the page unstyled, so the page states its own
    — its one stylesheet by hash, its icon as `data:`, a form that posts only here — in place
    of it, never beside it, and the hash is the stylesheet's own."""
    student = await _student(api, identity)

    page = await api.get(
        PATH, params={"token": _token(student, NotificationCategory.BILLING)}, headers=_from()
    )

    assert page.headers.get_list("content-security-policy") == [PAGE_CONTENT_SECURITY_POLICY]
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["x-content-type-options"] == "nosniff"
    style = re.search(r"<style>(.*?)</style>", page.text, re.DOTALL)
    assert style is not None
    digest = base64.b64encode(hashlib.sha256(style.group(1).encode()).digest()).decode()
    assert f"style-src 'sha256-{digest}'" in PAGE_CONTENT_SECURITY_POLICY
    assert "form-action 'self'" in PAGE_CONTENT_SECURITY_POLICY
    assert ' style="' not in page.text, "no inline style attribute the policy would refuse"
    assert "<script" not in page.text


async def test_every_other_response_keeps_the_strict_policy(api: httpx2.AsyncClient) -> None:
    response = await api.get("/health")

    assert response.headers.get_list("content-security-policy") == [
        "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
    ]


async def test_the_page_is_in_the_students_saved_language(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    student = await _student(api, identity)
    async with database.session() as session:
        user = await session.get(User, student)
        assert user is not None
        user.preferred_language = Language.AR

    page = await api.get(
        PATH, params={"token": _token(student, NotificationCategory.WEEKLY_RECAP)}, headers=_from()
    )

    assert '<html lang="ar" dir="rtl">' in page.text
    assert page.headers["content-language"] == "ar"
    assert "<h1>إيقاف رسائل الملخّص الأسبوعي؟</h1>" in page.text
    assert "إيقاف الرسائل</button>" in page.text


# ------------------------------------------------------------- the one click (POST) ---


@pytest.mark.parametrize("encoding", ["urlencoded", "multipart"])
async def test_one_click_turns_off_that_category_s_email_and_nothing_else(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database, encoding: str
) -> None:
    """RFC 8058 allows either form encoding; whichever the provider uses, exactly one switch
    moves — this category, this channel."""
    student = await _student(api, identity)
    token = _token(student, NotificationCategory.USAGE_WINDOW)

    if encoding == "urlencoded":
        response = await api.post(PATH, params={"token": token}, data=ONE_CLICK, headers=_from())
    else:
        response = await api.post(
            PATH,
            params={"token": token},
            files={"List-Unsubscribe": (None, "One-Click")},
            headers=_from(),
        )

    assert response.status_code == 200
    assert "<h1>Emails for Usage window are off</h1>" in response.text
    email = await _email_switches(database, student)
    assert email.pop("usage_window") is False
    assert all(email.values())
    assert all((await _in_app_switches(database, student)).values())


async def test_one_click_is_idempotent(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    """A replay — a provider's retry, a second press — is the same answer and the same state."""
    student = await _student(api, identity)
    token = _token(student, NotificationCategory.STREAK_MILESTONE)

    first = await api.post(PATH, params={"token": token}, data=ONE_CLICK, headers=_from())
    second = await api.post(PATH, params={"token": token}, data=ONE_CLICK, headers=_from())

    assert first.status_code == second.status_code == 200
    assert first.text == second.text
    assert (await _email_switches(database, student))["streak_milestone"] is False


async def test_a_post_without_the_one_click_body_asks_instead(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    """Only RFC 8058's body turns email off; anything else gets the page that asks."""
    student = await _student(api, identity)
    token = _token(student, NotificationCategory.COUNCIL_READY)

    for body in ({}, {"List-Unsubscribe": "yes"}, {"something": "else"}):
        response = await api.post(PATH, params={"token": token}, data=body, headers=_from())
        assert response.status_code == 400
        assert "<h1>Turn off emails for Council sessions?</h1>" in response.text

    assert all((await _email_switches(database, student)).values())


async def test_a_student_can_turn_the_emails_back_on_after_unsubscribing(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    """The link turns a switch off; the settings turn it back on, and the link does not fight
    them until it is used again."""
    identity.issue("returning", subject="returning")
    me = await api.get("/v1/me", headers=bearer("returning"))
    student = uuid.UUID(me.json()["id"])
    token = _token(student, NotificationCategory.BILLING)
    await api.post(PATH, params={"token": token}, data=ONE_CLICK, headers=_from())

    restored = await api.patch(
        "/v1/notifications/preferences",
        headers=bearer("returning"),
        json={"category": "billing", "channel": NotificationChannel.EMAIL.value, "enabled": True},
    )

    assert restored.status_code == 200
    assert (await _email_switches(database, student))["billing"] is True


async def test_a_deleted_or_unknown_account_is_told_its_emails_are_off(
    api: httpx2.AsyncClient,
) -> None:
    """A gone account gets no email at all; its link still answers truthfully, and records
    nothing."""
    response = await api.post(
        PATH,
        params={"token": _token(uuid.uuid4(), NotificationCategory.BILLING)},
        data=ONE_CLICK,
        headers=_from(),
    )

    assert response.status_code == 200
    assert "<h1>Emails for Billing are off</h1>" in response.text


# --------------------------------------------------------------- what is refused ---


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_an_altered_or_expired_link_turns_nothing_off(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database, method: str
) -> None:
    student = await _student(api, identity)
    good = _token(student, NotificationCategory.BILLING)
    user_hex, _category, day, signature = good.split(".")
    refused = [
        f"{user_hex}.weekly_recap.{day}.{signature}",
        f"{uuid.uuid4().hex}.billing.{day}.{signature}",
        _token(student, NotificationCategory.BILLING, days_ago=367),
        notifications.UnsubscribeTokens([bytes(32)]).issue(
            student, NotificationCategory.BILLING, today=datetime.now(UTC).date()
        ),
        "not-a-token",
    ]

    for token in refused:
        response = await api.request(
            method, PATH, params={"token": token}, data=ONE_CLICK, headers=_from()
        )
        assert response.status_code == 400, token
        assert "<h1>This link doesn&#x27;t work anymore</h1>" in response.text

    assert all((await _email_switches(database, student)).values())


@pytest.mark.parametrize(
    "params",
    [{}, {"token": ""}, {"token": "a" * 5000}, {"token": "a.b.c.é"}, {"token": "é.b.c.d"}],
    ids=["missing", "empty", "too-long", "non-ascii-signature", "non-ascii-account"],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_a_missing_truncated_or_crafted_token_gets_the_page_not_an_error(
    api: httpx2.AsyncClient, method: str, params: dict[str, str]
) -> None:
    """A mail client that truncated the link, or someone crafting one, gets the localized
    "doesn't work anymore" page — never a validation error, and never a server error."""
    response = await api.request(method, PATH, params=params, data=ONE_CLICK, headers=_from())

    assert response.status_code == 400
    assert "<h1>This link doesn&#x27;t work anymore</h1>" in response.text


async def test_the_body_is_capped_small_before_anything_reads_it(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    student = await _student(api, identity)

    response = await api.post(
        PATH,
        params={"token": _token(student, NotificationCategory.BILLING)},
        content=b"x" * (UNSUBSCRIBE_BODY_BYTES + 1),
        headers={**_from(), "Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 413


async def test_links_that_do_not_verify_are_limited_per_address(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    """Probing is all failures, so failures are what an address is limited on; the refusal says
    when to come back and turns nothing off."""
    student = await _student(api, identity)
    address = _from()

    for attempt in range(UNSUBSCRIBE_LIMIT_PER_MINUTE):
        refused = await api.get(PATH, params={"token": f"probe-{attempt}"}, headers=address)
        assert refused.status_code == 400
    busy = await api.post(PATH, params={"token": "probe"}, data=ONE_CLICK, headers=address)

    assert busy.status_code == 429
    assert int(busy.headers["retry-after"]) >= 1
    assert "<h1>Too many tries</h1>" in busy.text
    assert all((await _email_switches(database, student)).values())


async def test_a_link_that_does_not_verify_is_refused_even_uncounted(
    api_app: FastAPI, api: httpx2.AsyncClient
) -> None:
    """With the limiter unreachable the page still answers as it always does."""
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    setattr(api_app.state, STATE_ATTRIBUTE, replace(runtime, limiter=unreachable_limiter()))

    refused = await api.get(PATH, params={"token": "probe"}, headers=_from())

    assert refused.status_code == 400
    assert "<h1>This link doesn&#x27;t work anymore</h1>" in refused.text


async def test_a_mail_provider_s_shared_address_is_never_refused_a_valid_link(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    """One provider sends every one of its users' one-click requests from a few addresses;
    after a bulk send, many genuine unsubscribes a minute come from one. None is refused."""
    provider = _from()
    students = [await _student(api, identity) for _ in range(UNSUBSCRIBE_LIMIT_PER_MINUTE + 5)]

    for student in students:
        response = await api.post(
            PATH,
            params={"token": _token(student, NotificationCategory.WEEKLY_RECAP)},
            data=ONE_CLICK,
            headers=provider,
        )
        assert response.status_code == 200

    for student in students:
        assert (await _email_switches(database, student))["weekly_recap"] is False


async def test_a_deployment_with_no_key_turns_nothing_off(
    api_app: FastAPI, api: httpx2.AsyncClient, identity: StubIdentityProvider, database: Database
) -> None:
    """No key configured means no link was ever issued here: every token is refused."""
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, AccountsRuntime)
    setattr(
        api_app.state,
        STATE_ATTRIBUTE,
        replace(
            runtime,
            settings=runtime.settings.model_copy(update={"notification_unsubscribe_secrets": None}),
        ),
    )
    student = await _student(api, identity)

    response = await api.post(
        PATH,
        params={"token": _token(student, NotificationCategory.BILLING)},
        data=ONE_CLICK,
        headers=_from(),
    )

    assert response.status_code == 400
    assert all((await _email_switches(database, student)).values())
