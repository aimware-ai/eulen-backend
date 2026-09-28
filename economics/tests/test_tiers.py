import math

from eulen_economics.providers import CREDIT_USD, DECIDED_CAPACITIES, default_config
from eulen_economics.tiers import derive_bucket_capacities


def test_the_credit_is_the_fixed_dollar_value_in_every_tier():
    config = default_config()
    for tier_name in config.tiers:
        assert derive_bucket_capacities(config, tier_name).cost_per_credit_usd == CREDIT_USD


def test_tier_capacities_are_the_founder_decided_values():
    config = default_config()
    for name, (five_hour, five_day, web_five_hour, web_five_day) in DECIDED_CAPACITIES.items():
        caps = derive_bucket_capacities(config, name)
        assert math.isclose(caps.bucket_5h_credits, five_hour, rel_tol=1e-9)
        assert math.isclose(caps.bucket_5d_credits, five_day, rel_tol=1e-9)
        assert math.isclose(caps.web_search_5h_credits, web_five_hour, rel_tol=1e-9)
        assert math.isclose(caps.web_search_5d_credits, web_five_day, rel_tol=1e-9)


def test_the_ceiling_is_the_worst_case_cost_of_the_decided_window():
    # A fixed-dollar credit makes the worst case closed-form: the ceiling is exactly the
    # monthly spend that reproduces the decided 5-day window.
    config = default_config()
    for name, (_, five_day, _, _) in DECIDED_CAPACITIES.items():
        tier = config.tiers[name]
        expected = five_day * CREDIT_USD / tier.bucket_5d_fraction_of_monthly
        assert math.isclose(tier.target_monthly_cogs_ceiling_usd, expected, rel_tol=1e-12)


def test_bucket_split_fractions_applied_correctly():
    config = default_config()
    caps = derive_bucket_capacities(config, "mach")
    tier = config.tiers["mach"]
    expected_5d = caps.monthly_credit_budget * tier.bucket_5d_fraction_of_monthly
    expected_5h = expected_5d * tier.bucket_5h_fraction_of_5d
    assert math.isclose(caps.bucket_5d_credits, expected_5d, rel_tol=1e-9)
    assert math.isclose(caps.bucket_5h_credits, expected_5h, rel_tol=1e-9)


def test_5day_to_5hour_ratio_stays_in_the_benchmark_range():
    # doc/COMPARABLE_USAGE_BENCHMARKS.md Sec 5.5: the 5-day:5-hour ratio should sit in
    # the 3.0-3.5x range to absorb a realistic multi-day exam-period pattern. The decided
    # windows keep the chosen 3.25x to within a credit.
    config = default_config()
    for tier_name in ("idle", "mach", "escape"):
        caps = derive_bucket_capacities(config, tier_name)
        ratio = caps.bucket_5d_credits / caps.bucket_5h_credits
        assert 3.0 <= ratio <= 3.5
        assert math.isclose(ratio, 3.25, rel_tol=0.01)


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


# ---------------------------------------------------------------------------
# The separate web-search quota (EULEN_BACKEND_ARCHITECTURE.md Sec 18.2)
# ---------------------------------------------------------------------------


def test_web_search_budget_is_a_share_of_the_same_cogs_ceiling():
    config = default_config()
    for tier_name in ("idle", "mach", "escape"):
        caps = derive_bucket_capacities(config, tier_name)
        tier = config.tiers[tier_name]
        expected = (
            tier.target_monthly_cogs_ceiling_usd
            * tier.web_search_budget_fraction_of_monthly_cogs
        )
        assert math.isclose(caps.web_search_budget_usd, expected, rel_tol=1e-9)


def test_web_search_pool_reuses_the_monthly_to_five_day_fraction():
    # Sec 18.2: the same mechanism over the same windows. The 5-day window is the same
    # share of the month in both pools; only the 5-hour share is the quota's own.
    config = default_config()
    for tier_name in ("idle", "mach", "escape"):
        caps = derive_bucket_capacities(config, tier_name)
        tier = config.tiers[tier_name]
        assert math.isclose(
            caps.web_search_5d_credits,
            caps.web_search_monthly_credit_budget * tier.bucket_5d_fraction_of_monthly,
            rel_tol=1e-12,
        )
        assert math.isclose(
            caps.web_search_5h_credits,
            caps.web_search_5d_credits * tier.web_search_bucket_5h_fraction_of_5d,
            rel_tol=1e-12,
        )


def test_the_general_pool_is_untouched_by_the_web_search_budget():
    # Sec 18.1's general capacities are [DECIDED]. Adding the separate quota must not
    # move them, whatever share it is given.
    config = default_config()
    baseline = {
        name: derive_bucket_capacities(config, name)
        for name in ("idle", "mach", "escape")
    }
    widened = config
    for tier_name in config.tiers:
        widened = widened.with_tier_update(
            tier_name, web_search_budget_fraction_of_monthly_cogs=0.9
        )
    for tier_name, before in baseline.items():
        after = derive_bucket_capacities(widened, tier_name)
        assert math.isclose(after.bucket_5h_credits, before.bucket_5h_credits, rel_tol=1e-12)
        assert math.isclose(after.bucket_5d_credits, before.bucket_5d_credits, rel_tol=1e-12)
        assert after.web_search_5h_credits > before.web_search_5h_credits


def test_a_full_web_search_allowance_costs_exactly_its_budget():
    # Every call is charged its exact cost, so spending the whole allowance costs the
    # budget itself -- no margin sits between them any more.
    config = default_config()
    caps = derive_bucket_capacities(config, "idle")
    assert math.isclose(
        caps.web_search_calls_per_month,
        caps.web_search_monthly_credit_budget / caps.web_search_credits_per_call,
        rel_tol=1e-9,
    )
    assert math.isclose(
        caps.web_search_monthly_cost_at_full_use_usd, caps.web_search_budget_usd, rel_tol=1e-9
    )


def test_the_web_search_caps_climb_with_the_tier():
    # EULEN_UX_BLUEPRINT.md Sec 10.2: "Included, capped / Higher cap / Highest cap".
    config = default_config()
    idle = derive_bucket_capacities(config, "idle")
    mach = derive_bucket_capacities(config, "mach")
    escape = derive_bucket_capacities(config, "escape")
    assert idle.web_search_calls_per_month < mach.web_search_calls_per_month
    assert mach.web_search_calls_per_month < escape.web_search_calls_per_month


def test_a_web_search_share_outside_zero_to_one_is_rejected():
    config = default_config()
    for invalid in (-0.1, 1.0, 1.5):
        try:
            config.with_tier_update(
                "idle", web_search_budget_fraction_of_monthly_cogs=invalid
            )
            assert False, f"expected ValueError for {invalid!r}"
        except ValueError:
            pass


def test_a_web_search_five_hour_share_outside_its_range_is_rejected():
    config = default_config()
    for invalid in (0.0, -0.2, 1.2):
        try:
            config.with_tier_update("idle", web_search_bucket_5h_fraction_of_5d=invalid)
            assert False, f"expected ValueError for {invalid!r}"
        except ValueError:
            pass
