"""The signed operator surface's accounts: lookup, the overview, grants and renewal stops (§19.7).

What the staff console calls. The assertions are the founders' rules (2026-12-28) as the routes
answer them:

- **Nothing unsigned is served, or even parsed.**
- **A grant never sits on top of a plan somebody pays for** — by card, by an institution, or by a
  subscription Stripe still runs that the plan row does not show — and is refused where Stripe
  could not be asked. An account Stripe has never heard of is granted without asking it.
- **A refusal says why**: a `code` to switch on and a `message` a staff member can act on.
- **A renewal is stopped at Stripe, and recorded only once Stripe has answered.** Nothing is
  written to the plan; Stripe's own event does that.
- **A deleted account can be read and never changed.**

**Stripe is never called.** The gateway's two calls are answered by the test and recorded, so
what is asserted is what this backend decides: whether it asks, about whom, and what it does with
the answer.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import event, func, select

from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.institutions import HeldSeat, Institution, cover, provision, redeem
from eulen.accounts.models import User
from eulen.accounts.service import soft_delete
from eulen.accounts.subscriptions import (
    BillingInterval,
    EntitlementSnapshot,
    PlanGrant,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    pause,
    resolve,
    transition,
)
from eulen.billing.gateway import ProcessorUnavailableError
from eulen.billing.models import PlanRenewalStop
from eulen.billing.stripe_gateway import StripeGateway
from eulen.data.engine import Database
from tests.conftest import StubIdentityProvider, admin_signature, bearer
from tests.eulen.accounts.institution_terms import contract

ACCOUNTS = "/internal/v1/admin/accounts"
INSTITUTIONS = "/internal/v1/admin/institutions"
STAFF = "lina@aimware.test"
WHY = "Ticket T-88: a term's access for a competition winner"
NOBODY = uuid.UUID("00000000-0000-4000-8000-000000000000")
"""An id no account has. Fixed, so a parametrized test has the same name in every worker."""


# ---------------------------------------------------------------------------- harness ---


async def _get(api: httpx2.AsyncClient, target: str) -> httpx2.Response:
    """A signed read of exactly `target`: its path and its query, as sent."""
    return await api.get(
        target,
        headers={"X-Eulen-Admin-Signature": admin_signature(b"", method="GET", target=target)},
    )


async def _post(api: httpx2.AsyncClient, target: str, body: dict[str, Any]) -> httpx2.Response:
    payload = json.dumps(body).encode("utf-8")
    return await api.post(
        target,
        content=payload,
        headers={
            "X-Eulen-Admin-Signature": admin_signature(payload, method="POST", target=target),
            "Content-Type": "application/json",
        },
    )


def _act(**more: Any) -> dict[str, Any]:
    return {"operator": STAFF, "evidence": WHY} | more


async def _grant(
    api: httpx2.AsyncClient,
    user_id: uuid.UUID,
    tier: str = "pro",
    expires_at: datetime | None = None,
    **more: Any,
) -> httpx2.Response:
    body = _act(tier=tier, expires_at=None if expires_at is None else expires_at.isoformat())
    return await _post(api, f"{ACCOUNTS}/{user_id}/plan/grant", body | more)


async def _revoke(api: httpx2.AsyncClient, user_id: uuid.UUID) -> httpx2.Response:
    return await _post(api, f"{ACCOUNTS}/{user_id}/plan/grant/revoke", _act())


async def _stop(api: httpx2.AsyncClient, user_id: uuid.UUID) -> httpx2.Response:
    return await _post(api, f"{ACCOUNTS}/{user_id}/plan/renewal/stop", _act())


async def _overview(api: httpx2.AsyncClient, user_id: uuid.UUID) -> dict[str, Any]:
    response = await _get(api, f"{ACCOUNTS}/{user_id}")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _refusal(response: httpx2.Response, status_code: int, code: str) -> str:
    """Assert a refusal's status and code; its message, which every refusal has."""
    assert response.status_code == status_code, response.text
    detail = response.json()["detail"]
    assert set(detail) == {"code", "message"}
    assert detail["code"] == code
    assert detail["message"].strip()
    message: str = detail["message"]
    return message


@dataclass
class Stripe:
    """The gateway's two calls on this surface, answered by the test: every customer it was
    asked about and every subscription it was told to end, and what it says back. Set on the
    class, so the gateway the application was built with is the one recorded."""

    live: tuple[str, ...] = ()
    unreachable: bool = False
    ends: bool = True
    asked: list[str] = field(default_factory=list)
    ended: list[tuple[str, str]] = field(default_factory=list)
    during: Callable[[], Awaitable[None]] | None = None
    """Run while Stripe is "answering", to change what the caller will find afterwards."""

    async def live_subscriptions(self, customer_id: str) -> tuple[str, ...]:
        self.asked.append(customer_id)
        if self.during is not None:
            await self.during()
        if self.unreachable:
            raise ProcessorUnavailableError("APIConnectionError")
        return self.live

    async def end_at_period_end(self, subscription_id: str, *, idempotency_key: str) -> bool:
        self.ended.append((subscription_id, idempotency_key))
        return self.ends


