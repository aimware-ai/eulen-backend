"""Skills in shared threads: a student's own skills are withheld from the group (§15.3,
§16.5.1; founder decision 2026-10-13).

A shared thread is read by the whole group, so a catalog that named a student's private skills
would tell the group what they built, and invoking one would exercise it in front of everyone.
The platform library is shared by construction and stays.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

import httpx2
import pytest

from eulen.accounts.subscriptions import Subscription, Tier
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.agent import skills
from eulen.agent.models import Skill, SkillProvenance, SkillStatus
from eulen.agent.runtime import AgentRuntime
from tests.conftest import StubIdentityProvider
from tests.eulen.agent.conftest import signed_in

Subscribe = Callable[..., Awaitable[Subscription]]


async def _skills(runtime: AgentRuntime, user_id: uuid.UUID) -> tuple[Skill, Skill]:
    """One personal skill and one platform skill, both active."""
    async with runtime.database.session() as session:
        mine = Skill(
            owner_user_id=user_id,
            provenance=SkillProvenance.USER_CREATED,
            name="Exam Cram",
            description="Dense revision notes.",
            body="Write it as a one-page revision sheet.",
            status=SkillStatus.ACTIVE,
        )
        platform = Skill(
            owner_user_id=None,
            provenance=SkillProvenance.PLATFORM,
            name="Explain Simply",
            description="Plain-language explanations.",
            body="Explain it in plain language.",
            status=SkillStatus.ACTIVE,
        )
        session.add_all([mine, platform])
        await session.flush()
        session.expunge_all()
        return mine, platform


async def test_a_shared_threads_catalog_keeps_the_platform_library_and_drops_the_personal_one(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    user_id = await signed_in(api, identity, "shared-catalog")
    await subscribe(user_id, Tier.ESCAPE)
    mine, platform = await _skills(agent, user_id)

    async with agent.database.session() as session:
        subscription = await resolve_subscription(session, user_id)
        private = await skills.catalog_for(
            session, user_id, subscription=subscription, max_entries=40
        )
        shared = await skills.catalog_for(
            session, user_id, subscription=subscription, max_entries=40, personal=False
        )

    assert {entry.id for entry in private} == {mine.id, platform.id}
    assert {entry.id for entry in shared} == {platform.id}


async def test_a_personal_skill_cannot_be_invoked_in_a_shared_thread(
    api: httpx2.AsyncClient,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    agent: AgentRuntime,
) -> None:
    user_id = await signed_in(api, identity, "shared-invocation")
    await subscribe(user_id, Tier.ESCAPE)
    mine, platform = await _skills(agent, user_id)

    async with agent.database.session() as session:
        subscription = await resolve_subscription(session, user_id)
        assert (
            await skills.resolve_invocation(
                session, user_id=user_id, skill_id=mine.id, subscription=subscription
            )
            == "Write it as a one-page revision sheet."
        )
        with pytest.raises(skills.SkillNotInvocableError):
            await skills.resolve_invocation(
                session,
                user_id=user_id,
                skill_id=mine.id,
                subscription=subscription,
                shared=True,
            )
        # The platform library is everyone's, so it is invocable in a shared thread too.
        assert (
            await skills.resolve_invocation(
                session,
                user_id=user_id,
                skill_id=platform.id,
                subscription=subscription,
                shared=True,
            )
            == "Explain it in plain language."
        )
