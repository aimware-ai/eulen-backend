"""`GET /v1/capabilities` and `GET /v1/usage` — so no client hardcodes a tier rule
(§18.8, §19.3, §26.2).

**Every tier rule a client needs is served, not compiled in.** §26.2's capabilities
endpoint exists precisely so that a client never carries its own copy of the entitlement
matrix — the version that goes stale the first time a tier changes and then renders a
button that the server refuses. What is published here is the same `MATRIX` the server
gates on, so the two cannot disagree.

**Being told is not being granted** (§5.3). Nothing in this response is an
authorization. Every capability is re-checked where it is used, and a client that
ignored this endpoint entirely would find exactly the same doors closed.

**Prices are computed from Stripe, never hardcoded** (§19.3), and reach this module
through a small protocol rather than through an import. `accounts` owns entitlement and
`billing` owns the processor; `billing` already depends on `accounts`, so an import the
other way would make the two mutually dependent for the sake of three numbers. The
protocol is what keeps the dependency one-way.

**`GET /v1/usage` is §18.8's first obligation, standing on its own.** Remaining budget
in both windows is queryable at any time — not only when something is about to be
refused — because the composer surfaces a lighter signal once a window is more than
roughly three-quarters spent. The single sharpest complaint across the whole competitive
research was an undisclosed mid-task cliff, and a budget you can only learn about by
hitting it is that cliff with extra steps.

**Two budgets, never one bar** (§18.2). The general pool and the web-search quota are
returned as separate objects with separate windows, so a student who is out of web
search but not out of messages is never told they are "out".
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts.credits import Budget, CreditService, FreeAllowance, Usage
from eulen.accounts.dependencies import PrincipalDep, runtime_of
from eulen.accounts.entitlements import (
    MATRIX,
    DashboardAccess,
    DeepResearchAccess,
    QueuePriority,
    ReasoningCeiling,
    TierEntitlements,
    WriterAccess,
    capacities_for,
    permitted_levels,
)
from eulen.accounts.metering import ACTION_POOL, Action, Pool
from eulen.accounts.pricing.vendors import billed_as
from eulen.accounts.reasoning import ReasoningLevels, reasoning_levels
from eulen.accounts.subscriptions import BillingInterval, Subscription, SubscriptionStatus, Tier

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["capabilities"])

DEFAULT_BILLING_INTERVAL = BillingInterval.YEAR
"""The billing interval the toggle opens on (§19.3, `EULEN_UX_BLUEPRINT.md` §10.1).

Annual, with monthly demoted to secondary. Published by the server rather than assumed
by the client, for the same reason every other tier rule is: it is a product decision,
and a client that hardcoded it would have to ship a release to change it.

It is a **default, not a restriction**. Both intervals are offered and either can be
chosen; what this decides is which one is already selected when the page opens.
"""


class PoolLimits(BaseModel):
    """One pool's capacities, as caps a client may render (§18.1, §18.2)."""

    model_config = ConfigDict(frozen=True)

    pool: Pool
    capacity_5h: Decimal
    capacity_5d: Decimal


class ActionCost(BaseModel):
    """What one metered action costs, as far as it can be known before it runs (§18.3, §18.8).

    Every action is charged exactly what it cost at catalogued prices, so a single fixed
    number per action would be a fiction. What *can* be said honestly is published, and
    nothing else: what an action usually costs where it has been measured, and what it
    needs available to start where that does not depend on the request. Where it does —
    Council, Deep Research and an attachment scale with what they are given — both are
    null, and the start endpoint's refusal names exactly what the request needed
    (`needed_credits`).
    """

    model_config = ConfigDict(frozen=True)

    action: Action
    pool: Pool
    reasoning_level: str | None = None
    """The reasoning level this row prices, for a message — which has one row per level the
    served model offers, because what a turn costs depends on it — and `None` otherwise."""

    typical_credits: Decimal | None
    """The median measured cost (a message at its level, `eulen.accounts.pricing.holds`), or
    the exact price where it is known in advance (a web search); `None` where neither is."""

    hold_credits: Decimal | None
    """What must be available for the action to start — refunded down to what it costs —
    or `None` where that depends on the request."""


class CapabilityMatrix(BaseModel):
    """§10.2's entitlement matrix for one tier."""

    model_config = ConfigDict(frozen=True)

    reasoning_ceiling: ReasoningCeiling
    reasoning_levels: tuple[str, ...]
    """The reasoning levels this tier may select, least to most intensive — the served
    model's levels cut at `reasoning_ceiling` (`entitlements.permitted_levels`)."""

    queue_priority: QueuePriority
    deep_research: DeepResearchAccess
    council: bool
    agent_tasks: bool
    scheduled_tasks: bool
    study_groups: bool
    study_group_membership: bool
    weekly_recap: bool
    dashboard: DashboardAccess
    writer: WriterAccess
    export: bool
    reference_manager_import: bool
    grounded_retrieval: bool


