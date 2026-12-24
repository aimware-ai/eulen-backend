"""Study groups over the wire (§16.5, §32.55).

The founder decisions are the assertions: **Max creates; Plus, Pro and Max join, by a
single-use expiring invite; Idle is excluded**; ownership never transfers; the owner alone
moderates. An invite is a secret returned once and stored only as its hash, and every way a
token can be wrong is refused identically so a prober learns nothing (§21.2).

This module is the group's own lifecycle — creating, joining, listing, leaving, removing,
deleting. What a group *shares* — threads, and the turns, reports and moderation inside
them — is `test_shared_threads.py`.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from fastapi import status
from sqlalchemy import select

from eulen.accounts.errors import ErrorCode
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.agent import study_groups
from eulen.agent.models import (
    GroupRole,
    StudyGroup,
    StudyGroupEvent,
    StudyGroupEventKind,
    StudyGroupInvite,
    StudyGroupMember,
)
from eulen.agent.runtime import AgentRuntime
from eulen.chat import service as chat_service
from eulen.chat.models import MessageRole, Thread
from tests.conftest import StubIdentityProvider, bearer, until_waiting_on_a_lock
from tests.eulen.agent.conftest import signed_in_fresh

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
    user_id = await signed_in_fresh(api, identity, token)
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


async def test_a_token_beyond_any_mint_is_refused_at_the_schema(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Subscribe
) -> None:
    """`RedeemInviteRequest` bounds the token at 128 characters — headroom over the 43 that
    `secrets.token_urlsafe(TOKEN_BYTES)` mints, not a format — so a redeem cannot hash and
    look up an unbounded string. Validation, so no group needs to exist for the refusal, and
    every way a token can be *wrong* still gets the identical answer it always did (§21.2)."""
    await _on(api, identity, subscribe, JOINER, Tier.MAX)

    response = await api.post(
        "/v1/study-groups/join", json={"token": "x" * 129}, headers=bearer(JOINER)
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# ----------------------------------------------------------------------- creating ---


async def test_a_max_student_creates_a_group_and_owns_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.MAX)

    group_id = await _group(api)
    members = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer(OWNER))

    assert members.status_code == status.HTTP_200_OK
    assert members.json() == [
        {
            "group_id": group_id,
            "user_id": str(owner_id),
            "role": GroupRole.OWNER.value,
            "display_name": None,
            # §16.6: no picture yet, and never connected.
            "picture": None,
            "presence": {"state": "offline", "version": 0},
        }
    ]


@pytest.mark.parametrize("tier", [Tier.IDLE, Tier.PLUS, Tier.PRO])
async def test_only_max_creates_a_group(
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


@pytest.mark.parametrize("tier", [Tier.PLUS, Tier.PRO, Tier.MAX])
async def test_plus_pro_and_max_join_by_invite(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
    tier: Tier,
) -> None:
    """The regression for Plus: redemption was gated on the *create* flag, which is Max
    only, so every Plus student the founder decision admits was refused."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    token = await _invite(api, group_id, role=GroupRole.READER.value)
    joiner_id = await _on(api, identity, subscribe, JOINER, tier)

    joined = await _join(api, token)

    assert joined.status_code == status.HTTP_200_OK, joined.text
    assert joined.json() == {
        "group_id": group_id,
        "user_id": str(joiner_id),
        "role": GroupRole.READER.value,
        "display_name": None,
        "picture": None,
        "presence": {"state": "offline", "version": 0},
    }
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
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    token = await _invite(api, group_id)
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.IDLE)

    refused = await _join(api, token)
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert refused.json()["error"]["code"] == "not_entitled"

    await subscribe(joiner_id, Tier.PLUS)
    assert (await _join(api, token)).status_code == status.HTTP_200_OK


