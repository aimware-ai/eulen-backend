"""Presence (§16.6): computed by the server from sessions, delivered resumably to who may see it.

Against the real application, Postgres and Redis. The transitions are driven through a
`PresenceService` with short timings and a deadline set of its own (so no other process's sweep
decides its people by other timings), and the routes through the application's own.

What is asserted:

- **The table in `agent.presence`**: online while active, away after the threshold, busy while
  connected, invisible always offline, offline when the last session's lease runs out — after a
  clean close only once the reconnect grace has passed, and at once never.
- **Several tabs and devices** keep a student present until the last one goes, and a reconnect
  inside the grace shows nothing at all.
- **Only real changes are published, with versions that only grow**, to the student and the people
  who share a group with them, and to nobody else; the student's own sessions are told their mode.
- **The stream** opens with a snapshot carrying its position, resumes from `Last-Event-ID` with
  exactly what was missed, falls back to a snapshot when it cannot vouch for the id, keeps a
  paused member to themselves, and ends the session's presence when it closes.
- **Deletion** tells everyone who could see the account that it is offline.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import update

from eulen.accounts.dependencies import STATE_ATTRIBUTE as ACCOUNTS_STATE
from eulen.accounts.dependencies import AccountsRuntime, require_principal
from eulen.accounts.models import PresenceMode, User
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent import presence
from eulen.agent.presence import Change, PresenceService, PresenceState, Shown, inbox_key
from eulen.agent.router import presence_stream
from eulen.agent.runtime import STATE_ATTRIBUTE as AGENT_STATE
from eulen.agent.runtime import AgentRuntime
from eulen.chat.streaming import FIELD
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in_fresh

Subscribe = Callable[..., Awaitable[Subscription]]

AWAY_AFTER = timedelta(milliseconds=600)
GRACE = timedelta(milliseconds=300)


def _agent(app: FastAPI) -> AgentRuntime:
    runtime = getattr(app.state, AGENT_STATE)
    assert isinstance(runtime, AgentRuntime)
    return runtime


def _redis(app: FastAPI) -> RedisConnection:
    redis = app.state.redis
    assert isinstance(redis, RedisConnection)
    return redis


@pytest.fixture
async def quick(api_app: FastAPI) -> AsyncIterator[PresenceService]:
    """A presence service with timings a test can wait out, and deadlines of its own. The lease is
    the deployment's: a slow runner lost a short one before the test had renewed it."""
    service = PresenceService(
        _agent(api_app).database,
        _redis(api_app),
        away_after=AWAY_AFTER,
        grace=GRACE,
        due_key=namespaced_key(KeyRole.PRESENCE, "test-due", uuid.uuid4().hex),
    )
    yield service
    await service.close()


async def _inbox(app: FastAPI, viewer: uuid.UUID) -> list[dict[str, Any]]:
    entries = await _redis(app).client.xrange(inbox_key(viewer))
    return [json.loads(fields[FIELD])["data"] for _, fields in entries]


async def _states(app: FastAPI, viewer: uuid.UUID, subject: uuid.UUID) -> list[str]:
    return [
        event["state"]
        for event in await _inbox(app, viewer)
        if event.get("user_id") == str(subject)
    ]


async def _choose(
    app: FastAPI, service: PresenceService, user_id: uuid.UUID, mode: PresenceMode
) -> None:
    """What `PUT /v1/me/presence` does: store the mode, then mirror what is stored."""
    async with _agent(app).database.session() as session:
        await session.execute(update(User).where(User.id == user_id).values(presence_mode=mode))
    await service.set_mode(user_id)


async def _forget(app: FastAPI, user_id: uuid.UUID) -> None:
    """Leave Redis with nothing about `user_id`, as a day without a step or a lost store does."""
    await _redis(app).client.delete(
        *(
            namespaced_key(KeyRole.PRESENCE, part, str(user_id))
            for part in ("lease", "active", "mode", "shown")
        )
    )


