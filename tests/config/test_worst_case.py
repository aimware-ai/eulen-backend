"""The strict worst-case arithmetic behind the plans (§32.107). **[DECIDED — founder, 2026-11-08]**

Over any 31 days, one paying student costs at most 49% of the lowest monthly revenue their plan
earns. These tests check the sums the windows are sized from. The gate that makes the bound hold
under failures and concurrency is exercised against a real ledger in
`tests/eulen/accounts/test_cost_ceiling.py`.

A credit is a fixed $0.001, so a window's cost is exact whatever the model or its price.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Final

import pytest

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.cost_ceiling import (
    PAID_TIERS,
    WINDOWS_IN_WORST_PERIOD,
    allowance_usd,
    ceiling_breakdown,
    maximum_seat_discount,
    recap_bound_usd,
    require_within_ceiling,
)
from eulen.accounts.entitlements import capacities_for
from eulen.accounts.metering import Pool
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice, default_catalog
from eulen.accounts.pricing.units import CREDIT_USD
from eulen.accounts.subscriptions import BillingInterval, Tier, plan_price_usd

CEILING: Final = Decimal("0.49")


def chat_price(settings: AppSettings) -> ModelPrice:
    return default_catalog().model_price(
        ModelKey(
            provider=settings.inference_provider,
            model="deepseek-flash",
            service_tier=settings.inference_service_tier,
        ),
        datetime.now(UTC),
    )


def worst_period_usd(settings: AppSettings, tier: Tier, interval: BillingInterval) -> Decimal:
    """Every cost a student can cause over 31 days that began with full windows."""
    price = plan_price_usd(settings, tier, interval)
    months = Decimal(12) if interval is BillingInterval.YEAR else Decimal(1)
    fee = price * Decimal(str(settings.payment_fee_fraction)) + Decimal(
        str(settings.payment_fee_fixed_usd)
    )
    shared = price / months * Decimal(str(settings.shared_cost_contribution_fraction))
    return (
        allowance_usd(settings, tier)
        + fee / months
        + shared
        + recap_bound_usd(settings, chat_price(settings))
    )


@pytest.fixture
def settings() -> AppSettings:
    return load_settings(Environment.TEST)


def test_the_founders_prices(settings: AppSettings) -> None:
    assert plan_price_usd(settings, Tier.PLUS, BillingInterval.MONTH) == Decimal(9)
    assert plan_price_usd(settings, Tier.PRO, BillingInterval.MONTH) == Decimal(19)
    assert plan_price_usd(settings, Tier.MAX, BillingInterval.MONTH) == Decimal(39)


def test_the_worst_period_starts_full_and_refills_for_31_days() -> None:
    """One full five-day window, plus 6.2 refilled. The 6.2 alone understates a month that
    follows a rest, which is what the previous bound did."""
    assert Decimal("7.2") == WINDOWS_IN_WORST_PERIOD


@pytest.mark.parametrize("tier", PAID_TIERS)
@pytest.mark.parametrize("interval", list(BillingInterval))
def test_the_worst_period_stays_inside_49_percent_of_revenue(
    settings: AppSettings, tier: Tier, interval: BillingInterval
) -> None:
    months = Decimal(12) if interval is BillingInterval.YEAR else Decimal(1)
    revenue = plan_price_usd(settings, tier, interval) / months

    assert worst_period_usd(settings, tier, interval) <= revenue * CEILING


@pytest.mark.parametrize("tier", PAID_TIERS)
def test_the_windows_are_sized_for_the_lowest_revenue(settings: AppSettings, tier: Tier) -> None:
    binding = ceiling_breakdown(settings, tier, chat_price(settings))

    assert binding.interval is BillingInterval.YEAR
    assert binding.ceiling_usd == binding.monthly_revenue_usd * CEILING


@pytest.mark.parametrize("tier", PAID_TIERS)
def test_the_windows_spend_nearly_all_of_what_the_ceiling_allows(
    settings: AppSettings, tier: Tier
) -> None:
    """Allowances are the largest that fit: within 2 credits of a five-day window of the cap."""
    binding = ceiling_breakdown(settings, tier, chat_price(settings))
    slack = binding.usage_cap_usd - allowance_usd(settings, tier)

    assert Decimal(0) <= slack < WINDOWS_IN_WORST_PERIOD * 2 * CREDIT_USD


def test_the_ceiling_fraction_cannot_be_raised_from_the_environment() -> None:
    with pytest.raises(ValueError, match=r"less than or equal to 0.49"):
        AppSettings(cost_ceiling_fraction=0.5)


def test_a_window_pushed_past_the_ceiling_is_refused_at_boot(settings: AppSettings) -> None:
    moved = settings.model_copy(update={"credits_plus_5d": 2000.0})

    with pytest.raises(ValueError, match="plus: emptying its windows"):
        require_within_ceiling(moved, chat_price(moved))


def test_the_shipped_windows_pass_the_boot_check(settings: AppSettings) -> None:
    require_within_ceiling(settings, chat_price(settings))


@pytest.mark.parametrize("tier", PAID_TIERS)
def test_a_seat_discount_limit_keeps_the_ceiling(settings: AppSettings, tier: Tier) -> None:
    """A seat keeps its plan's windows whatever it sold for, and is invoiced, so no card fee."""
    price = chat_price(settings)
    limit = maximum_seat_discount(settings, tier, price)
    revenue = plan_price_usd(settings, tier, BillingInterval.YEAR) / 12 * (1 - limit)
    shared = revenue * Decimal(str(settings.shared_cost_contribution_fraction))
    worst = allowance_usd(settings, tier) + shared + recap_bound_usd(settings, price)

    assert Decimal(0) < limit < Decimal("0.2")
    assert worst <= revenue * CEILING + Decimal("0.000001")


@pytest.mark.parametrize("tier", PAID_TIERS)
def test_each_five_hour_window_is_its_five_day_one_over_three_and_a_quarter(
    settings: AppSettings, tier: Tier
) -> None:
    """`EULEN_UNIT_ECONOMICS.md` §10.3's decided ratio, rounded down to whole credits."""
    general = capacities_for(settings, tier, Pool.GENERAL)

    expected = (Decimal(str(general.five_day)) / Decimal("3.25")).to_integral_value(
        rounding=ROUND_FLOOR
    )
    assert Decimal(str(general.five_hour)) == expected


def test_each_plans_allowance_tracks_its_price(settings: AppSettings) -> None:
    """Twice and four times the annual price buy somewhat more than that much allowance, because
    the amounts every plan shares (the card's fixed fee, the recaps, the absorbed floor) weigh
    least on the largest."""
    plus = capacities_for(settings, Tier.PLUS, Pool.GENERAL).five_day
    pro = capacities_for(settings, Tier.PRO, Pool.GENERAL).five_day
    top = capacities_for(settings, Tier.MAX, Pool.GENERAL).five_day

    assert Decimal("2.0") <= pro / plus <= Decimal("2.5")
    assert Decimal("4.0") <= top / plus <= Decimal("5.0")


def test_idles_dollar_cap_is_seventy_five_cents_at_peak(settings: AppSettings) -> None:
    """500k input and 500k output at DeepSeek's peak rate: the cap every cost of Idle's one
    free session counts against (founder, 2026-11-11)."""
    price = chat_price(settings)
    cost = price.cost_usd(
        input_tokens=settings.idle_lifetime_input_tokens,
        output_tokens=settings.idle_lifetime_output_tokens,
    )

    assert cost == Decimal("0.75")
