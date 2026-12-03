"""Announcements and their dismissals, over the real application and a real Postgres (D28).

What `components/Announcement.md` §Remembering a dismissal asks of the backend, each asserted
rather than described:

- **The backend decides what is shown.** `GET /v1/announcements` returns what is published, not
  withdrawn and not closed by this account, in the account's language — so a notice closed on one
  device is absent from the next device's first answer.
- **One row per account and announcement, written idempotently.** A repeated close, two devices
  closing at once, and many concurrent requests all succeed and leave exactly one dismissal, whose
  instant is the first close's.
- **Unknown ids are refused**, with the typed `not_found` a client must not retry.
- **Deleting the account deletes its dismissals**, and nobody else's.
- **Publishing is an operator's signed act**, in both languages, refused unsigned before the body
  is read.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import replace
from datetime import datetime
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from eulen.accounts.dependencies import STATE_ATTRIBUTE as ACCOUNTS_STATE
from eulen.accounts.dependencies import AccountsRuntime
from eulen.data.engine import Database
from eulen.retention import announcements
from eulen.retention.models import Announcement, AnnouncementDismissal
from tests.conftest import StubIdentityProvider, admin_signature, bearer

ADMIN = "/internal/v1/admin/announcements"

TITLE_EN = "Sources now open beside the answer"
TITLE_AR = "المصادر تفتح الآن بجانب الإجابة"
BODY_EN = "Select a citation to read the passage it came from."
BODY_AR = "اختر اقتباسًا لتقرأ المقطع الذي جاء منه."


def _signed(method: str, target: str, body: dict[str, Any] | None) -> tuple[bytes, dict[str, str]]:
    payload = b"" if body is None else json.dumps(body).encode("utf-8")
    headers = {"X-Eulen-Admin-Signature": admin_signature(payload, method=method, target=target)}
    if body is not None:
        headers["Content-Type"] = "application/json"
    return payload, headers


async def _publish(api: httpx2.AsyncClient, **fields: Any) -> httpx2.Response:
    body = {
        "title_en": TITLE_EN,
        "title_ar": TITLE_AR,
        "operator": "ops@eulen",
        "evidence": "release of 2026-12-03",
    } | fields
    payload, headers = _signed("POST", ADMIN, body)
    return await api.post(ADMIN, content=payload, headers=headers)


async def _published(api: httpx2.AsyncClient, **fields: Any) -> str:
    response = await _publish(api, **fields)
    assert response.status_code == 201, response.text
    return str(response.json()["announcement_id"])


async def _withdraw(api: httpx2.AsyncClient, announcement_id: str) -> httpx2.Response:
    path = f"{ADMIN}/{announcement_id}/withdraw"
    payload, headers = _signed("POST", path, {"operator": "ops@eulen", "evidence": "superseded"})
    return await api.post(path, content=payload, headers=headers)


async def signed_in(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, token: str, *, subject: str
) -> uuid.UUID:
    """Sign in with `token` as the account `subject` names. Two tokens with one subject are the
    same account on two devices."""
    identity.issue(token, subject=subject)
    response = await api.get("/v1/me", headers=bearer(token))
    assert response.status_code == 200, response.text
    return uuid.UUID(response.json()["id"])


def _database(api_app: FastAPI) -> Database:
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    assert isinstance(runtime, AccountsRuntime)
    return runtime.database


async def _dismissals(api_app: FastAPI, user_id: uuid.UUID | None = None) -> int:
    statement = select(func.count()).select_from(AnnouncementDismissal)
    if user_id is not None:
        statement = statement.where(AnnouncementDismissal.user_id == user_id)
    async with _database(api_app).session() as session:
        return int(await session.scalar(statement) or 0)


async def _open(api: httpx2.AsyncClient, token: str) -> list[dict[str, Any]]:
    response = await api.get("/v1/announcements", headers=bearer(token))
    assert response.status_code == 200, response.text
    listed: list[dict[str, Any]] = response.json()
    return listed


async def _dismiss(api: httpx2.AsyncClient, token: str, announcement_id: str) -> httpx2.Response:
    return await api.put(f"/v1/announcements/{announcement_id}/dismissal", headers=bearer(token))


# ------------------------------------------------------------------ what is shown ---


async def test_an_account_sees_open_announcements_newest_first_in_its_own_language(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await signed_in(api, identity, "device-a", subject="student")
    assert await _open(api, "device-a") == []

    first = await _published(api, body_en=BODY_EN, body_ar=BODY_AR)
    second = await _published(api, title_en="Cards now flip", title_ar="البطاقات تنقلب الآن")

    listed = await _open(api, "device-a")
    assert [item["id"] for item in listed] == [second, first]
    assert listed[1] | {"published_at": None} == {
        "id": first,
        "language": "en",
        "title": TITLE_EN,
        "body": BODY_EN,
        "published_at": None,
    }
    assert listed[0]["body"] is None

    patched = await api.patch(
        "/v1/me/preferences", json={"preferred_language": "ar"}, headers=bearer("device-a")
    )
    assert patched.status_code == 200, patched.text
    arabic = await _open(api, "device-a")
    assert [(item["language"], item["title"], item["body"]) for item in arabic] == [
        ("ar", "البطاقات تنقلب الآن", None),
        ("ar", TITLE_AR, BODY_AR),
    ]


async def test_the_list_names_its_language_only_when_it_holds_text(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """`Content-Language` names the language the announcements were resolved into: the account's,
    whatever the device asks for. An empty list holds no text and names nothing."""
    await signed_in(api, identity, "device-a", subject="student")
    headers = {**bearer("device-a"), "Accept-Language": "en"}
    empty = await api.get("/v1/announcements", headers=headers)
    assert empty.json() == []
    assert "content-language" not in empty.headers

    await _published(api)
    await api.patch(
        "/v1/me/preferences", json={"preferred_language": "ar"}, headers=bearer("device-a")
    )
    listed = await api.get("/v1/announcements", headers=headers)
    assert listed.json()[0]["title"] == TITLE_AR
    assert listed.headers["content-language"] == "ar"


async def test_a_withdrawn_announcement_is_shown_to_nobody(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await signed_in(api, identity, "device-a", subject="student")
    kept = await _published(api)
    gone = await _published(api, title_en="Old notice", title_ar="إشعار قديم")

    withdrawn = await _withdraw(api, gone)
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["changed"] is True

    assert [item["id"] for item in await _open(api, "device-a")] == [kept]


# ------------------------------------------------------------------ dismissing ---


async def test_a_dismissal_on_one_device_hides_it_on_every_device(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Two tokens, one account: the second device's very first answer already excludes it."""
    user_id = await signed_in(api, identity, "laptop", subject="student")
    assert await signed_in(api, identity, "phone", subject="student") == user_id
    notice = await _published(api)
    other = await _published(api, title_en="Cards now flip", title_ar="البطاقات تنقلب الآن")

    response = await _dismiss(api, "laptop", notice)
    assert response.status_code == 200, response.text
    assert response.json()["announcement_id"] == notice

    assert [item["id"] for item in await _open(api, "phone")] == [other]
    assert [item["id"] for item in await _open(api, "laptop")] == [other]
    assert await _dismissals(api_app, user_id) == 1


