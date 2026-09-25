"""Study groups over the wire (§16.5, §32.55).

The founder decisions are the assertions: **Escape creates; Mach and Escape join, by a
single-use expiring invite; Idle is excluded**; ownership never transfers; the owner alone
moderates. An invite is a secret returned once and stored only as its hash, and every way a
token can be wrong is refused identically so a prober learns nothing (§21.2).

**What this module deliberately does not test is a shared thread** — `Thread.shared_thread_id`
and `chat.service.thread_for_participant` exist, but no route yet shares a thread into a
group. That is recorded as an open item (`EULEN_BACKEND_IMPLEMENTATION_PLAN.md` §14) rather
than exercised here; the resolver's own rules are tested directly in
`test_study_groups.py`.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from fastapi import status
from sqlalchemy import select

from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent.models import GroupRole, StudyGroupInvite
from eulen.agent.runtime import AgentRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in

Subscribe = Callable[..., Awaitable[Subscription]]

OWNER = "group-owner"
JOINER = "group-joiner"


async def _on(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    token: str,
    tier: Tier,
) -> uuid.UUID:
    user_id = await signed_in(api, identity, token)
    if tier is not Tier.IDLE:
        await subscribe(user_id, tier)
    return user_id


async def _group(api: httpx2.AsyncClient) -> str:
    created = await api.post(
        "/v1/study-groups", json={"name": "Organic chemistry"}, headers=bearer(OWNER)
    )
    assert created.status_code == status.HTTP_200_OK, created.text
    return str(created.json()["id"])


async def _invite(api: httpx2.AsyncClient, group_id: str, role: str = "contributor") -> str:
    response = await api.post(
        f"/v1/study-groups/{group_id}/invites", json={"role": role}, headers=bearer(OWNER)
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return str(response.json()["token"])


async def _join(api: httpx2.AsyncClient, token: str, who: str = JOINER) -> httpx2.Response:
    return await api.post("/v1/study-groups/join", json={"token": token}, headers=bearer(who))


# ----------------------------------------------------------------------- creating ---


async def test_an_escape_student_creates_a_group_and_owns_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)

    group_id = await _group(api)
    members = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer(OWNER))

    assert members.status_code == status.HTTP_200_OK
    assert members.json() == [{"user_id": str(owner_id), "role": GroupRole.OWNER.value}]


@pytest.mark.parametrize("tier", [Tier.IDLE, Tier.MACH])
async def test_only_escape_creates_a_group(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    tier: Tier,
) -> None:
    await _on(api, identity, subscribe, OWNER, tier)

    response = await api.post("/v1/study-groups", json={"name": "Mine"}, headers=bearer(OWNER))

    assert response.status_code == status.HTTP_403_FORBIDDEN


# ------------------------------------------------------------------------- joining ---


@pytest.mark.parametrize("tier", [Tier.MACH, Tier.ESCAPE])
async def test_mach_and_escape_join_by_invite(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    tier: Tier,
) -> None:
    """The regression for Mach: redemption was gated on the *create* flag, which is Escape
    only, so every Mach student the founder decision admits was refused."""
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    group_id = await _group(api)
    token = await _invite(api, group_id, role=GroupRole.READER.value)
    joiner_id = await _on(api, identity, subscribe, JOINER, tier)

    joined = await _join(api, token)

    assert joined.status_code == status.HTTP_200_OK, joined.text
    assert joined.json() == {"user_id": str(joiner_id), "role": GroupRole.READER.value}
    members = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer(JOINER))
    assert {member["user_id"] for member in members.json()} >= {str(joiner_id)}


async def test_an_idle_student_holding_an_invite_is_refused_with_the_entitlement_error(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§16.5: "the API refuses with an entitlement error naming the requirement" — and the
    invite is left unredeemed, so the student can use it after upgrading."""
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    group_id = await _group(api)
    token = await _invite(api, group_id)
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.IDLE)

    refused = await _join(api, token)
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert refused.json()["error"]["code"] == "not_entitled"

    await subscribe(joiner_id, Tier.MACH)
    assert (await _join(api, token)).status_code == status.HTTP_200_OK