@pytest.fixture
def stripe(monkeypatch: pytest.MonkeyPatch) -> Stripe:
    answers = Stripe()
    monkeypatch.setattr(StripeGateway, "live_subscriptions", answers.live_subscriptions)
    monkeypatch.setattr(StripeGateway, "end_at_period_end", answers.end_at_period_end)
    return answers


async def _account(database: Database, email: str | None = None, **fields: Any) -> uuid.UUID:
    async with database.session() as session:
        user = User(email=email or f"{uuid.uuid4().hex}@example.edu.jo", **fields)
        session.add(user)
        await session.flush()
        return user.id


@pytest.fixture
async def account(api: httpx2.AsyncClient, database: Database) -> uuid.UUID:
    """An account on Idle that Stripe has never heard of. Requests `api` so the application,
    and with it the account-deletion hooks it registers, exists before the account does."""
    return await _account(database)


async def _delete(database: Database, user_id: uuid.UUID) -> None:
    async with database.session() as session:
        user = await session.get(User, user_id)
        assert user is not None
        await soft_delete(session, user, datetime.now(UTC))


async def _card_plan(
    database: Database,
    user_id: uuid.UUID,
    status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
    *,
    ends_at_period_end: bool = False,
) -> datetime:
    """The account pays for Plus monthly by card: `cus_1`, `sub_1`. Its period's end."""
    period_end = datetime.now(UTC).replace(microsecond=0) + timedelta(days=20)
    async with database.session() as session:
        await transition(
            session,
            user_id,
            tier=Tier.PLUS,
            status=status,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            billing_interval=BillingInterval.MONTH,
            stripe_customer_id="cus_1",
            stripe_subscription_id="sub_1",
            current_period_end=period_end,
            ends_at_period_end=ends_at_period_end,
        )
    return period_end


async def _paused(database: Database, user_id: uuid.UUID) -> None:
    """The account's card plan ended: paused, its customer and its dead subscription on file."""
    await _card_plan(database, user_id)
    async with database.session() as session:
        await pause(session, user_id, reason=TransitionReason.CANCELLED, at=datetime.now(UTC))


async def _seat(database: Database, user_id: uuid.UUID, *, days: float = 30) -> Institution:
    """The account is on a Pro seat paid for `days` more days."""
    now = datetime.now(UTC)
    async with database.session() as session:
        provisioned = await provision(
            session, **contract(days=days), name="University of Jordan", tier=Tier.PRO, seats=3
        )
        seat = await redeem(session, key=provisioned.keys[0], user_id=user_id, now=now)
        assert seat is not None
        await cover(
            session,
            user_id,
            HeldSeat(seat=seat, institution=provisioned.institution),
            reason=TransitionReason.SEAT_REDEEMED,
            at=now,
        )
        session.expunge_all()
        return provisioned.institution


async def _count(database: Database, model: type[Any], user_id: uuid.UUID) -> int:
    async with database.session() as session:
        return int(
            await session.scalar(
                select(func.count()).select_from(model).where(model.user_id == user_id)
            )
            or 0
        )


async def _stored(database: Database, user_id: uuid.UUID) -> tuple[Tier, SubscriptionStatus]:
    async with database.session() as session:
        subscription = await resolve(session, user_id)
        return subscription.tier, subscription.status


# ---------------------------------------------------------------------------- signing ---


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"{ACCOUNTS}?email=someone@example.edu.jo"),
        ("GET", f"{ACCOUNTS}/{NOBODY}"),
        ("POST", f"{ACCOUNTS}/{NOBODY}/plan/grant"),
        ("POST", f"{ACCOUNTS}/{NOBODY}/plan/grant/revoke"),
        ("POST", f"{ACCOUNTS}/{NOBODY}/plan/renewal/stop"),
        ("GET", INSTITUTIONS),
    ],
    ids=["lookup", "overview", "grant", "revoke", "stop_renewal", "institutions"],
)
async def test_nothing_unsigned_is_served_or_parsed(
    api: httpx2.AsyncClient, method: str, path: str
) -> None:
    """A body that could not be parsed is refused as unsigned, not as invalid: the signature
    is checked first, so an anonymous caller learns nothing about what the route accepts."""
    unsigned = await api.request(method, path, content=b"{not json")
    wrongly_signed = await api.request(
        method,
        path,
        content=b"{not json",
        headers={
            "X-Eulen-Admin-Signature": admin_signature(
                b"{not json", method=method, target=path, secret="not-the-secret"
            )
        },
    )

    assert unsigned.status_code == 401
    assert wrongly_signed.status_code == 401
    assert unsigned.json() == wrongly_signed.json() == {"detail": "Unauthorized"}