class PlanResponse(BaseModel):
    """One priced plan (§19.3)."""

    model_config = ConfigDict(frozen=True)

    tier: Tier
    interval: BillingInterval
    amount: Decimal
    currency: str
    daily_equivalent: Decimal


class ReasoningResponse(BaseModel):
    """The reasoning levels the served model offers (§9.5).

    Published because the provider decides them (`accounts.reasoning`): a client renders
    exactly these, in this order, and never a list of its own that a model change would make
    wrong.
    """

    model_config = ConfigDict(frozen=True)

    levels: tuple[str, ...]
    """Every level, least to most intensive. A level outside this account's
    `capabilities.reasoning_levels` is shown locked, not hidden (§9.5)."""

    default: str
    """The level a student who has not chosen one is served at."""


class CapabilitiesResponse(BaseModel):
    """`GET /v1/capabilities` (§26.2)."""

    model_config = ConfigDict(frozen=True)

    tier: Tier
    """The tier whose entitlements currently apply. Idle for a paused subscriber
    (§19.5)."""

    held_tier: Tier
    """The tier the account holds. Differs from `tier` exactly when `dormant` is true,
    and it is what a resume restores — nothing was deleted to make them differ
    (§32.58)."""

    status: SubscriptionStatus
    dormant: bool
    """Whether entitlements are paused rather than absent (§19.5). What lets a client say
    "your tasks are paused, not gone" instead of showing a Max subscriber an empty
    room."""

    capabilities: CapabilityMatrix
    reasoning: ReasoningResponse
    limits: tuple[PoolLimits, ...]
    costs: tuple[ActionCost, ...]
    tiers: dict[Tier, CapabilityMatrix]
    """The whole matrix, not only this account's row.

    §10.1 of the blueprint shows all three tiers together with Plus visually central, so
    a client rendering the comparison needs every row — and serving them is what stops it
    keeping its own copy, which is the failure this endpoint exists to prevent.
    """

    plans: tuple[PlanResponse, ...]
    default_interval: BillingInterval


class BudgetResponse(BaseModel):
    """One pool's remaining budget in both windows (§18.1, §18.2, §18.8)."""

    model_config = ConfigDict(frozen=True)

    pool: Pool
    remaining_5h: Decimal
    remaining_5d: Decimal
    capacity_5h: Decimal
    capacity_5d: Decimal
    fraction_remaining: Decimal
    """The tighter of the two windows as a fraction of its capacity, never below zero."""

    near: bool
    """Whether the composer's lighter signal is due: the window `fraction_remaining` describes
    has fallen to `usage_near_fraction_remaining` of its capacity (a quarter by default —
    "more than roughly three-quarters spent", `EULEN_UX_BLUEPRINT.md` §10.3) and something is
    still left in it (§18.8).

    The server's judgement, so no client compiles in a threshold of its own. **False once the
    pool is empty** (`fraction_remaining` zero, a window without capacity included): that is
    exhaustion, not nearness, and it has its own response — the next action is refused with
    `window_exhausted`, naming the window that bound and when it refills."""


class FreeAllowanceResponse(BaseModel):
    """Idle's one free session: one chat turn, with the files it reads (§32.110)."""

    model_config = ConfigDict(frozen=True)

    session_used: bool
    """A chat turn was answered, or stopped once its work had begun. Every later action that
    costs anything meets the paywall; a turn that failed leaves the session unused."""


class UsageResponse(BaseModel):
    """`GET /v1/usage` (§26.2), and the shape §18.8 requires on every generation
    response."""

    model_config = ConfigDict(frozen=True)

    general: BudgetResponse
    web_search: BudgetResponse
    """Separate from `general` and never summed with it (§18.2)."""

    overage_credits: Decimal
    """Purchased credits remaining (§18.7). Reported plainly and never used as a prompt:
    overage is presented at the moment of a block, not pre-sold."""

    free_allowance: FreeAllowanceResponse | None = None
    """Idle's one free session (§32.110); absent on a paid plan. Idle's limit is this, not the
    windows above."""


def _matrix(entitlements: TierEntitlements, levels: ReasoningLevels) -> CapabilityMatrix:
    return CapabilityMatrix(
        reasoning_ceiling=entitlements.reasoning_ceiling,
        reasoning_levels=permitted_levels(entitlements, levels),
        queue_priority=entitlements.queue_priority,
        deep_research=entitlements.deep_research,
        council=entitlements.council,
        agent_tasks=entitlements.agent_tasks,
        scheduled_tasks=entitlements.scheduled_tasks,
        study_groups=entitlements.study_groups,
        study_group_membership=entitlements.study_group_membership,
        weekly_recap=entitlements.weekly_recap,
        dashboard=entitlements.dashboard,
        writer=entitlements.writer,
        export=entitlements.export,
        reference_manager_import=entitlements.reference_manager_import,
        grounded_retrieval=entitlements.grounded_retrieval,
    )


