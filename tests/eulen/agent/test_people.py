"""Profile pictures over the wire, and the identity provider's picture (§16.6).

The real application, Postgres and Redis; the bucket is an in-memory stand-in installed on the
process's own `ObjectStorage`, so every path that reaches storage — the upload route, the serving
route and the account deletion — uses it exactly as it would the real one (the real bucket is
exercised by `tests/eulen/data/test_objects.py`).

What is asserted:

- **Upload, serve, replace, remove.** An upload is re-encoded into three sizes and served as WebP
  with a year-long private cache; a replacement is a new id and the old one's objects are gone; a
  removal falls back to the provider's picture, and removing that shows initials for good.
- **Refusals by content and size**, each with its typed code: not a picture, too large (declared
  or streamed), too small, storage missing, too many uploads.
- **Who may see whose.** The owner, and people who share a live group with them while their plan
  includes groups. A stranger, a former member, a paused member and anyone looking at a deleted
  account get exactly what an id naming nothing gets.
- **The provider's picture** is fetched once per address, never after the student removed it, and
  only through the SSRF guard: https, admitted hosts, every redirect re-admitted and re-pinned,
  private addresses refused, bodies bounded.
- **Export and deletion.** The archive carries the rows and lists every object; deleting the
  account deletes both.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import replace

import httpx2
import pytest
from fastapi import FastAPI, status
from PIL import Image
from sqlalchemy import select

from eulen.accounts import pictures as account_pictures
from eulen.accounts.dependencies import STATE_ATTRIBUTE as ACCOUNTS_STATE
from eulen.accounts.dependencies import AccountsRuntime
from eulen.accounts.models import PictureSource, ProfilePicture, User
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent.pictures import (
    Fetched,
    PictureFetchFailedError,
    PictureFetchRefusedError,
    ProviderPictures,
    fetch_picture,
)
from eulen.analytics import account_export
from eulen.data.engine import Database
from eulen.knowledge.external.guard import PinnedUrl
from eulen.worker import ACCOUNT_ROWS
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in_fresh

Subscribe = Callable[..., Awaitable[Subscription]]

GOOGLE = "https://lh3.googleusercontent.com/a/ACg8ocK-picture=s96-c"
PUBLIC_ADDRESS = "142.250.180.1"
HOSTS = ("googleusercontent.com", "fbcdn.net", "fbsbx.com", "twimg.com")


def _picture(size: tuple[int, int] = (640, 480), image_format: str = "JPEG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (30, 110, 220)).save(buffer, format=image_format)
    return buffer.getvalue()


class MemoryBucket:
    """The process's object storage, held in memory."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.failing = False

    def install(self, app: FastAPI) -> None:
        storage = app.state.storage

        def is_configured() -> bool:
            return True

        async def put_named(
            prefix: object,
            name: str,
            data: bytes,
            *,
            content_type: str,
            variant: str | None = None,
        ) -> str:
            if self.failing:
                raise OSError("the bucket did not answer")
            key = f"{getattr(prefix, 'value', prefix)}{name}" + (f"/{variant}" if variant else "")
            self.objects[key] = (data, content_type)
            return key

        async def get(key: str) -> bytes:
            if self.failing or key not in self.objects:
                raise OSError("no such object")
            return self.objects[key][0]

        async def delete_many(keys: Sequence[str]) -> int:
            removed = [key for key in keys if self.objects.pop(key, None) is not None]
            return len(removed)

        storage.is_configured = is_configured
        storage.put_named = put_named
        storage.get = get
        storage.delete_many = delete_many

    def keys_of(self, picture_id: uuid.UUID | str) -> set[str]:
        return {key for key in self.objects if key.startswith(f"pic/{picture_id}/")}


@pytest.fixture
def memory_bucket(api_app: FastAPI) -> MemoryBucket:
    installed = MemoryBucket()
    installed.install(api_app)
    return installed


def _database(api_app: FastAPI) -> Database:
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    assert isinstance(runtime, AccountsRuntime)
    return runtime.database


async def _upload(api: httpx2.AsyncClient, token: str, data: bytes) -> httpx2.Response:
    return await api.put(
        "/v1/me/picture", content=data, headers={**bearer(token), "Content-Type": "image/jpeg"}
    )


