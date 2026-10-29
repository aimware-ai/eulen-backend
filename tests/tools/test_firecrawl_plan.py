"""`tools.firecrawl_plan`: the catalogued Firecrawl price against the account's real plan.

What is pinned: each self-serve plan's allotment maps to its published extra-credit price;
the catalog in force is at least every plan's price (so nothing is underpriced before the
plan is known); and each of the five outcomes is reported as itself.

The exit codes are `OPERATIONS.md`'s contract with the operator's shell, the documented
command builds the SDK client from the configured key and reads the allotment through its
usage endpoint, and the SDK field that names a plan is asserted rather than assumed — the
step that would otherwise fail silently as `unmeasured` if Firecrawl renamed it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from eulen.accounts.pricing.catalog import UnpricedVendorError, default_catalog
from eulen.accounts.pricing.vendors import Vendor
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


def test_the_exit_codes_are_what_operations_documents() -> None:
    """OPERATIONS.md names these as literal exit codes the operator's shell reads, so a
    renumbering that kept the names would still break every documented invocation."""
    assert (
        tool.EXIT_MATCHED,
        tool.EXIT_UNDERPRICED,
        tool.EXIT_OVERPRICED,
        tool.EXIT_UNMEASURED,
        tool.EXIT_UNSUITABLE,
    ) == (0, 1, 2, 3, 4)


def test_each_plan_is_firecrawls_published_allotment_at_its_published_rate() -> None:
    """Firecrawl's self-serve plans, by monthly allotment and extra-credit rate as published
    (`eval/launch/price_catalog_evidence.json`). A mistyped allotment would silently report
    that account as an Enterprise contract instead of naming the plan it is on."""
    assert {
        1_000: tool.Plan("free", None),
        5_000: tool.Plan("hobby", Decimal("5")),
        100_000: tool.Plan("standard", Decimal("2.5")),
        500_000: tool.Plan("growth", Decimal("2")),
        1_000_000: tool.Plan("scale", Decimal("1")),
    } == tool.PLANS_BY_MONTHLY_CREDITS


def test_the_sdk_reports_the_plan_allotment_the_tool_reads() -> None:
    """The tool names the plan from `CreditUsage.plan_credits`. If Firecrawl stopped
    carrying that field the tool would report `unmeasured` forever, telling an operator with
    a key that it could not read the account — a failure no other test would catch."""
    from firecrawl.v2.types import CreditUsage

    usage = CreditUsage(remaining_credits=4_000, plan_credits=5_000)

    assert getattr(usage, "plan_credits", None) == 5_000


def test_the_cli_reads_the_plan_through_the_authenticated_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The documented command builds the SDK client with the configured key and judges what
    its usage endpoint reports — the path a fake `source` never exercises."""
    from config import Environment, load_settings

    keyed = load_settings(Environment.TEST).model_copy(update={"firecrawl_api_key": "fc-plan-key"})
    monkeypatch.setattr(tool, "load_settings", lambda _environment: keyed)
    seen: list[str] = []

    class _Sdk:
        def __init__(self, api_key: str) -> None:
            seen.append(api_key)

        async def get_credit_usage(self) -> _Usage:
            return _Usage(5_000)

    monkeypatch.setattr("firecrawl.AsyncFirecrawl", _Sdk)

    # The tool prices a credit as of the day it runs, so the expectation is read the same way:
    # a fixed date would pin the test to whichever catalog entry was current when it was written.
    catalogued = default_catalog().vendor_price(Vendor.FIRECRAWL, datetime.now(UTC)).usd_per_1000
    expected = tool.judge(5_000, catalogued)

    assert tool.main([]) == expected.status
    assert seen == ["fc-plan-key"]


async def test_a_catalog_without_a_firecrawl_price_is_underpriced_not_a_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The catalog in force always prices Firecrawl. Were that entry removed, `run` must say
    the price is missing — append one — rather than let the pricing error escape to the CLI."""

    class _Unpriced:
        def vendor_price(self, vendor: Vendor, instant: datetime) -> object:
            raise UnpricedVendorError(vendor, instant)

    monkeypatch.setattr(tool, "default_catalog", lambda: _Unpriced())

    verdict = await tool.run(_Account(5_000), NOW)

    assert verdict.status == tool.EXIT_UNDERPRICED
    assert verdict.report["catalogued_usd_per_1000"] is None
