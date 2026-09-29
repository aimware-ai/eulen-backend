"""What bounds a study group, over the wire (§16.5, §32.55).

Two limits and one withdrawal, all owner-facing and all honest about why. An account owns
at most `study_group_max_owned` live groups; a group's seats — members plus invites still
able to admit someone — never exceed `study_group_max_members`; and an owner who has sent an
invite to the wrong person can see it and withdraw it, which frees the seat it held.

The limits are set small here (two groups, three seats) so each is reached in a few requests;
their production values are `config/base.py`'s.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

import httpx2
import pytest
from fastapi import status

from config.base import AppSettings
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent.runtime import AgentRuntime
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in_fresh

Subscribe = Callable[..., Awaitable[Subscription]]

OWNER = "limits-owner"
JOINER = "limits-joiner"


@pytest.fixture
def api_settings(api_settings: AppSettings) -> AppSettings:
    return api_settings.model_copy(
        update={"study_group_max_members": 3, "study_group_max_owned": 2}
    )


async def _on(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    token: str,
    tier: Tier,
) -> uuid.UUID:
    user_id = await signed_in_fresh(api, identity, token)
    await subscribe(user_id, tier)
    return user_id


async def _create(api: httpx2.AsyncClient, name: str = "Physics") -> httpx2.Response:
    return await api.post("/v1/study-groups", json={"name": name}, headers=bearer(OWNER))


async def _invite(api: httpx2.AsyncClient, group_id: str) -> httpx2.Response:
    return await api.post(
        f"/v1/study-groups/{group_id}/invites", json={"role": "reader"}, headers=bearer(OWNER)
    )


async def test_an_account_cannot_own_more_groups_than_the_limit_and_deleting_one_makes_room(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    first = await _create(api, "One")
    assert (await _create(api, "Two")).status_code == status.HTTP_200_OK

    refused = await _create(api, "Three")

    assert refused.status_code == status.HTTP_409_CONFLICT
    assert refused.json()["error"]["code"] == "study_group_limit"
    deleted = await api.delete(f"/v1/study-groups/{first.json()['id']}", headers=bearer(OWNER))
    assert deleted.status_code == status.HTTP_204_NO_CONTENT
    assert (await _create(api, "Three")).status_code == status.HTTP_200_OK


async def test_a_group_name_is_trimmed_and_cannot_be_blank(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)

    blank = await _create(api, "   ")
    padded = await _create(api, "  Organic chemistry  ")

    assert blank.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert padded.json()["name"] == "Organic chemistry"


async def test_open_invites_hold_seats_until_the_owner_withdraws_them(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The owner and two open invites fill three seats. The list shows the invites without
    their tokens; withdrawing one frees its seat, and the withdrawn token no longer works."""
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    await _on(api, identity, subscribe, JOINER, Tier.MACH)
    group_id = str((await _create(api)).json()["id"])
    withdrawn = (await _invite(api, group_id)).json()["token"]
    assert (await _invite(api, group_id)).status_code == status.HTTP_200_OK

    full = await _invite(api, group_id)
    listed = await api.get(f"/v1/study-groups/{group_id}/invites", headers=bearer(OWNER))

    assert full.status_code == status.HTTP_409_CONFLICT
    assert full.json()["error"]["code"] == "study_group_full"
    assert listed.status_code == status.HTTP_200_OK
    assert len(listed.json()) == 2
    assert all(
        set(invite) == {"id", "role", "created_at", "expires_at"} for invite in listed.json()
    )
    assert all(invite["role"] == "reader" for invite in listed.json())

    first = listed.json()[-1]["id"]  # newest first: the last is the first one sent
    revoked = await api.delete(
        f"/v1/study-groups/{group_id}/invites/{first}", headers=bearer(OWNER)
    )
    again = await api.delete(f"/v1/study-groups/{group_id}/invites/{first}", headers=bearer(OWNER))

    assert revoked.status_code == again.status_code == status.HTTP_204_NO_CONTENT
    remaining = await api.get(f"/v1/study-groups/{group_id}/invites", headers=bearer(OWNER))
    assert len(remaining.json()) == 1
    dead = await api.post(
        "/v1/study-groups/join", json={"token": withdrawn}, headers=bearer(JOINER)
    )
    assert dead.status_code == status.HTTP_404_NOT_FOUND
    assert (await _invite(api, group_id)).status_code == status.HTTP_200_OK


async def test_only_the_owner_sees_or_withdraws_a_groups_invites(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    await _on(api, identity, subscribe, JOINER, Tier.MACH)
    await _on(api, identity, subscribe, "limits-outsider", Tier.ESCAPE)
    group_id = str((await _create(api)).json()["id"])
    token = (await _invite(api, group_id)).json()["token"]
    joined = await api.post("/v1/study-groups/join", json={"token": token}, headers=bearer(JOINER))
    assert joined.status_code == status.HTTP_200_OK
    pending = (await _invite(api, group_id)).json()
    [listed] = (await api.get(f"/v1/study-groups/{group_id}/invites", headers=bearer(OWNER))).json()

    by_member = await api.get(f"/v1/study-groups/{group_id}/invites", headers=bearer(JOINER))
    revoke_by_member = await api.delete(
        f"/v1/study-groups/{group_id}/invites/{listed['id']}", headers=bearer(JOINER)
    )
    by_outsider = await api.get(
        f"/v1/study-groups/{group_id}/invites", headers=bearer("limits-outsider")
    )
    unknown = await api.delete(
        f"/v1/study-groups/{group_id}/invites/{uuid.uuid4()}", headers=bearer(OWNER)
    )

    assert pending["token"]
    assert by_member.status_code == revoke_by_member.status_code == status.HTTP_403_FORBIDDEN
    assert by_member.json()["error"]["code"] == "not_group_owner"
    assert by_outsider.status_code == status.HTTP_404_NOT_FOUND
    assert unknown.status_code == status.HTTP_404_NOT_FOUND


async def test_an_invite_already_redeemed_cannot_be_withdrawn(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Its student is a member: removing them is the remedy, and the refusal says so."""
    await _on(api, identity, subscribe, OWNER, Tier.ESCAPE)
    await _on(api, identity, subscribe, JOINER, Tier.MACH)
    group_id = str((await _create(api)).json()["id"])
    token = (await _invite(api, group_id)).json()["token"]
    [open_invite] = (
        await api.get(f"/v1/study-groups/{group_id}/invites", headers=bearer(OWNER))
    ).json()
    await api.post("/v1/study-groups/join", json={"token": token}, headers=bearer(JOINER))

    response = await api.delete(
        f"/v1/study-groups/{group_id}/invites/{open_invite['id']}", headers=bearer(OWNER)
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json()["error"]["code"] == "invalid_scope"
    assert (
        await api.get(f"/v1/study-groups/{group_id}/invites", headers=bearer(OWNER))
    ).json() == []