def _budget(budget: Budget, near_at: Decimal) -> BudgetResponse:
    return BudgetResponse(
        pool=budget.pool,
        remaining_5h=budget.remaining_5h,
        remaining_5d=budget.remaining_5d,
        capacity_5h=budget.capacity_5h,
        capacity_5d=budget.capacity_5d,
        fraction_remaining=budget.fraction_remaining,
        near=budget.near(near_at),
    )


def _usage(usage: Usage, allowance: FreeAllowance | None, near_at: Decimal) -> UsageResponse:
    return UsageResponse(
        general=_budget(usage.general, near_at),
        web_search=_budget(usage.web_search, near_at),
        overage_credits=usage.overage_credits,
        free_allowance=None
        if allowance is None
        else FreeAllowanceResponse(
            session_used=allowance.session_used,
        ),
    )


async def usage_snapshot(
    metering: CreditService, session: AsyncSession, subscription: Subscription, now: datetime
) -> UsageResponse:
    """§18.8's first obligation as one value: both pools, overage and Idle's free session.

    One builder for every place it is returned — `GET /v1/usage`, and the `budget` event that
    ends each generation's stream (`chat/streaming.py`) — so the two can never answer the same
    question differently. Reads without spending anything (`CreditService.usage`).
    """
    usage = await metering.usage(session, subscription, now)
    allowance = await metering.free_allowance(session, subscription, now)
    near_at = Decimal(str(metering.settings.usage_near_fraction_remaining))
    return _usage(usage, allowance, near_at)


@router.get("/capabilities", summary="Entitlements, caps and limits")
async def read_capabilities(request: Request, principal: PrincipalDep) -> CapabilitiesResponse:
    """§26.2's capabilities endpoint.

    Static per tier, so it does not read the buckets: what a plan *permits* and what a
    student has *left* are different questions, and folding them together would make
    every capability read a Redis round trip. `GET /v1/usage` answers the second.
    """
    runtime = runtime_of(request)
    entitlements = principal.entitlements
    tier = entitlements.tier
    levels = reasoning_levels(runtime.settings)

    limits: list[PoolLimits] = []
    for pool in (Pool.GENERAL, Pool.WEB_SEARCH):
        capacities = capacities_for(runtime.settings, tier, pool)
        limits.append(
            PoolLimits(
                pool=pool,
                capacity_5h=capacities.five_hour,
                capacity_5d=capacities.five_day,
            )
        )

    published = _costs(runtime.credits, runtime.settings, datetime.now(UTC))

    offers = await runtime.plans.offers() if runtime.plans is not None else ()
    return CapabilitiesResponse(
        tier=tier,
        held_tier=entitlements.held_tier,
        status=entitlements.subscription.status,
        dormant=entitlements.dormant,
        capabilities=_matrix(entitlements.capabilities, levels),
        reasoning=ReasoningResponse(levels=levels.levels, default=levels.default),
        limits=tuple(limits),
        costs=published,
        tiers={name: _matrix(row, levels) for name, row in MATRIX.items()},
        plans=tuple(
            PlanResponse(
                tier=offer.tier,
                interval=offer.interval,
                amount=offer.amount_usd,
                currency=offer.currency,
                daily_equivalent=offer.daily_equivalent_usd,
            )
            for offer in offers
        ),
        default_interval=DEFAULT_BILLING_INTERVAL,
    )


def _costs(metering: CreditService, settings: AppSettings, at: datetime) -> tuple[ActionCost, ...]:
    """Each action's publishable cost (§18.8's second obligation)."""
    vendor = (
        None
        if settings.web_search_provider is None
        else billed_as(settings.web_search_provider.value)
    )
    costs: list[ActionCost] = []
    for action in Action:
        if action is Action.REASONING_MESSAGE:
            for level in reasoning_levels(settings).levels:
                served = settings.inference_model is not None
                costs.append(
                    ActionCost(
                        action=action,
                        pool=ACTION_POOL[action],
                        reasoning_level=level,
                        typical_credits=metering.typical_turn(level, at) if served else None,
                        hold_credits=metering.turn_hold(level, at) if served else None,
                    )
                )
            continue
        typical: Decimal | None = None
        hold: Decimal | None = None
        if (
            action is Action.WEB_SEARCH_CALL
            and vendor is not None
            and metering.prices_vendor(vendor, at)
        ):
            typical = hold = metering.vendor_credits(vendor, 1, at)
        costs.append(
            ActionCost(
                action=action,
                pool=ACTION_POOL[action],
                typical_credits=typical,
                hold_credits=hold,
            )
        )
    return tuple(costs)


@router.get("/usage", summary="Remaining budget in both windows")
async def read_usage(request: Request, principal: PrincipalDep) -> UsageResponse:
    """§18.8's first obligation, as its own route (§26.2).

    Reads both pools without spending anything. A read is implemented as a spend of zero
    against the same script enforcement uses, so the number a student is shown is the
    number that will actually be checked — not a second computation of refill that can
    drift from the first.
    """
    runtime = runtime_of(request)
    subscription = principal.entitlements.subscription
    async with runtime.database.session() as session:
        return await usage_snapshot(runtime.credits, session, subscription, datetime.now(UTC))