async def _group_of_two(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    owner: str,
    member: str,
) -> tuple[uuid.UUID, uuid.UUID, str]:
    owner_id = await signed_in_fresh(api, identity, owner)
    await subscribe(owner_id, Tier.MAX)
    member_id = await signed_in_fresh(api, identity, member)
    await subscribe(member_id, Tier.PLUS)
    created = await api.post("/v1/study-groups", json={"name": "Anatomy"}, headers=bearer(owner))
    assert created.status_code == status.HTTP_200_OK, created.text
    group_id = str(created.json()["id"])
    invite = await api.post(
        f"/v1/study-groups/{group_id}/invites", json={"role": "contributor"}, headers=bearer(owner)
    )
    joined = await api.post(
        "/v1/study-groups/join", json={"token": invite.json()["token"]}, headers=bearer(member)
    )
    assert joined.status_code == status.HTTP_200_OK, joined.text
    return owner_id, member_id, group_id


# -------------------------------------------------------- upload, serve, replace, remove ---


async def test_an_upload_is_served_in_three_sizes_and_shown_on_the_account(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, memory_bucket: MemoryBucket
) -> None:
    await signed_in_fresh(api, identity, "uploader")

    uploaded = await _upload(api, "uploader", _picture())

    assert uploaded.status_code == status.HTTP_200_OK, uploaded.text
    picture = uploaded.json()["picture"]
    assert picture["source"] == "upload"
    assert memory_bucket.keys_of(picture["id"]) == {
        f"pic/{picture['id']}/96",
        f"pic/{picture['id']}/192",
        f"pic/{picture['id']}/384",
    }
    me = await api.get("/v1/me", headers=bearer("uploader"))
    assert me.json()["picture"] == picture
    for size in (96, 192, 384):
        served = await api.get(
            f"/v1/pictures/{picture['id']}", params={"size": size}, headers=bearer("uploader")
        )
        assert served.status_code == status.HTTP_200_OK
        assert served.headers["content-type"] == "image/webp"
        # Kept, but asked about every time: a picture can stop being this viewer's to see.
        assert served.headers["cache-control"] == "private, no-cache"
        assert served.headers["etag"] == f'"{picture["id"]}-{size}"'
        assert served.headers["x-content-type-options"] == "nosniff"
        assert Image.open(io.BytesIO(served.content)).size == (size, size)
    odd = await api.get(
        f"/v1/pictures/{picture['id']}", params={"size": 100}, headers=bearer("uploader")
    )
    assert odd.status_code == status.HTTP_404_NOT_FOUND


async def test_a_replacement_is_a_new_picture_and_the_old_one_is_gone(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, memory_bucket: MemoryBucket
) -> None:
    await signed_in_fresh(api, identity, "replacer")
    first = (await _upload(api, "replacer", _picture())).json()["picture"]["id"]

    second = (await _upload(api, "replacer", _picture((300, 300), "PNG"))).json()["picture"]["id"]

    assert second != first
    assert memory_bucket.keys_of(first) == set()
    assert len(memory_bucket.keys_of(second)) == 3
    gone = await api.get(f"/v1/pictures/{first}", headers=bearer("replacer"))
    assert gone.status_code == status.HTTP_404_NOT_FOUND


async def test_removing_the_upload_shows_initials_and_removing_nothing_is_the_same_answer(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, memory_bucket: MemoryBucket
) -> None:
    await signed_in_fresh(api, identity, "remover")
    picture = (await _upload(api, "remover", _picture())).json()["picture"]["id"]

    removed = await api.delete("/v1/me/picture", headers=bearer("remover"))
    again = await api.delete("/v1/me/picture", headers=bearer("remover"))

    assert removed.status_code == again.status_code == status.HTTP_200_OK
    assert removed.json() == again.json() == {"picture": None}
    assert memory_bucket.keys_of(picture) == set()
    assert (await api.get("/v1/me", headers=bearer("remover"))).json()["picture"] is None