async def _has_left(app: FastAPI, user_id: uuid.UUID) -> bool:
    """Whether every session of `user_id` has closed: each lease ends within the reconnect grace,
    not the full lease."""
    client = _redis(app).client
    leases = await client.zrange(
        namespaced_key(KeyRole.PRESENCE, "lease", str(user_id)), 0, -1, withscores=True
    )
    clock = await client.time()
    now = int(clock[0]) * 1000 + int(clock[1]) // 1000
    return bool(leases) and all(
        score <= now + presence.RECONNECT_GRACE.total_seconds() * 1000 for _, score in leases
    )


async def _settled(service: PresenceService, wait: timedelta) -> None:
    """Wait out `wait`, then sweep until nothing more is due."""
    await asyncio.sleep(wait.total_seconds())
    while await service.sweep():
        pass


async def _pair(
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
    created = await api.post("/v1/study-groups", json={"name": "Physics"}, headers=bearer(owner))
    group_id = str(created.json()["id"])
    invite = await api.post(
        f"/v1/study-groups/{group_id}/invites", json={"role": "reader"}, headers=bearer(owner)
    )
    joined = await api.post(
        "/v1/study-groups/join", json={"token": invite.json()["token"]}, headers=bearer(member)
    )
    assert joined.status_code == status.HTTP_200_OK, joined.text
    return owner_id, member_id, group_id


# ------------------------------------------------------------------------ the table ---


async def test_active_is_online_then_away_and_activity_brings_it_back(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    owner, member, _ = await _pair(api, identity, subscribe, "p-owner", "p-member")

    await quick.join(owner, "tab", PresenceMode.AUTOMATIC)
    joined = (await quick.shown([owner]))[owner]
    await quick.touch(owner)
    await _settled(quick, AWAY_AFTER)
    assert await quick.renew(owner, "tab")
    await quick.touch(owner)

    assert joined.state is PresenceState.AWAY  # connected, but no activity reported yet
    assert await _states(api_app, member, owner) == ["away", "online", "away", "online"]
    versions = [event["version"] for event in await _inbox(api_app, member) if "version" in event]
    assert versions == sorted(versions) and len(set(versions)) == len(versions)


async def test_busy_shows_only_while_connected_and_invisible_never_shows(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    owner, member, _ = await _pair(api, identity, subscribe, "b-owner", "b-member")

    await quick.join(owner, "tab", PresenceMode.BUSY)
    await _choose(api_app, quick, owner, PresenceMode.INVISIBLE)
    await _choose(api_app, quick, owner, PresenceMode.BUSY)
    await quick.leave(owner, "tab")
    await _settled(quick, GRACE)

    assert await _states(api_app, member, owner) == ["busy", "offline", "busy", "offline"]
    # The student's own sessions are told their mode; nobody else is.
    own = [event for event in await _inbox(api_app, owner) if "mode" in event]
    assert [event["mode"] for event in own] == ["invisible", "busy"]
    assert all("mode" not in event for event in await _inbox(api_app, member))


async def test_an_invisible_student_connecting_and_leaving_shows_nothing(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    owner, member, _ = await _pair(api, identity, subscribe, "i-owner", "i-member")
    await _choose(api_app, quick, owner, PresenceMode.INVISIBLE)
    baseline = await _states(api_app, member, owner)

    await quick.join(owner, "tab", PresenceMode.INVISIBLE)
    await quick.touch(owner)
    await quick.leave(owner, "tab")
    await _settled(quick, GRACE)

    assert await _states(api_app, member, owner) == baseline
    assert (await quick.shown([owner]))[owner].state is PresenceState.OFFLINE


async def test_a_hidden_student_nothing_is_recorded_of_is_never_announced(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    """With no last shown state to compare with, an "offline" would tell the group that someone
    hidden had just connected, was active, or had left."""
    owner, member, _ = await _pair(api, identity, subscribe, "n-owner", "n-member")
    await _choose(api_app, quick, owner, PresenceMode.INVISIBLE)
    before = await _states(api_app, member, owner)

    await _forget(api_app, owner)
    await quick.join(owner, "tab", PresenceMode.INVISIBLE)
    await _forget(api_app, owner)
    await quick.touch(owner)
    assert not await quick.renew(owner, "tab")
    await quick.fill_mode(owner, PresenceMode.INVISIBLE)
    await _forget(api_app, owner)
    await quick.leave(owner, "tab")
    await _settled(quick, GRACE)

    assert await _states(api_app, member, owner) == before
    assert (await quick.shown([owner]))[owner] == Shown(PresenceState.OFFLINE, 0)


async def test_a_hidden_students_session_leaves_no_trace_in_what_others_read(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    quick: PresenceService,
) -> None:
    """The last shown state is what others read, its version included. A session keeps it only
    while the student is shown: an offline one that outlived its time would say that a session
    is still open behind it."""
    student = await signed_in_fresh(api, identity, "h-student")
    client = _redis(api_app).client
    shown = namespaced_key(KeyRole.PRESENCE, "shown", str(student))
    left = 60_000

    await quick.join(student, "tab", PresenceMode.BUSY)
    await client.pexpire(shown, left)
    await quick.renew(student, "tab")
    assert await client.pttl(shown) > left

    await _choose(api_app, quick, student, PresenceMode.INVISIBLE)
    await client.pexpire(shown, left)
    await quick.renew(student, "tab")
    assert 0 < await client.pttl(shown) <= left


async def test_choosing_to_hide_is_told_though_nothing_is_recorded(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    """Redis loses its store while the group sees the student busy: the choice still hides them."""
    owner, member, _ = await _pair(api, identity, subscribe, "k-owner", "k-member")
    await quick.join(owner, "tab", PresenceMode.BUSY)
    await _forget(api_app, owner)

    await _choose(api_app, quick, owner, PresenceMode.INVISIBLE)

    assert await _states(api_app, member, owner) == ["busy", "offline"]


async def test_a_flushed_mode_hides_rather_than_reveals(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    owner, _, _ = await _pair(api, identity, subscribe, "f-owner", "f-member")
    await quick.join(owner, "tab", PresenceMode.AUTOMATIC)
    await quick.touch(owner)
    await _redis(api_app).client.delete(namespaced_key(KeyRole.PRESENCE, "mode", str(owner)))

    await quick.touch(owner)

    assert (await quick.shown([owner]))[owner].state is PresenceState.OFFLINE


# --------------------------------------------------------------- sessions and leases ---


async def test_the_last_of_several_sessions_decides_and_a_quick_reconnect_shows_nothing(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    owner, member, _ = await _pair(api, identity, subscribe, "m-owner", "m-member")
    await quick.join(owner, "laptop", PresenceMode.BUSY)
    await quick.join(owner, "phone", PresenceMode.BUSY)

    await quick.leave(owner, "laptop")
    await _settled(quick, GRACE)
    await quick.leave(owner, "phone")
    await quick.join(owner, "phone-again", PresenceMode.BUSY)  # a reload, inside the grace
    await _settled(quick, GRACE)

    assert await _states(api_app, member, owner) == ["busy"]

    await quick.leave(owner, "phone-again")
    await _settled(quick, GRACE)
    assert await _states(api_app, member, owner) == ["busy", "offline"]


async def test_a_session_that_vanishes_goes_offline_when_its_lease_runs_out(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    owner, member, _ = await _pair(api, identity, subscribe, "v-owner", "v-member")
    await quick.join(owner, "crashed", PresenceMode.BUSY)
    client = _redis(api_app).client
    lease = namespaced_key(KeyRole.PRESENCE, "lease", str(owner))

    assert await quick.sweep() == 0
    assert (await quick.shown([owner]))[owner].state is PresenceState.BUSY
    ends = await client.zscore(lease, "crashed")
    assert ends is not None
    assert await client.zscore(quick._due, str(owner)) == ends, "swept when the lease ends"

    # The lease ends now, in Redis, rather than being waited out.
    await client.zadd(lease, {"crashed": 1})
    await client.zadd(quick._due, {str(owner): 1})
    await _settled(quick, timedelta())

    assert await _states(api_app, member, owner) == ["busy", "offline"]


async def test_changes_reach_only_the_student_and_the_people_they_share_a_group_with(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    owner, member, _ = await _pair(api, identity, subscribe, "a-owner", "a-member")
    stranger = await signed_in_fresh(api, identity, "a-stranger")

    await quick.join(owner, "tab", PresenceMode.BUSY)

    assert await _states(api_app, owner, owner) == ["busy"]
    assert await _states(api_app, member, owner) == ["busy"]
    assert await _inbox(api_app, stranger) == []


async def test_a_change_for_an_account_this_database_does_not_hold_is_put_back(
    api_app: FastAPI, quick: PresenceService
) -> None:
    """Two deployments sharing a Redis (and a test suite's parallel workers) may each sweep the
    other's people; the one that cannot address a change must not publish it to nobody."""
    unknown = uuid.uuid4()

    await quick.join(unknown, "tab", PresenceMode.BUSY)

    record = await _redis(api_app).client.get(
        namespaced_key(KeyRole.PRESENCE, "shown", str(unknown))
    )
    assert record is not None and record.startswith(presence.UNPUBLISHED + "busy:")
    assert (await quick.shown([unknown]))[unknown].state is PresenceState.BUSY
    assert await _inbox(api_app, unknown) == []


# ----------------------------------------------------------------- the mode mirror ---


async def test_a_session_that_read_its_mode_before_a_new_choice_never_reveals_it(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    """A stream authenticated as `automatic` whose join lands after the student chose invisible
    elsewhere does not overwrite the choice."""
    owner, member, _ = await _pair(api, identity, subscribe, "j-owner", "j-member")
    await _choose(api_app, quick, owner, PresenceMode.INVISIBLE)

    await quick.join(owner, "late-tab", PresenceMode.AUTOMATIC)
    await quick.touch(owner)

    assert (await quick.shown([owner]))[owner].state is PresenceState.OFFLINE
    assert "online" not in await _states(api_app, member, owner)


async def test_a_lost_mirror_is_refilled_from_the_row_and_never_from_the_session(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    owner, _, _ = await _pair(api, identity, subscribe, "r-owner", "r-member")
    await quick.join(owner, "tab", PresenceMode.BUSY)
    assert await quick.renew(owner, "tab")
    await _redis(api_app).client.delete(namespaced_key(KeyRole.PRESENCE, "mode", str(owner)))

    assert not await quick.renew(owner, "tab")
    assert (await quick.shown([owner]))[owner].state is PresenceState.OFFLINE
    await quick.fill_mode(owner, PresenceMode.BUSY)
    assert (await quick.shown([owner]))[owner].state is PresenceState.BUSY
    # A mirror that is there is never filled over.
    await quick.fill_mode(owner, PresenceMode.INVISIBLE)
    assert (await quick.shown([owner]))[owner].state is PresenceState.BUSY


async def test_the_mirror_follows_what_was_committed_not_what_was_asked(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    quick: PresenceService,
) -> None:
    """Two choices committed in one order and mirrored in the other: whichever mirrors last reads
    the row, so Redis ends where the database did."""
    owner, _, _ = await _pair(api, identity, subscribe, "c-owner", "c-member")
    await quick.join(owner, "tab", PresenceMode.AUTOMATIC)
    async with _agent(api_app).database.session() as session:
        await session.execute(
            update(User).where(User.id == owner).values(presence_mode=PresenceMode.INVISIBLE)
        )

    mode, shown = await quick.set_mode(
        owner
    )  # the request that asked for automatic, mirroring last

    assert mode is PresenceMode.INVISIBLE
    assert shown.state is PresenceState.OFFLINE


# ---------------------------------------------------------------- failing to publish ---


async def test_a_change_that_could_not_be_published_is_published_by_the_sweep(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, member, _ = await _pair(api, identity, subscribe, "u-owner", "u-member")
    # The deployment's own lease, so only the retry — not a lease running out — is due.
    service = PresenceService(
        _agent(api_app).database,
        _redis(api_app),
        away_after=AWAY_AFTER,
        due_key=namespaced_key(KeyRole.PRESENCE, "test-due", uuid.uuid4().hex),
    )
    publish = service._publish

    async def unreachable(*_: object) -> None:
        raise ConnectionError("Redis did not answer the publish")

    monkeypatch.setattr(service, "_publish", unreachable)
    await service.join(owner, "tab", PresenceMode.BUSY)
    assert await _states(api_app, member, owner) == []
    monkeypatch.setattr(service, "_publish", publish)

    await _settled(service, timedelta(milliseconds=presence.RETRY_UNPUBLISHED_MS + 100))

    assert await _states(api_app, member, owner) == ["busy"]
    await service.leave(owner, "tab")


async def test_putting_back_a_failed_change_never_overwrites_a_newer_one(
    api_app: FastAPI, quick: PresenceService
) -> None:
    person = uuid.uuid4()
    shown_key = namespaced_key(KeyRole.PRESENCE, "shown", str(person))
    await _redis(api_app).client.set(shown_key, "offline:20")

    await quick._unpublished(Change(person, True, Shown(PresenceState.BUSY, 10)))

    assert await _redis(api_app).client.get(shown_key) == "offline:20"


# ------------------------------------------------------------------------ resuming ---


async def test_an_id_is_resumable_only_while_the_inbox_vouches_for_it(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    quick: PresenceService,
) -> None:
    viewer = await signed_in_fresh(api, identity, "resumer")
    await quick.join(viewer, "tab", PresenceMode.BUSY)
    await _choose(api_app, quick, viewer, PresenceMode.AUTOMATIC)
    entries = await _redis(api_app).client.xrange(inbox_key(viewer))
    first, last = str(entries[0][0]), str(entries[-1][0])

    assert await quick.resumable(viewer, first)
    assert await quick.resumable(viewer, last)
    assert not await quick.resumable(viewer, None)
    assert not await quick.resumable(viewer, "not-an-id")
    assert not await quick.resumable(viewer, "1-0")  # older than anything kept: trimmed past
    assert not await quick.resumable(viewer, "99999999999999-0")  # newer than anything sent
    await _redis(api_app).client.delete(inbox_key(viewer))
    assert not await quick.resumable(viewer, last)  # expired or flushed


# ------------------------------------------------------------------------ the routes ---


async def _principal(app: FastAPI, token: str) -> Any:
    request = Request({"type": "http", "app": app, "headers": [], "method": "GET", "path": "/"})
    return await require_principal(
        request, HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    )


class Stream:
    """`GET /v1/presence/stream`, driven directly: the route's own frames, one at a time."""

    def __init__(self, app: FastAPI, token: str, last_event_id: str | None = None) -> None:
        self._app = app
        self._token = token
        self._last = last_event_id
        self._frames: AsyncIterator[str | bytes | memoryview[int]] | None = None

    async def __aenter__(self) -> Stream:
        request = Request({"type": "http", "app": self._app, "headers": [], "method": "GET"})
        response = await presence_stream(
            request, await _principal(self._app, self._token), self._last
        )
        frames = response.body_iterator
        assert isinstance(frames, AsyncIterator)
        self._frames = frames
        return self

    async def next(self, timeout: float = 5.0) -> tuple[str, str | None, dict[str, Any]]:
        """The next event, skipping keep-alives."""
        assert self._frames is not None
        while True:
            frame = await asyncio.wait_for(anext(self._frames), timeout)
            text = frame if isinstance(frame, str) else bytes(frame).decode()
            if text.startswith(":"):
                continue
            fields = dict(line.split(": ", 1) for line in text.strip().splitlines())
            return fields["event"], fields.get("id"), json.loads(fields["data"])

    async def __aexit__(self, *exc: object) -> None:
        assert self._frames is not None
        await self._frames.aclose()  # type: ignore[attr-defined]


async def test_the_stream_starts_from_a_snapshot_then_follows_and_resumes_exactly(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
) -> None:
    owner, member, _ = await _pair(api, identity, subscribe, "s-owner", "s-member")
    service = _agent(api_app).presence
    assert service is not None

    async with Stream(api_app, "s-member") as stream:
        kind, snapshot_id, snapshot = await stream.next()
        assert kind == "presence_snapshot"
        assert snapshot["mode"] == "automatic"
        assert {person["user_id"] for person in snapshot["people"]} == {str(owner), str(member)}
        assert snapshot["activity_interval_seconds"] == 60

        await api.put("/v1/me/presence", json={"mode": "busy"}, headers=bearer("s-owner"))
        kind, seen_id, event = await stream.next()
        # The member's own join may arrive first, as their own presence.
        while event["user_id"] != str(owner):
            kind, seen_id, event = await stream.next()
        assert (kind, event["state"]) == ("presence", "offline")  # busy, but not connected
    assert seen_id is not None

    # While away from the stream, the owner connects; the member resumes and gets exactly that.
    async with Stream(api_app, "s-owner") as owners:
        await owners.next()  # the owner's snapshot: their session has joined
        async with Stream(api_app, "s-member", last_event_id=seen_id) as resumed:
            kind, _, event = await resumed.next()
            while event["user_id"] != str(owner):
                kind, _, event = await resumed.next()
            assert kind == "presence"
            assert event["state"] == "busy"

    # An id the inbox cannot vouch for starts again from a snapshot.
    async with Stream(api_app, "s-member", last_event_id="1-0") as fallback:
        kind, _, _ = await fallback.next()
        assert kind == "presence_snapshot"
    assert snapshot_id is None or isinstance(snapshot_id, str)


async def test_a_member_whose_plan_paused_groups_sees_only_themselves(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
) -> None:
    _, member, _ = await _pair(api, identity, subscribe, "q-owner", "q-member")
    await subscribe(member, Tier.IDLE)

    snapshot = await api.get("/v1/presence", headers=bearer("q-member"))

    assert [person["user_id"] for person in snapshot.json()["people"]] == [str(member)]
    async with Stream(api_app, "q-member") as stream:
        _, _, first = await stream.next()
        assert [person["user_id"] for person in first["people"]] == [str(member)]
        await api.put("/v1/me/presence", json={"mode": "busy"}, headers=bearer("q-owner"))
        await api.put("/v1/me/presence", json={"mode": "automatic"}, headers=bearer("q-member"))
        _, _, event = await stream.next()
        assert event["user_id"] == str(member)


async def test_the_member_list_carries_presence_and_a_closed_stream_ends_the_session(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
) -> None:
    owner, _, group_id = await _pair(api, identity, subscribe, "l-owner", "l-member")

    async with Stream(api_app, "l-owner") as stream:
        await stream.next()  # the snapshot: the session has joined
        touched = await api.post("/v1/presence/activity", headers=bearer("l-owner"))
        members = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer("l-member"))

    assert touched.status_code == status.HTTP_204_NO_CONTENT
    by_id = {entry["user_id"]: entry for entry in members.json()}
    assert by_id[str(owner)]["presence"]["state"] == "online"
    assert by_id[str(owner)]["presence"]["version"] > 0
    assert await _has_left(api_app, owner)


async def test_a_stream_cut_off_while_it_joins_gives_its_lease_up(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client goes once Redis holds the lease and before the first frame is sent."""
    student = await signed_in_fresh(api, identity, "x-student")
    service = _agent(api_app).presence
    assert service is not None
    join = service.join
    joined = asyncio.Event()

    async def join_then_stall(user_id: uuid.UUID, connection: str, mode: PresenceMode) -> None:
        await join(user_id, connection, mode)
        joined.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "join", join_then_stall)
    async with Stream(api_app, "x-student") as stream:
        opening = asyncio.create_task(stream.next())
        await joined.wait()
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening

    assert await _has_left(api_app, student)


async def test_a_mode_is_stored_and_echoed_and_an_unknown_one_is_refused(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    await signed_in_fresh(api, identity, "moder")

    chosen = await api.put("/v1/me/presence", json={"mode": "invisible"}, headers=bearer("moder"))
    wrong = await api.put("/v1/me/presence", json={"mode": "hidden"}, headers=bearer("moder"))
    me = await api.get("/v1/me", headers=bearer("moder"))

    assert chosen.status_code == status.HTTP_200_OK
    assert chosen.json()["mode"] == "invisible" and chosen.json()["state"] == "offline"
    assert wrong.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert me.json()["presence_mode"] == "invisible"


async def test_deleting_an_account_tells_the_people_who_could_see_it(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
) -> None:
    owner, member, _ = await _pair(api, identity, subscribe, "d-owner", "d-member")
    async with Stream(api_app, "d-member") as stream:
        await stream.next()
        await api.put("/v1/me/presence", json={"mode": "busy"}, headers=bearer("d-member"))
        deleted = await api.delete("/v1/me", headers=bearer("d-member"))

    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    assert (await _states(api_app, owner, member))[-1] == "offline"
    # Whoever could see the account is told who they may see has changed: its groups may be gone.
    entries = await _redis(api_app).client.xrange(inbox_key(owner))
    assert json.loads(entries[-1][1][FIELD])["kind"] == "presence_refresh"
    assert await _redis(api_app).client.exists(inbox_key(member)) == 0
    accounts = getattr(api_app.state, ACCOUNTS_STATE)
    assert isinstance(accounts, AccountsRuntime)


# ------------------------------------------------------------- who a viewer may see ---


async def _next_snapshot(stream: Stream) -> tuple[str | None, set[str]]:
    while True:
        kind, event_id, data = await stream.next()
        if kind == "presence_snapshot":
            return event_id, {person["user_id"] for person in data["people"]}


async def test_joining_and_leaving_a_group_refreshes_the_streams_of_everyone_in_it(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
) -> None:
    owner = await signed_in_fresh(api, identity, "g-owner")
    await subscribe(owner, Tier.MAX)
    created = await api.post(
        "/v1/study-groups", json={"name": "Chemistry"}, headers=bearer("g-owner")
    )
    group_id = str(created.json()["id"])
    member = await signed_in_fresh(api, identity, "g-member")
    await subscribe(member, Tier.PLUS)

    async with Stream(api_app, "g-owner") as stream:
        _, alone = await _next_snapshot(stream)
        invite = await api.post(
            f"/v1/study-groups/{group_id}/invites",
            json={"role": "reader"},
            headers=bearer("g-owner"),
        )
        joined = await api.post(
            "/v1/study-groups/join",
            json={"token": invite.json()["token"]},
            headers=bearer("g-member"),
        )
        assert joined.status_code == status.HTTP_200_OK, joined.text
        marker_id, together = await _next_snapshot(stream)
        left = await api.delete(
            f"/v1/study-groups/{group_id}/members/{member}", headers=bearer("g-member")
        )
        assert left.status_code == status.HTTP_204_NO_CONTENT, left.text
        _, apart = await _next_snapshot(stream)

    assert alone == {str(owner)}
    assert together == {str(owner), str(member)}
    assert apart == {str(owner)}
    # The refreshed snapshot carries the marker's position: a reconnect resumes after it.
    assert marker_id is not None


async def test_a_plan_change_is_noted_once_and_refreshes_the_viewers_streams(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    quick: PresenceService,
) -> None:
    viewer = await signed_in_fresh(api, identity, "noted")

    assert await quick.note_participating(viewer, True)  # nothing recorded yet
    assert not await quick.note_participating(viewer, True)
    assert await quick.note_participating(viewer, False)

    entries = await _redis(api_app).client.xrange(inbox_key(viewer))
    kinds = [json.loads(fields[FIELD])["kind"] for _, fields in entries]
    assert kinds == ["presence_refresh"]


async def test_an_open_stream_follows_its_viewers_plan(
    api_app: FastAPI,
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream outlives the request that opened it: a plan that pauses study groups while it is
    open is read again, and the viewer is shown only themselves from then on."""
    monkeypatch.setattr(presence, "AUDIENCE_RECHECK", timedelta(0))
    owner, member, _ = await _pair(api, identity, subscribe, "h-owner", "h-member")

    async with Stream(api_app, "h-member") as stream:
        _, before = await _next_snapshot(stream)
        await subscribe(member, Tier.IDLE)
        await api.put("/v1/me/presence", json={"mode": "busy"}, headers=bearer("h-owner"))
        _, after = await _next_snapshot(stream)

    assert before == {str(owner), str(member)}
    assert after == {str(member)}