async def test_closing_it_again_from_another_device_succeeds_and_keeps_the_first_instant(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    user_id = await signed_in(api, identity, "laptop", subject="student")
    await signed_in(api, identity, "phone", subject="student")
    notice = await _published(api)

    first = await _dismiss(api, "laptop", notice)
    again = await _dismiss(api, "phone", notice)
    once_more = await _dismiss(api, "laptop", notice)

    assert first.status_code == again.status_code == once_more.status_code == 200
    instants = {
        datetime.fromisoformat(response.json()["dismissed_at"])
        for response in (first, again, once_more)
    }
    assert len(instants) == 1
    assert await _dismissals(api_app, user_id) == 1


async def test_concurrent_dismissals_from_two_devices_leave_one_row(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """Many writes at once, interleaved across two devices: every one succeeds, one row stays."""
    user_id = await signed_in(api, identity, "laptop", subject="student")
    await signed_in(api, identity, "phone", subject="student")
    notice = await _published(api)

    responses = await asyncio.gather(
        *(_dismiss(api, "laptop" if index % 2 else "phone", notice) for index in range(12))
    )

    assert [response.status_code for response in responses] == [200] * 12
    assert len({response.json()["dismissed_at"] for response in responses}) == 1
    assert await _dismissals(api_app, user_id) == 1


async def test_concurrent_writes_in_separate_transactions_leave_one_row(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """The same race below the HTTP layer: two sessions insert at once, and each holds its
    transaction open after writing, so the second insert has to wait on the first's uncommitted
    row and then find it, rather than racing into a unique violation."""
    user_id = await signed_in(api, identity, "laptop", subject="student")
    notice = uuid.UUID(await _published(api))
    database = _database(api_app)

    async def close_it() -> datetime:
        async with database.session() as session:
            row = await announcements.dismiss(session, user_id, notice)
            assert row is not None
            instant = row.created_at
            await asyncio.sleep(0.2)
        return instant

    instants = await asyncio.gather(close_it(), close_it())

    assert instants[0] == instants[1]
    assert await _dismissals(api_app, user_id) == 1


async def test_one_accounts_dismissal_does_not_hide_it_from_another(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await signed_in(api, identity, "mine", subject="student")
    await signed_in(api, identity, "theirs", subject="classmate")
    notice = await _published(api)

    assert (await _dismiss(api, "mine", notice)).status_code == 200

    assert await _open(api, "mine") == []
    assert [item["id"] for item in await _open(api, "theirs")] == [notice]


async def test_an_unknown_announcement_is_not_found_and_records_nothing(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    await signed_in(api, identity, "device-a", subject="student")

    response = await _dismiss(api, "device-a", str(uuid.uuid4()))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert await _dismissals(api_app) == 0


async def test_a_malformed_id_is_refused_before_anything_is_written(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    await signed_in(api, identity, "device-a", subject="student")

    response = await _dismiss(api, "device-a", "not-a-uuid")

    assert response.status_code == 422
    assert await _dismissals(api_app) == 0


async def test_a_withdrawn_announcement_can_still_be_dismissed(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    """A device that drew it before the withdrawal is closing something real."""
    user_id = await signed_in(api, identity, "device-a", subject="student")
    notice = await _published(api)
    assert (await _withdraw(api, notice)).status_code == 200

    assert (await _dismiss(api, "device-a", notice)).status_code == 200
    assert await _dismissals(api_app, user_id) == 1


async def test_both_routes_need_a_signed_in_account(api: httpx2.AsyncClient) -> None:
    notice = str(uuid.uuid4())
    assert (await api.get("/v1/announcements")).status_code == 401
    assert (await api.put(f"/v1/announcements/{notice}/dismissal")).status_code == 401


# ------------------------------------------------------------ account deletion ---


async def test_deleting_the_account_deletes_its_dismissals_and_nobody_elses(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: StubIdentityProvider
) -> None:
    leaving = await signed_in(api, identity, "leaving", subject="student")
    staying = await signed_in(api, identity, "staying", subject="classmate")
    notice = await _published(api)
    other = await _published(api, title_en="Cards now flip", title_ar="البطاقات تنقلب الآن")
    for token in ("leaving", "staying"):
        for announcement_id in (notice, other):
            assert (await _dismiss(api, token, announcement_id)).status_code == 200

    deleted = await api.delete("/v1/me", headers=bearer("leaving"))

    assert deleted.status_code == 204
    assert await _dismissals(api_app, leaving) == 0
    assert await _dismissals(api_app, staying) == 2
    # The notices themselves are platform content and stay.
    async with _database(api_app).session() as session:
        assert await session.scalar(select(func.count()).select_from(Announcement)) == 2


# ------------------------------------------------------------- the operator surface ---


async def test_publishing_returns_the_whole_record(api: httpx2.AsyncClient) -> None:
    response = await _publish(api, body_en=BODY_EN, body_ar=BODY_AR)

    assert response.status_code == 201
    published = response.json()
    assert uuid.UUID(published["announcement_id"]).version == 4
    assert published | {"announcement_id": None, "published_at": None} == {
        "announcement_id": None,
        "title_en": TITLE_EN,
        "title_ar": TITLE_AR,
        "body_en": BODY_EN,
        "body_ar": BODY_AR,
        "published_at": None,
        "published_by": "ops@eulen",
        "publication_evidence": "release of 2026-12-03",
        "withdrawn_at": None,
        "withdrawn_by": None,
        "withdrawal_evidence": None,
    }


async def test_publishing_trims_the_words(api: httpx2.AsyncClient) -> None:
    response = await _publish(api, title_en=f"  {TITLE_EN} ", title_ar=f"\n{TITLE_AR}  ")

    assert response.status_code == 201
    assert (response.json()["title_en"], response.json()["title_ar"]) == (TITLE_EN, TITLE_AR)


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"body_en": BODY_EN}, "both its English and its Arabic"),
        ({"body_ar": BODY_AR}, "both its English and its Arabic"),
        ({"title_ar": TITLE_EN}, "the same as its English"),
        ({"title_ar": "Sources"}, "no Arabic letters"),
        ({"title_en": "New sources!"}, "exclamation mark"),
        ({"title_ar": "مصادر جديدة!"}, "exclamation mark"),
        ({"title_en": "   "}, "both its English and its Arabic"),
        ({"operator": "  "}, "who published it and why"),
    ],
)
async def test_words_that_fail_the_checks_are_refused_with_what_to_change(
    api: httpx2.AsyncClient, api_app: FastAPI, fields: dict[str, str], reason: str
) -> None:
    response = await _publish(api, **fields)

    assert response.status_code == 422
    assert reason in response.json()["detail"]
    async with _database(api_app).session() as session:
        assert await session.scalar(select(func.count()).select_from(Announcement)) == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"title_en": "x" * 121},
        {"body_en": "x" * 301, "body_ar": BODY_AR},
        {"evidence": ""},
        {"unexpected": "field"},
    ],
)
async def test_out_of_shape_requests_are_refused(
    api: httpx2.AsyncClient, fields: dict[str, str]
) -> None:
    assert (await _publish(api, **fields)).status_code == 422


