import math

from eulen_economics.actions import ActionType
from eulen_economics.providers import default_config
from eulen_economics.simulate import _tier_allowed_action_mix, run_population_simulation
from eulen_economics.usage_model import ActionMix, expected_usage_profile


def _run(config, tier: str = "idle", n_users: int = 200):
    profile = expected_usage_profile()
    return run_population_simulation(
        config, tier, n_users, 30, profile.distribution, profile.action_mix, seed=7
    )


def test_a_tier_below_the_highest_level_never_sends_it():
    actions, probs = _tier_allowed_action_mix(ActionMix(), False, False, "below_highest")
    assert probs[actions.index(ActionType.MAX)] == 0.0
    assert math.isclose(probs.sum(), 1.0)
    actions, probs = _tier_allowed_action_mix(ActionMix(), True, True, "all")
    assert probs[actions.index(ActionType.MAX)] > 0.0


def test_the_covered_cost_is_the_spend_inside_the_windows():
    result = _run(default_config())
    assert math.isclose(
        result.mean_covered_cost_per_user_usd,
        result.mean_cost_per_user_usd - result.mean_overage_cost_usd,
        rel_tol=1e-12,
    )
    assert 0.0 < result.mean_covered_cost_per_user_usd <= result.mean_cost_per_user_usd


def test_a_smaller_window_lowers_the_covered_cost_and_not_the_demand():
    config = default_config()
    tier = config.tiers["idle"]
    halved = config.with_tier_update(
        "idle", target_monthly_cogs_ceiling_usd=tier.target_monthly_cogs_ceiling_usd / 2
    )
    before, after = _run(config), _run(halved)
    assert after.mean_covered_cost_per_user_usd < before.mean_covered_cost_per_user_usd
    assert math.isclose(after.mean_cost_per_user_usd, before.mean_cost_per_user_usd, rel_tol=1e-9)
    assert after.general_window_exhaustion_rate > before.general_window_exhaustion_rate
