"""`tools.firecrawl_plan`: the catalogued Firecrawl price against the account's real plan.

What is pinned: each self-serve plan's allotment maps to its published extra-credit price;
the catalog in force is at least every plan's price (so nothing is underpriced before the
plan is known); and each of the five outcomes is reported as itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from eulen.accounts.pricing.catalog import default_catalog
from eulen.analytics.vendors import Vendor
from tools import firecrawl_plan as tool

NOW = datetime(2026, 9, 28, tzinfo=UTC)


@pytest.mark.parametrize(
    ("allotment", "plan", "price"),
    [
        (5_000, "hobby", Decimal("5")),
        (100_000, "standard", Decimal("2.5")),
        (500_000, "growth", Decimal("2")),
        (1_000_000, "scale", Decimal("1")),
    ],
)
def test_each_plan_is_matched_only_by_its_own_price(
    allotment: int, plan: str, price: Decimal
) -> None:
    matched = tool.judge(allotment, price)
    assert (matched.status, matched.report["plan"]) == (tool.EXIT_MATCHED, plan)

    assert tool.judge(allotment, price - Decimal("0.5")).status == tool.EXIT_UNDERPRICED
    assert tool.judge(allotment, price + Decimal("0.5")).status == tool.EXIT_OVERPRICED


def test_the_catalog_in_force_underprices_no_self_serve_plan() -> None:
    """Until the account's plan is verified the catalog prices a credit at the highest
    extra-credit rate any self-serve plan charges — so a student is never charged less
    than a credit costs, whichever plan the account turns out to be on."""
    catalogued = default_catalog().vendor_price(Vendor.FIRECRAWL, NOW).usd_per_1000
    rates = [
        plan.extra_credits_usd_per_1000
        for plan in tool.PLANS_BY_MONTHLY_CREDITS.values()
        if plan.extra_credits_usd_per_1000 is not None
    ]

    assert catalogued == max(rates) == Decimal("5")


def test_a_free_plan_is_unsuitable_rather_than_priced() -> None:
    """It cannot buy credits: past its allotment every scrape answers 402."""
    verdict = tool.judge(1_000, Decimal("5"))

    assert verdict.status == tool.EXIT_UNSUITABLE
    assert verdict.report["plan"] == "free"


def test_an_unlisted_allotment_is_a_contract_to_catalogue_not_a_guess() -> None:
    assert tool.judge(3_000_000, Decimal("5")).status == tool.EXIT_UNMEASURED
    assert tool.judge(None, Decimal("5")).status == tool.EXIT_UNMEASURED


def test_no_catalogued_price_is_reported_as_underpriced() -> None:
    assert tool.judge(100_000, None).status == tool.EXIT_UNDERPRICED


@dataclass
class _Usage:
    plan_credits: int | None


@dataclass
class _Account:
    plan_credits: int | None

    async def get_credit_usage(self) -> _Usage:
        return _Usage(self.plan_credits)


async def test_the_account_is_read_through_its_usage_endpoint() -> None:
    assert (await tool.run(_Account(5_000), NOW)).status == tool.EXIT_MATCHED
    assert (await tool.run(_Account(100_000), NOW)).status == tool.EXIT_OVERPRICED
    assert (await tool.run(None, NOW)).status == tool.EXIT_UNMEASURED


def test_without_a_key_the_cli_says_it_cannot_measure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config import Environment, load_settings

    unkeyed = load_settings(Environment.TEST).model_copy(update={"firecrawl_api_key": None})
    monkeypatch.setattr(tool, "load_settings", lambda _environment: unkeyed)

    assert tool.main([]) == tool.EXIT_UNMEASURED
