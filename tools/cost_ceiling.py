"""The plans' worst-case arithmetic, and what the shared-cost contribution recovers (§32.107).

```
uv run --frozen python -m tools.cost_ceiling
uv run --frozen python -m tools.cost_ceiling --plus 400 --pro 60 --shared-bill 480
```

Spends nothing and calls nothing: every figure comes from the configured settings and the price
catalog. With subscriber counts and the month's shared bills it also reports how much of that bill
the contribution would recover. That is the number to watch, because the founder's rule is that
students contribute to those bills and never carry all of them
(`shared_cost_contribution_fraction`): if recovery reaches 100%, lower the fraction.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.cost_ceiling import (
    PAID_TIERS,
    allowance_usd,
    ceiling_breakdown,
    maximum_seat_discount,
)
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice, default_catalog
from eulen.accounts.subscriptions import BillingInterval, Tier, annual_discount, plan_price_usd


def _chat_price(settings: AppSettings) -> ModelPrice:
    return default_catalog().model_price(
        ModelKey(
            provider=settings.inference_provider,
            model=str(settings.inference_model or "deepseek-flash"),
            service_tier=settings.inference_service_tier,
        ),
        datetime.now(UTC),
    )


def report(
    settings: AppSettings, *, counts: dict[Tier, int], shared_bill: Decimal
) -> dict[str, Any]:
    """Each plan's breakdown, and the recovery ratio when a bill and counts are given."""
    price = _chat_price(settings)
    plans: dict[str, Any] = {}
    contribution = Decimal(0)
    for tier in PAID_TIERS:
        binding = ceiling_breakdown(settings, tier, price)
        allowance = allowance_usd(settings, tier)
        total = (
            allowance
            + binding.payment_processing_usd
            + binding.shared_cost_contribution_usd
            + binding.recap_usd
        )
        contribution += binding.shared_cost_contribution_usd * counts.get(tier, 0)
        plans[tier.value] = {
            "monthly_usd": str(plan_price_usd(settings, tier, BillingInterval.MONTH)),
            "yearly_usd": str(plan_price_usd(settings, tier, BillingInterval.YEAR)),
            "binding_interval": binding.interval.value,
            "lowest_monthly_revenue_usd": str(round(binding.monthly_revenue_usd, 4)),
            "ceiling_usd": str(round(binding.ceiling_usd, 4)),
            "payment_processing_usd": str(round(binding.payment_processing_usd, 4)),
            "shared_cost_contribution_usd": str(round(binding.shared_cost_contribution_usd, 4)),
            "recap_usd": str(round(binding.recap_usd, 4)),
            "usage_cap_usd": str(round(binding.usage_cap_usd, 4)),
            "windows_fully_emptied_usd": str(round(allowance, 4)),
            "total_worst_case_usd": str(round(total, 4)),
            "share_of_revenue": str(round(total / binding.monthly_revenue_usd, 4)),
            "annual_discount": str(annual_discount(settings, tier).quantize(Decimal("0.0001"))),
            "maximum_seat_discount": str(round(maximum_seat_discount(settings, tier, price), 4)),
        }
    result: dict[str, Any] = {"plans": plans}
    if shared_bill > 0:
        result["shared_costs"] = {
            "monthly_bill_usd": str(shared_bill),
            "contribution_usd": str(round(contribution, 2)),
            "recovered_share": str(round(contribution / shared_bill, 4)),
            "students_carry_the_whole_bill": contribution >= shared_bill,
        }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools.cost_ceiling", description=__doc__)
    parser.add_argument("--plus", type=int, default=0, help="Paying Plus students")
    parser.add_argument("--pro", type=int, default=0, help="Paying Pro students")
    parser.add_argument("--max", type=int, default=0, help="Paying Max students")
    parser.add_argument("--shared-bill", type=Decimal, default=Decimal(0), help="USD a month")
    args = parser.parse_args(argv)
    settings = load_settings(Environment.LOCAL)
    outcome = report(
        settings,
        counts={Tier.PLUS: args.plus, Tier.PRO: args.pro, Tier.MAX: args.max},
        shared_bill=args.shared_bill,
    )
    sys.stdout.write(json.dumps(outcome, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
