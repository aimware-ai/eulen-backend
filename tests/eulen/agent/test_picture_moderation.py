"""Picture moderation on the administrative surface (§16.6).

Against the real application, Postgres and Redis, with object storage held in memory
(`test_people.MemoryBucket`). What is asserted:

- **Only signed requests** reach the routes: unsigned or wrongly signed, `401`, before the body is
  read; an account that does not exist or was deleted, `404`.
- **A removal** takes away the upload and the provider's picture, deletes their objects, shows
  initials, answers `not_found` for the old id to everyone — a revalidating client included — and
  tells open streams at once. Repeated, it changes and records nothing.
- **A suspension** refuses uploads with the localized `picture_suspended`, says so on `/v1/me`, and
  stops the provider's picture being offered or stored; a restoration lifts only that. Each is
  idempotent and recorded with its operator and evidence.
- **The record** is in the account's export, and goes — with the suspension — when the account
  is deleted.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select, update

from eulen.accounts import pictures as account_pictures
from eulen.accounts.copy import PICTURE_SUSPENDED
from eulen.accounts.dependencies import STATE_ATTRIBUTE as ACCOUNTS_STATE
from eulen.accounts.models import PictureModeration, PictureSource, User
from eulen.accounts.subscriptions import Tier
from eulen.agent.pictures import ProviderPictures
from eulen.analytics import account_export
from eulen.worker import ACCOUNT_ROWS
from tests.conftest import StubIdentityProvider, admin_signature, bearer
from tests.eulen.agent.conftest import signed_in_fresh
from tests.eulen.agent.test_people import (
    GOOGLE,
    MemoryBucket,
    Offers,
    Subscribe,
    _database,
    _group_of_two,
    _picture,
    _public,
    _serving,
    _upload,
)
from tests.eulen.agent.test_presence import Stream

ADMIN = "/internal/v1/admin/accounts"
ACT = {"operator": "ops@eulen", "evidence": "report R-17: picture reported by two members"}


@pytest.fixture
def memory_bucket(api_app: FastAPI) -> MemoryBucket:
    installed = MemoryBucket()
    installed.install(api_app)
    return installed


@pytest.fixture(autouse=True)
def _no_ingest_left_registered() -> Any:
    yield
    account_pictures.register_provider_picture_ingest(None)


def _signed(method: str, target: str, body: dict[str, Any] | None) -> tuple[bytes, dict[str, str]]:
    payload = b"" if body is None else json.dumps(body).encode("utf-8")
    headers = {"X-Eulen-Admin-Signature": admin_signature(payload, method=method, target=target)}
    if body is not None:
        headers["Content-Type"] = "application/json"
    return payload, headers


async def _act(
    api: httpx2.AsyncClient, user_id: uuid.UUID, action: str, body: dict[str, Any] | None = None
) -> httpx2.Response:
    path = f"{ADMIN}/{user_id}/picture/{action}"
    payload, headers = _signed("POST", path, ACT if body is None else body)
    return await api.post(path, content=payload, headers=headers)


async def _state(api: httpx2.AsyncClient, user_id: uuid.UUID) -> httpx2.Response:
    path = f"{ADMIN}/{user_id}/picture"
    _, headers = _signed("GET", path, None)
    return await api.get(path, headers=headers)


async def _with_provider_picture(
    api_app: FastAPI, api: httpx2.AsyncClient, identity: StubIdentityProvider, token: str
) -> uuid.UUID:
    """An account whose provider's picture has been fetched and stored, as the worker does."""
    offers = Offers()
    account_pictures.register_provider_picture_ingest(offers)
    identity.issue(
        token, subject=f"google-{uuid.uuid4().hex}", picture_url=GOOGLE, name="Rana Saleh"
    )
    user_id = uuid.UUID((await api.get("/v1/me", headers=bearer(token))).json()["id"])
    stored = await _ingester(api_app).ingest(user_id, GOOGLE)
    assert stored is PictureSource.PROVIDER
    return user_id


