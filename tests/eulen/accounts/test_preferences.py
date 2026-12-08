"""§9.5's dial on the wire, and Council's own (§13.4): stored, published, and refused where
the tier says no.

**The refusal is the point.** On Idle, High is *visible but locked* — `GET /v1/capabilities`
publishes the ceiling so a client can render the lock honestly, and this route refuses the
parameter if it arrives anyway. A gate a client is trusted to apply is not a gate (§5.3),
and both halves have to be true at once: publishing without enforcing leaves the door open,
and enforcing without publishing makes a locked option look like a bug.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
import pytest
from fastapi import status

from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from tests.conftest import StubIdentityProvider, bearer

TOKEN = "reasoning-student"

Subscribe = Callable[..., Awaitable[Subscription]]


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    """An account created the way every account is: by its first authenticated request."""
    identity.issue(TOKEN)
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


async def _preferences(api: httpx2.AsyncClient, **fields: Any) -> httpx2.Response:
    return await api.patch("/v1/me/preferences", json=fields, headers=bearer(TOKEN))


async def _me(api: httpx2.AsyncClient) -> dict[str, Any]:
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    body: dict[str, Any] = response.json()
    return body


async def test_a_new_account_starts_at_the_decided_default(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """No account is ever without a setting: every turn is generated at some intensity."""
    assert (await _me(api))["reasoning_default"] == "high"


async def test_a_student_may_move_the_dial_within_their_tier(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    response = await _preferences(api, reasoning_default="low")

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["reasoning_default"] == "low"


async def test_idle_is_refused_the_top_level_rather_than_quietly_downgraded(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§9.5's server-side refusal.

    Refused rather than silently set to another level: a student who asked for one and was
    quietly given something else would have a setting that lies to them, which is a worse
    outcome than a refusal naming the reason.
    """
    response = await _preferences(api, reasoning_default="max")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["error"]["code"] == "not_entitled"


