"""Derive token-bucket capacities for each subscription tier from its
budget target and the credit's fixed dollar value.

Implements the formula chain from EULEN_UNIT_ECONOMICS.md Sec 5:

    monthly_credits = target_monthly_cogs_ceiling / credit_usd
    bucket_5d = monthly_credits * tier.bucket_5d_fraction_of_monthly
    bucket_5h = bucket_5d * tier.bucket_5h_fraction_of_5d

**And the same chain a second time, for the separate web-search quota**
(EULEN_BACKEND_ARCHITECTURE.md Sec 18.2):

    web_search_budget = target_monthly_cogs_ceiling
                        * tier.web_search_budget_fraction_of_monthly_cogs
    web_search_monthly_credits = web_search_budget / credit_usd
    web_search_5d = web_search_monthly_credits * tier.bucket_5d_fraction_of_monthly
    web_search_5h = web_search_5d * tier.web_search_bucket_5h_fraction_of_5d

Three properties of that second chain are deliberate and load-bearing:

1. **The general-pool capacities are untouched by it.** Sec 18.1's per-tier
   5h/5d values are `[DECIDED]` and unchanged, so the web-search budget is
   derived *alongside* the general one rather than carved out of it. What
   the fraction expresses is how much of the tier's monthly COGS ceiling
   the web-search quota is permitted to add, not how much it takes away.
   Sec 18.2 states the consequence plainly and this module does not soften
   it: a separate quota is additional cost the margin simulation had not
   priced, which is why `run.py` now measures it.
2. **The same monthly-to-5-day fraction is reused**, because Sec 18.2 requires
   the same mechanism over the same windows -- "a third and fourth bucket
   keyed to the same user, not a different algorithm". Only the 5-hour share
   is the web-search quota's own, because the decided caps set it so.
3. **The credit is the same fixed dollar amount in both pools.** A student
   who spends an entire web-search allowance costs exactly its capacity at
   `credit_usd`, the same relationship the general pool has.

**The ceiling input is DERIVED, not assumed.** The founders decide the
capacities (`config/base.py`), so `providers.py` sets each ceiling to the value
that reproduces the decided windows at `credit_usd`, and
`tests/economics/test_canonical_capacities_match.py` asserts the two agree.

**It is a sizing constant, neither a business budget nor the worst case.** It is
the monthly spend that reproduces a decided window when a month is counted as
1/0.24375 = 4.1 five-day windows; a student who exhausts every window draws 6.2
in a 31-day month (`tests/config/test_worst_case.py`). Aimware's per-user
budget is the average, checked against the business in `eval/economics/REPORT.md`
Sec 13, and the two are held apart in `EULEN_UNIT_ECONOMICS.md` Sec 5.1.1.
Nothing here is a margin input: margins are computed from simulated spend.
"""

from __future__ import annotations

from dataclasses import dataclass

from .actions import ActionType, credit_cost, dollar_cost
from .config import EulenEconomicConfig


@dataclass(frozen=True)
class TierBucketCapacities:
    tier_name: str
    cost_per_credit_usd: float  # the credit's fixed dollar value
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
        web-search allowance -- equal to `web_search_budget_usd`, because every
        call is charged exactly what it cost."""
        return self.web_search_calls_per_month * self.web_search_dollar_cost_per_call


def derive_bucket_capacities(
    config: EulenEconomicConfig, tier_name: str
) -> TierBucketCapacities:
    if tier_name not in config.tiers:
        raise KeyError(
            f"Unknown tier {tier_name!r}; known tiers: {sorted(config.tiers)}"
        )
    tier = config.tiers[tier_name]
    cost_per_credit = config.credit_usd

    monthly_credits = tier.target_monthly_cogs_ceiling_usd / cost_per_credit
    bucket_5d = monthly_credits * tier.bucket_5d_fraction_of_monthly
    bucket_5h = bucket_5d * tier.bucket_5h_fraction_of_5d

    web_search_budget = (
        tier.target_monthly_cogs_ceiling_usd
        * tier.web_search_budget_fraction_of_monthly_cogs
    )
    web_search_monthly_credits = web_search_budget / cost_per_credit
    web_search_5d = web_search_monthly_credits * tier.bucket_5d_fraction_of_monthly
    web_search_5h = web_search_5d * tier.web_search_bucket_5h_fraction_of_5d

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