async def test_a_signature_for_one_account_does_not_open_another(
    api: httpx2.AsyncClient, account: uuid.UUID
) -> None:
    """The signature covers the path: a captured grant cannot be replayed onto another id."""
    payload = json.dumps(_act(tier="max", expires_at=None)).encode()
    signed_for = f"{ACCOUNTS}/{uuid.uuid4()}/plan/grant"

    response = await api.post(
        f"{ACCOUNTS}/{account}/plan/grant",
        content=payload,
        headers={
            "X-Eulen-Admin-Signature": admin_signature(payload, method="POST", target=signed_for)
        },
    )

    assert response.status_code == 401


# ----------------------------------------------------------------------------- lookup ---


async def test_accounts_are_found_by_their_exact_address_whatever_its_case(
    api: httpx2.AsyncClient, database: Database
) -> None:
    """Exact, never a search: a partial address lists nobody. An address is not unique, and a
    deleted account keeps its own, so both are listed, the deleted one marked, newest first."""
    address = f"Lina.{uuid.uuid4().hex[:8]}@Example.edu.jo"
    earlier = datetime.now(UTC) - timedelta(days=400)
    deleted = await _account(database, address, created_at=earlier, display_name="Lina")
    await _delete(database, deleted)
    live = await _account(database, address.lower())
    await _account(database, f"x{address}")

    found = await _get(api, f"{ACCOUNTS}?email={quote(address.upper())}")
    partial = await _get(api, f"{ACCOUNTS}?email={quote(address[:-3])}")

    assert found.status_code == 200, found.text
    first, second = found.json()
    assert set(first) == {
        "user_id",
        "email",
        "display_name",
        "created_at",
        "suspended_at",
        "closed_at",
        "deleted_at",
    }
    assert (first["user_id"], first["email"], first["deleted_at"]) == (
        str(live),
        address.lower(),
        None,
    )
    assert (second["user_id"], second["email"], second["display_name"]) == (
        str(deleted),
        address,
        "Lina",
    )
    assert second["deleted_at"] is not None
    assert partial.status_code == 200
    assert partial.json() == []


async def test_a_lookup_needs_an_address(api: httpx2.AsyncClient) -> None:
    assert (await _get(api, ACCOUNTS)).status_code == 422
    assert (await _get(api, f"{ACCOUNTS}?email=")).status_code == 422


# --------------------------------------------------------------------------- overview ---


async def test_an_account_nobody_has_is_not_found(api: httpx2.AsyncClient) -> None:
    _refusal(await _get(api, f"{ACCOUNTS}/{NOBODY}"), 404, "account_not_found")
    _refusal(await _grant(api, NOBODY), 404, "account_not_found")
    _refusal(await _revoke(api, NOBODY), 404, "account_not_found")
    _refusal(await _stop(api, NOBODY), 404, "account_not_found")


async def test_an_idle_account_reads_whole_with_nothing_in_its_history(
    api: httpx2.AsyncClient, database: Database
) -> None:
    address = f"{uuid.uuid4().hex}@example.edu.jo"
    user_id = await _account(database, address, display_name="Omar")

    body = await _overview(api, user_id)

    assert set(body) == {
        "account",
        "plan",
        "grant",
        "usage",
        "plan_history",
        "grants",
        "renewal_stops",
    }
    account = body["account"]
    assert datetime.fromisoformat(account.pop("created_at")) <= datetime.now(UTC)
    assert account == {
        "user_id": str(user_id),
        "email": address,
        "email_verified_at": None,
        "display_name": "Omar",
        "role": None,
        "preferred_language": "en",
        "suspended_at": None,
        "closed_at": None,
        "deleted_at": None,
    }
    assert body["plan"] == {
        "tier": "idle",
        "status": "active",
        "payer": "none",
        "billing_interval": None,
        "current_period_end": None,
        "ends_at_period_end": False,
        "institution_id": None,
        "institution_name": None,
        "stripe_customer_id": None,
        "stripe_subscription_id": None,
    }
    assert body["grant"] is None
    assert (body["plan_history"], body["grants"], body["renewal_stops"]) == ([], [], [])