async def test_a_refused_dial_change_stores_nothing(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """A refusal that half-applied would be worse than one that did not apply at all."""
    await _preferences(api, reasoning_default="max")

    assert (await _me(api))["reasoning_default"] == "high"


async def test_a_paid_tier_may_select_the_top_level(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Subscribe
) -> None:
    await subscribe(student, Tier.PLUS)

    response = await _preferences(api, reasoning_default="max")

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["reasoning_default"] == "max"


async def test_a_level_the_served_model_does_not_offer_is_invalid_not_aliased(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Subscribe
) -> None:
    """`medium` is what the previous ladder sent, and DeepSeek silently runs it as `high`: it
    is refused as invalid at every tier rather than stored or mapped onto a neighbour."""
    await subscribe(student, Tier.MAX)

    response = await _preferences(api, reasoning_default="medium")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert (await _me(api))["reasoning_default"] == "high"


async def test_a_paused_subscriber_is_gated_at_idles_ceiling(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Subscribe
) -> None:
    """§19.5 and §32.58: dormancy is computed, and the dial follows it.

    The stored value is untouched by the pause — nothing is rewritten on downgrade — so a
    resume restores exactly what the student had. What changes is the answer the gate
    gives while the plan is paused.
    """
    await subscribe(student, Tier.PLUS)
    await _preferences(api, reasoning_default="max")
    await subscribe(student, Tier.PLUS, SubscriptionStatus.PAUSED)

    stored = await _me(api)
    refused = await _preferences(api, reasoning_default="max")

    assert stored["reasoning_default"] == "max", "nothing is rewritten on a pause"
    assert refused.status_code == status.HTTP_403_FORBIDDEN


async def test_the_capabilities_endpoint_publishes_the_ceiling_the_server_enforces(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Visible but locked (§9.5): the client can render the lock rather than guess."""
    response = await api.get("/v1/capabilities", headers=bearer(TOKEN))

    body = response.json()
    assert body["capabilities"]["reasoning_ceiling"] == "below_highest"
    assert body["capabilities"]["reasoning_levels"] == ["none", "low", "high"]
    assert body["tiers"]["plus"]["reasoning_ceiling"] == "all"
    assert body["tiers"]["plus"]["reasoning_levels"] == ["none", "low", "high", "max"]
    assert body["reasoning"] == {"levels": ["none", "low", "high", "max"], "default": "high"}


async def test_each_preference_is_independently_optional(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """A student changing their language does not restate their reasoning setting."""
    await _preferences(api, reasoning_default="low")

    response = await _preferences(api, preferred_language="ar")

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["preferred_language"] == "ar"
    assert response.json()["reasoning_default"] == "low"


async def test_an_empty_preference_patch_changes_nothing(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Absence is not a request to clear: neither preference has an unset state."""
    response = await _preferences(api)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["reasoning_default"] == "high"
    assert response.json()["preferred_language"] == "en"


async def test_an_unknown_preference_is_a_validation_error(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """`extra="forbid"`: a setting that appears to save and changes nothing is worse."""
    response = await _preferences(api, reasoning="high")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# ------------------------------------------------------------------ Council's own dial ---


async def test_a_new_account_starts_councils_dial_at_the_decided_default(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§13.4's separate stored preference is part of the account, rendered like the Chat dial."""
    assert (await _me(api))["council_reasoning_default"] == "high"


async def test_a_council_plan_sets_councils_dial_apart_from_the_chat_dial(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Subscribe
) -> None:
    """§13.4: "a student might run everyday Chat at `high` and push Council to `max`" — two
    settings that vary independently, each stored and returned as itself."""
    await subscribe(student, Tier.MAX)

    response = await _preferences(api, reasoning_default="low", council_reasoning_default="max")

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.json()["reasoning_default"] == "low"
    assert response.json()["council_reasoning_default"] == "max"
    stored = await _me(api)
    assert (stored["reasoning_default"], stored["council_reasoning_default"]) == ("low", "max")

    await _preferences(api, reasoning_default="high")

    assert (await _me(api))["council_reasoning_default"] == "max", "Chat's dial moved alone"


async def test_a_plan_without_council_is_refused_councils_dial_and_stores_nothing(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Subscribe
) -> None:
    """Council is part of one plan (§13.5): elsewhere there is no Council to set a dial for, so
    the setting is refused with the entitlement error rather than stored — even at a level the
    plan's Chat dial may use."""
    await subscribe(student, Tier.PLUS)

    response = await _preferences(api, council_reasoning_default="low")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["error"]["code"] == "not_entitled"
    assert (await _me(api))["council_reasoning_default"] == "high"


async def test_councils_dial_takes_only_levels_the_served_model_offers(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Subscribe
) -> None:
    """Invalid on every plan, before any gate is asked, and never mapped onto a neighbour."""
    await subscribe(student, Tier.MAX)

    response = await _preferences(api, council_reasoning_default="medium")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert "council_reasoning_default" in response.text
    assert (await _me(api))["council_reasoning_default"] == "high"


async def test_a_refused_council_dial_leaves_the_rest_of_the_patch_unapplied(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """One body, one decision: a refusal that half-applied would be worse than none."""
    response = await _preferences(api, reasoning_default="low", council_reasoning_default="low")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert (await _me(api))["reasoning_default"] == "high"


async def test_a_paused_council_subscriber_keeps_the_dial_and_is_refused_a_change(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Subscribe
) -> None:
    """§32.58's computed dormancy, as for the Chat dial: nothing is rewritten on a pause, so a
    resume restores exactly what the student had; the gate answers for the paused plan."""
    await subscribe(student, Tier.MAX)
    await _preferences(api, council_reasoning_default="max")
    await subscribe(student, Tier.MAX, SubscriptionStatus.PAUSED)

    stored = await _me(api)
    refused = await _preferences(api, council_reasoning_default="low")

    assert stored["council_reasoning_default"] == "max", "nothing is rewritten on a pause"
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert (await _me(api))["council_reasoning_default"] == "max"
