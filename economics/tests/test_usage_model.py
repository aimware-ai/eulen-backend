import math

import numpy as np

from eulen_economics.usage_model import (
    ActionMix,
    UsageDistributionParams,
    seasonal_multiplier,
)


def test_distribution_calibrates_to_target_p95_p50_ratio_analytically():
    dist = UsageDistributionParams(median_messages_per_day=3.7, p95_to_p50_ratio=11.0)
    p50 = dist.percentile(50)
    p95 = dist.percentile(95)
    assert math.isclose(p50, 3.7, rel_tol=1e-6)
    assert math.isclose(p95 / p50, 11.0, rel_tol=1e-6)


def test_distribution_sampling_approximately_matches_calibration():
    dist = UsageDistributionParams(median_messages_per_day=3.7, p95_to_p50_ratio=11.0)
    rng = np.random.default_rng(0)
    samples = dist.sample(200_000, rng)
    empirical_p50 = np.percentile(samples, 50)
    empirical_p95 = np.percentile(samples, 95)
    # Large-sample Monte Carlo should land within 10% of the analytic target.
    assert abs(empirical_p50 - 3.7) / 3.7 < 0.10
    assert abs((empirical_p95 / empirical_p50) - 11.0) / 11.0 < 0.15


def test_distribution_rejects_invalid_ratio():
    try:
        UsageDistributionParams(median_messages_per_day=3.7, p95_to_p50_ratio=1.0)
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_seasonal_multiplier_is_baseline_far_from_exam():
    assert seasonal_multiplier(days_before_exam=60) == 1.0


def test_seasonal_multiplier_peaks_at_exam_date():
    m = seasonal_multiplier(days_before_exam=0, peak_multiplier=2.35)
    assert math.isclose(m, 2.35, rel_tol=1e-9)


def test_seasonal_multiplier_ramps_monotonically():
    values = [seasonal_multiplier(d) for d in [30, 20, 10, 5, 0]]
    assert values == sorted(values)


def test_action_mix_must_sum_to_one():
    ActionMix()  # default should be valid
    try:
        ActionMix(p_low=0.5, p_medium=0.5, p_high=0.5)
        assert False, "expected ValueError"
    except ValueError:
        pass