async def test_staff_read_the_usage_the_account_itself_is_shown(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """One builder for both, so the two cannot answer differently."""
    identity.issue("usage-token", subject=f"usage-token-{uuid.uuid4().hex}")
    me = await api.get("/v1/me", headers=bearer("usage-token"))
    user_id = uuid.UUID(me.json()["id"])
    assert (await _grant(api, user_id, "max")).status_code == 200

    own = await api.get("/v1/usage", headers=bearer("usage-token"))
    staff = await _overview(api, user_id)

    assert own.status_code == 200
    assert staff["usage"] == own.json()
    assert set(staff["usage"]) >= {"general", "web_search", "overage_credits"}


async def test_a_card_plan_reads_as_paid_by_card(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID
) -> None:
    period_end = await _card_plan(database, account, ends_at_period_end=True)

    body = await _overview(api, account)

    plan = body["plan"]
    assert datetime.fromisoformat(plan.pop("current_period_end")) == period_end
    assert plan == {
        "tier": "plus",
        "status": "active",
        "payer": "card",
        "billing_interval": "month",
        "ends_at_period_end": True,
        "institution_id": None,
        "institution_name": None,
        "stripe_customer_id": "cus_1",
        "stripe_subscription_id": "sub_1",
    }
    (change,) = body["plan_history"]
    assert datetime.fromisoformat(change.pop("at")) <= datetime.now(UTC)
    assert change == {
        "from_tier": "idle",
        "unknown_from_tier": None,
        "to_tier": "plus",
        "unknown_to_tier": None,
        "from_status": "active",
        "unknown_from_status": None,
        "to_status": "active",
        "unknown_to_status": None,
        "reason": "checkout",
        "unknown_reason": None,
    }


async def test_a_seat_names_its_institution(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID
) -> None:
    institution = await _seat(database, account)

    plan = (await _overview(api, account))["plan"]

    assert (plan["tier"], plan["status"], plan["payer"]) == ("pro", "institutional", "institution")
    assert plan["institution_id"] == str(institution.id)
    assert plan["institution_name"] == "University of Jordan"


async def test_the_plan_history_is_the_latest_fifty_newest_first(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID
) -> None:
    start = datetime.now(UTC) - timedelta(days=100)
    async with database.session() as session:
        session.add_all(
            EntitlementSnapshot(
                user_id=account,
                from_tier=Tier.IDLE,
                to_tier=Tier.PLUS,
                from_status=SubscriptionStatus.ACTIVE,
                to_status=SubscriptionStatus.ACTIVE,
                reason=TransitionReason.RENEWAL,
                at=start + timedelta(days=day),
                created_at=start + timedelta(days=day),
            )
            for day in range(55)
        )

    history = (await _overview(api, account))["plan_history"]

    assert len(history) == 50
    instants = [datetime.fromisoformat(change["at"]) for change in history]
    assert instants == sorted(instants, reverse=True)
    assert instants[0] == start + timedelta(days=54)


async def test_a_deleted_account_can_be_read_and_never_changed(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, stripe: Stripe
) -> None:
    """Its grant ended with the account, and reads say so; every act on it is refused."""
    assert (await _grant(api, account, "max")).status_code == 200
    await _delete(database, account)

    body = await _overview(api, account)

    assert body["account"]["deleted_at"] is not None
    assert (body["plan"]["tier"], body["plan"]["status"], body["plan"]["payer"]) == (
        "idle",
        "active",
        "none",
    )
    assert body["grant"] is None
    (ended,) = body["grants"]
    assert (ended["end_cause"], ended["ended_by"], ended["end_reason"]) == (
        "revoked",
        None,
        "The account was deleted.",
    )
    for refused in (
        await _grant(api, account),
        await _revoke(api, account),
        await _stop(api, account),
    ):
        assert "deleted" in _refusal(refused, 404, "account_not_found")
    assert await _count(database, PlanGrant, account) == 1
    assert (stripe.asked, stripe.ended) == ([], [])


# ----------------------------------------------------------------------------- grants ---


async def test_a_grant_puts_an_idle_account_on_the_plan_without_asking_stripe(
    api: httpx2.AsyncClient, account: uuid.UUID, stripe: Stripe
) -> None:
    """The account has no Stripe customer, so there is nothing Stripe could hold for it."""
    until = datetime.now(UTC).replace(microsecond=0) + timedelta(days=90)

    response = await _grant(api, account, "max", until)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"changed", "account"}
    assert body["changed"] is True
    overview = body["account"]
    assert overview == await _overview(api, account)
    plan = overview["plan"]
    assert datetime.fromisoformat(plan.pop("current_period_end")) == until
    assert plan == {
        "tier": "max",
        "status": "granted",
        "payer": "grant",
        "billing_interval": None,
        "ends_at_period_end": False,
        "institution_id": None,
        "institution_name": None,
        "stripe_customer_id": None,
        "stripe_subscription_id": None,
    }
    grant = overview["grant"]
    assert set(grant) == {"grant_id", "tier", "expires_at", "granted_by", "reason", "granted_at"}
    assert (grant["tier"], grant["granted_by"], grant["reason"]) == ("max", STAFF, WHY)
    assert datetime.fromisoformat(grant["expires_at"]) == until
    (recorded,) = overview["grants"]
    assert recorded == grant | {
        "ended_at": None,
        "end_cause": None,
        "ended_by": None,
        "end_reason": None,
    }
    assert [change["reason"] for change in overview["plan_history"]] == ["granted"]
    assert stripe.asked == []


