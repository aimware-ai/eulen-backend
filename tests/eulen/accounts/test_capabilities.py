"""`GET /v1/capabilities` and `GET /v1/usage`, against the real application (§18.8,
§19.3, §26.2).

Both routes exist to stop a client keeping its own copy of something the server owns, so
what is asserted here is agreement rather than shape:

- **The published matrix is the matrix the server gates on.** Every tier's row is
  compared field by field against `MATRIX` — not only the caller's own row, because
  §10.1 of the blueprint shows all four plans together and a client that had to assemble
  the comparison itself would be carrying the copy this endpoint exists to prevent.
- **A paused subscriber is described, not erased** (§19.5, §32.58). `tier` and
  `held_tier` differ, `dormant` says why, and nothing had to be deleted to produce that.
- **Two budgets, never one bar** (§18.2). The general pool and the web-search quota are
  separate objects with separate windows, and reading them spends nothing.
- **Prices are Stripe's or absent** (§19.3, §32.44). An unconfigured processor publishes
  an empty catalogue rather than a hardcoded amount.

Stripe is never called. The one priced test seeds the gateway's own price cache, so the
catalogue's cached read is the real one and the network path is simply never reached.
"""

from __future__ import annotations

import ipaddress
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from redis.exceptions import ConnectionError as RedisConnectionError

from config import Environment, load_settings
from eulen.accounts import grants
from eulen.accounts.capabilities import DEFAULT_BILLING_INTERVAL, CapabilityMatrix
from eulen.accounts.credits import Budget
from eulen.accounts.dependencies import STATE_ATTRIBUTE, AccountsRuntime
from eulen.accounts.entitlements import (
    MATRIX,
    AllowanceKind,
    DeepResearchAccess,
    allowance_kind,
    capacities_for,
    deep_research_run_cap,
    permits,
    permitted_levels,
)
from eulen.accounts.errors import ErrorCode
from eulen.accounts.institutions import HeldSeat, cover, provision, redeem
from eulen.accounts.metering import ACTION_POOL, Action, Pool
from eulen.accounts.reasoning import reasoning_levels
from eulen.accounts.subscriptions import (
    BillingInterval,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    pause,
    transition,
)
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.billing.catalogue import PlanCatalogue
from eulen.billing.factories import build_stripe_gateway
from eulen.billing.stripe_gateway import StripeGateway
from eulen.data.engine import Database
from eulen.data.redis import Cache
from eulen.workspace.card_generation import GENERATION_ACTION
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.accounts.institution_terms import contract
from tests.eulen.accounts.test_credits import drain

TOKEN = "student-token"
PLUS_YEAR = "price_plus_year_test"


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    """An account created the way every account is: by its first authenticated request.

    A subject of the test's own: §6.4's per-principal limiter counts in a one-minute Redis
    window that outlives the test's database, and this module authenticates every request
    through one token — sixteen tests' worth of them. One shared subject pours them into one
    window, which a targeted selection (back-to-back rather than spread across the full
    gate) reaches, and the suite then rate-limits itself. `chat/test_routes.py` states the
    same rule.
    """
    identity.issue(TOKEN, subject=f"{TOKEN}-{uuid.uuid4().hex}")
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == 200
    return uuid.UUID(response.json()["id"])


async def _capabilities(api: httpx2.AsyncClient) -> dict[str, Any]:
    response = await api.get("/v1/capabilities", headers=bearer(TOKEN))
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


async def _usage(api: httpx2.AsyncClient) -> dict[str, Any]:
    response = await api.get("/v1/usage", headers=bearer(TOKEN))
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


# ------------------------------------------------------- GET /v1/capabilities ---