def _ingester(api_app: FastAPI) -> ProviderPictures:
    return ProviderPictures(
        database=_database(api_app),
        storage=api_app.state.storage,
        settings=getattr(api_app.state, ACCOUNTS_STATE).settings,
        transport=_serving(_picture((200, 200), "PNG")),  # type: ignore[arg-type]
        resolver=_public,
    )


# --------------------------------------------------------------------------- signing ---


@pytest.mark.parametrize(
    ("method", "suffix"),
    [("GET", ""), ("POST", "/remove"), ("POST", "/suspend"), ("POST", "/restore")],
)
async def test_an_unsigned_or_wrongly_signed_request_is_refused(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, method: str, suffix: str
) -> None:
    user_id = await signed_in_fresh(api, identity, f"unsigned{suffix.replace('/', '-')}")
    path = f"{ADMIN}/{user_id}/picture{suffix}"
    body = json.dumps(ACT).encode() if method == "POST" else b""
    forged = admin_signature(body, method=method, target=path, secret="not-the-secret")

    unsigned = await api.request(method, path, content=body)
    wrong = await api.request(
        method, path, content=body, headers={"X-Eulen-Admin-Signature": forged}
    )
    # A student's own token is no key to this surface either.
    student = await api.request(
        method, path, content=body, headers=bearer(f"unsigned{suffix.replace('/', '-')}")
    )

    assert unsigned.status_code == status.HTTP_401_UNAUTHORIZED
    assert wrong.status_code == status.HTTP_401_UNAUTHORIZED
    assert student.status_code == status.HTTP_401_UNAUTHORIZED


async def test_an_unknown_or_deleted_account_is_not_found(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
) -> None:
    leaving = await signed_in_fresh(api, identity, "moderated-leaving")
    assert (await api.delete("/v1/me", headers=bearer("moderated-leaving"))).status_code == 204

    for user_id in (uuid.uuid4(), leaving):
        assert (await _state(api, user_id)).status_code == status.HTTP_404_NOT_FOUND
        for action in ("remove", "suspend", "restore"):
            assert (await _act(api, user_id, action)).status_code == status.HTTP_404_NOT_FOUND


async def test_an_act_without_an_operator_or_evidence_is_refused(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, memory_bucket: MemoryBucket
) -> None:
    user_id = await signed_in_fresh(api, identity, "unattributed")

    blank = await _act(api, user_id, "suspend", {"operator": "  ", "evidence": "x"})
    missing = await _act(api, user_id, "remove", {"operator": "ops@eulen"})

    assert blank.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert missing.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert (await _state(api, user_id)).json()["history"] == []


# --------------------------------------------------------------------------- removal ---


