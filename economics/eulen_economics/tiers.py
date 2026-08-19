"""Derive token-bucket capacities for each subscription tier from its
budget target and the currently-active provider's cost per credit.

Implements the formula chain from EULEN_UNIT_ECONOMICS.md Sec 5:

    cost_per_credit = baseline_unit_cost * (1 + safety_margin.padding_fraction)
    monthly_credits = target_monthly_cogs_ceiling / cost_per_credit
    bucket_5d = monthly_credits * tier.bucket_5d_fraction_of_monthly
    bucket_5h = bucket_5d * tier.bucket_5h_fraction_of_5d
"""

from __future__ import annotations

from dataclasses import dataclass

from .actions import baseline_unit_cost
from .config import EulenEconomicConfig


@dataclass(frozen=True)
class TierBucketCapacities:
    tier_name: str
    cost_per_credit_usd: float  # includes safety margin
    monthly_credit_budget: float
    bucket_5d_credits: float
    bucket_5h_credits: float


def cost_per_credit_with_safety_margin(config: EulenEconomicConfig) -> float:
    base = baseline_unit_cost(config)
    return base * (1.0 + config.safety_margin.padding_fraction)


def derive_bucket_capacities(
    config: EulenEconomicConfig, tier_name: str
) -> TierBucketCapacities:
    if tier_name not in config.tiers:
        raise KeyError(
            f"Unknown tier {tier_name!r}; known tiers: {sorted(config.tiers)}"
        )
    tier = config.tiers[tier_name]
    cost_per_credit = cost_per_credit_with_safety_margin(config)
    monthly_credits = tier.target_monthly_cogs_ceiling_usd / cost_per_credit
    bucket_5d = monthly_credits * tier.bucket_5d_fraction_of_monthly
    bucket_5h = bucket_5d * tier.bucket_5h_fraction_of_5d
    return TierBucketCapacities(
        tier_name=tier_name,
        cost_per_credit_usd=cost_per_credit,
        monthly_credit_budget=monthly_credits,
        bucket_5d_credits=bucket_5d,
        bucket_5h_credits=bucket_5h,
    )


def all_tier_capacities(
    config: EulenEconomicConfig,
) -> dict[str, TierBucketCapacities]:
    return {name: derive_bucket_capacities(config, name) for name in config.tiers}
