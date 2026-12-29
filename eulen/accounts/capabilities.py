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
from enum import StrEnum
from typing import Final

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import errors
from eulen.accounts.credits import (
    Admission,
    Budget,
    CreditService,
    FreeAllowance,
    Usage,
    refusal_error,
)
from eulen.accounts.dependencies import (
    RATE_LIMIT_WINDOW,
    AccountsRuntime,
    PrincipalDep,
    runtime_of,
)
from eulen.accounts.entitlements import (
    MATRIX,
    AllowanceKind,
    DashboardAccess,
    DeepResearchAccess,
    QueuePriority,
    ReasoningCeiling,
    TierEntitlements,
    WriterAccess,
    allowance_kind,
    capacities_for,
    deep_research_run_cap,
    entitlements_for,
    permits,
    permitted_level,
    permitted_levels,
)
from eulen.accounts.institutions import InstitutionSeat, institution_of
from eulen.accounts.metering import ACTION_POOL, Action, Pool
from eulen.accounts.models import User
from eulen.accounts.pricing.vendors import billed_as
from eulen.accounts.reasoning import ReasoningLevels, reasoning_levels
from eulen.accounts.subscriptions import (
    PLANS_REUSE,
    BillingInterval,
    Subscription,
    SubscriptionStatus,
    Tier,
    personal_plan_in_force,
)
from eulen.data.redis import BROKER_UNAVAILABLE, RedisNotConfiguredError
from eulen.security.abuse import attributable_address

logger = logging.getLogger(__name__)

_BROKER_UNAVAILABLE: Final[tuple[type[Exception], ...]] = (
    *BROKER_UNAVAILABLE,
    RedisNotConfiguredError,
)
"""What "the broker cannot run" is for `GET /v1/plans`: unreachable, or never configured."""

PLANS_CACHE_CONTROL: Final = f"public, max-age={int(PLANS_REUSE.total_seconds())}"
"""How long a browser or shared cache may reuse `GET /v1/plans` — exactly as long as the server
reuses the offers it is built from (`PLANS_REUSE`), so a cached copy is never older than what the
server would answer. Public, because the response reads no credential and is the same for
everyone."""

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
    writer_drafting: bool
    """Whether this tier may ask Eulen to draft into a Writer document or propose a change to one
    (§16.2) — what a client shows "Ask Eulen" locked by, rather than discovering a refusal.
    Computed from the gate a draft is admitted by (`permits` on `writer_draft`), as
    `card_generation` is. Idle has the document canvas (`writer`) but not drafting: its one free
    session is a chat turn (§32.110). Which sub-editors may be drafted into is `writer`'s."""

    card_sets: bool
    """Writing, studying and reviewing card sets — every plan."""

    card_generation: bool
    """Whether this tier may have Eulen generate a set from its material. Computed from the gate
    generation is admitted by (`permits` on `writer_draft`, the action it reserves), never stored
    beside it, so what a client is told cannot drift from what `reserve` enforces."""

    grounded_retrieval: bool


class PlanResponse(BaseModel):
    """One priced plan (§19.3)."""

    model_config = ConfigDict(frozen=True)

    tier: Tier
    interval: BillingInterval
    amount: Decimal
    currency: str
    daily_equivalent: Decimal
    """`amount` restated per day, half-up to the cent (`Price.daily_equivalent_usd`) — a unit
    conversion, never a discount (`EULEN_UX_BLUEPRINT.md` §10.1)."""

    monthly_equivalent: Decimal
    """`amount` restated per month — a yearly plan's over twelve months, a monthly plan's as
    itself — half-up to the cent (`Price.monthly_equivalent_usd`). A unit conversion, never a
    discount: what a client says a yearly plan costs a month is this figure, never one it
    computed."""


