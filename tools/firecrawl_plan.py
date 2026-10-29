"""Which Firecrawl plan Eulen's account is on, and whether the catalog prices it right (§18.11).

```
uv run --env-file .env python -m tools.firecrawl_plan
```

**Why this exists.** Firecrawl's marginal price depends on the plan: credits beyond a plan's
monthly allotment are bought in 5 USD increments, and an increment buys 1,000 credits on
Hobby, 2,000 on Standard, 2,500 on Growth and 5,000 on Scale (`docs.firecrawl.dev/billing`,
retrieved 2026-09-28). A catalogued price below the account's increment price understates
what every scrape costs Eulen; one above it overcharges students for the difference.

**The catalog's rule.** It prices a credit at the extra-credit rate of the plan the account is
verifiably on — and at the highest such rate of any self-serve plan, Hobby's $5 per 1,000,
until that plan has been verified. This reads the account's monthly allotment from
Firecrawl's own usage endpoint, names the plan it belongs to, and says which of three
things is true:

- **matched** — the catalog prices the account's plan exactly;
- **underpriced** — the catalog's price is below the plan's: students are being charged less
  than a credit costs. Append a catalog entry at the plan's price now;
- **overpriced** — the catalog's price is above it: append an entry at the plan's price,
  effective from when the account moved onto the plan, to stop overcharging.

A Free-plan account is refused outright: it cannot buy credits at all, so once its monthly
allotment is spent every scrape answers `402` — there is no marginal price to catalogue, and
no production deployment should run on it.

Reports and changes nothing. A catalog entry is appended by hand, effective-dated, and
re-pinned with `python -m eulen.accounts.pricing --lock` — a deliberate act.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Protocol

from config import Environment, load_settings
from eulen.accounts.pricing.catalog import UnpricedVendorError, default_catalog
from eulen.accounts.pricing.vendors import Vendor

EXIT_MATCHED: Final = 0
EXIT_UNDERPRICED: Final = 1
EXIT_OVERPRICED: Final = 2
EXIT_UNMEASURED: Final = 3
EXIT_UNSUITABLE: Final = 4


@dataclass(frozen=True, slots=True)
class Plan:
    name: str
    extra_credits_usd_per_1000: Decimal | None
    """What 1,000 credits beyond the monthly allotment cost; `None` where the plan cannot
    buy any."""


PLANS_BY_MONTHLY_CREDITS: Final[dict[int, Plan]] = {
    1_000: Plan("free", None),
    5_000: Plan("hobby", Decimal("5")),
    100_000: Plan("standard", Decimal("2.5")),
    500_000: Plan("growth", Decimal("2")),
    1_000_000: Plan("scale", Decimal("1")),
}
"""Firecrawl's self-serve plans by monthly allotment, each with its extra-credit price:
5 USD buys 1,000 credits on Hobby, 2,000 on Standard, 2,500 on Growth and 5,000 on Scale
(`docs.firecrawl.dev/billing`, `eval/launch/price_catalog_evidence.json`). An allotment not
listed is an Enterprise contract, whose price is its contract's, not a published one."""


class CreditUsageSource(Protocol):
    async def get_credit_usage(self) -> Any: ...


@dataclass(frozen=True, slots=True)
class Verdict:
    status: int
    report: dict[str, Any]


def judge(plan_credits: int | None, catalogued: Decimal | None) -> Verdict:
    """The account's plan against the catalogued price, as one of the five outcomes."""
    report: dict[str, Any] = {
        "plan_credits": plan_credits,
        "catalogued_usd_per_1000": None if catalogued is None else str(catalogued),
    }
    plan = PLANS_BY_MONTHLY_CREDITS.get(plan_credits) if plan_credits is not None else None
    if plan is None:
        report["finding"] = (
            "The account's monthly allotment matches no published self-serve plan — an "
            "Enterprise contract, or an answer Firecrawl changed. Catalogue its contract price."
        )
        return Verdict(EXIT_UNMEASURED, report)
    report["plan"] = plan.name
    if plan.extra_credits_usd_per_1000 is None:
        report["finding"] = (
            "The Free plan cannot buy credits: once its allotment is spent every scrape "
            "answers 402. Move the account to a paid plan before production."
        )
        return Verdict(EXIT_UNSUITABLE, report)
    required = plan.extra_credits_usd_per_1000
    report["plan_usd_per_1000"] = str(required)
    if catalogued is None:
        report["finding"] = "Firecrawl has no catalogued price, so the product never calls it."
        return Verdict(EXIT_UNDERPRICED, report)
    if catalogued < required:
        report["finding"] = (
            f"Underpriced: a credit costs ${required}/1,000 on {plan.name} and the catalog "
            f"charges ${catalogued}/1,000. Append an entry at the plan's price now."
        )
        return Verdict(EXIT_UNDERPRICED, report)
    if catalogued > required:
        report["finding"] = (
            f"Overpriced: the catalog charges ${catalogued}/1,000 and a credit costs "
            f"${required}/1,000 on {plan.name}. Append an entry at the plan's price, "
            "effective from when the account moved onto it."
        )
        return Verdict(EXIT_OVERPRICED, report)
    report["finding"] = f"Matched: the catalog prices the {plan.name} plan exactly."
    return Verdict(EXIT_MATCHED, report)


async def run(source: CreditUsageSource | None, at: datetime) -> Verdict:
    try:
        catalogued: Decimal | None = (
            default_catalog().vendor_price(Vendor.FIRECRAWL, at).usd_per_1000
        )
    except UnpricedVendorError:
        catalogued = None
    if source is None:
        return Verdict(
            EXIT_UNMEASURED,
            {"finding": "FIRECRAWL_API_KEY is not set, so the account cannot be read."},
        )
    usage = await source.get_credit_usage()
    plan_credits = getattr(usage, "plan_credits", None)
    return judge(plan_credits if isinstance(plan_credits, int) else None, catalogued)


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(
        prog="firecrawl_plan",
        description="Check the catalogued Firecrawl price against the account's plan.",
    ).parse_args(argv)
    settings = load_settings(Environment.LOCAL)
    source: CreditUsageSource | None = None
    if settings.firecrawl_api_key:
        from firecrawl import AsyncFirecrawl

        source = AsyncFirecrawl(api_key=settings.firecrawl_api_key)
    verdict = asyncio.run(run(source, datetime.now(UTC)))
    sys.stdout.write(json.dumps(verdict.report, ensure_ascii=False, indent=2) + "\n")
    return verdict.status


if __name__ == "__main__":
    sys.exit(main())
