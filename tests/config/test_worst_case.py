"""The founder's worst-case bound on what a paid tier can cost (§18.1). **[DECIDED —
founder, 2026-09-27]**

A paid tier's worst case — a student who exhausts every window in a 31-day month — costs at
most **half its price**, including the separate web-search pool and the failures Eulen
absorbs for them. With a credit fixed at $0.001 of cost that worst case is exact rather than
estimated: a 31-day month refills 6.2 five-day windows, and every credit spent is a
thousandth of a dollar whatever the model or its price.

The capacities are environment-settable (§18.1), so this is what stops an operator — or a
later change to a default — from moving one past the bound without anyone noticing.
"""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal
from typing import Final

import pytest

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.entitlements import capacities_for
from eulen.accounts.metering import Pool
from eulen.accounts.pricing.units import CREDIT_USD
from eulen.accounts.subscriptions import Tier

MONTHLY_PRICE_USD: Final = {Tier.MACH: Decimal(10), Tier.ESCAPE: Decimal(30)}
"""The decided monthly prices (`AIMWARE_CONCEPT.md` §4.9.2), against which the bound is
stated. Annual billing discounts neither the windows nor this bound's month."""

WORST_CASE_SHARE: Final = Decimal("0.5")
MONTH_OF_REFILLS: Final = Decimal(31) / Decimal(5)
"""How many five-day windows a 31-day month refills."""


def worst_month_usd(settings: AppSettings, tier: Tier) -> Decimal:
    general = capacities_for(settings, tier, Pool.GENERAL)
    web_search = capacities_for(settings, tier, Pool.WEB_SEARCH)
    absorbed = Decimal(str(general.five_day)) * Decimal(str(settings.absorbed_budget_fraction))
    per_window = Decimal(str(general.five_day)) + Decimal(str(web_search.five_day)) + absorbed
    return MONTH_OF_REFILLS * per_window * CREDIT_USD


@pytest.mark.parametrize("tier", [Tier.MACH, Tier.ESCAPE])
def test_a_paid_tiers_worst_month_costs_at_most_half_its_price(tier: Tier) -> None:
    settings = load_settings(Environment.TEST)

    assert worst_month_usd(settings, tier) <= MONTHLY_PRICE_USD[tier] * WORST_CASE_SHARE


def test_the_decided_windows_sit_just_under_the_bound() -> None:
    """$4.99 of $10 and $14.95 of $30 — the bound is spent, not left idle, which is what
    makes the capacities the largest the decision allows."""
    settings = load_settings(Environment.TEST)

    assert worst_month_usd(settings, Tier.MACH).quantize(Decimal("0.01")) == Decimal("4.99")
    assert worst_month_usd(settings, Tier.ESCAPE).quantize(Decimal("0.01")) == Decimal("14.95")


def test_a_window_pushed_past_the_bound_fails_here() -> None:
    settings = load_settings(Environment.TEST).model_copy(update={"credits_mach_5d": 700.0})

    assert worst_month_usd(settings, Tier.MACH) > MONTHLY_PRICE_USD[Tier.MACH] * WORST_CASE_SHARE


@pytest.mark.parametrize("tier", [Tier.IDLE, Tier.MACH, Tier.ESCAPE])
def test_each_five_hour_window_is_its_five_day_one_over_three_and_a_quarter(tier: Tier) -> None:
    """`EULEN_UNIT_ECONOMICS.md` §10.3's decided ratio, rounded down to whole credits."""
    settings = load_settings(Environment.TEST)
    general = capacities_for(settings, tier, Pool.GENERAL)

    expected = (Decimal(str(general.five_day)) / Decimal("3.25")).to_integral_value(
        rounding=ROUND_FLOOR
    )
    assert Decimal(str(general.five_hour)) == expected
