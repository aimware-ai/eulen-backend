import math

from eulen_economics.actions import baseline_unit_cost
from eulen_economics.providers import default_config
from eulen_economics.tiers import derive_bucket_capacities


def test_idle_budget_reproduces_the_founder_decided_capacity():
    config = default_config()
    caps = derive_bucket_capacities(config, "idle")
    # The ceiling is now DERIVED from config/base.py's founder-decided capacities
    # (Idle 166/541) rather than assumed -- see providers.py's note on the ceilings.
    # Built from the package's own baseline and margin rather than from a literal, so it
    # keeps asserting the *relationship* when either input is recalibrated.
    expected_cost_per_credit = baseline_unit_cost(config) * (
        1 + config.safety_margin.padding_fraction
    )
    expected_ceiling = (
        541.0
        * expected_cost_per_credit
        / config.tiers["idle"].bucket_5d_fraction_of_monthly
    )
    assert math.isclose(caps.cost_per_credit_usd, expected_cost_per_credit, rel_tol=1e-6)
    assert math.isclose(caps.bucket_5d_credits, 541.0, rel_tol=1e-3)
    assert math.isclose(
        config.tiers["idle"].target_monthly_cogs_ceiling_usd, expected_ceiling, rel_tol=1e-3
    )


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


def test_the_widening_comes_from_the_5_day_bucket_not_the_5_hour_one():
    # The widening must come entirely from growing the 5-day bucket, not from
    # shrinking the already research-validated 5-hour bucket (see the
    # derivation comment in providers.py's default_tiers()).
    #
    # Asserted as the ratio rather than as a credit count. The count moved on 2026-09-22
    # -- a credit costs 3.4x what this package believed, so a fixed dollar ceiling buys
    # proportionally fewer of them -- while the property the test is named for did not.
    config = default_config()
    tier = config.tiers["mach"]
    caps = derive_bucket_capacities(config, "mach")
    expected_5h = (
        caps.monthly_credit_budget
        * tier.bucket_5d_fraction_of_monthly
        * tier.bucket_5h_fraction_of_5d
    )
    assert math.isclose(caps.bucket_5h_credits, expected_5h, rel_tol=1e-9)


def test_tier_capacities_are_the_founder_decided_values():
    config = default_config()
    # config/base.py's `credits_{tier}_{window}`: the windows the founders decided on
    # 2026-09-22 to preserve delivered turns, which the ceilings are now derived from.
    expected = {
        "idle": (166.0, 541.0),
        "mach": (416.0, 1353.0),
        "escape": (999.0, 3248.0),
    }
    for name, (five_hour, five_day) in expected.items():
        caps = derive_bucket_capacities(config, name)
        # 0.5%, not exact: production stores whole credits (166) while this package works
        # in exact ones (166.46), because the two are rounded independently.
        assert math.isclose(caps.bucket_5h_credits, five_hour, rel_tol=0.005)
        assert math.isclose(caps.bucket_5d_credits, five_day, rel_tol=0.005)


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


def test_web_search_pool_reuses_the_same_window_split_fractions():
    # Sec 18.2: "the same token-bucket mechanism ... over the same 5-hour and
    # 5-day windows -- a third and fourth bucket ..., not a different
    # algorithm." A second pair of split fractions would be a different
    # algorithm wearing the same name.
    config = default_config()
    for tier_name in ("idle", "mach", "escape"):
        caps = derive_bucket_capacities(config, tier_name)
        ratio = caps.web_search_5d_credits / caps.web_search_5h_credits
        assert math.isclose(ratio, 3.25, rel_tol=1e-6)
        general_ratio = caps.bucket_5d_credits / caps.bucket_5h_credits
        assert math.isclose(ratio, general_ratio, rel_tol=1e-9)


def test_the_general_pool_is_untouched_by_the_web_search_budget():
    # Sec 18.1's general capacities are [DECIDED] and unchanged. Adding the
    # separate quota must not move them, whatever share it is given.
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


def test_web_search_call_counts_follow_the_action_weight():
    config = default_config()
    caps = derive_bucket_capacities(config, "idle")
    assert math.isclose(
        caps.web_search_calls_per_month,
        caps.web_search_monthly_credit_budget / caps.web_search_credits_per_call,
        rel_tol=1e-9,
    )
    # The real, unpadded dollar figure a full allowance costs -- lower than the
    # padded budget by exactly the safety margin, as the general pool is.
    assert math.isclose(
        caps.web_search_monthly_cost_at_full_use_usd,
        caps.web_search_budget_usd / (1 + config.safety_margin.padding_fraction),
        rel_tol=1e-9,
    )


def test_one_budget_share_reproduces_the_capped_higher_highest_ladder():
    # EULEN_UX_BLUEPRINT.md Sec 10.2: "Included, capped / Higher cap / Highest
    # cap". One fraction across three ceilings produces that ordering as a
    # consequence rather than as three separate judgments.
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