async def test_a_grant_with_no_end_has_none(api: httpx2.AsyncClient, account: uuid.UUID) -> None:
    body = (await _grant(api, account, "plus", None)).json()

    assert body["account"]["grant"]["expires_at"] is None
    assert body["account"]["plan"]["current_period_end"] is None


async def test_a_paused_account_is_granted_once_stripe_says_nothing_still_runs(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, stripe: Stripe
) -> None:
    """It has a customer, so Stripe is asked about exactly that customer first."""
    await _paused(database, account)

    response = await _grant(api, account, "pro")

    assert response.status_code == 200, response.text
    plan = response.json()["account"]["plan"]
    assert (plan["tier"], plan["status"], plan["payer"]) == ("pro", "granted", "grant")
    assert (plan["stripe_customer_id"], plan["stripe_subscription_id"]) == ("cus_1", None)
    assert stripe.asked == ["cus_1"]


@pytest.mark.parametrize(
    ("status", "ends_at_period_end"),
    [
        (SubscriptionStatus.ACTIVE, False),
        (SubscriptionStatus.PAST_DUE, False),
        (SubscriptionStatus.ACTIVE, True),
    ],
)
async def test_a_card_plan_in_force_refuses_a_grant(
    api: httpx2.AsyncClient,
    database: Database,
    account: uuid.UUID,
    stripe: Stripe,
    status: SubscriptionStatus,
    ends_at_period_end: bool,
) -> None:
    """Paid, being retried, or set to end: refused on the plan row alone, before Stripe."""
    await _card_plan(database, account, status, ends_at_period_end=ends_at_period_end)

    _refusal(await _grant(api, account), 409, "card_plan_in_force")

    assert await _stored(database, account) == (Tier.PLUS, status)
    assert await _count(database, PlanGrant, account) == 0
    assert stripe.asked == []


async def test_a_seat_still_paid_for_refuses_a_grant(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID
) -> None:
    await _seat(database, account)

    _refusal(await _grant(api, account), 409, "seat_in_force")

    assert await _stored(database, account) == (Tier.PRO, SubscriptionStatus.INSTITUTIONAL)
    assert await _count(database, PlanGrant, account) == 0


async def test_a_subscription_stripe_still_runs_refuses_a_grant(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, stripe: Stripe
) -> None:
    """The plan row says the card plan ended; Stripe says a subscription still runs. Granting
    would leave it charging beside a free plan, and the staff member is told which it is."""
    await _paused(database, account)
    stripe.live = ("sub_still_running",)

    message = _refusal(await _grant(api, account), 409, "stripe_subscription_live")

    assert "sub_still_running" in message
    assert await _stored(database, account) == (Tier.PLUS, SubscriptionStatus.PAUSED)
    assert await _count(database, PlanGrant, account) == 0


async def test_a_grant_is_refused_where_stripe_cannot_be_reached(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, stripe: Stripe
) -> None:
    await _paused(database, account)
    stripe.unreachable = True

    _refusal(await _grant(api, account), 503, "stripe_unavailable")

    assert await _stored(database, account) == (Tier.PLUS, SubscriptionStatus.PAUSED)
    assert await _count(database, PlanGrant, account) == 0


async def test_a_grant_is_refused_where_stripe_is_not_configured_and_the_account_has_a_customer(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID
) -> None:
    """The suite's gateway holds no key, as a deployment without Stripe does. An account with
    a customer cannot be vouched for there; one without is granted (the tests above)."""
    await _paused(database, account)

    _refusal(await _grant(api, account), 503, "stripe_unavailable")

    assert await _count(database, PlanGrant, account) == 0


