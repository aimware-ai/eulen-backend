"""The strict per-student cost ceiling, and Idle's dollar cap (§32.107, §32.110).

**The rule.** Over any 31 days, everything one paying student causes to be spent costs at most
their plan's ceiling — 62% for Plus and Pro, 49% for Max (`ceiling_fraction`) — of the revenue
their plan earns, at the plan's lowest monthly revenue: the annual price over twelve. Founder
decisions, 2026-11-08 and 2026-12-15.

**Two mechanisms, and only one of them is the guarantee.**

- *The windows* (`credits_{tier}_*`) are sized by `allowance_usd` so that a student who empties
  every window of a 31-day month that began with them full stays inside the ceiling. They shape
  ordinary use, but they cannot be the guarantee: a failed call is free to the student, so it
  never touches a window, and a turn is charged only once it has finished, whatever that
  leaves the window at.
- *The gate* is the guarantee, asked before every provider call (`CreditService.open_call`,
  §32.108). A call leaves only if what the student really cost over the trailing 31 days —
  charged and absorbed alike — plus what everything unfinished can still cost, plus this
  call's own worst case, fits the cap. An action is asked the same first (`reserve`), so one
  there is no room for is refused before it starts.

**Deductions come off the cap before any usage does.** `ceiling_breakdown` subtracts what a
student costs whether or not they send a message: the card processor's fee, a bounded weekly
recap, and a fixed share of revenue toward shared costs (Firecrawl, the hosted browser, Tinybird,
Railway, Postgres, Redis, storage, email and error tracking). That share is a contribution, not
a recovery: Eulen absorbs the rest of those bills, so it needs no subscriber count
(`shared_cost_contribution_fraction`). OpenRouter's 5.5% credit-purchase fee is not a deduction
here: it is inside the catalogued rate of every gateway model, so each call already draws it
from the student's credits.

**Outside the ceiling, deliberately.** One-time platform investment and resources every
subscriber shares — book-library OCR, corpus embeddings, general evaluation — benefit no
individual student. A purchased overage credit is paid for by the student who spends it.

**Idle earns nothing, so a share of it would be nothing.** It has one free session instead, once
per account: one chat turn, with the files it reads, then the paywall (founder, 2026-11-11). The
same gate holds the session to a dollar cap, what `idle_lifetime_input_tokens` and
`idle_lifetime_output_tokens` cost together at the catalogued chat price ($0.75), and every cost
counts against it, whatever it was spent on (`CreditService._ceiling_credits`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Final

from config.base import AppSettings
from eulen.accounts.entitlements import capacities_for
from eulen.accounts.metering import Pool
from eulen.accounts.pricing.bounds import call_bound_usd, output_cap
from eulen.accounts.pricing.catalog import ModelPrice
from eulen.accounts.pricing.units import CREDIT_USD, MICRO_CREDIT
from eulen.accounts.subscriptions import BillingInterval, Tier, plan_price_usd

CEILING_PERIOD: Final = timedelta(days=31)
"""The longest calendar month, measured as a rolling span so no month boundary resets it."""

WINDOWS_IN_WORST_PERIOD: Final = Decimal(31) / Decimal(5) + Decimal(1)
"""How many five-day windows 31 days can spend: the one the student starts with, full, and the
6.2 that refill continuously over the period."""

RECAPS_IN_PERIOD: Final = 5
"""The most weekly recaps 31 days can hold."""

RECAP_INPUT_TOKENS: Final = 16_000
"""A ceiling on what a recap reads: one week's activity facts and its instructions."""

PAID_TIERS: Final = (Tier.PLUS, Tier.PRO, Tier.MAX)


@dataclass(frozen=True, slots=True)
class CeilingBreakdown:
    """How one billing interval's revenue becomes the dollars its student may cost, monthly."""

    tier: Tier
    interval: BillingInterval
    monthly_revenue_usd: Decimal
    ceiling_usd: Decimal
    payment_processing_usd: Decimal
    shared_cost_contribution_usd: Decimal
    recap_usd: Decimal

    @property
    def usage_cap_usd(self) -> Decimal:
        """What is left for the student's own usage after every deduction."""
        return (
            self.ceiling_usd
            - self.payment_processing_usd
            - self.shared_cost_contribution_usd
            - self.recap_usd
        )

    @property
    def usage_cap_credits(self) -> Decimal:
        """The cap in credits, down to the micro-credit a ledger amount carries.

        Down, because a revenue share need not end within `MICRO_CREDIT` (62% of Plus's
        annual month does not): an unrounded cap would sit between two storable amounts, and
        a balance stored at the cap would read as past it.
        """
        return (self.usage_cap_usd / CREDIT_USD).quantize(MICRO_CREDIT, rounding=ROUND_FLOOR)


def recap_bound_usd(settings: AppSettings, chat_price: ModelPrice) -> Decimal:
    """The most the weekly recaps of one period can cost, at the served model's price."""
    one = call_bound_usd(
        chat_price,
        estimated_input_tokens=RECAP_INPUT_TOKENS,
        max_output_tokens=output_cap(settings, settings.inference_internal_reasoning_level),
    )
    return one * RECAPS_IN_PERIOD