class Payer(StrEnum):
    """Who pays for the plan the account is on (§19.2, §19.6, §19.7)."""

    CARD = "card"
    """The student's own card, through a Stripe subscription in a paying status."""

    INSTITUTION = "institution"
    """An institution's seat (§19.6)."""

    GRANT = "grant"
    """Nobody: the plan was given free by Eulen's staff (§19.7). The account's `status` is
    `granted`, and the plan is the paid plan in everything it permits."""

    NONE = "none"
    """Nobody: Idle, or a plan that is paused."""


class AccountBillingResponse(BaseModel):
    """The account's own billing facts, as the plan surface states them (§19.2, §19.6, §19.7).

    Each is read from the account's `subscriptions` row, which Stripe's webhooks, the seat
    lifecycle and a staff grant write; nothing here is computed from a price or a clock. Like
    the rest of this endpoint it authorizes nothing.
    """

    model_config = ConfigDict(frozen=True)

    interval: BillingInterval | None
    """The plan's billing interval — kept on a paused plan, so a resume can offer the one it
    had — or null on a plan that was never billed, and on a granted plan, which is not billed."""

    current_period_end: datetime | None
    """When the paid period ends, as Stripe reports it; on a seat, the seat's paid-through date;
    on a granted plan, when the grant ends; on a paused plan, when its last period ended. Null
    on a plan that was never paid for, on a grant with no end, or before Stripe has reported a
    period."""

    ends_at_period_end: bool
    """Whether a card plan is set to end at `current_period_end` instead of renewing — a
    cancellation in billing settings, which leaves the plan `active` until then. Always false
    on a plan that is not a card plan."""

    payer: Payer

    institution_name: str | None
    """The institution whose seat the account is on, or null when it is not on one."""

    has_billing_account: bool
    """Whether the student has a Stripe customer — what opening billing settings needs. False
    is the case `no_billing_account` refuses, so a client offers that action only where this is
    true."""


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


class PlansResponse(BaseModel):
    """`GET /v1/plans`: what every plan costs and includes, with nothing about who asks (§19.3,
    §26.2).

    The plan-level half of `CapabilitiesResponse`, which extends it — so the public pricing page
    and the signed-in plan surface are built by one function (`_published`) and cannot describe a
    plan differently. Nothing here is about an account: no tier, status, usage or billing fact,
    because the route that serves it reads no credential.
    """

    model_config = ConfigDict(frozen=True)

    plans: tuple[PlanResponse, ...]
    """Every plan this deployment can sell, priced from Stripe; empty where none can be priced
    (§32.44) — the honest state, never an invented amount."""

    default_interval: BillingInterval
    reasoning: ReasoningResponse
    costs: tuple[ActionCost, ...]
    tiers: dict[Tier, CapabilityMatrix]
    """The whole matrix, not only this account's row.

    §10.1 of the blueprint shows all four plans together with Plus visually central, so
    a client rendering the comparison needs every row — and serving them is what stops it
    keeping its own copy, which is the failure this endpoint exists to prevent.
    """

    tier_limits: dict[Tier, tuple[PoolLimits, ...]]
    """Every tier's capacities for both pools — `limits` for each row of `tiers`.

    What separates the paid plans is mostly how much they hold, not what they may do (Plus and
    Pro share a matrix row), so a comparison that had only this account's `limits` could not
    say what a plan above or below it holds. Read with the same `capacities_for` the windows
    are enforced with.

    **Idle's windows are not its limit.** Idle has windows like every tier, but what it is held
    to is one free session per account under a lifetime dollar cap (§32.110), used long before
    either window is. Only a tier whose `allowances` entry is `windows` is limited by its row
    here; a comparison never presents a `free_session` tier's row as its allowance."""

    allowances: dict[Tier, AllowanceKind]
    """What each tier's usage is limited by: `windows` (its row of `tier_limits`) or
    `free_session` (one free session per account — Idle's; `free_allowance` on
    `GET /v1/usage` says whether it is used). Read from `allowance_kind`, the function the tier
    gate holds Idle to its session with."""

    deep_research_runs_per_5d: dict[Tier, int | None]
    """How many Deep Research runs each tier may start per rolling 5 days where its
    `deep_research` is `limited` — what `limited` means — and null where it is `none` or
    `full`. Read from the cap the start endpoint refuses past (`deep_research_run_cap`)."""