async def test_a_checkout_that_completed_while_stripe_answered_refuses_the_grant(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, stripe: Stripe
) -> None:
    """What was decided before Stripe was asked is asked again under the plan's lock."""
    await _paused(database, account)

    async def checkout_completes() -> None:
        async with database.session() as session:
            await transition(
                session,
                account,
                tier=Tier.MAX,
                status=SubscriptionStatus.ACTIVE,
                reason=TransitionReason.CHECKOUT,
                at=datetime.now(UTC),
                stripe_subscription_id="sub_new",
            )

    stripe.during = checkout_completes

    _refusal(await _grant(api, account), 409, "card_plan_in_force")

    assert await _stored(database, account) == (Tier.MAX, SubscriptionStatus.ACTIVE)
    assert await _count(database, PlanGrant, account) == 0


async def test_a_customer_made_while_the_grant_was_decided_refuses_it(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, stripe: Stripe
) -> None:
    """Stripe was not asked about a customer the account did not have a moment ago: a checkout
    began. Nothing is granted on what Stripe was never asked, and the remedy is to ask again."""
    await _paused(database, account)

    async def another_customer() -> None:
        async with database.session() as session:
            subscription = await resolve(session, account, for_update=True)
            subscription.stripe_customer_id = "cus_2"

    stripe.during = another_customer

    assert "again" in _refusal(await _grant(api, account), 503, "stripe_unavailable")
    assert await _count(database, PlanGrant, account) == 0

    stripe.during = None
    assert (await _grant(api, account)).status_code == 200
    assert stripe.asked == ["cus_1", "cus_2"]


async def test_the_same_grant_again_changes_nothing_and_does_not_ask_stripe_again(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, stripe: Stripe
) -> None:
    """A repeat is answered from what is already recorded, so it is safe to send again even
    while Stripe is down."""
    await _paused(database, account)
    until = datetime.now(UTC).replace(microsecond=0) + timedelta(days=30)
    first = await _grant(api, account, "pro", until)
    stripe.unreachable = True

    again = await _grant(api, account, "pro", until, operator="omar@aimware.test")

    assert first.json()["changed"] is True
    assert again.status_code == 200, again.text
    assert again.json()["changed"] is False
    assert again.json()["account"] == first.json()["account"]
    assert await _count(database, PlanGrant, account) == 1
    assert stripe.asked == ["cus_1"]


async def test_a_new_grant_replaces_the_open_one(
    api: httpx2.AsyncClient, account: uuid.UUID
) -> None:
    await _grant(api, account, "plus")

    response = await _grant(
        api, account, "max", operator="omar@aimware.test", evidence="Ticket T-91: raised to Max"
    )

    body = response.json()
    assert body["changed"] is True
    new, old = body["account"]["grants"]
    assert body["account"]["grant"]["grant_id"] == new["grant_id"]
    assert (new["tier"], new["granted_by"], new["ended_at"]) == ("max", "omar@aimware.test", None)
    assert old["ended_at"] is not None
    assert (old["tier"], old["end_cause"], old["ended_by"], old["end_reason"]) == (
        "plus",
        "replaced",
        "omar@aimware.test",
        "Ticket T-91: raised to Max",
    )
    assert body["account"]["plan"]["tier"] == "max"


@pytest.mark.parametrize(
    "body",
    [
        _act(tier="idle", expires_at=None),
        _act(tier="platinum", expires_at=None),
        _act(tier="pro"),
        _act(tier="pro", expires_at="2099-01-01T00:00:00"),
        _act(tier="pro", expires_at="soon"),
        _act(tier="pro", expires_at=None, until="2099-01-01T00:00:00Z"),
        {"tier": "pro", "expires_at": None, "evidence": WHY},
        {"tier": "pro", "expires_at": None, "operator": STAFF},
        _act(tier="pro", expires_at=None, operator="  "),
        _act(tier="pro", expires_at=None, evidence=""),
    ],
    ids=[
        "idle",
        "no_such_plan",
        "end_not_stated",
        "end_without_offset",
        "end_not_a_date",
        "unknown_field",
        "no_operator",
        "no_evidence",
        "blank_operator",
        "blank_evidence",
    ],
)
async def test_a_grant_that_is_not_well_formed_is_refused_whole(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, body: dict[str, Any]
) -> None:
    response = await _post(api, f"{ACCOUNTS}/{account}/plan/grant", body)

    assert response.status_code == 422, response.text
    assert await _count(database, PlanGrant, account) == 0


async def test_a_grant_cannot_end_in_the_past(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID
) -> None:
    response = await _grant(api, account, "pro", datetime.now(UTC) - timedelta(minutes=1))

    _refusal(response, 422, "expiry_not_in_future")
    assert await _count(database, PlanGrant, account) == 0


# ---------------------------------------------------------------------------- revoking ---