def ceiling_fraction(settings: AppSettings, tier: Tier) -> Decimal:
    """The share of `tier`'s lowest monthly revenue one student may cost over 31 days: 62% for
    Plus and Pro, 49% for Max (founder, 2026-12-15). Each paid plan has its own setting, so raising
    one plan's ceiling moves nothing for another."""
    fractions = {
        Tier.PLUS: settings.cost_ceiling_fraction_plus,
        Tier.PRO: settings.cost_ceiling_fraction_pro,
        Tier.MAX: settings.cost_ceiling_fraction_max,
    }
    if tier not in fractions:
        raise ValueError(f"{tier.value} earns no revenue, so it has no cost ceiling (§32.110).")
    return Decimal(str(fractions[tier]))


def _breakdown(
    settings: AppSettings, tier: Tier, interval: BillingInterval, recap_usd: Decimal
) -> CeilingBreakdown:
    price = plan_price_usd(settings, tier, interval)
    months = Decimal(12) if interval is BillingInterval.YEAR else Decimal(1)
    revenue = price / months
    fee = price * Decimal(str(settings.payment_fee_fraction)) + Decimal(
        str(settings.payment_fee_fixed_usd)
    )
    return CeilingBreakdown(
        tier=tier,
        interval=interval,
        monthly_revenue_usd=revenue,
        ceiling_usd=revenue * ceiling_fraction(settings, tier),
        payment_processing_usd=fee / months,
        shared_cost_contribution_usd=revenue
        * Decimal(str(settings.shared_cost_contribution_fraction)),
        recap_usd=recap_usd,
    )


def ceiling_breakdown(
    settings: AppSettings, tier: Tier, chat_price: ModelPrice
) -> CeilingBreakdown:
    """The binding breakdown: the billing interval that leaves the student the least.

    One set of windows serves both intervals, so it is sized for the one that earns less.
    """
    recap = recap_bound_usd(settings, chat_price)
    return min(
        (_breakdown(settings, tier, interval, recap) for interval in BillingInterval),
        key=lambda breakdown: breakdown.usage_cap_usd,
    )


def allowance_usd(settings: AppSettings, tier: Tier) -> Decimal:
    """What emptying every window of a full-start 31-day period costs, absorbed budget included."""
    general = capacities_for(settings, tier, Pool.GENERAL).five_day
    web_search = capacities_for(settings, tier, Pool.WEB_SEARCH).five_day
    absorbed = absorbed_budget_credits(settings, tier)
    return WINDOWS_IN_WORST_PERIOD * (general + web_search + absorbed) * CREDIT_USD


def absorbed_budget_credits(settings: AppSettings, tier: Tier) -> Decimal:
    """How much company-side failure Eulen absorbs for one student, per rolling 5 days (§18.9).

    A share of the plan's 5-day window, and never less than one citation correction at the most
    expensive level: a smaller budget than that would refuse every correction it exists to pay for.
    """
    general = capacities_for(settings, tier, Pool.GENERAL).five_day
    return max(
        general * Decimal(str(settings.absorbed_budget_fraction)),
        Decimal(str(settings.absorbed_budget_floor_credits)),
    )


def maximum_seat_discount(settings: AppSettings, tier: Tier, chat_price: ModelPrice) -> Decimal:
    """The largest institutional discount off the annual price that still keeps the ceiling.

    A seat has the plan's windows whatever it was sold at, and it is invoiced, so it carries no
    card fee. Solves `ceiling(r) - contribution(r) - recap >= allowance` for the revenue `r`.
    """
    full = plan_price_usd(settings, tier, BillingInterval.YEAR) / Decimal(12)
    kept = ceiling_fraction(settings, tier) - Decimal(
        str(settings.shared_cost_contribution_fraction)
    )
    needed = allowance_usd(settings, tier) + recap_bound_usd(settings, chat_price)
    discount = Decimal(1) - needed / (kept * full)
    # Down to what `institutions.discount` can store, so storing it cannot round it up.
    return max(Decimal(0), discount).quantize(Decimal("0.0001"), rounding=ROUND_FLOOR)


def require_within_ceiling(settings: AppSettings, chat_price: ModelPrice) -> None:
    """Refuse a configuration whose windows could not be emptied inside the ceiling.

    The gate holds the ceiling whatever the windows say; this stops a deployment from promising
    an allowance it would then refuse to deliver.
    """
    for tier in PAID_TIERS:
        cap = ceiling_breakdown(settings, tier, chat_price).usage_cap_usd
        allowance = allowance_usd(settings, tier)
        if allowance > cap:
            raise ValueError(
                f"{tier.value}: emptying its windows costs ${allowance:.4f}, above the "
                f"${cap:.4f} its ceiling leaves for usage (§32.107)."
            )


__all__ = [
    "CEILING_PERIOD",
    "PAID_TIERS",
    "WINDOWS_IN_WORST_PERIOD",
    "CeilingBreakdown",
    "absorbed_budget_credits",
    "allowance_usd",
    "ceiling_breakdown",
    "ceiling_fraction",
    "maximum_seat_discount",
    "recap_bound_usd",
    "require_within_ceiling",
]