class CapabilitiesResponse(PlansResponse):
    """`GET /v1/capabilities` (§26.2): `PlansResponse`, and what applies to this account."""

    model_config = ConfigDict(frozen=True)

    tier: Tier
    """The tier whose entitlements currently apply. Idle for a paused subscriber
    (§19.5)."""

    held_tier: Tier
    """The tier the account holds. Differs from `tier` exactly when `dormant` is true,
    and it is what a resume restores — nothing was deleted to make them differ
    (§32.58)."""

    status: SubscriptionStatus
    """The plan's own status (§4.2). `granted` is a plan Eulen's staff gave free (§19.7):
    entitled as `active` is, and paid by nobody (`account.payer` is `grant`)."""

    dormant: bool
    """Whether entitlements are paused rather than absent (§19.5). What lets a client say
    "your tasks are paused, not gone" instead of showing a Max subscriber an empty
    room."""

    capabilities: CapabilityMatrix
    limits: tuple[PoolLimits, ...]
    account: AccountBillingResponse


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


class MessageBlockResponse(BaseModel):
    """Why the next chat message would not start now (§18.8), said before it is written."""

    model_config = ConfigDict(frozen=True)

    code: str
    """The error code sending it would answer with: `window_exhausted`, `exceeds_window`,
    `cost_ceiling_reached` or `free_allowance_exhausted`."""

    message: str | None
    """That answer's own words, in the language of the student's account."""

    reset_at: datetime | None = None
    """When a message can start again, where waiting helps."""

    overage_available: bool = False
    """Whether extra credits can be bought to go on now (§18.7)."""

    waits: bool = False
    """The message is accepted all the same and answered at `reset_at` (`users.auto_resume`)."""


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

    message_block: MessageBlockResponse | None = None
    """What stops a chat message sent now, or null where nothing does."""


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
        writer_drafting=permits(entitlements, Action.WRITER_DRAFT),
        export=entitlements.export,
        reference_manager_import=entitlements.reference_manager_import,
        card_sets=entitlements.card_sets,
        card_generation=permits(entitlements, Action.WRITER_DRAFT),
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


def _message_block(refused: Admission, user: User) -> MessageBlockResponse:
    error = refusal_error(refused)
    return MessageBlockResponse(
        code=error.code.value,
        message=error.copy.resolve(user.preferred_language) if error.copy is not None else None,
        reset_at=refused.reset_at,
        overage_available=refused.overage_available,
        waits=refused.waits_for_reset and user.auto_resume,
    )


def _usage(
    usage: Usage,
    allowance: FreeAllowance | None,
    near_at: Decimal,
    message_block: MessageBlockResponse | None,
) -> UsageResponse:
    return UsageResponse(
        general=_budget(usage.general, near_at),
        web_search=_budget(usage.web_search, near_at),
        overage_credits=usage.overage_credits,
        free_allowance=None
        if allowance is None
        else FreeAllowanceResponse(
            session_used=allowance.session_used,
        ),
        message_block=message_block,
    )


async def usage_snapshot(
    metering: CreditService, session: AsyncSession, subscription: Subscription, now: datetime
) -> UsageResponse:
    """§18.8's first obligation as one value: both pools, overage, Idle's free session, and what
    stops a message sent now.

    One builder for every place it is returned — `GET /v1/usage`, and the `budget` event that
    ends each generation's stream (`chat/streaming.py`) — so the two can never answer the same
    question differently. Reads without spending anything (`CreditService.usage`).
    """
    usage = await metering.usage(session, subscription, now)
    allowance = await metering.free_allowance(session, subscription, now)
    near_at = Decimal(str(metering.settings.usage_near_fraction_remaining))
    user = await session.get(User, subscription.user_id)
    block: MessageBlockResponse | None = None
    if user is not None:
        level = permitted_level(
            entitlements_for(subscription),
            user.reasoning_default,
            reasoning_levels(metering.settings),
        )
        refused = await metering.message_refusal(session, subscription, level=level, now=now)
        block = _message_block(refused, user) if refused is not None else None
    return _usage(usage, allowance, near_at, block)