async def test_an_invite_is_single_use_and_stored_only_as_its_hash(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    token = await _invite(api, group_id)
    await _on(api, identity, subscribe, JOINER, Tier.MAX)
    await _on(api, identity, subscribe, "third", Tier.MAX)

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
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    token = await _invite(api, group_id)
    await _on(api, identity, subscribe, JOINER, Tier.MAX)
    async with agent.database.session() as session:
        invite = (await session.execute(select(StudyGroupInvite))).scalars().one()
        invite.expires_at = datetime.now(UTC) - timedelta(seconds=1)

    expired = await _join(api, token)
    unknown = await _join(api, "not-a-real-invite")

    assert expired.status_code == unknown.status_code == status.HTTP_404_NOT_FOUND
    assert expired.json() == unknown.json()


async def test_a_member_joining_again_is_taken_to_the_group_and_the_invite_is_left_unused(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The regression: a member redeeming a second invite was told the invite was not valid —
    `not_found`, the answer for a forged token — and had nowhere to go. It is `already_member`
    now, naming the group, and the invite stays a seat for whoever it was meant for."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    first, second = await _invite(api, group_id), await _invite(api, group_id)
    await _on(api, identity, subscribe, JOINER, Tier.MAX)
    await _on(api, identity, subscribe, "group-late", Tier.PLUS)

    assert (await _join(api, first)).status_code == status.HTTP_200_OK
    again = await _join(api, second)

    assert again.status_code == status.HTTP_409_CONFLICT
    assert again.json()["error"]["code"] == "already_member"
    assert again.json()["error"]["details"] == {"group_id": group_id}
    assert again.json()["error"]["message"]
    async with agent.database.session() as session:
        unused = (
            await session.execute(
                select(StudyGroupInvite).where(
                    StudyGroupInvite.token_hash == hashlib.sha256(second.encode()).hexdigest()
                )
            )
        ).scalar_one()
        assert unused.redeemed_at is None and unused.redeemed_by is None
        joins = (
            await session.execute(
                select(StudyGroupEvent).where(StudyGroupEvent.kind == StudyGroupEventKind.JOINED)
            )
        ).all()
        assert len(joins) == 1
    assert (await _join(api, second, who="group-late")).status_code == status.HTTP_200_OK


async def test_the_invite_a_member_joined_with_takes_them_back_to_the_group(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The token a member most often holds is the one they already used. To anyone else a
    spent invite is `not_found`; to its member it says where the group is."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    token = await _invite(api, group_id)
    await _on(api, identity, subscribe, JOINER, Tier.PLUS)
    await _on(api, identity, subscribe, "group-late", Tier.PLUS)
    assert (await _join(api, token)).status_code == status.HTTP_200_OK

    again = await _join(api, token)
    stranger = await _join(api, token, who="group-late")

    assert again.status_code == status.HTTP_409_CONFLICT
    assert again.json()["error"]["details"] == {"group_id": group_id}
    assert stranger.status_code == status.HTTP_404_NOT_FOUND


# ------------------------------------------------------------------------ previewing ---


async def _preview(api: httpx2.AsyncClient, token: str, who: str = JOINER) -> httpx2.Response:
    return await api.post(
        "/v1/study-groups/invites/preview", json={"token": token}, headers=bearer(who)
    )


async def test_an_invite_is_previewed_before_joining_on_any_plan_and_nothing_changes(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§16.5: whoever holds a token sees what it is an invite to — never the group's id — and
    an Idle holder too, since joining is where they are told it needs a plan. Looking writes
    nothing: the invite is as it was, no event is recorded, and it still admits them."""
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    async with agent.database.session() as session:
        owner = await session.get(User, owner_id)
        assert owner is not None
        owner.display_name = "Huda"
    invite = await api.post(
        f"/v1/study-groups/{group_id}/invites", json={"role": "reader"}, headers=bearer(OWNER)
    )
    token = str(invite.json()["token"])
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.IDLE)
    async with agent.database.session() as session:
        events_before = len((await session.execute(select(StudyGroupEvent))).all())

    previewed = await _preview(api, token)

    assert previewed.status_code == status.HTTP_200_OK, previewed.text
    assert previewed.json() == {
        "group_name": "Organic chemistry",
        "owner_display_name": "Huda",
        "role": GroupRole.READER.value,
        "expires_at": invite.json()["expires_at"],
        "member_count": 1,
        "already_member": False,
    }
    assert group_id not in previewed.text
    async with agent.database.session() as session:
        stored = (await session.execute(select(StudyGroupInvite))).scalars().one()
        assert stored.redeemed_at is None and stored.redeemed_by is None
        assert len((await session.execute(select(StudyGroupEvent))).all()) == events_before
    refused = await _join(api, token)
    assert refused.json()["error"]["code"] == "not_entitled"

    await subscribe(joiner_id, Tier.PLUS)
    assert (await _join(api, token)).status_code == status.HTTP_200_OK
    seen_by_member = await _preview(api, token)
    assert seen_by_member.status_code == status.HTTP_200_OK
    assert seen_by_member.json()["already_member"] is True
    assert seen_by_member.json()["member_count"] == 2
    assert seen_by_member.json()["owner_display_name"] == "Huda"


async def test_an_owner_who_set_no_name_is_previewed_as_having_none(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    token = await _invite(api, group_id)

    own = await _preview(api, token, who=OWNER)

    assert own.status_code == status.HTTP_200_OK
    assert own.json()["owner_display_name"] is None
    assert own.json()["already_member"] is True
    assert own.json()["role"] == GroupRole.CONTRIBUTOR.value


async def test_every_wrong_invite_is_previewed_as_joining_refuses_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """Unknown, expired, redeemed, revoked, or into a deleted group: one `not_found`, the
    body joining answers with, so a preview tells a prober no more than a join does (§21.2)."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    expired, redeemed, revoked, orphaned = [await _invite(api, group_id) for _ in range(4)]
    await _on(api, identity, subscribe, JOINER, Tier.PLUS)
    await _on(api, identity, subscribe, "group-first", Tier.PLUS)
    assert (await _join(api, redeemed, who="group-first")).status_code == status.HTTP_200_OK
    async with agent.database.session() as session:
        by_hash = {
            invite.token_hash: invite
            for invite in (await session.execute(select(StudyGroupInvite))).scalars().all()
        }
        by_hash[hashlib.sha256(expired.encode()).hexdigest()].expires_at = datetime.now(
            UTC
        ) - timedelta(seconds=1)
        revoked_id = by_hash[hashlib.sha256(revoked.encode()).hexdigest()].id
    withdrawn = await api.delete(
        f"/v1/study-groups/{group_id}/invites/{revoked_id}", headers=bearer(OWNER)
    )
    assert withdrawn.status_code == status.HTTP_204_NO_CONTENT
    unknown = await _join(api, "not-a-real-invite")
    answers = [await _preview(api, token) for token in ("not-a-real-invite", expired, redeemed)]
    answers.append(await _preview(api, revoked))
    assert (
        await api.delete(f"/v1/study-groups/{group_id}", headers=bearer(OWNER))
    ).status_code == status.HTTP_204_NO_CONTENT
    answers.append(await _preview(api, orphaned))
    answers.append(await _preview(api, redeemed, who="group-first"))

    assert {answer.status_code for answer in answers} == {status.HTTP_404_NOT_FOUND}
    assert all(answer.json() == unknown.json() for answer in answers)
    oversized = await _preview(api, "x" * 129)
    assert oversized.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# ------------------------------------------------------------------ administration ---


async def test_an_invite_cannot_grant_ownership(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The regression: the refusal was raised and never caught, so the request was a
    `500`. Ownership has no succession (§16.5), so it is a validation refusal."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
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
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.MAX)
    assert (await _join(api, await _invite(api, group_id))).status_code == status.HTTP_200_OK

    invite = await api.post(f"/v1/study-groups/{group_id}/invites", json={}, headers=bearer(JOINER))
    remove_owner = await api.delete(
        f"/v1/study-groups/{group_id}/members/{owner_id}", headers=bearer(JOINER)
    )

    assert invite.status_code == status.HTTP_403_FORBIDDEN
    assert remove_owner.status_code == status.HTTP_403_FORBIDDEN
    # Not a plan refusal: no upgrade makes a member the owner, so the copy must not say so.
    assert invite.json()["error"]["code"] == "not_group_owner"
    assert remove_owner.json()["error"]["code"] == "not_group_owner"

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
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    await _on(api, identity, subscribe, JOINER, Tier.MAX)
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


async def test_an_outsider_learns_nothing_even_about_a_group_that_exists(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§21.2: owner-only routes answer a non-member exactly as they answer a missing group —
    a `403` would confirm to someone probing ids that the group is real."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    await _on(api, identity, subscribe, JOINER, Tier.MAX)

    invite = await api.post(f"/v1/study-groups/{group_id}/invites", json={}, headers=bearer(JOINER))
    delete = await api.delete(f"/v1/study-groups/{group_id}", headers=bearer(JOINER))

    assert invite.status_code == delete.status_code == status.HTTP_404_NOT_FOUND


# ----------------------------------------------------------------- the group list ---


async def test_a_student_lists_their_groups_with_their_role_in_each(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """How a member who joined by invite finds the group again — and only the owner is shown
    how many reports await them."""
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    await _on(api, identity, subscribe, JOINER, Tier.PLUS)
    assert (await _join(api, await _invite(api, group_id))).status_code == status.HTTP_200_OK

    owners = (await api.get("/v1/study-groups", headers=bearer(OWNER))).json()
    joiners = (await api.get("/v1/study-groups", headers=bearer(JOINER))).json()

    assert owners == [
        {
            "id": group_id,
            "name": "Organic chemistry",
            "owner_user_id": str(owner_id),
            "role": GroupRole.OWNER.value,
            "open_reports": 0,
            "members_may_steer_others": False,
        }
    ]
    assert joiners == [
        {
            "id": group_id,
            "name": "Organic chemistry",
            "owner_user_id": str(owner_id),
            "role": GroupRole.CONTRIBUTOR.value,
            "open_reports": None,
            "members_may_steer_others": False,
        }
    ]


async def test_a_suspended_member_still_sees_their_groups_but_not_inside_them(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§16.5: a participant who drops to Idle is suspended, and restored on re-upgrade with
    nothing lost — the membership row is never touched (§32.58)."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.PLUS)
    assert (await _join(api, await _invite(api, group_id))).status_code == status.HTTP_200_OK

    await subscribe(joiner_id, Tier.PLUS, SubscriptionStatus.PAUSED)
    listed = await api.get("/v1/study-groups", headers=bearer(JOINER))
    inside = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer(JOINER))

    assert [group["id"] for group in listed.json()] == [group_id]
    assert inside.status_code == status.HTTP_403_FORBIDDEN
    assert inside.json()["error"]["code"] == "not_entitled"

    await subscribe(joiner_id, Tier.PLUS)
    restored = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer(JOINER))
    assert restored.status_code == status.HTTP_200_OK


async def test_a_suspended_owner_moderates_but_does_not_grow_the_group(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.PLUS)
    assert (await _join(api, await _invite(api, group_id))).status_code == status.HTTP_200_OK

    await subscribe(owner_id, Tier.MAX, SubscriptionStatus.PAUSED)
    invite = await api.post(f"/v1/study-groups/{group_id}/invites", json={}, headers=bearer(OWNER))
    removed = await api.delete(
        f"/v1/study-groups/{group_id}/members/{joiner_id}", headers=bearer(OWNER)
    )

    assert invite.status_code == status.HTTP_403_FORBIDDEN
    assert invite.json()["error"]["code"] == "not_entitled"
    assert removed.status_code == status.HTTP_204_NO_CONTENT


async def test_members_are_listed_under_the_names_they_chose(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§16.5's visible permissions are only readable with names; a member who set none is
    listed as having none, never as a fabricated one."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.PLUS)
    assert (await _join(api, await _invite(api, group_id))).status_code == status.HTTP_200_OK
    async with agent.database.session() as session:
        joiner = await session.get(User, joiner_id)
        assert joiner is not None
        joiner.display_name = "Lina"

    members = (await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer(OWNER))).json()

    assert [(member["role"], member["display_name"]) for member in members] == [
        (GroupRole.OWNER.value, None),
        (GroupRole.CONTRIBUTOR.value, "Lina"),
    ]


# ----------------------------------------------------------------- leaving, deleting ---


async def test_a_member_leaves_by_removing_themselves(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.PLUS)
    assert (await _join(api, await _invite(api, group_id))).status_code == status.HTTP_200_OK

    left = await api.delete(
        f"/v1/study-groups/{group_id}/members/{joiner_id}", headers=bearer(JOINER)
    )

    assert left.status_code == status.HTTP_204_NO_CONTENT
    assert (await api.get("/v1/study-groups", headers=bearer(JOINER))).json() == []
    after = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer(JOINER))
    assert after.status_code == status.HTTP_404_NOT_FOUND


async def test_the_owner_cannot_leave_a_group_with_no_succession(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)

    response = await api.delete(
        f"/v1/study-groups/{group_id}/members/{owner_id}", headers=bearer(OWNER)
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert response.json()["error"]["code"] == "invalid_scope"


async def test_the_owner_deletes_the_group_and_it_disappears_for_everyone(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§16.5's "delete": a flag, not a row deletion — and an outstanding invite into the
    deleted group is as dead as an expired one. Idempotent for the owner."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    outstanding = await _invite(api, group_id)
    await _on(api, identity, subscribe, JOINER, Tier.PLUS)

    deleted = await api.delete(f"/v1/study-groups/{group_id}", headers=bearer(OWNER))
    again = await api.delete(f"/v1/study-groups/{group_id}", headers=bearer(OWNER))

    assert deleted.status_code == again.status_code == status.HTTP_204_NO_CONTENT
    assert (await api.get("/v1/study-groups", headers=bearer(OWNER))).json() == []
    members = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer(OWNER))
    assert members.status_code == status.HTTP_404_NOT_FOUND
    assert (await _join(api, outstanding)).status_code == status.HTTP_404_NOT_FOUND
    async with agent.database.session() as session:
        stored = await session.get(StudyGroup, uuid.UUID(group_id))
        assert stored is not None and stored.deleted_at is not None


async def test_only_the_owner_deletes_the_group(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    await _on(api, identity, subscribe, JOINER, Tier.MAX)
    assert (await _join(api, await _invite(api, group_id))).status_code == status.HTTP_200_OK

    response = await api.delete(f"/v1/study-groups/{group_id}", headers=bearer(JOINER))

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["error"]["code"] == "not_group_owner"


async def test_deleting_an_account_takes_it_out_of_its_groups(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§4.6 and §16.5, through the real `DELETE /v1/me`. A member's account leaves the group
    as a member does; the owner's ends it, because ownership has no succession and a group
    nobody can moderate is the state the owner's inability to leave exists to prevent."""
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    outstanding = await _invite(api, group_id)
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.PLUS)
    assert (await _join(api, await _invite(api, group_id))).status_code == status.HTTP_200_OK
    await _on(api, identity, subscribe, "group-late", Tier.PLUS)

    left = await api.delete("/v1/me", headers=bearer(JOINER))

    assert left.status_code == status.HTTP_204_NO_CONTENT
    members = await api.get(f"/v1/study-groups/{group_id}/members", headers=bearer(OWNER))
    assert [member["user_id"] for member in members.json()] == [str(owner_id)]

    ended = await api.delete("/v1/me", headers=bearer(OWNER))

    assert ended.status_code == status.HTTP_204_NO_CONTENT
    assert (
        await _join(api, outstanding, who="group-late")
    ).status_code == status.HTTP_404_NOT_FOUND
    async with agent.database.session() as session:
        stored = await session.get(StudyGroup, uuid.UUID(group_id))
        assert stored is not None and stored.deleted_at is not None
        history = (
            await session.execute(
                select(StudyGroupEvent.kind, StudyGroupEvent.actor_user_id).where(
                    StudyGroupEvent.group_id == stored.id
                )
            )
        ).all()
    assert {(row.kind, row.actor_user_id) for row in history} >= {
        (StudyGroupEventKind.LEFT, joiner_id),
        (StudyGroupEventKind.DELETED, owner_id),
    }


async def test_an_account_may_be_deleted_while_the_owner_is_removing_it(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The deletion holds the account and waits for the group; the removal holds the group and
    writes the account's copy of a thread. Neither may wait for the other for ever."""
    owner_id = await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = uuid.UUID(await _group(api))
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.PLUS)
    joined = await _join(api, await _invite(api, str(group_id)))
    assert joined.status_code == status.HTTP_200_OK, joined.text
    async with agent.database.session() as session:
        thread = Thread(user_id=owner_id, shared_thread_id=group_id)
        session.add(thread)
        await session.flush()
        await chat_service.append(
            session, thread, role=MessageRole.USER, content="Mine", parent=None, author=joiner_id
        )
        thread_id = thread.id

    async with agent.database.session() as removal:
        group = await removal.get(StudyGroup, group_id, with_for_update=True)
        assert group is not None
        deleting = asyncio.create_task(api.delete("/v1/me", headers=bearer(JOINER)))
        await until_waiting_on_a_lock(agent.database)
        await study_groups.remove_member(
            removal, group, requesting_user_id=owner_id, target_user_id=joiner_id
        )

    assert (await deleting).status_code == status.HTTP_204_NO_CONTENT
    async with agent.database.session() as session:
        copies = await session.execute(
            select(Thread.user_id).where(Thread.snapshot_of_thread_id == thread_id)
        )
        assert copies.scalars().all() == [joiner_id]
        departed = await session.get(User, joiner_id)
        assert departed is not None and departed.deleted_at is not None


async def _seated(agent: AgentRuntime, user_id: uuid.UUID) -> bool:
    """Whether the account holds a seat in any group, as stored: no member list shows a deleted
    account."""
    async with agent.database.session() as session:
        seat = select(StudyGroupMember.id).where(StudyGroupMember.user_id == user_id)
        return await session.scalar(seat) is not None


async def test_an_account_deleted_while_it_joins_a_group_leaves_that_group_too(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """The deletion waits for the join under way, and then finds the group it has to leave."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    token = await _invite(api, await _group(api))
    joiner_id = await signed_in_fresh(api, identity, JOINER)
    plan = await subscribe(joiner_id, Tier.PLUS)

    async with agent.database.session() as joining:
        joiner = await joining.get(User, joiner_id)
        assert joiner is not None
        await study_groups.redeem_invite(joining, token=token, user=joiner, subscription=plan)
        deleting = asyncio.create_task(api.delete("/v1/me", headers=bearer(JOINER)))
        await until_waiting_on_a_lock(agent.database)

    assert (await deleting).status_code == status.HTTP_204_NO_CONTENT
    assert not await _seated(agent, joiner_id)


async def test_a_join_that_waited_for_its_account_to_be_deleted_is_refused(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    token = await _invite(api, await _group(api))
    joiner_id = await _on(api, identity, subscribe, JOINER, Tier.PLUS)

    async with agent.database.session() as deletion:
        departing = await deletion.get(User, joiner_id, with_for_update={"key_share": True})
        assert departing is not None
        departing.deleted_at = datetime.now(UTC)
        joining = asyncio.create_task(_join(api, token))
        await until_waiting_on_a_lock(agent.database)

    refused = await joining
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert refused.json()["error"]["code"] == ErrorCode.ACCOUNT_DELETED.value
    assert not await _seated(agent, joiner_id)


# ---------------------------------------------------------------------- settings ---


async def test_only_the_owner_decides_whether_members_may_steer_each_other(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """§7.9's one group setting: off by default, the owner's alone to change, and — to
    anyone outside the group — a group that does not exist (§21.2)."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    await _on(api, identity, subscribe, JOINER, Tier.PLUS)
    assert (await _join(api, await _invite(api, group_id))).status_code == status.HTTP_200_OK
    await _on(api, identity, subscribe, "group-outsider", Tier.MAX)
    allow = {"members_may_steer_others": True}

    by_member = await api.patch(f"/v1/study-groups/{group_id}", json=allow, headers=bearer(JOINER))
    by_outsider = await api.patch(
        f"/v1/study-groups/{group_id}", json=allow, headers=bearer("group-outsider")
    )
    unknown = await api.patch(
        f"/v1/study-groups/{group_id}", json={"anything": True}, headers=bearer(OWNER)
    )
    by_owner = await api.patch(f"/v1/study-groups/{group_id}", json=allow, headers=bearer(OWNER))

    assert by_member.status_code == status.HTTP_403_FORBIDDEN
    assert by_member.json()["error"]["code"] == "not_group_owner"
    assert by_outsider.status_code == status.HTTP_404_NOT_FOUND
    assert unknown.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert by_owner.status_code == status.HTTP_200_OK
    assert by_owner.json()["members_may_steer_others"] is True
    [seen_by_member] = (await api.get("/v1/study-groups", headers=bearer(JOINER))).json()
    assert seen_by_member["members_may_steer_others"] is True

    off = await api.patch(
        f"/v1/study-groups/{group_id}",
        json={"members_may_steer_others": False},
        headers=bearer(OWNER),
    )
    assert off.json()["members_may_steer_others"] is False
    assert off.json()["name"] == "Organic chemistry"


async def test_only_the_owner_renames_the_group_and_an_edit_names_something_to_change(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    """A rename is the owner's, under the constraints a name is created with, and leaves the
    steering setting as it was; an edit naming nothing, or naming it blank, is refused as a
    malformed request. Who is in the group is all its history records, so a rename writes
    none."""
    await _on(api, identity, subscribe, OWNER, Tier.MAX)
    group_id = await _group(api)
    await _on(api, identity, subscribe, JOINER, Tier.PLUS)
    assert (await _join(api, await _invite(api, group_id))).status_code == status.HTTP_200_OK
    path = f"/v1/study-groups/{group_id}"
    async with agent.database.session() as session:
        events_before = len((await session.execute(select(StudyGroupEvent))).all())

    by_member = await api.patch(path, json={"name": "Mine now"}, headers=bearer(JOINER))
    refused = [
        await api.patch(path, json=body, headers=bearer(OWNER))
        for body in (
            {},
            {"name": None, "members_may_steer_others": None},
            {"name": "   "},
            {"name": "x" * 201},
        )
    ]
    renamed = await api.patch(
        path, json={"name": "  Organic chemistry II  "}, headers=bearer(OWNER)
    )
    both = await api.patch(
        path,
        json={"name": "Organic chemistry III", "members_may_steer_others": True},
        headers=bearer(OWNER),
    )

    assert by_member.status_code == status.HTTP_403_FORBIDDEN
    assert by_member.json()["error"]["code"] == "not_group_owner"
    assert {response.status_code for response in refused} == {status.HTTP_422_UNPROCESSABLE_CONTENT}
    assert renamed.status_code == status.HTTP_200_OK, renamed.text
    assert renamed.json()["name"] == "Organic chemistry II"
    assert renamed.json()["members_may_steer_others"] is False
    assert both.json()["name"] == "Organic chemistry III"
    assert both.json()["members_may_steer_others"] is True
    [seen_by_member] = (await api.get("/v1/study-groups", headers=bearer(JOINER))).json()
    assert seen_by_member["name"] == "Organic chemistry III"
    async with agent.database.session() as session:
        assert len((await session.execute(select(StudyGroupEvent))).all()) == events_before