async def test_revoking_a_grant_returns_the_account_to_idle_at_once(
    api: httpx2.AsyncClient, account: uuid.UUID
) -> None:
    await _grant(api, account, "max")

    response = await _post(
        api,
        f"{ACCOUNTS}/{account}/plan/grant/revoke",
        _act(operator="omar@aimware.test", evidence="Ticket T-92: given in error"),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["changed"] is True
    overview = body["account"]
    assert (overview["plan"]["tier"], overview["plan"]["status"], overview["plan"]["payer"]) == (
        "idle",
        "active",
        "none",
    )
    assert overview["grant"] is None
    (ended,) = overview["grants"]
    assert ended["ended_at"] is not None
    assert (ended["end_cause"], ended["ended_by"], ended["end_reason"]) == (
        "revoked",
        "omar@aimware.test",
        "Ticket T-92: given in error",
    )
    assert [change["reason"] for change in overview["plan_history"]] == [
        "grant_revoked",
        "granted",
    ]


async def test_revoking_where_no_grant_is_open_changes_nothing(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID
) -> None:
    """Twice, and on a plan an institution pays for: staff cannot end that plan from here."""
    await _grant(api, account)
    assert (await _revoke(api, account)).json()["changed"] is True
    again = await _revoke(api, account)
    seated = await _account(database)
    await _seat(database, seated)

    on_a_seat = await _revoke(api, seated)

    assert (again.status_code, again.json()["changed"]) == (200, False)
    assert len(again.json()["account"]["grants"]) == 1
    assert (on_a_seat.status_code, on_a_seat.json()["changed"]) == (200, False)
    assert on_a_seat.json()["account"]["plan"]["status"] == "institutional"
    assert await _stored(database, seated) == (Tier.PRO, SubscriptionStatus.INSTITUTIONAL)


@pytest.mark.parametrize(
    "body",
    [{"operator": STAFF}, {"evidence": WHY}, _act(tier="pro")],
    ids=["no_evidence", "no_operator", "unknown_field"],
)
async def test_an_act_names_who_and_why_and_nothing_else(
    api: httpx2.AsyncClient, account: uuid.UUID, body: dict[str, Any]
) -> None:
    for act in ("plan/grant/revoke", "plan/renewal/stop"):
        assert (await _post(api, f"{ACCOUNTS}/{account}/{act}", body)).status_code == 422


# ----------------------------------------------------------------------- renewal stops ---


@pytest.mark.parametrize("status", [SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE])
async def test_stopping_a_renewal_asks_stripe_and_records_who_asked(
    api: httpx2.AsyncClient,
    database: Database,
    account: uuid.UUID,
    stripe: Stripe,
    status: SubscriptionStatus,
) -> None:
    """Stripe ends the plan at its period end. The plan row is not written: it still reads as
    renewing until Stripe's own event says otherwise, and access is untouched."""
    await _card_plan(database, account, status)

    response = await _stop(api, account)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["changed"] is True
    ((subscription_id, key),) = stripe.ended
    assert subscription_id == "sub_1"
    assert key.startswith("staff-renewal-stop:sub_1:")
    (stop,) = body["account"]["renewal_stops"]
    assert datetime.fromisoformat(stop.pop("stopped_at")) <= datetime.now(UTC)
    assert uuid.UUID(stop.pop("stop_id")).version == 4
    assert stop == {"stripe_subscription_id": "sub_1", "stopped_by": STAFF, "reason": WHY}
    plan = body["account"]["plan"]
    assert (plan["tier"], plan["status"], plan["payer"]) == ("plus", status.value, "card")
    assert plan["ends_at_period_end"] is False
    async with database.session() as session:
        assert (await resolve(session, account)).ends_at_period_end is False


async def test_a_second_stop_before_stripes_event_is_asked_under_a_key_of_its_own(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, stripe: Stripe
) -> None:
    """Stripe replays what it saved under a key, so each request has its own."""
    await _card_plan(database, account)

    await _stop(api, account)
    await _stop(api, account)

    (first, second) = stripe.ended
    assert first[0] == second[0] == "sub_1"
    assert first[1] != second[1]
    assert await _count(database, PlanRenewalStop, account) == 2


async def test_a_plan_already_set_to_end_is_not_stopped_again(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, stripe: Stripe
) -> None:
    await _card_plan(database, account, ends_at_period_end=True)

    response = await _stop(api, account)

    assert response.status_code == 200, response.text
    assert response.json()["changed"] is False
    assert response.json()["account"]["plan"]["ends_at_period_end"] is True
    assert stripe.ended == []
    assert await _count(database, PlanRenewalStop, account) == 0


@pytest.mark.parametrize("plan", ["idle", "paused", "institution", "grant"])
async def test_only_a_card_plan_in_force_has_a_renewal_to_stop(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, stripe: Stripe, plan: str
) -> None:
    """Idle and a paused plan have nothing running; a seat is the institution's, and not
    staff's to end from here; a granted plan is revoked, not stopped."""
    if plan == "paused":
        await _paused(database, account)
    elif plan == "institution":
        await _seat(database, account)
    elif plan == "grant":
        assert (await _grant(api, account)).status_code == 200
    before = await _stored(database, account)

    message = _refusal(await _stop(api, account), 409, "no_card_plan")

    assert ("institution" in message) is (plan == "institution")
    assert ("grant" in message) is (plan == "grant")
    assert await _stored(database, account) == before
    assert stripe.ended == []
    assert await _count(database, PlanRenewalStop, account) == 0


async def test_a_stop_stripe_did_not_confirm_records_nothing_and_says_so(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID, stripe: Stripe
) -> None:
    await _card_plan(database, account)
    stripe.ends = False

    message = _refusal(await _stop(api, account), 503, "stripe_unavailable")

    assert "nothing was recorded" in message
    assert len(stripe.ended) == 1
    assert await _count(database, PlanRenewalStop, account) == 0
    assert (await _overview(api, account))["renewal_stops"] == []


async def test_a_stop_is_refused_where_stripe_is_not_configured(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID
) -> None:
    await _card_plan(database, account)

    _refusal(await _stop(api, account), 503, "stripe_unavailable")

    assert await _count(database, PlanRenewalStop, account) == 0


# ------------------------------------------------------------------------ institutions ---


async def _institution(database: Database, name: str, *, age_days: int, seats: int = 2) -> Any:
    async with database.session() as session:
        provisioned = await provision(
            session, **contract(days=30 + age_days), name=name, tier=Tier.PLUS, seats=seats
        )
        provisioned.institution.created_at = datetime.now(UTC) - timedelta(days=age_days)
        session.expunge_all()
        return provisioned


async def test_every_institution_is_listed_newest_first_with_its_seats_and_its_admin(
    api: httpx2.AsyncClient, database: Database, account: uuid.UUID
) -> None:
    older = await _institution(database, "Yarmouk University", age_days=300, seats=3)
    newer = await _institution(database, "University of Jordan", age_days=5)
    admin = await _account(database, "registrar@example.edu.jo")
    async with database.session() as session:
        institution = await session.get(Institution, older.institution.id)
        assert institution is not None
        institution.admin_user_id = admin
        seat = await redeem(session, key=older.keys[0], user_id=account, now=datetime.now(UTC))
        assert seat is not None
        paid_through = seat.paid_through

    response = await _get(api, INSTITUTIONS)

    assert response.status_code == 200, response.text
    first, second = response.json()
    assert first == {
        "institution_id": str(newer.institution.id),
        "name": "University of Jordan",
        "tier": "plus",
        "status": "active",
        "seats": 2,
        "seats_redeemed": 0,
        "paid_through": first["paid_through"],
        "admin_email": None,
        "admin_deleted": None,
    }
    assert datetime.fromisoformat(second.pop("paid_through")) == paid_through
    assert second == {
        "institution_id": str(older.institution.id),
        "name": "Yarmouk University",
        "tier": "plus",
        "status": "active",
        "seats": 3,
        "seats_redeemed": 1,
        "admin_email": "registrar@example.edu.jo",
        "admin_deleted": False,
    }

    await _delete(database, admin)
    listed = (await _get(api, INSTITUTIONS)).json()
    assert (listed[1]["admin_email"], listed[1]["admin_deleted"]) == (
        "registrar@example.edu.jo",
        True,
    )


async def test_no_institution_is_an_empty_list(api: httpx2.AsyncClient) -> None:
    response = await _get(api, INSTITUTIONS)

    assert (response.status_code, response.json()) == (200, [])


async def test_the_list_costs_the_same_however_many_institutions_there_are(
    api: httpx2.AsyncClient, api_app: FastAPI, database: Database
) -> None:
    """One query for the list, not one per institution for its seats and its admin."""
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, AccountsRuntime)
    statements: list[str] = []

    def record(_connection: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    async def reads() -> int:
        statements.clear()
        assert (await _get(api, INSTITUTIONS)).status_code == 200
        return len(statements)

    engine = runtime.database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        await _institution(database, "One", age_days=1)
        one = await reads()
        for number in range(4):
            await _institution(database, f"More {number}", age_days=2 + number)
        five = await reads()
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert len((await _get(api, INSTITUTIONS)).json()) == 5
    assert one == five == 1