async def test_listing_returns_every_announcement_withdrawn_included(
    api: httpx2.AsyncClient,
) -> None:
    first = await _published(api)
    second = await _published(api, title_en="Cards now flip", title_ar="البطاقات تنقلب الآن")
    assert (await _withdraw(api, first)).status_code == 200

    _, headers = _signed("GET", ADMIN, None)
    response = await api.get(ADMIN, headers=headers)

    assert response.status_code == 200
    listed = response.json()
    assert [item["announcement_id"] for item in listed] == [second, first]
    assert listed[1]["withdrawn_by"] == "ops@eulen"
    assert listed[0]["withdrawn_at"] is None


async def test_a_repeated_withdrawal_changes_nothing(api: httpx2.AsyncClient) -> None:
    notice = await _published(api)
    first = (await _withdraw(api, notice)).json()

    again = await _withdraw(api, notice)

    assert again.status_code == 200
    assert again.json()["changed"] is False
    assert again.json()["announcement"] == first["announcement"]


async def test_withdrawing_an_unknown_announcement_is_not_found(api: httpx2.AsyncClient) -> None:
    assert (await _withdraw(api, str(uuid.uuid4()))).status_code == 404


async def test_unsigned_or_wrongly_signed_requests_are_refused_before_the_body_is_read(
    api: httpx2.AsyncClient, api_app: FastAPI
) -> None:
    body = json.dumps({"title_en": TITLE_EN}).encode()
    unsigned = await api.post(ADMIN, content=body, headers={"Content-Type": "application/json"})
    # A signature for another target is a signature for another request.
    _, elsewhere = _signed("POST", f"{ADMIN}/{uuid.uuid4()}/withdraw", None)
    misdirected = await api.post(ADMIN, content=body, headers=elsewhere)
    listing = await api.get(ADMIN)

    assert unsigned.status_code == misdirected.status_code == listing.status_code == 401
    async with _database(api_app).session() as session:
        assert await session.scalar(select(func.count()).select_from(Announcement)) == 0


async def test_the_surface_is_closed_where_no_admin_secret_is_configured(
    api: httpx2.AsyncClient, api_app: FastAPI
) -> None:
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    assert isinstance(runtime, AccountsRuntime)
    settings = runtime.settings.model_copy(update={"admin_api_secret": None})
    setattr(api_app.state, ACCOUNTS_STATE, replace(runtime, settings=settings))

    assert (await _publish(api)).status_code == 401