async def test_a_removal_takes_every_picture_and_the_old_one_is_gone_everywhere(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    memory_bucket: MemoryBucket,
) -> None:
    owner = await _with_provider_picture(api_app, api, identity, "reported")
    await subscribe(owner, Tier.MAX)
    member = await signed_in_fresh(api, identity, "reporter")
    await subscribe(member, Tier.PLUS)
    group = (
        await api.post("/v1/study-groups", json={"name": "Optics"}, headers=bearer("reported"))
    ).json()
    invite = await api.post(
        f"/v1/study-groups/{group['id']}/invites",
        json={"role": "reader"},
        headers=bearer("reported"),
    )
    await api.post(
        "/v1/study-groups/join", json={"token": invite.json()["token"]}, headers=bearer("reporter")
    )
    upload = (await _upload(api, "reported", _picture())).json()["picture"]["id"]
    seen = await api.get(f"/v1/pictures/{upload}", params={"size": 96}, headers=bearer("reporter"))
    assert seen.status_code == status.HTTP_200_OK

    removed = await _act(api, owner, "remove")

    assert removed.status_code == status.HTTP_200_OK, removed.text
    outcome = removed.json()
    assert outcome["changed"] is True and len(outcome["removed"]) == 2
    assert outcome["account"]["pictures"] == []
    assert [act["action"] for act in outcome["account"]["history"]] == ["removed"]
    assert outcome["account"]["history"][0]["operator"] == "ops@eulen"
    assert memory_bucket.objects == {}
    assert (await api.get("/v1/me", headers=bearer("reported"))).json()["picture"] is None
    # Not served again — not even to a client asking whether the copy it kept is still good.
    again = await api.get(
        f"/v1/pictures/{upload}",
        params={"size": 96},
        headers={**bearer("reporter"), "If-None-Match": seen.headers["etag"]},
    )
    assert again.status_code == status.HTTP_404_NOT_FOUND
    members = await api.get(f"/v1/study-groups/{group['id']}/members", headers=bearer("reporter"))
    assert {entry["user_id"]: entry["picture"] for entry in members.json()}[str(owner)] is None
    # The same provider address is not fetched again at the next sign-in.
    async with _database(api_app).session() as session:
        user = await session.get(User, owner)
        assert user is not None
        assert user.provider_picture_digest == account_pictures.provider_address_digest(GOOGLE)

    repeated = await _act(api, owner, "remove")
    assert repeated.json()["changed"] is False and repeated.json()["removed"] == []
    assert len(repeated.json()["account"]["history"]) == 1


async def test_a_kept_copy_is_confirmed_without_its_bytes_while_it_may_be_seen(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, memory_bucket: MemoryBucket
) -> None:
    await signed_in_fresh(api, identity, "revalidating")
    picture = (await _upload(api, "revalidating", _picture())).json()["picture"]["id"]
    first = await api.get(
        f"/v1/pictures/{picture}", params={"size": 192}, headers=bearer("revalidating")
    )

    confirmed = await api.get(
        f"/v1/pictures/{picture}",
        params={"size": 192},
        headers={**bearer("revalidating"), "If-None-Match": f"W/{first.headers['etag']}"},
    )
    other_size = await api.get(
        f"/v1/pictures/{picture}",
        params={"size": 96},
        headers={**bearer("revalidating"), "If-None-Match": first.headers["etag"]},
    )

    assert confirmed.status_code == status.HTTP_304_NOT_MODIFIED
    assert confirmed.content == b""
    assert confirmed.headers["cache-control"] == "private, no-cache"
    assert other_size.status_code == status.HTTP_200_OK


async def test_a_removal_reaches_open_streams_at_once(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    memory_bucket: MemoryBucket,
) -> None:
    owner, _, _ = await _group_of_two(api, identity, subscribe, "streamed-owner", "streamed-member")
    await _upload(api, "streamed-owner", _picture())

    async with (
        Stream(api_app, "streamed-member") as viewer,
        Stream(api_app, "streamed-owner") as own,
    ):
        await viewer.next()
        await own.next()
        await _act(api, owner, "remove")
        for stream in (viewer, own):
            kind, _, data = await stream.next()
            while kind != "picture":
                kind, _, data = await stream.next()
            assert data == {"user_id": str(owner), "picture": None}


# ------------------------------------------------------------------------ suspension ---


