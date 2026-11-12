"""The founder's three paid plans: their prices, order, discounts and ceilings (§32.109)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from config import Environment, load_settings
from eulen.accounts.cost_ceiling import PAID_TIERS, absorbed_budget_credits
from eulen.accounts.entitlements import MATRIX, DeepResearchAccess
from eulen.accounts.subscriptions import BillingInterval, Tier, annual_discount, plan_price_usd
from eulen.agent.deep_research import deep_research_run_cap

SETTINGS = load_settings(Environment.TEST)


@pytest.mark.parametrize(
    ("tier", "monthly", "yearly"),
    [(Tier.PLUS, 9, 89), (Tier.PRO, 19, 179), (Tier.MAX, 39, 359)],
)
def test_the_prices_are_the_founders(tier: Tier, monthly: int, yearly: int) -> None:
    assert plan_price_usd(SETTINGS, tier, BillingInterval.MONTH) == Decimal(str(float(monthly)))
    assert plan_price_usd(SETTINGS, tier, BillingInterval.YEAR) == Decimal(str(float(yearly)))


def test_the_ladder_runs_idle_plus_pro_max() -> None:
    assert [tier.rank for tier in (Tier.IDLE, Tier.PLUS, Tier.PRO, Tier.MAX)] == [0, 1, 2, 3]
    assert PAID_TIERS == (Tier.PLUS, Tier.PRO, Tier.MAX)


def test_the_annual_discount_rises_at_every_step() -> None:
    discounts = [annual_discount(SETTINGS, tier) for tier in PAID_TIERS]

    assert [round(discount * 100, 2) for discount in discounts] == [
        Decimal("17.59"),
        Decimal("21.49"),
        Decimal("23.29"),
    ]
    assert discounts == sorted(discounts)


def test_what_only_max_has_is_unchanged_from_the_old_top_plan() -> None:
    top = MATRIX[Tier.MAX]
    assert (top.council, top.agent_tasks, top.scheduled_tasks, top.study_groups) == (
        True,
        True,
        True,
        True,
    )
    assert top.deep_research is DeepResearchAccess.FULL


def test_pro_is_plus_with_more_deep_research() -> None:
    plus, pro = MATRIX[Tier.PLUS], MATRIX[Tier.PRO]
    assert (pro.council, pro.agent_tasks, pro.scheduled_tasks, pro.study_groups) == (
        False,
        False,
        False,
        False,
    )
    assert pro.deep_research is DeepResearchAccess.LIMITED
    assert (
        deep_research_run_cap(SETTINGS, Tier.PRO) > deep_research_run_cap(SETTINGS, Tier.PLUS) > 0
    )
    assert pro.study_group_membership == plus.study_group_membership


@pytest.mark.parametrize("tier", PAID_TIERS)
def test_every_plan_can_afford_a_correction_at_any_level(tier: Tier) -> None:
    assert absorbed_budget_credits(SETTINGS, tier) >= Decimal(48)