async def _published(runtime: AccountsRuntime) -> PlansResponse:
    """Every plan-level fact both routes publish, assembled once (§19.3, §26.2).

    The one builder `GET /v1/plans` and `GET /v1/capabilities` share, so the public pricing page
    and the signed-in plan surface cannot describe a plan differently. Reads no account: what a
    plan costs and includes is the same whoever asks.
    """
    levels = reasoning_levels(runtime.settings)
    offers = await runtime.plans.offers() if runtime.plans is not None else ()
    return PlansResponse(
        plans=tuple(
            PlanResponse(
                tier=offer.tier,
                interval=offer.interval,
                amount=offer.amount_usd,
                currency=offer.currency,
                daily_equivalent=offer.daily_equivalent_usd,
                monthly_equivalent=offer.monthly_equivalent_usd,
            )
            for offer in offers
        ),
        default_interval=DEFAULT_BILLING_INTERVAL,
        reasoning=ReasoningResponse(levels=levels.levels, default=levels.default),
        costs=_costs(runtime.credits, runtime.settings, datetime.now(UTC)),
        tiers={name: _matrix(row, levels) for name, row in MATRIX.items()},
        tier_limits={name: _limits(runtime.settings, name) for name in MATRIX},
        allowances={name: allowance_kind(name) for name in MATRIX},
        deep_research_runs_per_5d={
            name: deep_research_run_cap(runtime.settings, name)
            if row.deep_research is DeepResearchAccess.LIMITED
            else None
            for name, row in MATRIX.items()
        },
    )


@router.get("/plans", summary="Plans, prices and what each includes")
async def read_plans(request: Request, response: Response) -> PlansResponse:
    """The public pricing surface: `GET /v1/capabilities` without the account (§19.3).

    **Reads no credential.** It is listed in `PUBLIC_PATHS`, declares no principal, and never
    looks at `Authorization`, so a page with no session — the pricing page — reads exactly what a
    signed-in student's plan surface reads, from the same builder.

    **Anonymous traffic cannot reach Stripe per request.** Prices come from the catalogue, which
    reuses one answer per process for `PLANS_REUSE` (`accounts.subscriptions`) on top of the
    price cache, so however many requests arrive, the processor is asked at most once per process
    per interval. Each address is also counted against `plans_rate_limit_per_address_per_minute`
    (§6.4), the way §19.6's redemption limit counts one.

    **Cached by the browser for as long as the server reuses the answer** (`Cache-Control`), so a
    cached copy is never older than what the server itself would answer.

    A broker that cannot run answers `billing_unavailable` (`503`): the limiter lives there, and
    a surface that stopped limiting when its control was down would be a surface with no limit.
    """
    runtime = runtime_of(request)
    try:
        await _count_address(request, runtime)
        published = await _published(runtime)
    except _BROKER_UNAVAILABLE:
        logger.warning("Plans could not be read: the broker is unavailable", exc_info=True)
        raise errors.billing_unavailable() from None
    response.headers["Cache-Control"] = PLANS_CACHE_CONTROL
    return published


