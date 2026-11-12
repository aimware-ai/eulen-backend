import math

from eulen_economics.growth import (
    ADOPTION_MILESTONES,
    JORDAN_INTERNATIONAL_TERTIARY_STUDENTS,
    JORDAN_RESIDENT_TERTIARY_STUDENTS,
    JORDAN_TOTAL_TERTIARY_ENROLLMENT,
    AdoptionScenario,
    Milestone,
    active_users_at_milestone,
    all_capacity_estimates,
    all_growth_milestones,
    estimate_capacity_at_milestone,
)
from eulen_economics.providers import default_config


def test_resident_population_derived_correctly():
    assert JORDAN_RESIDENT_TERTIARY_STUDENTS == (
        JORDAN_TOTAL_TERTIARY_ENROLLMENT - JORDAN_INTERNATIONAL_TERTIARY_STUDENTS
    )
    assert JORDAN_RESIDENT_TERTIARY_STUDENTS == 424_599


def test_active_users_at_milestone_computes_expected_fraction():
    result = active_users_at_milestone(AdoptionScenario.BASE, Milestone.YEAR_1)
    expected = round(0.030 * JORDAN_TOTAL_TERTIARY_ENROLLMENT)
    assert result.active_users == expected
    assert result.penetration_fraction == 0.030


def test_adoption_fractions_increase_monotonically_within_each_scenario():
    order = [Milestone.YEAR_1, Milestone.YEAR_2, Milestone.YEAR_3, Milestone.MATURE]
    for scenario in AdoptionScenario:
        fractions = [ADOPTION_MILESTONES[scenario][m] for m in order]
        assert fractions == sorted(fractions), (
            f"{scenario} milestones are not monotonically increasing"
        )


def test_adoption_fractions_increase_across_scenarios_at_each_milestone():
    for milestone in Milestone:
        conservative = ADOPTION_MILESTONES[AdoptionScenario.CONSERVATIVE][milestone]
        base = ADOPTION_MILESTONES[AdoptionScenario.BASE][milestone]
        optimistic = ADOPTION_MILESTONES[AdoptionScenario.OPTIMISTIC][milestone]
        assert conservative < base < optimistic


def test_optimistic_mature_stays_under_category_adoption_ceiling():
    # Sec 12 anchor: 70-90% category-wide GenAI usage is evidence of behavior
    # normalization, not a transferable single-product-share benchmark --
    # OPTIMISTIC must stay meaningfully under it.
    optimistic_mature = ADOPTION_MILESTONES[AdoptionScenario.OPTIMISTIC][Milestone.MATURE]
    assert optimistic_mature < 0.70


def test_all_growth_milestones_returns_every_combination():
    milestones = all_growth_milestones()
    assert len(milestones) == len(AdoptionScenario) * len(Milestone)


def test_estimate_capacity_at_milestone_produces_positive_figures_for_nonzero_users():
    config = default_config()
    milestone = active_users_at_milestone(AdoptionScenario.BASE, Milestone.MATURE)
    estimate = estimate_capacity_at_milestone(config, milestone)
    assert estimate.concurrency.peak_concurrent_sessions > 0
    assert estimate.concurrency.required_tokens_per_second > 0
    assert estimate.runpod_pods_needed is not None
    assert estimate.runpod_pods_needed >= 1
    assert estimate.runpod_monthly_infra_cost_usd is not None
    assert estimate.runpod_monthly_infra_cost_usd > 0


def test_runpod_pod_count_matches_hand_calculation():
    config = default_config()
    milestone = active_users_at_milestone(AdoptionScenario.CONSERVATIVE, Milestone.YEAR_1)
    estimate = estimate_capacity_at_milestone(config, milestone)

    effective_tps = config.runpod_economics.effective_tokens_per_sec()
    expected_pods = max(
        1, math.ceil(estimate.concurrency.required_tokens_per_second / effective_tps)
    )
    assert estimate.runpod_pods_needed == expected_pods

    expected_cost = expected_pods * config.runpod_economics.gpu_hourly_cost_usd * 24.0 * 30.4375
    assert math.isclose(estimate.runpod_monthly_infra_cost_usd, expected_cost, rel_tol=1e-9)


def test_all_capacity_estimates_length_matches_milestones():
    config = default_config()
    estimates = all_capacity_estimates(config)
    assert len(estimates) == len(all_growth_milestones())
