"""Derive token-bucket capacities for each subscription tier from its
budget target and the currently-active provider's cost per credit.

Implements the formula chain from EULEN_UNIT_ECONOMICS.md Sec 5:

    cost_per_credit = baseline_unit_cost * (1 + safety_margin.padding_fraction)
    monthly_credits = target_monthly_cogs_ceiling / cost_per_credit
    bucket_5d = monthly_credits * tier.bucket_5d_fraction_of_monthly
    bucket_5h = bucket_5d * tier.bucket_5h_fraction_of_5d

**And the same chain a second time, for the separate web-search quota**
(EULEN_BACKEND_ARCHITECTURE.md Sec 18.2):

    web_search_budget = target_monthly_cogs_ceiling
                        * tier.web_search_budget_fraction_of_monthly_cogs
    web_search_monthly_credits = web_search_budget / cost_per_credit
    ... then the identical 5d/5h split fractions

Three properties of that second chain are deliberate and load-bearing:

1. **The general-pool capacities are untouched by it.** Sec 18.1's per-tier
   5h/5d values are `[DECIDED]` and unchanged, so the web-search budget is
   derived *alongside* the general one rather than carved out of it. What
   the fraction expresses is how much of the tier's monthly COGS ceiling
   the web-search quota is permitted to add, not how much it takes away.
   Sec 18.2 states the consequence plainly and this module does not soften
   it: a separate quota is additional cost the margin simulation had not
   priced, which is why `run.py` now measures it.
2. **The same 5d/5h split fractions are reused**, because Sec 18.2 requires
   the same mechanism over the same windows -- "a third and fourth bucket
   keyed to the same user, not a different algorithm". A second pair of
   split fractions would be a different algorithm wearing the same name.
3. **The safety margin applies to both pools identically.** Credits are
   budgeted at the padded cost per credit, so a student who spends an
   entire web-search allowance costs the real, unpadded dollar figure --
   the same relationship the general pool already has.

**The ceiling input is now DERIVED, not assumed.** Until 2026-09-24
`target_monthly_cogs_ceiling_usd` was an assumed business input that the
capacities were computed *from*, and it disagreed with the founder-decided
windows in `config/base.py` by 1.95x (`eval/economics/REPORT.md` Sec 5.1).
The founders resolved that by deciding the capacities, so `providers.py` now
sets each ceiling to the value that reproduces the decided windows, and
`tests/economics/test_canonical_capacities_match.py` asserts the two agree.
The chain below is unchanged; only which end is the input changed.

**It is a sizing constant, not a business budget.** It is the monthly spend
that reproduces a decided window for a student who exhausts it. Aimware's
per-user budget is a different number that kept its old value -- $1.00 /
$2.50 / $6.00, checked against the business in `eval/economics/REPORT.md`
Sec 13 -- and the two are held apart in `EULEN_UNIT_ECONOMICS.md` Sec 5.1.1.
Nothing here is a margin input: margins are computed from simulated spend.
"""

from __future__ import annotations

from dataclasses import dataclass

from .actions import ActionType, baseline_unit_cost, credit_cost, dollar_cost
from .config import EulenEconomicConfig


@dataclass(frozen=True)
class TierBucketCapacities:
    tier_name: str
    cost_per_credit_usd: float  # includes safety margin
    monthly_credit_budget: float
    bucket_5d_credits: float
    bucket_5h_credits: float
    # The separate web-search quota (EULEN_BACKEND_ARCHITECTURE.md Sec 18.2).
    web_search_budget_usd: float
    web_search_monthly_credit_budget: float
    web_search_5d_credits: float
    web_search_5h_credits: float
    web_search_credits_per_call: float
    web_search_dollar_cost_per_call: float

    @property
    def web_search_calls_per_month(self) -> float:
        return self.web_search_monthly_credit_budget / self.web_search_credits_per_call

    @property
    def web_search_calls_per_5d(self) -> float:
        return self.web_search_5d_credits / self.web_search_credits_per_call

    @property
    def web_search_calls_per_5h(self) -> float:
        return self.web_search_5h_credits / self.web_search_credits_per_call

    @property
    def web_search_monthly_cost_at_full_use_usd(self) -> float:
        """Real dollars a student costs by spending the whole monthly
        web-search allowance -- the unpadded figure, which is what actually
        lands on the bill. Lower than `web_search_budget_usd` by exactly the
        safety margin, for the same reason the general pool's is."""
        return self.web_search_calls_per_month * self.web_search_dollar_cost_per_call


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

    web_search_budget = (
        tier.target_monthly_cogs_ceiling_usd
        * tier.web_search_budget_fraction_of_monthly_cogs
    )
    web_search_monthly_credits = web_search_budget / cost_per_credit
    web_search_5d = web_search_monthly_credits * tier.bucket_5d_fraction_of_monthly
    web_search_5h = web_search_5d * tier.bucket_5h_fraction_of_5d

    return TierBucketCapacities(
        tier_name=tier_name,
        cost_per_credit_usd=cost_per_credit,
        monthly_credit_budget=monthly_credits,
        bucket_5d_credits=bucket_5d,
        bucket_5h_credits=bucket_5h,
        web_search_budget_usd=web_search_budget,
        web_search_monthly_credit_budget=web_search_monthly_credits,
        web_search_5d_credits=web_search_5d,
        web_search_5h_credits=web_search_5h,
        web_search_credits_per_call=credit_cost(ActionType.WEB_SEARCH, config),
        web_search_dollar_cost_per_call=dollar_cost(ActionType.WEB_SEARCH, config),
    )


def all_tier_capacities(
    config: EulenEconomicConfig,
) -> dict[str, TierBucketCapacities]:
    return {name: derive_bucket_capacities(config, name) for name in config.tiers}
