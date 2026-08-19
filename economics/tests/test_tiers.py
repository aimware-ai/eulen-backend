import math

from eulen_economics.providers import default_config
from eulen_economics.tiers import derive_bucket_capacities


def test_idle_budget_matches_hand_calculation():
    config = default_config()
    caps = derive_bucket_capacities(config, "idle")
    # $1.00 target COGS / ($0.00019 * 1.35 safety-padded cost-per-credit)
    expected_cost_per_credit = 0.00019 * 1.35
    expected_monthly = 1.00 / expected_cost_per_credit
    assert math.isclose(caps.cost_per_credit_usd, expected_cost_per_credit, rel_tol=1e-6)
    assert math.isclose(caps.monthly_credit_budget, expected_monthly, rel_tol=1e-6)


def test_bucket_split_fractions_applied_correctly():
    config = default_config()
    caps = derive_bucket_capacities(config, "mach")
    tier = config.tiers["mach"]
    expected_5d = caps.monthly_credit_budget * tier.bucket_5d_fraction_of_monthly
    expected_5h = expected_5d * tier.bucket_5h_fraction_of_5d
    assert math.isclose(caps.bucket_5d_credits, expected_5d, rel_tol=1e-9)
    assert math.isclose(caps.bucket_5h_credits, expected_5h, rel_tol=1e-9)


def test_5day_to_5hour_ratio_matches_benchmark_recommendation():
    # doc/COMPARABLE_USAGE_BENCHMARKS.md Sec 5.5: the 5-day:5-hour ratio should
    # sit in the 3.0-3.5x range (widened from the original 2.222x) to absorb a
    # realistic multi-day exam-period usage pattern. Target chosen: 3.25x.
    config = default_config()
    for tier_name in ("idle", "mach", "escape"):
        caps = derive_bucket_capacities(config, tier_name)
        ratio = caps.bucket_5d_credits / caps.bucket_5h_credits
        assert math.isclose(ratio, 3.25, rel_tol=1e-6)


def test_5hour_bucket_unchanged_by_the_ratio_widening():
    # The widening must come entirely from growing the 5-day bucket, not from
    # shrinking the already research-validated 5-hour bucket (see the
    # derivation comment in providers.py's default_tiers()).
    config = default_config()
    caps = derive_bucket_capacities(config, "mach")
    assert math.isclose(caps.bucket_5h_credits, 731, abs_tol=1)


def test_tier_multipliers_are_independent_of_safety_margin():
    config = default_config()
    idle = derive_bucket_capacities(config, "idle")
    mach = derive_bucket_capacities(config, "mach")
    escape = derive_bucket_capacities(config, "escape")
    # Multipliers come from the ratio of COGS ceilings, which safety margin
    # (a multiplicative factor on cost-per-credit) cancels out of.
    assert math.isclose(
        mach.monthly_credit_budget / idle.monthly_credit_budget, 2.5, rel_tol=1e-9
    )
    assert math.isclose(
        escape.monthly_credit_budget / idle.monthly_credit_budget, 6.0, rel_tol=1e-9
    )


def test_unknown_tier_raises():
    config = default_config()
    try:
        derive_bucket_capacities(config, "nonexistent")
        assert False, "expected KeyError"
    except KeyError:
        pass


def test_with_tier_update_produces_independent_copy():
    config = default_config()
    updated = config.with_tier_update("mach", allow_deep_research=False)
    assert config.tiers["mach"].allow_deep_research is True
    assert updated.tiers["mach"].allow_deep_research is False
    # everything else on the tier is preserved
    assert updated.tiers["mach"].monthly_price_usd == config.tiers["mach"].monthly_price_usd