async def test_a_suspension_refuses_uploads_and_a_restoration_lifts_only_that(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, memory_bucket: MemoryBucket
) -> None:
    user_id = await signed_in_fresh(api, identity, "suspended")
    kept = (await _upload(api, "suspended", _picture())).json()["picture"]["id"]

    suspended = await _act(api, user_id, "suspend")
    refused = await _upload(api, "suspended", _picture())
    await api.patch(
        "/v1/me/preferences", headers=bearer("suspended"), json={"preferred_language": "ar"}
    )
    refused_ar = await _upload(api, "suspended", _picture())
    await api.patch(
        "/v1/me/preferences", headers=bearer("suspended"), json={"preferred_language": "en"}
    )
    me = (await api.get("/v1/me", headers=bearer("suspended"))).json()
    repeated = await _act(api, user_id, "suspend")

    assert suspended.json()["changed"] is True
    assert suspended.json()["account"]["suspended_at"] is not None
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert refused.json()["error"]["code"] == "picture_suspended"
    assert refused.json()["error"]["message"] == PICTURE_SUSPENDED.en
    assert refused_ar.json()["error"]["message"] == PICTURE_SUSPENDED.ar
    assert me["picture_suspended"] is True
    # A suspension removes nothing by itself: the picture shown stays until it is removed.
    assert me["picture"]["id"] == kept
    # Removing their own picture is still the student's.
    assert (await api.delete("/v1/me/picture", headers=bearer("suspended"))).status_code == 200
    assert repeated.json()["changed"] is False

    restored = await _act(api, user_id, "restore")
    again = await _act(api, user_id, "restore")
    uploaded = await _upload(api, "suspended", _picture())

    assert restored.json()["changed"] is True and restored.json()["account"]["suspended_at"] is None
    assert again.json()["changed"] is False
    assert uploaded.status_code == status.HTTP_200_OK
    actions = [act["action"] for act in (await _state(api, user_id)).json()["history"]]
    assert actions == ["restored", "suspended"]
    assert (await api.get("/v1/me", headers=bearer("suspended"))).json()[
        "picture_suspended"
    ] is False


async def test_a_suspended_account_takes_no_picture_from_its_provider(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
) -> None:
    offers = Offers()
    account_pictures.register_provider_picture_ingest(offers)
    subject = f"google-{uuid.uuid4().hex}"
    identity.issue("quiet", subject=subject)
    user_id = uuid.UUID((await api.get("/v1/me", headers=bearer("quiet"))).json()["id"])
    await _act(api, user_id, "suspend")

    identity.issue("quiet", subject=subject, picture_url=GOOGLE)
    await api.get("/v1/me", headers=bearer("quiet"))

    assert offers.calls == []
    # A fetch already on its way when the suspension landed stores nothing.
    async with _database(api_app).session() as session:
        await session.execute(
            update(User)
            .where(User.id == user_id)
            .values(provider_picture_digest=account_pictures.provider_address_digest(GOOGLE))
        )
    assert await _ingester(api_app).ingest(user_id, GOOGLE) is None
    assert memory_bucket.objects == {}


async def test_a_suspension_landing_during_an_upload_stores_nothing(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
) -> None:
    user_id = await signed_in_fresh(api, identity, "mid-suspension")
    await _act(api, user_id, "suspend")

    with pytest.raises(account_pictures.PictureSuspendedError):
        await account_pictures.store(
            _database(api_app),
            api_app.state.storage,
            user_id=user_id,
            source=PictureSource.UPLOAD,
            renditions=account_pictures.render(_picture()),
        )

    assert memory_bucket.objects == {}


# --------------------------------------------------------------- export and deletion ---


async def test_the_record_is_exported_and_goes_with_the_account(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
) -> None:
    user_id = await signed_in_fresh(api, identity, "recorded")
    await _upload(api, "recorded", _picture())
    await _act(api, user_id, "remove")
    await _act(api, user_id, "suspend")

    async with _database(api_app).session() as session:
        archive = await account_export.assemble(session, user_id, ACCOUNT_ROWS)
    rows = {table.name: table.rows for table in archive.tables}
    assert sorted(row["action"] for row in rows["picture_moderations"]) == ["removed", "suspended"]
    assert {row["evidence"] for row in rows["picture_moderations"]} == {ACT["evidence"]}
    assert rows["users"][0]["picture_suspended_at"] is not None

    assert (await api.delete("/v1/me", headers=bearer("recorded"))).status_code == 204

    async with _database(api_app).session() as session:
        left = await session.execute(
            select(PictureModeration).where(PictureModeration.user_id == user_id)
        )
        assert left.scalars().all() == []
        user = await session.get(User, user_id)
        assert user is not None and user.deleted_at is not None
        assert user.picture_suspended_at is None
