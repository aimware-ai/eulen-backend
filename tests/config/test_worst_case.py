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

import pytest

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.cost_ceiling import (
    PAID_TIERS,
    WINDOWS_IN_WORST_PERIOD,
    allowance_usd,
    ceiling_breakdown,
    ceiling_fraction,
    maximum_seat_discount,
    recap_bound_usd,
    require_within_ceiling,
)
from eulen.accounts.entitlements import capacities_for
from eulen.accounts.metering import Pool
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice, default_catalog
from eulen.accounts.pricing.units import CREDIT_USD
from eulen.accounts.subscriptions import BillingInterval, Tier, plan_price_usd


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
def test_the_worst_period_stays_inside_its_plans_ceiling(
    settings: AppSettings, tier: Tier, interval: BillingInterval
) -> None:
    months = Decimal(12) if interval is BillingInterval.YEAR else Decimal(1)
    revenue = plan_price_usd(settings, tier, interval) / months

    assert worst_period_usd(settings, tier, interval) <= revenue * ceiling_fraction(settings, tier)


@pytest.mark.parametrize("tier", PAID_TIERS)
def test_the_windows_are_sized_for_the_lowest_revenue(settings: AppSettings, tier: Tier) -> None:
    binding = ceiling_breakdown(settings, tier, chat_price(settings))

    assert binding.interval is BillingInterval.YEAR
    assert binding.ceiling_usd == binding.monthly_revenue_usd * ceiling_fraction(settings, tier)


def test_maxs_windows_spend_nearly_all_of_what_its_ceiling_allows(settings: AppSettings) -> None:
    """Max's allowance is the largest that fits its 49%: within 2 credits of a five-day window."""
    binding = ceiling_breakdown(settings, Tier.MAX, chat_price(settings))
    slack = binding.usage_cap_usd - allowance_usd(settings, Tier.MAX)

    assert Decimal(0) <= slack < WINDOWS_IN_WORST_PERIOD * 2 * CREDIT_USD


@pytest.mark.parametrize(("tier", "sized"), [(Tier.PLUS, 289), (Tier.PRO, 653)])
def test_plus_and_pro_windows_grew_with_the_measured_cost_inside_their_ceiling(
    settings: AppSettings, tier: Tier, sized: int
) -> None:
    """Founder, 2026-12-15: Plus's and Pro's five-day windows are 1.40x what the 49% ceiling first
    sized, the measured rise in a turn's mean cost on DeepSeek-V4.1-Flash-1214, and their ceiling
    was raised to 62% so the larger windows still fit it."""
    general = capacities_for(settings, tier, Pool.GENERAL)
    binding = ceiling_breakdown(settings, tier, chat_price(settings))

    assert Decimal(str(general.five_day)) == (Decimal(sized) * Decimal("1.40")).to_integral_value()
    assert allowance_usd(settings, tier) <= binding.usage_cap_usd


@pytest.mark.parametrize(
    ("field", "decided"),
    [
        ("cost_ceiling_fraction_plus", 0.62),
        ("cost_ceiling_fraction_pro", 0.62),
        ("cost_ceiling_fraction_max", 0.49),
    ],
)
def test_no_ceiling_can_be_raised_from_the_environment(field: str, decided: float) -> None:
    """Each plan's ceiling is bounded at what the founder decided for it (2026-12-15: 62% for
    Plus and Pro, 49% for Max), so no environment can raise one."""
    with pytest.raises(ValueError, match=rf"less than or equal to {decided}"):
        AppSettings.model_validate({field: decided + 0.01})


def test_raising_plus_and_pro_moves_nothing_for_max() -> None:
    """The 2026-12-15 decision raised Plus's and Pro's ceilings and windows and nothing else."""
    settings = AppSettings()
    assert ceiling_fraction(settings, Tier.PLUS) == ceiling_fraction(settings, Tier.PRO)
    assert ceiling_fraction(settings, Tier.PLUS) == Decimal("0.62")
    assert ceiling_fraction(settings, Tier.MAX) == Decimal("0.49")
    assert (settings.credits_max_5h, settings.credits_max_5d) == (422.0, 1374.0)
    with pytest.raises(ValueError):
        ceiling_fraction(settings, Tier.IDLE)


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
    assert worst <= revenue * ceiling_fraction(settings, tier) + Decimal("0.000001")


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
    """Pro's price is about twice Plus's and buys a little more than that much allowance, both at
    62%. Max, at four times Plus's price and still at 49%, buys about 3.4 times Plus's."""
    plus = capacities_for(settings, Tier.PLUS, Pool.GENERAL).five_day
    pro = capacities_for(settings, Tier.PRO, Pool.GENERAL).five_day
    top = capacities_for(settings, Tier.MAX, Pool.GENERAL).five_day

    assert Decimal("2.0") <= pro / plus <= Decimal("2.5")
    assert Decimal("3.0") <= top / plus <= Decimal("4.0")


def test_idles_dollar_cap_is_seventy_five_cents_at_peak(settings: AppSettings) -> None:
    """500k input and 500k output at DeepSeek's peak rate: the cap every cost of Idle's one
    free session counts against (founder, 2026-11-11)."""
    price = chat_price(settings)
    cost = price.cost_usd(
        input_tokens=settings.idle_lifetime_input_tokens,
        output_tokens=settings.idle_lifetime_output_tokens,
    )

    assert cost == Decimal("0.75")