async def test_a_new_account_is_told_it_is_on_idle(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§19.2: no subscription row *is* Idle, and the endpoint says so plainly rather
    than reporting an absent plan a client would have to interpret."""
    body = await _capabilities(api)

    assert body["tier"] == Tier.IDLE
    assert body["held_tier"] == Tier.IDLE
    assert body["status"] == SubscriptionStatus.ACTIVE
    assert body["dormant"] is False


def _expected(tier: Tier, name: str) -> Any:
    """What `MATRIX` says a tier's published field is. `reasoning_levels` is the one field the
    row does not hold directly: the served model's levels cut at the row's ceiling."""
    if name == "reasoning_levels":
        levels = reasoning_levels(load_settings(Environment.TEST))
        return list(permitted_levels(MATRIX[tier], levels))
    if name == "card_generation":
        return permits(MATRIX[tier], GENERATION_ACTION)
    if name == "writer_drafting":
        return permits(MATRIX[tier], Action.WRITER_DRAFT)
    return getattr(MATRIX[tier], name)


async def test_card_generation_is_published_from_the_gate_generation_is_admitted_by(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Idle studies and writes sets but has no generation; every paid plan has it. Read from the
    same `permits` call `reserve` makes for the action generation holds, so the two cannot
    disagree."""
    body = await _capabilities(api)

    assert body["capabilities"]["card_generation"] is False
    assert {tier: row["card_generation"] for tier, row in body["tiers"].items()} == {
        Tier.IDLE.value: False,
        Tier.PLUS.value: True,
        Tier.PRO.value: True,
        Tier.MAX.value: True,
    }
    assert {row["card_sets"] for row in body["tiers"].values()} == {True}


async def test_writer_drafting_is_published_from_the_gate_a_draft_is_admitted_by(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Idle has the document canvas but not drafting into it (§32.110: its one free session is a
    chat turn); every paid plan drafts. Read from the same `permits` call `reserve` makes for
    `writer_draft`, so a client showing "Ask Eulen" locked is told exactly what a draft would be
    refused."""
    body = await _capabilities(api)

    assert body["capabilities"]["writer_drafting"] is False
    assert body["capabilities"]["writer"] == "document"
    assert {tier: row["writer_drafting"] for tier, row in body["tiers"].items()} == {
        Tier.IDLE.value: False,
        Tier.PLUS.value: True,
        Tier.PRO.value: True,
        Tier.MAX.value: True,
    }


async def test_the_callers_own_row_is_their_tiers_row(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """The gate and the disclosure read the same table, so an Idle account is told
    exactly what an Idle account may do."""
    body = await _capabilities(api)

    for name in CapabilityMatrix.model_fields:
        assert body["capabilities"][name] == _expected(Tier.IDLE, name), name


async def test_every_tier_is_published_not_only_the_callers(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§10.1 of the blueprint shows the four plans together with Plus visually central, so a client
    rendering that comparison needs every row.

    Serving them is what stops it keeping its own copy — which is the exact failure
    §26.2's endpoint exists to prevent — so this asserts the whole matrix, field by
    field, against the one the server gates on.
    """
    body = await _capabilities(api)

    assert set(body["tiers"]) == {tier.value for tier in Tier}
    for tier in Tier:
        published = body["tiers"][tier.value]
        for name in CapabilityMatrix.model_fields:
            assert published[name] == _expected(tier, name), (tier, name)


async def test_an_upgraded_account_is_told_what_it_bought(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The row served follows the plan, so a Plus subscriber is not still being told
    Idle's answer by a response assembled at signup."""
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
        )

    body = await _capabilities(api)

    assert body["tier"] == Tier.PLUS
    assert body["held_tier"] == Tier.PLUS
    for name in CapabilityMatrix.model_fields:
        assert body["capabilities"][name] == _expected(Tier.PLUS, name), name


async def test_a_paused_subscriber_is_described_rather_than_emptied(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.5 and §32.58: dormancy is computed at use time, never materialised.

    The two tiers differ and `dormant` says why — which is what lets a client say "your
    tasks are paused, not gone" instead of showing a Max subscriber an empty room.
    """
    now = datetime.now(UTC)
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.MAX,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=now,
        )
    async with database.session() as session:
        await pause(
            session, student, reason=TransitionReason.PAYMENT_FAILED, at=now + timedelta(minutes=1)
        )

    body = await _capabilities(api)

    assert body["tier"] == Tier.IDLE
    assert body["held_tier"] == Tier.MAX
    assert body["status"] == SubscriptionStatus.PAUSED
    assert body["dormant"] is True
    assert body["capabilities"]["council"] is MATRIX[Tier.IDLE].council


async def test_both_pools_caps_are_published(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§18.1–§18.2: two budgets with their own capacities, so no client hardcodes a
    number that a recalibration would leave stale."""
    body = await _capabilities(api)
    settings = _accounts(api_app).settings

    limits = {row["pool"]: row for row in body["limits"]}
    assert set(limits) == {Pool.GENERAL.value, Pool.WEB_SEARCH.value}
    for pool in (Pool.GENERAL, Pool.WEB_SEARCH):
        capacities = capacities_for(settings, Tier.IDLE, pool)
        assert Decimal(limits[pool.value]["capacity_5h"]) == capacities.five_hour
        assert Decimal(limits[pool.value]["capacity_5d"]) == capacities.five_day


async def test_every_tiers_caps_are_published_as_enforced(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """Plus and Pro share a matrix row, so what separates them is what they hold. Every tier's
    capacities are published, read with the function the windows are enforced with, so a
    comparison never has to know them itself — and the caller's own `limits` are its row."""
    body = await _capabilities(api)
    settings = _accounts(api_app).settings

    assert set(body["tier_limits"]) == {tier.value for tier in Tier}
    for tier in Tier:
        published = {row["pool"]: row for row in body["tier_limits"][tier.value]}
        assert set(published) == {Pool.GENERAL.value, Pool.WEB_SEARCH.value}
        for pool in (Pool.GENERAL, Pool.WEB_SEARCH):
            capacities = capacities_for(settings, tier, pool)
            assert Decimal(published[pool.value]["capacity_5h"]) == capacities.five_hour
            assert Decimal(published[pool.value]["capacity_5d"]) == capacities.five_day
    assert body["tier_limits"][Tier.IDLE.value] == body["limits"]


async def test_each_tiers_allowance_says_whether_its_windows_are_its_limit(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Idle publishes windows like every tier, but its limit is one free session per account
    (§32.110). A comparison told only `tier_limits` would show Idle holding more than Plus, so
    each tier says what it is held to — read from the function the tier gate holds Idle to its
    session with, and agreeing with that gate."""
    body = await _capabilities(api)

    assert body["allowances"] == {
        Tier.IDLE.value: AllowanceKind.FREE_SESSION.value,
        Tier.PLUS.value: AllowanceKind.WINDOWS.value,
        Tier.PRO.value: AllowanceKind.WINDOWS.value,
        Tier.MAX.value: AllowanceKind.WINDOWS.value,
    }
    for tier in Tier:
        assert body["allowances"][tier.value] == allowance_kind(tier).value
        # A free-session tier is the one held to the session's actions; a windows tier is not.
        held_to_session = not permits(MATRIX[tier], Action.WRITER_DRAFT)
        assert held_to_session is (allowance_kind(tier) is AllowanceKind.FREE_SESSION), tier


async def test_limited_deep_research_publishes_its_run_cap(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """`limited` is given its number — the cap the start endpoint refuses past — and a tier
    that has none or all of it gets null, never a number it does not have."""
    body = await _capabilities(api)
    settings = _accounts(api_app).settings

    runs = body["deep_research_runs_per_5d"]
    assert set(runs) == {tier.value for tier in Tier}
    for tier, row in MATRIX.items():
        if row.deep_research is DeepResearchAccess.LIMITED:
            assert runs[tier.value] == deep_research_run_cap(settings, tier)
        else:
            assert runs[tier.value] is None
    assert runs[Tier.PLUS.value] == settings.deep_research_plus_run_cap_per_5d
    assert runs[Tier.PRO.value] == settings.deep_research_pro_run_cap_per_5d
    assert runs[Tier.IDLE.value] is None
    assert runs[Tier.MAX.value] is None


async def test_an_idle_account_has_no_billing_facts(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """No row is Idle: nobody pays, nothing ends, and there is no billing account to open."""
    body = await _capabilities(api)

    assert body["account"] == {
        "interval": None,
        "current_period_end": None,
        "ends_at_period_end": False,
        "payer": "none",
        "institution_name": None,
        "has_billing_account": False,
    }


async def test_a_card_plan_set_to_end_says_so(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A cancellation in billing settings keeps the plan `active` to its period end: the plan
    is paid by card, yearly, through that date, and set to end there rather than renew."""
    period_end = datetime(2027, 3, 5, 12, 0, tzinfo=UTC)
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            billing_interval=BillingInterval.YEAR,
            stripe_customer_id="cus_test_1",
            stripe_subscription_id="sub_test_1",
            current_period_end=period_end,
            ends_at_period_end=True,
        )

    account = (await _capabilities(api))["account"]

    assert account["interval"] == BillingInterval.YEAR
    assert datetime.fromisoformat(account["current_period_end"]) == period_end
    assert account["ends_at_period_end"] is True
    assert account["payer"] == "card"
    assert account["institution_name"] is None
    assert account["has_billing_account"] is True


async def test_a_paused_plan_keeps_its_interval_and_is_paid_by_nobody(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """A resume is offered at the interval the plan had, so the interval outlives the pause;
    nothing is being paid, and a paused plan is not "set to end" — it has ended."""
    now = datetime.now(UTC)
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PRO,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=now,
            billing_interval=BillingInterval.MONTH,
            stripe_customer_id="cus_test_1",
            stripe_subscription_id="sub_test_1",
            ends_at_period_end=True,
        )
    async with database.session() as session:
        await pause(session, student, reason=TransitionReason.CANCELLED, at=now)

    account = (await _capabilities(api))["account"]

    assert account["interval"] == BillingInterval.MONTH
    assert account["ends_at_period_end"] is False
    assert account["payer"] == "none"
    assert account["has_billing_account"] is True


async def test_a_seat_names_its_institution_and_its_paid_through_date(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.6: the plan is the institution's. Its name and the seat's own paid-through date are
    what the plan surface states; the student has never paid, so there is no billing account."""
    async with database.session() as session:
        provisioned = await provision(
            session, **contract(), name="University of Jordan", tier=Tier.PRO, seats=1
        )
        seat = await redeem(
            session, key=provisioned.keys[0], user_id=student, now=datetime.now(UTC)
        )
        assert seat is not None
        await cover(
            session,
            student,
            HeldSeat(seat=seat, institution=provisioned.institution),
            reason=TransitionReason.SEAT_REDEEMED,
            at=datetime.now(UTC),
        )
        paid_through = seat.paid_through

    body = await _capabilities(api)

    assert body["tier"] == Tier.PRO
    account = body["account"]
    assert datetime.fromisoformat(account.pop("current_period_end")) == paid_through
    assert account == {
        "interval": provisioned.institution.billing_interval.value,
        "ends_at_period_end": False,
        "payer": "institution",
        "institution_name": "University of Jordan",
        "has_billing_account": False,
    }


async def test_a_granted_plan_is_the_plan_itself_with_nobody_paying(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """§19.7: a plan staff gave free is the paid plan in everything it permits and holds. What
    differs is who pays: `granted`, paid by a grant, on no billing interval, never "set to
    end", and dated to the grant's own end."""
    until = datetime.now(UTC) + timedelta(days=30)
    async with database.session() as session:
        await grants.grant(
            session,
            student,
            tier=Tier.PRO,
            expires_at=until,
            operator="staff@aimware.test",
            reason="Ticket T-88",
            stripe_customer_asked=None,
            now=datetime.now(UTC),
        )
    granted = await _capabilities(api)
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PRO,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.CHECKOUT,
            at=datetime.now(UTC),
            billing_interval=BillingInterval.MONTH,
            stripe_customer_id="cus_test_1",
            stripe_subscription_id="sub_test_1",
        )
    paid = await _capabilities(api)

    for same in ("tier", "held_tier", "dormant", "capabilities", "limits"):
        assert granted[same] == paid[same], same
    assert (granted["tier"], granted["dormant"]) == (Tier.PRO, False)
    assert (granted["status"], paid["status"]) == ("granted", "active")
    account = granted["account"]
    assert datetime.fromisoformat(account.pop("current_period_end")) == until
    assert account == {
        "interval": None,
        "ends_at_period_end": False,
        "payer": "grant",
        "institution_name": None,
        "has_billing_account": False,
    }


async def test_a_permanent_grant_reports_no_end(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    async with database.session() as session:
        await grants.grant(
            session,
            student,
            tier=Tier.MAX,
            expires_at=None,
            operator="staff@aimware.test",
            reason="Ticket T-88",
            stripe_customer_asked=None,
            now=datetime.now(UTC),
        )

    body = await _capabilities(api)

    assert (body["tier"], body["status"]) == (Tier.MAX, "granted")
    assert body["account"]["payer"] == "grant"
    assert body["account"]["current_period_end"] is None


async def test_a_published_cost_is_what_a_turn_usually_costs(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§18.8's second obligation: a costly action names its cost *before* it is committed
    to. A turn is charged exactly what it cost once it has finished, and takes nothing to
    start (§32.155), so what can be said beforehand is what one usually costs — from the
    same catalog and calibration the charge uses. No amount to have in hand is published,
    because none is asked for."""
    body = await _capabilities(api)
    metering = _accounts(api_app).credits
    now = datetime.now(UTC)

    rows = body["costs"]
    assert {row["action"] for row in rows} == {action.value for action in Action}
    messages = [row for row in rows if row["action"] == Action.REASONING_MESSAGE.value]
    # One row per level the served model offers, because what a turn costs depends on it.
    assert [row["reasoning_level"] for row in messages] == ["none", "low", "high", "max"]
    for row in rows:
        action = Action(row["action"])
        assert row["pool"] == ACTION_POOL[action], action
    for row in messages:
        level = row["reasoning_level"]
        # A typical turn is stated from the measured turns.
        typical = metering.typical_turn(level, now)
        assert typical is not None
        assert Decimal(row["typical_credits"]) == typical
    assert all(row["reasoning_level"] is None for row in rows if row not in messages)
    assert all(set(row) == {"action", "pool", "reasoning_level", "typical_credits"} for row in rows)


async def test_the_billing_toggle_opens_on_annual(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§19.3 and `EULEN_UX_BLUEPRINT.md` §10.1: annual defaulted, monthly demoted to
    secondary — a product decision published by the server, so changing it is not a
    client release. It is a default, not a restriction: both intervals are still offered.
    """
    body = await _capabilities(api)

    assert body["default_interval"] == BillingInterval.YEAR
    assert DEFAULT_BILLING_INTERVAL is BillingInterval.YEAR


async def test_an_unconfigured_processor_publishes_no_prices(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§32.44: configuration is not availability, and a pricing surface with no prices
    is the honest state. Inventing an amount would send a student to a checkout that
    charges something else."""
    body = await _capabilities(api)

    assert body["plans"] == []


async def test_a_configured_price_is_published_with_its_daily_equivalent(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§19.3: prices and daily-equivalents are computed values, so a price change needs
    no client release.

    The amount is seeded into the gateway's own price cache rather than fetched, so the
    cached read the catalogue performs is the real one and Stripe is never reachable
    (§29.3). What is asserted is that the published figure is derived from the amount —
    $96.00 a year is 26 cents a day — rather than authored anywhere.
    """
    accounts = _accounts(api_app)
    settings = accounts.settings.model_copy(update={"stripe_price_plus_year": PLUS_YEAR})
    gateway = build_stripe_gateway(
        settings.model_copy(update={"stripe_secret_key": "sk_test_unreachable"}),
        api_app.state.redis,
    )
    # Stripe's terms as the gateway caches them: $89.00, in dollars, active, once a year.
    await Cache(api_app.state.redis).set(
        StripeGateway.PRICE_CACHE_SEGMENT,
        PLUS_YEAR,
        value="89.00|USD|1|year",
        ttl=timedelta(minutes=5),
    )
    setattr(
        api_app.state,
        STATE_ATTRIBUTE,
        replace(accounts, plans=PlanCatalogue(gateway)),
    )

    body = await _capabilities(api)

    assert len(body["plans"]) == 1
    plan = body["plans"][0]
    assert plan["tier"] == Tier.PLUS
    assert plan["interval"] == BillingInterval.YEAR
    assert Decimal(plan["amount"]) == Decimal("89.00")
    assert plan["currency"] == "USD"
    assert Decimal(plan["daily_equivalent"]) == Decimal("0.24")
    # $89.00 over twelve months is 7.4166…, published half-up.
    assert Decimal(plan["monthly_equivalent"]) == Decimal("7.42")


async def test_capabilities_needs_authentication(api: httpx2.AsyncClient) -> None:
    """§5.3's deny-by-default. Being told what a tier permits is still a read of an
    account's state."""
    response = await api.get("/v1/capabilities")

    assert response.status_code == 401


# ------------------------------------------------------------- GET /v1/plans ---

PLAN_LEVEL_FIELDS: frozenset[str] = frozenset(
    {
        "plans",
        "default_interval",
        "reasoning",
        "costs",
        "tiers",
        "tier_limits",
        "allowances",
        "deep_research_runs_per_5d",
    }
)
"""What `GET /v1/plans` publishes: `GET /v1/capabilities` without the account."""

CALLER_FIELDS: frozenset[str] = frozenset(
    {"tier", "held_tier", "status", "dormant", "capabilities", "limits", "account"}
)
"""What only `GET /v1/capabilities` may say, because it is about the caller."""


def _visitor() -> dict[str, str]:
    """Headers presenting a request as one visitor's, behind the platform's edge.

    The ASGI transport's peer is `127.0.0.1`, which the default `trusted_proxy_networks` reads as
    a proxy, so the right-most `X-Forwarded-For` entry is the address the limiter keys on. A fresh
    documentation-range address per call, because the suite's Redis is shared and never flushed:
    a window inherited from another test or run would fail on history rather than behaviour."""
    host = (0x20010DB8 << 96) | (uuid.uuid4().int & ((1 << 96) - 1))
    return {"X-Forwarded-For": str(ipaddress.ip_address(host))}


def _priced(api_app: FastAPI) -> str:
    """Put a catalogue holding one Plus price on the application, Stripe never reachable — the
    price is seeded into the gateway's own cache, as `test_a_configured_price_is_published_…`
    does."""
    accounts = _accounts(api_app)
    price_id = f"price_plus_year_{uuid.uuid4().hex}"
    settings = accounts.settings.model_copy(
        update={"stripe_price_plus_year": price_id, "stripe_secret_key": "sk_test_unreachable"}
    )
    gateway = build_stripe_gateway(settings, api_app.state.redis)
    setattr(
        api_app.state,
        STATE_ATTRIBUTE,
        replace(accounts, plans=PlanCatalogue(gateway)),
    )
    return price_id


async def test_plans_are_published_without_a_credential(api: httpx2.AsyncClient) -> None:
    """The pricing page has no session, so the route reads none — and says so to a cache."""
    response = await api.get("/v1/plans")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=60"
    body = response.json()
    assert body["plans"] == []
    assert body["default_interval"] == BillingInterval.YEAR
    assert set(body["tiers"]) == {tier.value for tier in MATRIX}


async def test_plans_never_read_the_authorization_header(api: httpx2.AsyncClient) -> None:
    """A token nobody issued would be a `401` on any route that looked at it."""
    response = await api.get("/v1/plans", headers=bearer("never-issued"))

    assert response.status_code == 200


async def test_plans_publish_exactly_the_plan_level_fields(api: httpx2.AsyncClient) -> None:
    """Nothing about a caller: there is none, and a field that described one would be a lie."""
    body = (await api.get("/v1/plans")).json()

    assert set(body) == PLAN_LEVEL_FIELDS
    assert not set(body) & CALLER_FIELDS


async def test_plans_say_exactly_what_capabilities_says_about_every_plan(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """One builder serves both, so the pricing page and a signed-in student's plan surface
    cannot disagree — priced, so the comparison covers the amounts too."""
    price_id = _priced(api_app)
    await Cache(api_app.state.redis).set(
        StripeGateway.PRICE_CACHE_SEGMENT,
        price_id,
        value="89.00|USD|1|year",
        ttl=timedelta(minutes=5),
    )

    public = (await api.get("/v1/plans")).json()
    signed_in = await _capabilities(api)

    assert len(public["plans"]) == 1
    assert set(signed_in) == PLAN_LEVEL_FIELDS | CALLER_FIELDS
    assert public == {name: signed_in[name] for name in PLAN_LEVEL_FIELDS}


async def test_every_plan_is_published_with_its_daily_and_monthly_equivalents(
    api: httpx2.AsyncClient, api_app: FastAPI
) -> None:
    """Every paid tier at both intervals, priced at its configured amount: the site says "about
    $X a month" from `monthly_equivalent` and never computes it. A yearly price over twelve
    months, half-up; a monthly price as itself."""
    accounts = _accounts(api_app)
    terms = {
        (Tier.PLUS, BillingInterval.MONTH): ("9.00", "0.30", "9.00"),
        (Tier.PLUS, BillingInterval.YEAR): ("89.00", "0.24", "7.42"),
        (Tier.PRO, BillingInterval.MONTH): ("19.00", "0.63", "19.00"),
        (Tier.PRO, BillingInterval.YEAR): ("179.00", "0.49", "14.92"),
        (Tier.MAX, BillingInterval.MONTH): ("39.00", "1.30", "39.00"),
        (Tier.MAX, BillingInterval.YEAR): ("359.00", "0.98", "29.92"),
    }
    price_ids = {plan: f"price_{plan[0]}_{plan[1]}_{uuid.uuid4().hex}" for plan in terms}
    settings = accounts.settings.model_copy(
        update={
            "stripe_secret_key": "sk_test_unreachable",
            **{
                f"stripe_price_{tier}_{interval}": id_
                for (tier, interval), id_ in price_ids.items()
            },
        }
    )
    gateway = build_stripe_gateway(settings, api_app.state.redis)
    setattr(
        api_app.state,
        STATE_ATTRIBUTE,
        replace(accounts, plans=PlanCatalogue(gateway)),
    )
    cache = Cache(api_app.state.redis)
    for (tier, interval), price_id in price_ids.items():
        amount = terms[(tier, interval)][0]
        await cache.set(
            StripeGateway.PRICE_CACHE_SEGMENT,
            price_id,
            value=f"{amount}|USD|1|{interval}",
            ttl=timedelta(minutes=5),
        )

    response = await api.get("/v1/plans", headers=_visitor())

    assert response.status_code == 200
    published = {
        (Tier(plan["tier"]), BillingInterval(plan["interval"])): plan
        for plan in response.json()["plans"]
    }
    assert set(published) == set(terms)
    for plan, (amount, daily, monthly) in terms.items():
        assert Decimal(published[plan]["amount"]) == Decimal(amount), plan
        assert Decimal(published[plan]["daily_equivalent"]) == Decimal(daily), plan
        assert Decimal(published[plan]["monthly_equivalent"]) == Decimal(monthly), plan


async def test_each_address_is_limited_and_told_when_to_come_back(
    api: httpx2.AsyncClient, api_app: FastAPI
) -> None:
    """§6.4's bare `429`, keyed on the visitor's address because there is no principal."""
    accounts = _accounts(api_app)
    setattr(
        api_app.state,
        STATE_ATTRIBUTE,
        replace(
            accounts,
            settings=accounts.settings.model_copy(
                update={"plans_rate_limit_per_address_per_minute": 2}
            ),
        ),
    )
    visitor, other = _visitor(), _visitor()

    statuses = [(await api.get("/v1/plans", headers=visitor)).status_code for _ in range(2)]
    refused = await api.get("/v1/plans", headers=visitor)

    assert statuses == [200, 200]
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == ErrorCode.RATE_LIMITED.value
    assert 0 < float(refused.headers["retry-after"]) <= 60
    assert "cache-control" not in refused.headers
    assert (await api.get("/v1/plans", headers=other)).status_code == 200


class _BrokerDown:
    """A limiter, or a plan source, whose broker is unreachable."""

    async def check(self, *_parts: str, **_options: object) -> object:
        raise RedisConnectionError("unreachable")

    async def offers(self) -> tuple[object, ...]:
        raise RedisConnectionError("unreachable")


@pytest.mark.parametrize("collaborator", ["limiter", "plans"])
async def test_a_broker_that_cannot_run_is_an_honest_refusal(
    api: httpx2.AsyncClient, api_app: FastAPI, collaborator: str
) -> None:
    """The limiter and the price cache live in the broker. Down, the route answers the
    product's own envelope with `503` — never a bare `500`, and never unlimited."""
    accounts = _accounts(api_app)
    down: Any = _BrokerDown()
    patched = (
        replace(accounts, limiter=down)
        if collaborator == "limiter"
        else replace(accounts, plans=down)
    )
    setattr(api_app.state, STATE_ATTRIBUTE, patched)

    response = await api.get("/v1/plans", headers=_visitor())

    assert response.status_code == 503
    assert response.json()["error"]["code"] == ErrorCode.BILLING_UNAVAILABLE.value


# --------------------------------------------------------------- GET /v1/usage ---


async def test_usage_reports_the_two_pools_separately(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """§18.2: a student who is out of web search but not out of messages is never told
    they are "out". The two budgets are separate objects and are never summed."""
    body = await _usage(api)
    settings = _accounts(api_app).settings

    assert body["general"]["pool"] == Pool.GENERAL
    assert body["web_search"]["pool"] == Pool.WEB_SEARCH
    for pool, key in ((Pool.GENERAL, "general"), (Pool.WEB_SEARCH, "web_search")):
        capacities = capacities_for(settings, Tier.IDLE, pool)
        assert Decimal(body[key]["capacity_5h"]) == capacities.five_hour
        assert Decimal(body[key]["capacity_5d"]) == capacities.five_day
        assert Decimal(body[key]["remaining_5h"]) == capacities.five_hour
        assert Decimal(body[key]["remaining_5d"]) == capacities.five_day


async def test_a_fresh_account_has_spent_nothing_and_holds_no_overage(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Overage is reported plainly and never used as a prompt (§18.7): it is presented
    at the moment of a block, not pre-sold from a budget read."""
    body = await _usage(api)

    assert Decimal(body["general"]["fraction_remaining"]) == Decimal(1)
    assert body["general"]["near"] is False
    assert body["web_search"]["near"] is False
    assert Decimal(body["overage_credits"]) == Decimal(0)
    assert body["message_block"] is None


def _budget(remaining_5h: str, remaining_5d: str, capacity: str = "100") -> Budget:
    return Budget(
        pool=Pool.GENERAL,
        remaining_5h=Decimal(remaining_5h),
        remaining_5d=Decimal(remaining_5d),
        capacity_5h=Decimal(capacity),
        capacity_5d=Decimal(capacity),
    )


QUARTER = Decimal("0.25")


@pytest.mark.parametrize(
    ("remaining_5h", "remaining_5d", "near"),
    [
        ("100", "100", False),  # full
        ("26", "100", False),  # just above the line
        ("25.01", "100", False),
        ("25", "100", True),  # at it
        ("24.99", "100", True),  # just below it
        ("1", "100", True),
        ("0.001", "100", True),  # nearly empty is still near
        ("0", "100", False),  # empty is exhausted, not near
        ("-3", "100", False),  # an overrun below zero is empty too
        ("100", "20", True),  # the tighter window decides, whichever it is
        ("20", "0", False),  # one empty window empties the pool
    ],
)
def test_near_is_the_tighter_window_at_or_under_the_line_but_not_empty(
    remaining_5h: str, remaining_5d: str, near: bool
) -> None:
    """§18.8, `EULEN_UX_BLUEPRINT.md` §10.3: the composer's lighter signal is due once a
    window is more than three-quarters spent, and stops being the signal once it is empty —
    exhaustion has its own response (`window_exhausted`, with the reset instant)."""
    assert _budget(remaining_5h, remaining_5d).near(QUARTER) is near


def test_a_window_without_capacity_is_never_near() -> None:
    """A pool this tier does not have has nothing to run out of — read as `fraction_remaining`
    reads it, as empty."""
    assert _budget("0", "0", capacity="0").near(QUARTER) is False


async def test_near_is_the_servers_judgement_of_each_pool_separately(
    api: httpx2.AsyncClient, api_app: FastAPI, database: Database, student: uuid.UUID
) -> None:
    """Plus then Max: an upgrade raises the ceilings and carries the balance (above). With
    part of Plus's general pool spent, what is carried is under a quarter of Max's windows,
    while the untouched web-search quota is just over it. One read, two pools, each judged on
    its own against the configured line (§18.2)."""

    async def upgrade_and_read(tier: Tier) -> dict[str, Any]:
        async with database.session() as session:
            await transition(
                session,
                student,
                tier=tier,
                status=SubscriptionStatus.ACTIVE,
                reason=TransitionReason.UPGRADE,
                at=datetime.now(UTC),
            )
        # A read is what carries the balance into the new tier's windows.
        return await _usage(api)

    await upgrade_and_read(Tier.PLUS)
    accounts = _accounts(api_app)
    line = Decimal(str(accounts.settings.usage_near_fraction_remaining))
    # A full Plus general window is over a quarter of Max's, so spend enough of it first.
    plus = capacities_for(accounts.settings, Tier.PLUS, Pool.GENERAL).five_hour
    most = capacities_for(accounts.settings, Tier.MAX, Pool.GENERAL).five_hour
    async with database.session() as session:
        plan = await resolve_subscription(session, student)
    await drain(accounts.credits, database, plan, str(plus - line * most + 1), at=datetime.now(UTC))
    body = await upgrade_and_read(Tier.MAX)

    general = Decimal(body["general"]["fraction_remaining"])
    web_search = Decimal(body["web_search"]["fraction_remaining"])
    assert Decimal(0) < general <= line, "the carried general balance is under the line"
    assert web_search > line, "the carried web-search balance is over it"
    assert body["general"]["near"] is True
    assert body["web_search"]["near"] is False


async def test_reading_the_budget_spends_none_of_it(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§18.8's first obligation is a *query*. A disclosure endpoint that debited what it
    disclosed would make checking your budget cost you your budget — and the composer
    reads this on the way to a warning, so it would charge for the warning too."""
    first = await _usage(api)
    second = await _usage(api)

    assert second["general"]["remaining_5h"] == first["general"]["remaining_5h"]
    assert second["general"]["remaining_5d"] == first["general"]["remaining_5d"]
    assert second["web_search"]["remaining_5h"] == first["web_search"]["remaining_5h"]


async def test_an_upgrade_raises_the_ceiling_without_re_granting_the_balance(
    api: httpx2.AsyncClient, database: Database, student: uuid.UUID
) -> None:
    """The window a student is shown is the window their plan actually has — and what an
    upgrade buys is a higher ceiling and a faster refill, not a fresh full bucket.

    Re-granting on every upgrade would make upgrade-then-downgrade a way to mint credits,
    so the balance is carried forward and clamped. That is visible from here: the caps
    move, the remaining balance does not jump with them.
    """
    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.PLUS,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.UPGRADE,
            at=datetime.now(UTC),
        )
    idle = await _usage(api)

    async with database.session() as session:
        await transition(
            session,
            student,
            tier=Tier.MAX,
            status=SubscriptionStatus.ACTIVE,
            reason=TransitionReason.UPGRADE,
            at=datetime.now(UTC),
        )

    max_plan = await _usage(api)
    assert Decimal(max_plan["general"]["capacity_5h"]) > Decimal(idle["general"]["capacity_5h"])
    assert Decimal(max_plan["general"]["capacity_5d"]) > Decimal(idle["general"]["capacity_5d"])

    carried = Decimal(max_plan["general"]["remaining_5h"])
    assert carried >= Decimal(idle["general"]["remaining_5h"])
    assert carried < Decimal(max_plan["general"]["capacity_5h"]) / 2
    assert Decimal(max_plan["general"]["fraction_remaining"]) < Decimal(1)


async def test_usage_needs_authentication(api: httpx2.AsyncClient) -> None:
    """A budget is account state, and §5.3 admits nothing without a principal."""
    response = await api.get("/v1/usage")

    assert response.status_code == 401


def _accounts(app: FastAPI) -> AccountsRuntime:
    """The accounts runtime the application was assembled with."""
    runtime = getattr(app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, AccountsRuntime)
    return runtime