async def _count_address(request: Request, runtime: AccountsRuntime) -> None:
    """Count one anonymous request against its address's window, or refuse it (§6.4).

    Keyed on the address the request can be attributed to (`attributable_address`), as §19.6's
    redemption limit is. Where none can be — the peer is a proxy whose forwarding entry is
    missing — the bucket is skipped rather than keyed on the proxy, which would let one caller
    spend every visitor's allowance; that is a deployment defect, so it is logged at error.
    """
    address = attributable_address(
        request.headers,
        request.client.host if request.client is not None else None,
        trusted_networks=runtime.settings.trusted_proxy_networks,
    )
    if address is None:
        logger.error("No client address could be attributed; plans are read unlimited")
        return
    decision = await runtime.limiter.check(
        "plans",
        "address",
        address,
        limit=runtime.settings.plans_rate_limit_per_address_per_minute,
        window=RATE_LIMIT_WINDOW,
        label="plans_address",
    )
    if not decision.allowed:
        raise errors.rate_limited(decision.retry_after_seconds)


@router.get("/capabilities", summary="Entitlements, caps and limits")
async def read_capabilities(request: Request, principal: PrincipalDep) -> CapabilitiesResponse:
    """§26.2's capabilities endpoint: `GET /v1/plans`, and what applies to this account.

    Static per tier, so it does not read the buckets: what a plan *permits* and what a
    student has *left* are different questions, and folding them together would make
    every capability read a Redis round trip. `GET /v1/usage` answers the second.
    """
    runtime = runtime_of(request)
    entitlements = principal.entitlements
    tier = entitlements.tier
    published = await _published(runtime)
    return CapabilitiesResponse(
        **dict(published),
        tier=tier,
        held_tier=entitlements.held_tier,
        status=entitlements.subscription.status,
        dormant=entitlements.dormant,
        capabilities=_matrix(entitlements.capabilities, reasoning_levels(runtime.settings)),
        limits=_limits(runtime.settings, tier),
        account=await _account(request, entitlements.subscription),
    )


def _limits(settings: AppSettings, tier: Tier) -> tuple[PoolLimits, ...]:
    """`tier`'s capacities in both pools, as the windows enforce them (§18.1, §18.2)."""
    limits: list[PoolLimits] = []
    for pool in (Pool.GENERAL, Pool.WEB_SEARCH):
        capacities = capacities_for(settings, tier, pool)
        limits.append(
            PoolLimits(
                pool=pool,
                capacity_5h=capacities.five_hour,
                capacity_5d=capacities.five_day,
            )
        )
    return tuple(limits)


def payer_of(subscription: Subscription) -> Payer:
    """Who pays for the plan on this row: the one decision the account's own plan surface and
    the staff's view of it (`billing.account_admin`) both state."""
    if personal_plan_in_force(subscription):
        return Payer.CARD
    if subscription.status is SubscriptionStatus.INSTITUTIONAL:
        return Payer.INSTITUTION
    if subscription.status is SubscriptionStatus.GRANTED:
        return Payer.GRANT
    return Payer.NONE


async def _account(request: Request, subscription: Subscription) -> AccountBillingResponse:
    """The account's billing facts, from its `subscriptions` row (§19.2, §19.6).

    Reads the database only for a seat, whose institution's name is on another table; every
    other answer is on the row the principal already carries.
    """
    payer = payer_of(subscription)

    institution_name: str | None = None
    seat_id = subscription.institution_seat_id
    if payer is Payer.INSTITUTION and seat_id is not None:
        async with runtime_of(request).database.session() as session:
            seat = await session.get(InstitutionSeat, seat_id)
            if seat is not None and seat.redeemed_by_user_id == subscription.user_id:
                institution_name = (await institution_of(session, seat)).name

    return AccountBillingResponse(
        interval=subscription.billing_interval,
        current_period_end=subscription.current_period_end,
        ends_at_period_end=payer is Payer.CARD and subscription.ends_at_period_end,
        payer=payer,
        institution_name=institution_name,
        has_billing_account=subscription.stripe_customer_id is not None,
    )


def _costs(metering: CreditService, settings: AppSettings, at: datetime) -> tuple[ActionCost, ...]:
    """Each action's publishable cost (§18.8's second obligation)."""
    # A search is held at the first provider discovery asks; a fallback is held only when asked.
    searches = settings.web_search_providers
    vendor = billed_as(searches[0].value) if searches else None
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