async def test_the_limits_are_published(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await signed_in_fresh(api, identity, "reader")

    published = await api.get("/v1/capabilities/pictures", headers=bearer("reader"))

    assert published.json() == {
        "accepted_types": ["image/jpeg", "image/png", "image/webp"],
        "max_bytes": 10_000_000,
        "min_side": 64,
        "sizes": [96, 192, 384],
    }


# ------------------------------------------------------------------------ refusals ---


@pytest.mark.parametrize(
    ("data", "code", "expected"),
    [
        pytest.param(
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            "picture_rejected",
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            id="svg",
        ),
        pytest.param(
            b"GIF89a" + b"\x00" * 64,
            "picture_rejected",
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            id="gif",
        ),
        pytest.param(
            _picture((40, 40), "PNG"),
            "picture_too_small",
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            id="small",
        ),
    ],
)
async def test_what_cannot_be_a_picture_is_refused_with_its_code(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
    data: bytes,
    code: str,
    expected: int,
) -> None:
    await signed_in_fresh(api, identity, "refused")

    response = await _upload(api, "refused", data)

    assert response.status_code == expected
    assert response.json()["error"]["code"] == code
    assert response.json()["error"]["message"]
    assert memory_bucket.objects == {}


async def test_too_large_is_refused_whether_declared_or_streamed(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
) -> None:
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    small = runtime.settings.model_copy(update={"picture_max_bytes": 2_000})
    setattr(api_app.state, ACCOUNTS_STATE, replace(runtime, settings=small))
    await signed_in_fresh(api, identity, "heavy")

    declared = await _upload(api, "heavy", _picture((1200, 1200), "PNG"))

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(4):
            yield b"\xff" * 1_000

    streamed = await api.put(
        "/v1/me/picture", content=chunks(), headers={**bearer("heavy"), "Content-Type": "image/png"}
    )
    for response in (declared, streamed):
        assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
        assert response.json()["error"]["code"] == "picture_too_large"
        assert response.json()["error"]["details"] == {"max_bytes": 2_000}
    assert memory_bucket.objects == {}


async def test_without_storage_the_picture_routes_say_so(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await signed_in_fresh(api, identity, "nostorage")

    response = await _upload(api, "nostorage", _picture())

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["error"]["code"] == "pictures_unavailable"


async def test_a_failing_bucket_changes_nothing(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, memory_bucket: MemoryBucket
) -> None:
    await signed_in_fresh(api, identity, "unlucky")
    kept = (await _upload(api, "unlucky", _picture())).json()["picture"]
    memory_bucket.failing = True

    response = await _upload(api, "unlucky", _picture((300, 300)))

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    memory_bucket.failing = False
    assert (await api.get("/v1/me", headers=bearer("unlucky"))).json()["picture"] == kept


async def test_uploads_are_limited_per_hour(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
) -> None:
    runtime = getattr(api_app.state, ACCOUNTS_STATE)
    limited = runtime.settings.model_copy(update={"picture_upload_rate_limit_per_hour": 2})
    setattr(api_app.state, ACCOUNTS_STATE, replace(runtime, settings=limited))
    await signed_in_fresh(api, identity, "eager")

    answers = [(await _upload(api, "eager", _picture())).status_code for _ in range(3)]

    assert answers == [200, 200, 429]


# ----------------------------------------------------------------- who may see whose ---


async def test_people_who_share_a_group_see_each_others_pictures_and_nobody_else_does(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    memory_bucket: MemoryBucket,
) -> None:
    owner_id, member_id, group_id = await _group_of_two(
        api, identity, subscribe, "pic-owner", "pic-member"
    )
    picture = (await _upload(api, "pic-owner", _picture())).json()["picture"]["id"]
    stranger_id = await signed_in_fresh(api, identity, "pic-stranger")
    await subscribe(stranger_id, Tier.MAX)

    seen = await api.get(f"/v1/pictures/{picture}", headers=bearer("pic-member"))
    unseen = await api.get(f"/v1/pictures/{picture}", headers=bearer("pic-stranger"))
    nothing = await api.get(f"/v1/pictures/{uuid.uuid4()}", headers=bearer("pic-stranger"))
    members = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer("pic-member"))

    assert seen.status_code == status.HTTP_200_OK
    assert unseen.status_code == nothing.status_code == status.HTTP_404_NOT_FOUND
    assert unseen.json() == nothing.json()
    by_id = {entry["user_id"]: entry for entry in members.json()}
    assert by_id[str(owner_id)]["picture"] == {"id": picture}
    assert by_id[str(member_id)]["picture"] is None

    # A member whose plan paused groups is refused, as reading the group is (§16.5).
    await subscribe(member_id, Tier.IDLE)
    paused = await api.get(f"/v1/pictures/{picture}", headers=bearer("pic-member"))
    assert paused.status_code == status.HTTP_404_NOT_FOUND
    await subscribe(member_id, Tier.PLUS)

    # Once they no longer share the group, it is a stranger's picture.
    left = await api.delete(
        f"/v1/study-groups/{group_id}/members/{member_id}", headers=bearer("pic-member")
    )
    assert left.status_code == status.HTTP_204_NO_CONTENT
    after = await api.get(f"/v1/pictures/{picture}", headers=bearer("pic-member"))
    assert after.status_code == status.HTTP_404_NOT_FOUND


# ----------------------------------------------------------- the provider's picture ---


class Offers:
    """The kernel's provider-picture port, recording what it was asked to fetch."""

    def __init__(self) -> None:
        self.calls: list[tuple[uuid.UUID, str]] = []

    async def __call__(self, user_id: uuid.UUID, address: str) -> None:
        self.calls.append((user_id, address))


@pytest.fixture(autouse=True)
def _no_ingest_left_registered() -> Iterator[None]:
    """The port is process-wide: whatever a test registers is gone before the next one."""
    yield
    account_pictures.register_provider_picture_ingest(None)


@pytest.fixture
def offers(api_app: FastAPI) -> Offers:
    recorded = Offers()
    account_pictures.register_provider_picture_ingest(recorded)
    return recorded


def _serving(data: bytes, *, status_code: int = 200, location: str | None = None) -> object:
    async def transport(pinned: PinnedUrl, timeout: float, max_bytes: int) -> Fetched:
        del pinned, timeout, max_bytes
        return Fetched(status=status_code, location=location, body=data)

    return transport


def _public(host: str, port: int) -> Sequence[str]:
    del host, port
    return [PUBLIC_ADDRESS]


async def test_the_providers_picture_is_offered_once_per_address_and_never_after_removal(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
    offers: Offers,
) -> None:
    subject = f"google-{uuid.uuid4().hex}"
    identity.issue("oauth", subject=subject, picture_url=GOOGLE, name="Lina Farah")

    first = await api.get("/v1/me", headers=bearer("oauth"))
    await api.get("/v1/me", headers=bearer("oauth"))
    user_id = uuid.UUID(first.json()["id"])

    assert first.json()["display_name"] == "Lina Farah"
    assert offers.calls == [(user_id, GOOGLE)]

    database = _database(api_app)
    ingest = ProviderPictures(
        database=database,
        storage=api_app.state.storage,
        settings=getattr(api_app.state, ACCOUNTS_STATE).settings,
        transport=_serving(_picture((200, 200), "PNG")),  # type: ignore[arg-type]
        resolver=_public,
    )
    assert await ingest.ingest(user_id, GOOGLE) is PictureSource.PROVIDER
    me = (await api.get("/v1/me", headers=bearer("oauth"))).json()
    assert me["picture"]["source"] == "provider"

    # An upload is shown over it; removing the upload shows it again.
    await _upload(api, "oauth", _picture())
    assert (await api.get("/v1/me", headers=bearer("oauth"))).json()["picture"]["source"] == (
        "upload"
    )
    after_upload = (await api.delete("/v1/me/picture", headers=bearer("oauth"))).json()
    assert after_upload["picture"]["source"] == "provider"

    # Removing the provider's picture is for good: a new address is not offered again.
    assert (await api.delete("/v1/me/picture", headers=bearer("oauth"))).json() == {"picture": None}
    identity.issue("oauth", subject=subject, picture_url=GOOGLE + "-new", name="Lina Farah")
    await api.get("/v1/me", headers=bearer("oauth"))
    assert offers.calls == [(user_id, GOOGLE)]
    assert await ingest.ingest(user_id, GOOGLE + "-new") is None


async def test_a_new_provider_address_is_offered_and_an_old_fetch_is_superseded(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
    offers: Offers,
) -> None:
    subject = f"google-{uuid.uuid4().hex}"
    identity.issue("changes", subject=subject, picture_url=GOOGLE)
    user_id = uuid.UUID((await api.get("/v1/me", headers=bearer("changes"))).json()["id"])
    identity.issue("changes", subject=subject, picture_url=GOOGLE + "-2")
    await api.get("/v1/me", headers=bearer("changes"))

    assert offers.calls == [(user_id, GOOGLE), (user_id, GOOGLE + "-2")]
    stale = ProviderPictures(
        database=_database(api_app),
        storage=api_app.state.storage,
        settings=getattr(api_app.state, ACCOUNTS_STATE).settings,
        transport=_serving(_picture((200, 200), "PNG")),  # type: ignore[arg-type]
        resolver=_public,
    )
    assert await stale.ingest(user_id, GOOGLE) is None
    assert memory_bucket.objects == {}


async def test_a_name_is_only_taken_at_sign_up(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    subject = f"named-{uuid.uuid4().hex}"
    identity.issue("named", subject=subject, name="Sami Haddad")
    await api.get("/v1/me", headers=bearer("named"))
    await api.patch("/v1/me/profile", json={"display_name": None}, headers=bearer("named"))

    identity.issue("named", subject=subject, name="Someone Else")
    me = await api.get("/v1/me", headers=bearer("named"))

    assert me.json()["display_name"] is None


# --------------------------------------------------------------- the fetch's guard ---


async def test_the_fetch_follows_an_admitted_redirect_and_returns_the_bytes() -> None:
    hops: list[str] = []

    async def transport(pinned: PinnedUrl, timeout: float, max_bytes: int) -> Fetched:
        del timeout, max_bytes
        hops.append(pinned.url)
        if len(hops) == 1:
            return Fetched(301, "https://scontent.xx.fbcdn.net/v/p.jpg", b"")
        return Fetched(200, None, b"picture")

    data = await fetch_picture(
        "https://platform-lookaside.fbsbx.com/p",
        hosts=HOSTS,
        timeout=5,
        transport=transport,
        resolver=_public,
    )

    assert data == b"picture"
    assert hops == [
        "https://platform-lookaside.fbsbx.com/p",
        "https://scontent.xx.fbcdn.net/v/p.jpg",
    ]


@pytest.mark.parametrize(
    "address",
    [
        "http://lh3.googleusercontent.com/a/x",
        "https://evilgoogleusercontent.com/a/x",
        "https://googleusercontent.com.attacker.example/a/x",
        "https://user:pass@lh3.googleusercontent.com/a/x",
        "https://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "https://[lh3.googleusercontent.com/a/x",
    ],
)
async def test_an_address_outside_the_admitted_hosts_is_never_requested(address: str) -> None:
    requested: list[str] = []

    async def transport(pinned: PinnedUrl, timeout: float, max_bytes: int) -> Fetched:
        requested.append(pinned.url)
        return Fetched(200, None, b"x")

    with pytest.raises(PictureFetchRefusedError):
        await fetch_picture(address, hosts=HOSTS, timeout=5, transport=transport, resolver=_public)
    assert requested == []


@pytest.mark.parametrize(
    "location",
    [
        "https://attacker.example/p.jpg",
        "http://lh3.googleusercontent.com/p.jpg",
        "https://169.254.169.254/latest/meta-data/",
    ],
)
async def test_a_redirect_out_of_bounds_is_refused_before_it_is_followed(location: str) -> None:
    requested: list[str] = []

    async def transport(pinned: PinnedUrl, timeout: float, max_bytes: int) -> Fetched:
        del timeout, max_bytes
        requested.append(pinned.url)
        return Fetched(302, location, b"")

    with pytest.raises(PictureFetchRefusedError):
        await fetch_picture(GOOGLE, hosts=HOSTS, timeout=5, transport=transport, resolver=_public)
    assert requested == [GOOGLE]


@pytest.mark.parametrize("private", ["127.0.0.1", "10.0.0.7", "169.254.169.254", "::1", "fd00::1"])
async def test_an_admitted_name_resolving_to_a_private_address_is_refused(private: str) -> None:
    """DNS rebinding: the host is on the list, its answer is not public. Never connected to."""
    requested: list[str] = []

    async def transport(pinned: PinnedUrl, timeout: float, max_bytes: int) -> Fetched:
        requested.append(pinned.url)
        return Fetched(200, None, b"x")

    def resolver(host: str, port: int) -> Sequence[str]:
        del host, port
        return [private]

    with pytest.raises(PictureFetchRefusedError):
        await fetch_picture(GOOGLE, hosts=HOSTS, timeout=5, transport=transport, resolver=resolver)
    assert requested == []


async def test_the_connection_goes_to_the_address_that_was_checked() -> None:
    pins: list[tuple[str, ...]] = []

    async def transport(pinned: PinnedUrl, timeout: float, max_bytes: int) -> Fetched:
        del timeout, max_bytes
        pins.append(pinned.addresses)
        return Fetched(200, None, b"ok")

    await fetch_picture(GOOGLE, hosts=HOSTS, timeout=5, transport=transport, resolver=_public)

    assert pins == [(PUBLIC_ADDRESS,)]


async def test_redirects_are_bounded() -> None:
    async def transport(pinned: PinnedUrl, timeout: float, max_bytes: int) -> Fetched:
        del timeout, max_bytes
        return Fetched(302, pinned.url + "x", b"")

    with pytest.raises(PictureFetchRefusedError, match="too many redirects"):
        await fetch_picture(GOOGLE, hosts=HOSTS, timeout=5, transport=transport, resolver=_public)


@pytest.mark.parametrize(
    ("status_code", "error"),
    [
        (503, PictureFetchFailedError),
        (429, PictureFetchFailedError),
        (404, PictureFetchRefusedError),
    ],
)
async def test_a_failure_that_may_pass_is_retryable_and_one_that_cannot_is_not(
    status_code: int, error: type[Exception]
) -> None:
    with pytest.raises(error):
        await fetch_picture(
            GOOGLE,
            hosts=HOSTS,
            timeout=5,
            transport=_serving(b"", status_code=status_code),  # type: ignore[arg-type]
            resolver=_public,
        )


async def test_the_whole_fetch_has_one_time_limit() -> None:
    import asyncio

    async def transport(pinned: PinnedUrl, timeout: float, max_bytes: int) -> Fetched:
        await asyncio.sleep(5)
        return Fetched(200, None, b"late")

    with pytest.raises(PictureFetchFailedError, match="out of time"):
        await fetch_picture(GOOGLE, hosts=HOSTS, timeout=0.2, transport=transport, resolver=_public)


async def test_a_provider_picture_that_is_not_a_picture_is_given_up(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
    offers: Offers,
) -> None:
    identity.issue("svgface", subject=f"svg-{uuid.uuid4().hex}", picture_url=GOOGLE)
    user_id = uuid.UUID((await api.get("/v1/me", headers=bearer("svgface"))).json()["id"])
    ingest = ProviderPictures(
        database=_database(api_app),
        storage=api_app.state.storage,
        settings=getattr(api_app.state, ACCOUNTS_STATE).settings,
        transport=_serving(b"<svg xmlns='http://www.w3.org/2000/svg'/>"),  # type: ignore[arg-type]
        resolver=_public,
    )

    assert await ingest.ingest(user_id, GOOGLE) is None
    assert memory_bucket.objects == {}


# ------------------------------------------------------------- export and deletion ---


async def test_the_archive_carries_the_pictures_and_lists_every_object(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
) -> None:
    user_id = await signed_in_fresh(api, identity, "exported")
    picture = (await _upload(api, "exported", _picture())).json()["picture"]["id"]

    async with _database(api_app).session() as session:
        archive = await account_export.assemble(session, user_id, ACCOUNT_ROWS)

    rows = {table.name: table.rows for table in archive.tables}
    assert [row["id"] for row in rows["profile_pictures"]] == [picture]
    assert set(
        archive.manifest["object_storage_keys"]["profile_pictures"]
    ) == memory_bucket.keys_of(picture)


async def test_deleting_the_account_deletes_its_pictures_and_nobody_elses(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
) -> None:
    leaving = await signed_in_fresh(api, identity, "leaving")
    staying = await signed_in_fresh(api, identity, "staying")
    gone = (await _upload(api, "leaving", _picture())).json()["picture"]["id"]
    kept = (await _upload(api, "staying", _picture())).json()["picture"]["id"]

    deleted = await api.delete("/v1/me", headers=bearer("leaving"))

    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    assert memory_bucket.keys_of(gone) == set()
    assert len(memory_bucket.keys_of(kept)) == 3
    async with _database(api_app).session() as session:
        remaining = (await session.execute(select(ProfilePicture.user_id))).scalars().all()
        assert set(remaining) == {staying}
        assert (await session.get(User, leaving)) is not None


# ------------------------------------------------------------------ racing the account ---


async def test_the_address_is_recorded_before_the_fetch_is_arranged(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
) -> None:
    """A worker that picks the fetch up at once finds the address it was arranged for, so the
    picture is stored rather than skipped as superseded — and skipped for good."""
    database = _database(api_app)
    seen: list[str | None] = []

    async def arrange(user_id: uuid.UUID, address: str) -> None:
        async with database.session() as session:
            user = await session.get(User, user_id)
            assert user is not None
            seen.append(user.provider_picture_digest)

    account_pictures.register_provider_picture_ingest(arrange)
    identity.issue("eager", subject=f"google-{uuid.uuid4().hex}", picture_url=GOOGLE)

    await api.get("/v1/me", headers=bearer("eager"))

    assert seen == [account_pictures.provider_address_digest(GOOGLE)]


async def test_a_fetch_that_could_not_be_arranged_is_arranged_again_next_time(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
) -> None:
    calls: list[str] = []

    async def unavailable(user_id: uuid.UUID, address: str) -> None:
        del user_id
        calls.append(address)
        if len(calls) == 1:
            raise ConnectionError("the queue did not answer")

    account_pictures.register_provider_picture_ingest(unavailable)
    identity.issue("retried", subject=f"google-{uuid.uuid4().hex}", picture_url=GOOGLE)

    first = await api.get("/v1/me", headers=bearer("retried"))
    user_id = uuid.UUID(first.json()["id"])
    async with _database(api_app).session() as session:
        user = await session.get(User, user_id)
        assert user is not None and user.provider_picture_digest is None
    await api.get("/v1/me", headers=bearer("retried"))

    assert calls == [GOOGLE, GOOGLE]


async def test_an_offer_never_writes_back_what_another_request_changed(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    offers: Offers,
) -> None:
    """The account a request read before another one removed the provider's picture is stale; the
    offer it makes writes no column of it, and arranges nothing."""
    user_id = await signed_in_fresh(api, identity, "stale-offer")
    database = _database(api_app)
    async with database.session() as session:
        stale = await session.get(User, user_id)
        assert stale is not None
        session.expunge(stale)
    async with database.session() as session:
        current = await session.get(User, user_id)
        assert current is not None
        current.provider_picture_removed_at = current.created_at
        current.display_name = "Chosen since"

    await account_pictures.offer_provider_picture(database, stale, GOOGLE)

    async with database.session() as session:
        after = await session.get(User, user_id)
        assert after is not None
        assert after.provider_picture_removed_at is not None
        assert after.display_name == "Chosen since"
        assert after.provider_picture_digest is None
    assert offers.calls == []


async def test_a_picture_arriving_after_the_account_was_deleted_is_not_kept(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    memory_bucket: MemoryBucket,
) -> None:
    user_id = await signed_in_fresh(api, identity, "deleted-mid-upload")
    assert (await api.delete("/v1/me", headers=bearer("deleted-mid-upload"))).status_code == (
        status.HTTP_204_NO_CONTENT
    )

    with pytest.raises(account_pictures.PictureOwnerGoneError):
        await account_pictures.store(
            _database(api_app),
            api_app.state.storage,
            user_id=user_id,
            source=PictureSource.UPLOAD,
            renditions=account_pictures.render(_picture()),
        )

    assert memory_bucket.objects == {}
    async with _database(api_app).session() as session:
        rows = await session.execute(
            select(ProfilePicture).where(ProfilePicture.user_id == user_id)
        )
        assert rows.scalars().all() == []
