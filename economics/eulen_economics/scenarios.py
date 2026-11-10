"""Named scenarios exercising the full model, per the founder's explicit
request list. Each scenario function returns a small, structured result
object; `run_all_scenarios()` runs the complete suite and returns everything
together for report.py to render.
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass

from .actions import DEFAULT_MESSAGE, cost_table, default_message_tokens
from .aggregate import ConcurrencyEstimate, capacity_multiplier_needed, estimate_peak_concurrency
from .config import EulenEconomicConfig, ProviderName
from .growth import (
    JORDAN_TOTAL_TERTIARY_ENROLLMENT,
    MilestoneCapacityEstimate,
    all_capacity_estimates,
)
from .institutional import (
    DEFAULT_MARGIN_FLOOR,
    InstitutionalDiscountSweep,
    scenario_institutional_discount_sweep,
)
from .providers import default_config
from .simulate import SimulationResult, run_population_simulation
from .tiers import TierBucketCapacities, all_tier_capacities
from .usage_model import (
    exam_period_usage_profile,
    expected_usage_profile,
    heavy_usage_profile,
)

DEFAULT_N_USERS = 2000
DEFAULT_SIMULATED_DAYS = 30


def _stable_seed(*parts: str) -> int:
    """A deterministic, cross-process-stable seed derived from string parts.

    Python's built-in `hash()` on strings is randomized per-process by
    design (PEP 456, since Python 3.3, for security reasons) -- using it to
    derive a Monte Carlo seed silently breaks this package's own
    "reproducible seeded sampling" guarantee: the same scenario would sample
    a *different* population every time the process restarts, even with
    every input held fixed. `zlib.crc32` has no such randomization and is
    stable across processes, machines, and Python versions.
    """
    return zlib.crc32("|".join(parts).encode("utf-8"))


# ---------------------------------------------------------------------------
# Scenario 1: baseline cost table + bucket capacities under the active config
# ---------------------------------------------------------------------------


@dataclass
class CostAndCapacityScenario:
    label: str
    cost_table: dict[str, dict[str, float]]
    tier_capacities: dict[str, TierBucketCapacities]


def scenario_cost_and_capacity(config: EulenEconomicConfig, label: str) -> CostAndCapacityScenario:
    return CostAndCapacityScenario(
        label=label,
        cost_table=cost_table(config),
        tier_capacities=all_tier_capacities(config),
    )


# ---------------------------------------------------------------------------
# Scenario 2: provider switch (DeepSeek vs RunPod), same everything else
# ---------------------------------------------------------------------------


@dataclass
class ProviderSwitchScenario:
    deepseek: CostAndCapacityScenario
    runpod: CostAndCapacityScenario
    baseline_cost_ratio_runpod_to_deepseek: float


def scenario_provider_switch(config: EulenEconomicConfig) -> ProviderSwitchScenario:
    di_config = config.with_provider(ProviderName.DEEPSEEK)
    rp_config = config.with_provider(ProviderName.RUNPOD)
    di = scenario_cost_and_capacity(di_config, "deepseek")
    rp = scenario_cost_and_capacity(rp_config, "runpod")
    ratio = (
        rp.cost_table[DEFAULT_MESSAGE.value]["dollar_cost"]
        / di.cost_table[DEFAULT_MESSAGE.value]["dollar_cost"]
    )
    return ProviderSwitchScenario(
        deepseek=di, runpod=rp, baseline_cost_ratio_runpod_to_deepseek=ratio
    )


# ---------------------------------------------------------------------------
# Scenario 3: population simulations under expected / heavy / exam-peak usage
# ---------------------------------------------------------------------------


@dataclass
class UsageStressScenarios:
    expected: dict[str, SimulationResult]
    heavy: dict[str, SimulationResult]
    exam_peak: dict[str, SimulationResult]


def scenario_usage_stress(
    config: EulenEconomicConfig,
    n_users: int = DEFAULT_N_USERS,
    simulated_days: int = DEFAULT_SIMULATED_DAYS,
) -> UsageStressScenarios:
    profiles = {
        "expected": expected_usage_profile(),
        "heavy": heavy_usage_profile(),
        "exam_peak": exam_period_usage_profile(),
    }
    results: dict[str, dict[str, SimulationResult]] = {k: {} for k in profiles}
    for profile_key, profile in profiles.items():
        for tier_name in config.tiers:
            results[profile_key][tier_name] = run_population_simulation(
                config=config,
                tier_name=tier_name,
                n_users=n_users,
                simulated_days=simulated_days,
                distribution=profile.distribution,
                action_mix=profile.action_mix,
                seed=_stable_seed(profile_key, tier_name),
            )
    return UsageStressScenarios(
        expected=results["expected"],
        heavy=results["heavy"],
        exam_peak=results["exam_peak"],
    )


# ---------------------------------------------------------------------------
# Scenario 4: Deep Research / Council tier-eligibility economic impact
# ---------------------------------------------------------------------------


@dataclass
class TierEligibilityScenario:
    feature: str
    tier_name: str
    with_feature: SimulationResult
    without_feature: SimulationResult
    margin_delta: float  # without - with; positive means the feature costs margin


def scenario_feature_eligibility(
    config: EulenEconomicConfig,
    feature: str,  # "deep_research" or "council"
    tier_name: str,
    n_users: int = DEFAULT_N_USERS,
    simulated_days: int = DEFAULT_SIMULATED_DAYS,
) -> TierEligibilityScenario:
    if feature not in ("deep_research", "council"):
        raise ValueError("feature must be 'deep_research' or 'council'")

    flag_name = "allow_deep_research" if feature == "deep_research" else "allow_council"

    with_config = config.with_tier_update(tier_name, **{flag_name: True})
    without_config = config.with_tier_update(tier_name, **{flag_name: False})

    profile = heavy_usage_profile()  # use the heavier mix so the feature's
    # usage rate is high enough to produce a measurable margin difference --
    # under the default "expected" mix its probability is small enough that
    # the effect would be swamped by simulation noise at DEFAULT_N_USERS.

    with_result = run_population_simulation(
        with_config,
        tier_name,
        n_users,
        simulated_days,
        profile.distribution,
        profile.action_mix,
        seed=1001,
    )
    without_result = run_population_simulation(
        without_config,
        tier_name,
        n_users,
        simulated_days,
        profile.distribution,
        profile.action_mix,
        seed=1001,
    )

    margin_delta = without_result.implied_margin - with_result.implied_margin
    return TierEligibilityScenario(
        feature=feature,
        tier_name=tier_name,
        with_feature=with_result,
        without_feature=without_result,
        margin_delta=margin_delta,
    )


# ---------------------------------------------------------------------------
# Scenario 5: provider-price sensitivity
# ---------------------------------------------------------------------------


@dataclass
class PriceSensitivityScenario:
    """What a provider price change does under a fixed-dollar credit.

    A turn is charged its exact cost, so the price moves how many turns a window buys
    and never what a window costs: the worst-case monthly cost per tier is the same in
    every row, and that invariance is the property this sweep exists to show.
    """

    multipliers: list[float]
    credits_per_default_turn: dict[float, float]
    turns_per_5d_window: dict[float, dict[str, float]]
    worst_case_monthly_cogs_usd: dict[float, dict[str, float]]


def scenario_price_sensitivity(
    config: EulenEconomicConfig,
    multipliers: list[float] | None = None,
) -> PriceSensitivityScenario:
    if not multipliers:
        multipliers = [0.25, 0.5, 1.0, 2.0, 4.0]
    pricing = config.deepseek_pricing
    credits: dict[float, float] = {}
    turns: dict[float, dict[str, float]] = {}
    worst: dict[float, dict[str, float]] = {}
    for multiplier in multipliers:
        cached = pricing.cached_input_price_per_million
        swept = config.model_copy(
            update={
                "deepseek_pricing": pricing.model_copy(
                    update={
                        "input_price_per_million": pricing.input_price_per_million * multiplier,
                        "output_price_per_million": pricing.output_price_per_million * multiplier,
                        "cached_input_price_per_million": (
                            None if cached is None else cached * multiplier
                        ),
                    }
                )
            }
        )
        per_turn = cost_table(swept)[DEFAULT_MESSAGE.value]["credit_cost"]
        capacities = all_tier_capacities(swept)
        credits[multiplier] = per_turn
        turns[multiplier] = {
            name: cap.bucket_5d_credits / per_turn for name, cap in capacities.items()
        }
        worst[multiplier] = {
            name: cap.monthly_credit_budget * cap.cost_per_credit_usd
            for name, cap in capacities.items()
        }
    return PriceSensitivityScenario(
        multipliers=list(multipliers),
        credits_per_default_turn=credits,
        turns_per_5d_window=turns,
        worst_case_monthly_cogs_usd=worst,
    )


# ---------------------------------------------------------------------------
# Scenario 5b: overage-markup sensitivity
# ---------------------------------------------------------------------------


@dataclass
class OverageMarkupScenario:
    price_multipliers: list[float]
    results_by_multiplier: dict[float, dict[str, SimulationResult]]


def scenario_overage_markup_sweep(
    config: EulenEconomicConfig,
    price_multipliers: list[float] | None = None,
    n_users: int = DEFAULT_N_USERS,
    simulated_days: int = DEFAULT_SIMULATED_DAYS,
) -> OverageMarkupScenario:
    """How much would a modest overage markup improve margin, given how
    frequently overage is already purchased even under expected usage?
    Run under the heavy profile, since that's where overage purchase rates
    (and therefore markup sensitivity) are highest."""
    if not price_multipliers:
        price_multipliers = [1.0, 1.2, 1.5, 2.0]

    profile = heavy_usage_profile()
    results: dict[float, dict[str, SimulationResult]] = {}
    for multiplier in price_multipliers:
        swept_config = config.model_copy(
            update={
                "overage_pricing": config.overage_pricing.model_copy(
                    update={"price_multiplier": multiplier}
                )
            }
        )
        results[multiplier] = {
            tier_name: run_population_simulation(
                swept_config,
                tier_name,
                n_users,
                simulated_days,
                profile.distribution,
                profile.action_mix,
                seed=2002,
            )
            for tier_name in ("plus", "pro", "max")
        }
    return OverageMarkupScenario(
        price_multipliers=list(price_multipliers), results_by_multiplier=results
    )


# ---------------------------------------------------------------------------
# Scenario 5c: web-search cap sweep -- the separate quota's sizing decision
# ---------------------------------------------------------------------------


@dataclass
class WebSearchCapSweep:
    """What each candidate web-search budget fraction actually buys.

    This scenario exists to close EULEN_BACKEND_ARCHITECTURE.md Sec 33.2
    item 8. That item is explicit that the sizing "is a real budget call,
    not arithmetic", so this does not pick a number -- it renders the
    consequences of each candidate side by side so the call can be made
    against something. The active default lives in providers.py.
    """

    budget_fractions: list[float]
    capacities_by_fraction: dict[float, dict[str, TierBucketCapacities]]
    active_fraction_by_tier: dict[str, float]


def scenario_web_search_cap_sweep(
    config: EulenEconomicConfig,
    budget_fractions: list[float] | None = None,
) -> WebSearchCapSweep:
    if not budget_fractions:
        budget_fractions = [0.10, 0.15, 0.20, 0.25, 0.30, 0.40]

    results: dict[float, dict[str, TierBucketCapacities]] = {}
    for fraction in budget_fractions:
        swept = config
        for tier_name in config.tiers:
            swept = swept.with_tier_update(
                tier_name, web_search_budget_fraction_of_monthly_cogs=fraction
            )
        results[fraction] = all_tier_capacities(swept)

    return WebSearchCapSweep(
        budget_fractions=list(budget_fractions),
        capacities_by_fraction=results,
        active_fraction_by_tier={
            name: tier.web_search_budget_fraction_of_monthly_cogs
            for name, tier in config.tiers.items()
        },
    )


# ---------------------------------------------------------------------------
# Scenario 6: exam-period aggregate concurrency check
# ---------------------------------------------------------------------------


@dataclass
class ConcurrencyScenario:
    label: str
    assumptions: dict[str, float]
    estimate: ConcurrencyEstimate
    capacity_multiplier_needed: float | None


def scenario_exam_period_concurrency(
    config: EulenEconomicConfig,
    base_active_users: int = 2000,  # ASSUMED: illustrative early-launch cohort size
    fraction_active_in_peak_window: float = 0.15,  # ASSUMED: fraction of the
    # base cohort actively using Eulen in any given peak moment
    avg_session_duration_seconds: float = 600.0,  # ASSUMED: 10-minute session
    assumed_capacity_tokens_per_second: float | None = None,
) -> ConcurrencyScenario:
    avg_session_total_tokens = float(default_message_tokens(config)) * 3
    # ASSUMED: ~3 messages per session as a rough session-shape proxy.

    estimate = estimate_peak_concurrency(
        base_active_users=base_active_users,
        fraction_active_in_peak_window=fraction_active_in_peak_window,
        avg_session_total_tokens=avg_session_total_tokens,
        avg_session_duration_seconds=avg_session_duration_seconds,
        seasonal_multiplier_at_peak=2.35,
        assumed_capacity_tokens_per_second=assumed_capacity_tokens_per_second,
    )
    return ConcurrencyScenario(
        label="exam_period_peak_concurrency",
        assumptions={
            "base_active_users": base_active_users,
            "fraction_active_in_peak_window": fraction_active_in_peak_window,
            "avg_session_total_tokens": avg_session_total_tokens,
            "avg_session_duration_seconds": avg_session_duration_seconds,
            "seasonal_multiplier_at_peak": 2.35,
        },
        estimate=estimate,
        capacity_multiplier_needed=capacity_multiplier_needed(estimate),
    )


# ---------------------------------------------------------------------------
# Scenario 7: Jordan growth-model-driven concurrency/infrastructure sizing
# ---------------------------------------------------------------------------


@dataclass
class GrowthCapacityScenario:
    tam: int
    estimates: list[MilestoneCapacityEstimate]


def scenario_growth_capacity(
    config: EulenEconomicConfig, tam: int = JORDAN_TOTAL_TERTIARY_ENROLLMENT
) -> GrowthCapacityScenario:
    return GrowthCapacityScenario(tam=tam, estimates=all_capacity_estimates(config, tam))


# ---------------------------------------------------------------------------
# Scenario 8: institutional volume-discount schedule
# ---------------------------------------------------------------------------


@dataclass
class InstitutionalDiscountScenario:
    plus: InstitutionalDiscountSweep
    pro: InstitutionalDiscountSweep


def scenario_institutional_discounts(
    config: EulenEconomicConfig,
    n_users: int = DEFAULT_N_USERS,
    simulated_days: int = DEFAULT_SIMULATED_DAYS,
    margin_floor: float = DEFAULT_MARGIN_FLOOR,
) -> InstitutionalDiscountScenario:
    return InstitutionalDiscountScenario(
        plus=scenario_institutional_discount_sweep(
            config,
            "plus",
            margin_floor=margin_floor,
            n_users=n_users,
            simulated_days=simulated_days,
        ),
        pro=scenario_institutional_discount_sweep(
            config, "max", margin_floor=margin_floor, n_users=n_users, simulated_days=simulated_days
        ),
    )


# ---------------------------------------------------------------------------
# Full suite
# ---------------------------------------------------------------------------


@dataclass
class FullScenarioSuite:
    baseline: CostAndCapacityScenario
    provider_switch: ProviderSwitchScenario
    usage_stress: UsageStressScenarios
    deep_research_on_plus: TierEligibilityScenario
    council_on_plus: TierEligibilityScenario
    council_on_max: TierEligibilityScenario
    price_sensitivity: PriceSensitivityScenario
    overage_markup_sweep: OverageMarkupScenario
    web_search_cap_sweep: WebSearchCapSweep
    exam_period_concurrency: ConcurrencyScenario
    growth_capacity: GrowthCapacityScenario
    institutional_discounts: InstitutionalDiscountScenario
    active_overage_multiplier: float  # the multiplier actually used to compute
    # Sec 4's margin figures -- read from the config, never hardcoded in the
    # report, so this can never silently drift out of sync with providers.py
    # the way a hardcoded string in report.py once did.


def run_all_scenarios(config: EulenEconomicConfig | None = None) -> FullScenarioSuite:
    cfg = config or default_config()

    baseline = scenario_cost_and_capacity(cfg, "baseline_deepseek")
    provider_switch = scenario_provider_switch(cfg)
    usage_stress = scenario_usage_stress(cfg)
    deep_research_on_plus = scenario_feature_eligibility(cfg, "deep_research", "plus")
    council_on_plus = scenario_feature_eligibility(cfg, "council", "plus")
    council_on_max = scenario_feature_eligibility(cfg, "council", "max")
    price_sensitivity = scenario_price_sensitivity(cfg)
    overage_markup_sweep = scenario_overage_markup_sweep(cfg)
    web_search_cap_sweep = scenario_web_search_cap_sweep(cfg)
    exam_period_concurrency = scenario_exam_period_concurrency(cfg)
    growth_capacity = scenario_growth_capacity(cfg)
    institutional_discounts = scenario_institutional_discounts(cfg)

    return FullScenarioSuite(
        baseline=baseline,
        provider_switch=provider_switch,
        usage_stress=usage_stress,
        deep_research_on_plus=deep_research_on_plus,
        council_on_plus=council_on_plus,
        council_on_max=council_on_max,
        price_sensitivity=price_sensitivity,
        overage_markup_sweep=overage_markup_sweep,
        web_search_cap_sweep=web_search_cap_sweep,
        exam_period_concurrency=exam_period_concurrency,
        growth_capacity=growth_capacity,
        institutional_discounts=institutional_discounts,
        active_overage_multiplier=cfg.overage_pricing.price_multiplier,
    )