async def test_an_invite_is_single_use_and_stored_only_as_its_hash(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    group_id = await _group(api)
    token = await _invite(api, group_id)
    await _on(api, identity, subscribe, JOINER, Tier.ESCAPE)
    await _on(api, identity, subscribe, "third", Tier.ESCAPE)

    assert (await _join(api, token)).status_code == status.HTTP_200_OK
    again = await _join(api, token, who="third")

    assert again.status_code == status.HTTP_404_NOT_FOUND
    async with agent.database.session() as session:
        stored = (await session.execute(select(StudyGroupInvite))).scalars().one()
    assert stored.token_hash == hashlib.sha256(token.encode("utf-8")).hexdigest()
    assert token not in stored.token_hash
    assert stored.redeemed_at is not None


async def test_an_expired_or_unknown_invite_is_refused_identically(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """One refusal for every way a token can be wrong (§21.2)."""
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    group_id = await _group(api)
    token = await _invite(api, group_id)
    await _on(api, identity, subscribe, JOINER, Tier.ESCAPE)
    async with agent.database.session() as session:
        invite = (await session.execute(select(StudyGroupInvite))).scalars().one()
        invite.expires_at = datetime.now(UTC) - timedelta(seconds=1)

    expired = await _join(api, token)
    unknown = await _join(api, "not-a-real-invite")

    assert expired.status_code == unknown.status_code == status.HTTP_404_NOT_FOUND
    assert expired.json() == unknown.json()


async def test_a_member_cannot_join_the_same_group_twice(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    group_id = await _group(api)
    first, second = await _invite(api, group_id), await _invite(api, group_id)
    await _on(api, identity, subscribe, JOINER, Tier.ESCAPE)

    assert (await _join(api, first)).status_code == status.HTTP_200_OK
    assert (await _join(api, second)).status_code == status.HTTP_404_NOT_FOUND


# ------------------------------------------------------------------ administration ---


async def test_an_invite_cannot_grant_ownership(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The regression: the refusal was raised and never caught, so the request was a
    `500`. Ownership has no succession (§16.5), so it is a validation refusal."""
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    group_id = await _group(api)

    response = await api.post(
        f"/v1/study-groups/{group_id}/invites",
        json={"role": GroupRole.OWNER.value},
        headers=bearer(OWNER),
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json()["error"]["code"] == "invalid_scope"


async def test_only_the_owner_invites_and_removes(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    group_id = await _group(api)
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.ESCAPE)
    assert (await _join(api, await _invite(api, group_id))).status_code == status.HTTP_200_OK

    invite = await api.post(f"/v1/study-groups/{group_id}/invites", json={}, headers=bearer(JOINER))
    remove_owner = await api.delete(
        f"/v1/study-groups/{group_id}/members/{owner_id}", headers=bearer(JOINER)
    )

    assert invite.status_code == status.HTTP_403_FORBIDDEN
    assert remove_owner.status_code == status.HTTP_403_FORBIDDEN

    removed = await api.delete(
        f"/v1/study-groups/{group_id}/members/{joiner_id}", headers=bearer(OWNER)
    )
    assert removed.status_code == status.HTTP_204_NO_CONTENT
    members = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer(OWNER))
    assert [member["user_id"] for member in members.json()] == [str(owner_id)]
    # Removing somebody who is not a member is a no-op, not an error.
    again = await api.delete(
        f"/v1/study-groups/{group_id}/members/{joiner_id}", headers=bearer(OWNER)
    )
    assert again.status_code == status.HTTP_204_NO_CONTENT


async def test_a_group_is_invisible_to_anyone_outside_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Invite-only, no discovery (founder, 2026-08-21): an outsider cannot list the
    members, and a group that does not exist looks the same as one they are not in."""
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    group_id = await _group(api)
    await _on(api, identity, subscribe, JOINER, Tier.ESCAPE)
    missing = str(uuid.uuid4())

    outsider = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer(JOINER))
    nowhere = await api.get(f"/v1/study-groups/{missing}/members", headers=bearer(JOINER))
    invite = await api.post(f"/v1/study-groups/{missing}/invites", json={}, headers=bearer(OWNER))
    remove = await api.delete(
        f"/v1/study-groups/{missing}/members/{uuid.uuid4()}", headers=bearer(OWNER)
    )

    assert outsider.status_code == status.HTTP_404_NOT_FOUND
    assert nowhere.status_code == status.HTTP_404_NOT_FOUND
    assert invite.status_code == status.HTTP_404_NOT_FOUND
    assert remove.status_code == status.HTTP_404_NOT_FOUND
