"""Institutional/bulk volume-discount analysis.

`AIMWARE_CONCEPT.md` Sec 4.9.3 already decided the *mechanics* of
institutional licensing (sales-assisted sign-up, per-seat activation keys,
one annual Plus-or-Pro tier per institution, invoice-then-Stripe-fallback
billing) -- the one piece left open was the volume-discount *schedule*
itself. Per the founder's explicit instruction, that schedule should follow
from Plus/Pro's own already-decided pricing and this package's own
completed margin simulations, not from new external research: an
institutional deal is priced off the same product, at the same cost, sold in
bulk -- the only question this module answers is how much discount that
already-measured margin can absorb before it stops being a real business.

Method: hold everything about the simulated tier (bucket sizes, action costs,
usage pattern) fixed, and sweep only `monthly_price_usd` downward by a
discount fraction, re-running the exact same population simulation used
everywhere else in this package. This reuses real, already-validated cost
data -- no institutional-specific cost or usage assumption is introduced.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import EulenEconomicConfig
from .simulate import SimulationResult, run_population_simulation
from .usage_model import heavy_usage_profile

DEFAULT_N_USERS = 2000
DEFAULT_SIMULATED_DAYS = 30

# BEST-JUDGMENT, not sourced externally (per the founder's explicit
# direction that this schedule should follow from Eulen's own numbers, not
# further research): the minimum true margin (subscription + overage revenue
# vs. real cost) an institutional deal must retain to still be a defensible
# business, not just a break-even volume play. 50% is chosen because it sits
# comfortably above raw COGS breakeven, leaves real headroom for the
# uncosted operational overhead EULEN_UNIT_ECONOMICS.md Sec 8 names
# (Supabase/Tinybird/hosting, the memory layer's own LLM-mediated write
# path), and is consistent with common enterprise/wholesale SaaS practice of
# selling bulk seats at a real, but bounded, margin compression relative to
# retail -- retail Plus/Pro margins run 75-96% across profiles (Sec 4 of
# the generated report), so a 50% floor represents a genuine, substantial
# discount headroom, not a token one.
DEFAULT_MARGIN_FLOOR = 0.50

# Swept under the founder's own stated concern: heavy, not expected, usage --
# institutional/university-affiliated cohorts are plausibly correlated
# toward heavier, more exam-synchronized usage than the general individual
# population (the same correlated-demand risk EULEN_UNIT_ECONOMICS.md Sec 6
# already flags), so the discount schedule is sized against the more
# conservative, margin-binding profile rather than the more comfortable
# "expected" one.


@dataclass(frozen=True)
class DiscountLevelResult:
    discount_fraction: float
    effective_monthly_price_usd: float
    simulation: SimulationResult


@dataclass(frozen=True)
class InstitutionalDiscountSweep:
    tier_name: str
    margin_floor: float
    results_by_discount: list[DiscountLevelResult]
    max_defensible_discount: float | None  # highest swept discount that still clears the floor


def _price_at_discount(
    config: EulenEconomicConfig, tier_name: str, discount: float
) -> EulenEconomicConfig:
    tier = config.tiers[tier_name]
    new_price = tier.monthly_price_usd * (1.0 - discount)
    return config.with_tier_update(tier_name, monthly_price_usd=new_price)


def scenario_institutional_discount_sweep(
    config: EulenEconomicConfig,
    tier_name: str,
    discount_fractions: list[float] | None = None,
    margin_floor: float = DEFAULT_MARGIN_FLOOR,
    n_users: int = DEFAULT_N_USERS,
    simulated_days: int = DEFAULT_SIMULATED_DAYS,
) -> InstitutionalDiscountSweep:
    if not discount_fractions:
        discount_fractions = [0.0, 0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90]

    profile = heavy_usage_profile()
    results: list[DiscountLevelResult] = []
    for discount in discount_fractions:
        swept_config = _price_at_discount(config, tier_name, discount)
        sim = run_population_simulation(
            swept_config,
            tier_name,
            n_users,
            simulated_days,
            profile.distribution,
            profile.action_mix,
            seed=3003,
        )
        results.append(
            DiscountLevelResult(
                discount_fraction=discount,
                effective_monthly_price_usd=swept_config.tiers[tier_name].monthly_price_usd,
                simulation=sim,
            )
        )

    # Margin decreases monotonically as discount increases (same cost, less
    # revenue), so the max defensible discount is simply the largest swept
    # value that still clears the floor -- computed from the results
    # regardless of the order `discount_fractions` was passed in.
    qualifying = [
        r.discount_fraction for r in results if r.simulation.implied_margin >= margin_floor
    ]
    max_defensible = max(qualifying) if qualifying else None

    return InstitutionalDiscountSweep(
        tier_name=tier_name,
        margin_floor=margin_floor,
        results_by_discount=results,
        max_defensible_discount=max_defensible,
    )
