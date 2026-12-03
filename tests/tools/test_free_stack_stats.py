"""The held-out campaign's statistics are correct where a known answer exists (C4).

Each routine is checked against a value that does not depend on the routine: a closed form, a
published table, or a property that must hold by construction. A bootstrap is checked by what it
must recover from data whose truth is known, with a seed fixed so the check is exact.
"""

from __future__ import annotations

import math
import random
import statistics

import pytest

from tools import free_stack_stats as stats
from tools.paper_retrieval_comparison import paired as tuning_paired


def test_the_paired_estimate_is_the_mean_difference() -> None:
    result = stats.paired_bootstrap([3.0, 5.0, 4.0], [1.0, 2.0, 1.0])

    assert result.difference == pytest.approx(8 / 3)
    assert result.n == 3
    assert result.sd == pytest.approx(statistics.stdev([2.0, 3.0, 3.0]))


def test_the_interval_matches_the_tuning_campaigns_own_bootstrap() -> None:
    """Same resampling, same seed, same indices: a held-out interval and a tuning interval are
    the same kind of number."""
    generator = random.Random(1)
    a = [generator.random() for _ in range(40)]
    b = [generator.random() * 0.8 for _ in range(40)]

    held_out = stats.paired_bootstrap(a, b, seed=7, resamples=stats.BOOTSTRAP)
    tuning = tuning_paired(a, b, random.Random(7))

    assert held_out.low == pytest.approx(tuning["low"])
    assert held_out.high == pytest.approx(tuning["high"])
    assert held_out.difference == pytest.approx(tuning["difference"])


def test_a_real_effect_is_separated_and_a_null_is_not() -> None:
    generator = random.Random(3)
    noise = [generator.gauss(0, 0.2) for _ in range(80)]
    base = [generator.random() for _ in range(80)]
    lifted = [x + 0.15 + e for x, e in zip(base, noise, strict=True)]
    shuffled = [x + e for x, e in zip(base, noise, strict=True)]

    effect = stats.paired_bootstrap(lifted, base)
    null = stats.paired_bootstrap(shuffled, base)

    assert effect.separated and effect.low > 0.0 and effect.p_value < 0.001
    assert not null.separated and null.p_value > 0.05


def test_the_bootstrap_is_deterministic_in_its_seed() -> None:
    a, b = [0.1, 0.4, 0.9, 0.3], [0.2, 0.1, 0.5, 0.3]

    assert stats.paired_bootstrap(a, b, seed=5) == stats.paired_bootstrap(a, b, seed=5)
    assert stats.paired_bootstrap(a, b, seed=5) != stats.paired_bootstrap(a, b, seed=6)


def test_the_p_value_is_never_reported_as_exactly_zero() -> None:
    result = stats.paired_bootstrap([1.0] * 30, [0.0] * 30, resamples=1000)

    assert result.p_value == pytest.approx(2 / 1001)
    assert result.p_value > 0.0


def test_unequal_or_empty_samples_are_refused() -> None:
    with pytest.raises(ValueError, match="differ in length"):
        stats.paired_bootstrap([1.0, 2.0], [1.0])
    with pytest.raises(ValueError, match="at least one pair"):
        stats.paired_bootstrap([], [])


def test_a_clustered_interval_is_wider_when_clusters_carry_the_effect() -> None:
    """Ten disciplines, half with the effect and half without: the naive interval sees 100
    independent queries, the clustered one sees ten disciplines and is honest about it."""
    generator = random.Random(11)
    a: list[float] = []
    b: list[float] = []
    clusters: list[str] = []
    for cluster in range(10):
        shift = 0.3 if cluster < 5 else 0.0
        for _ in range(10):
            base = generator.random()
            b.append(base)
            a.append(base + shift + generator.gauss(0, 0.05))
            clusters.append(f"d{cluster}")

    naive = stats.paired_bootstrap(a, b)
    clustered = stats.clustered_bootstrap(a, b, clusters)

    assert clustered.difference == pytest.approx(naive.difference)
    assert (clustered.high - clustered.low) > (naive.high - naive.low)


def test_a_clustered_interval_needs_a_cluster_per_pair() -> None:
    with pytest.raises(ValueError, match="every pair needs a cluster"):
        stats.clustered_bootstrap([1.0, 2.0], [0.0, 0.0], ["a"])
    with pytest.raises(ValueError, match="at least one pair"):
        stats.clustered_bootstrap([], [], [])


def test_the_mean_interval_brackets_the_mean_and_shrinks_with_more_data() -> None:
    generator = random.Random(2)
    small = [generator.gauss(10, 2) for _ in range(20)]
    large = [generator.gauss(10, 2) for _ in range(400)]

    mean_small, low_small, high_small = stats.mean_interval(small)
    mean_large, low_large, high_large = stats.mean_interval(large)

    assert low_small < mean_small < high_small
    assert (high_large - low_large) < (high_small - low_small)
    assert mean_large == pytest.approx(statistics.fmean(large))
    with pytest.raises(ValueError, match="at least one value"):
        stats.mean_interval([])


@pytest.mark.parametrize(
    ("q", "expected"),
    [(0.0, 1.0), (0.5, 3.0), (1.0, 5.0), (0.25, 2.0), (0.9, 4.6)],
)
def test_quantiles_interpolate_between_order_statistics(q: float, expected: float) -> None:
    assert stats.quantile([5.0, 1.0, 3.0, 2.0, 4.0], q) == pytest.approx(expected)


def test_a_quantile_outside_zero_one_or_of_nothing_is_refused() -> None:
    with pytest.raises(ValueError, match="outside"):
        stats.quantile([1.0], 1.5)
    with pytest.raises(ValueError, match="at least one value"):
        stats.quantile([], 0.5)


def test_a_quantile_interval_brackets_its_estimate() -> None:
    generator = random.Random(4)
    values = [generator.expovariate(1 / 300) for _ in range(60)]

    estimate, low, high = stats.quantile_interval(values, 0.9)

    assert estimate == pytest.approx(stats.quantile(values, 0.9))
    assert low <= estimate <= high


@pytest.mark.parametrize(
    ("successes", "trials", "low", "high"),
    [
        # Values from Wilson's formula, worked by hand for z = 1.96.
        (0, 10, 0.0, 0.2775),
        (10, 10, 0.7225, 1.0),
        (5, 10, 0.2366, 0.7634),
        (50, 50, 0.9287, 1.0),
    ],
)
def test_the_wilson_interval_matches_the_worked_values(
    successes: int, trials: int, low: float, high: float
) -> None:
    rate, lower, upper = stats.wilson(successes, trials)

    assert rate == pytest.approx(successes / trials)
    assert lower == pytest.approx(low, abs=1e-3)
    assert upper == pytest.approx(high, abs=1e-3)


def test_a_rate_over_no_trials_is_refused_rather_than_reported_as_zero() -> None:
    with pytest.raises(ValueError, match="at least one trial"):
        stats.wilson(0, 0)
    with pytest.raises(ValueError, match="successes in"):
        stats.wilson(5, 4)


def test_holm_matches_a_worked_family() -> None:
    """Sorted p = 0.01, 0.02, 0.04 with m = 3: adjusted 0.03, 0.04, 0.04 (monotone)."""
    result = stats.holm({"a": 0.04, "b": 0.01, "c": 0.02})

    assert result["b"].adjusted == pytest.approx(0.03)
    assert result["c"].adjusted == pytest.approx(0.04)
    assert result["a"].adjusted == pytest.approx(0.04)
    assert all(outcome.rejected for outcome in result.values())


def test_holm_stops_rejecting_at_the_first_failure() -> None:
    """p = 0.01, 0.03, 0.04, m = 3: adjusted 0.03, 0.06, 0.06 — only the smallest survives."""
    result = stats.holm({"a": 0.01, "b": 0.03, "c": 0.04})

    assert [result[name].rejected for name in ("a", "b", "c")] == [True, False, False]
    assert result["b"].adjusted == pytest.approx(0.06)


def test_holm_never_exceeds_one_and_is_never_below_the_raw_p() -> None:
    result = stats.holm({"a": 0.6, "b": 0.7})

    assert all(outcome.adjusted <= 1.0 for outcome in result.values())
    assert all(outcome.adjusted >= outcome.p_value for outcome in result.values())


def test_the_minimum_detectable_effect_matches_the_closed_form() -> None:
    """(z_0.975 + z_0.8) * sd / sqrt(n) = 2.8016 * 0.14 / 10 for sd = 0.14, n = 100."""
    assert stats.minimum_detectable_effect(0.14, 100) == pytest.approx(0.0392, abs=1e-4)
    assert stats.minimum_detectable_effect(0.14, 400) == pytest.approx(0.0196, abs=1e-4)
    with pytest.raises(ValueError, match="at least one pair"):
        stats.minimum_detectable_effect(0.14, 0)


def test_a_result_reports_the_effect_its_own_sample_could_detect() -> None:
    result = stats.paired_bootstrap([0.5] * 50 + [0.3] * 50, [0.4] * 50 + [0.4] * 50)

    assert result.minimum_detectable == pytest.approx(
        stats.minimum_detectable_effect(result.sd, result.n)
    )
    assert math.isfinite(result.minimum_detectable)


def test_non_inferiority_is_the_lower_bound_clearing_the_margin() -> None:
    generator = random.Random(9)
    a = [generator.random() for _ in range(60)]
    slightly_worse = [x - 0.01 + generator.gauss(0, 0.01) for x in a]
    much_worse = [x - 0.2 + generator.gauss(0, 0.01) for x in a]

    assert stats.non_inferior(stats.paired_bootstrap(slightly_worse, a), 0.05)
    assert not stats.non_inferior(stats.paired_bootstrap(much_worse, a), 0.05)


# ------------------------------------------------- the draws, reused and unchanged ---


@pytest.mark.parametrize("n", [1, 2, 3, 7, 64, 65, 100, 1000])
def test_a_draw_is_randrange_s_draw(n: int) -> None:
    """`_draws` is `randrange(n)`'s rejection loop written once: the same numbers, in the same
    order, from the same state — so every committed interval is reproduced."""
    expected = random.Random(stats.SEED)
    draw = stats._draws(random.Random(stats.SEED), n)

    assert [draw() for _ in range(5000)] == [expected.randrange(n) for _ in range(5000)]


def test_resamples_are_the_draws_a_fresh_generator_makes_and_are_shared() -> None:
    """Every bootstrap starts from `random.Random(seed)`, so the indices for one size are the
    same whichever bootstrap asks; they are drawn once and handed out as tuples."""
    rng = random.Random(stats.SEED)
    expected = tuple(tuple(rng.randrange(37) for _ in range(37)) for _ in range(200))

    first = stats._resamples(stats.SEED, 37, 200)

    assert first == expected
    assert stats._resamples(stats.SEED, 37, 200) is first


def test_the_bootstraps_give_what_drawing_afresh_gave() -> None:
    """The intervals are the numbers the per-call `randrange` implementation produced."""
    generator = random.Random(4)
    a = [generator.random() for _ in range(53)]
    b = [generator.random() for _ in range(53)]
    resamples = 2000

    rng = random.Random(stats.SEED)
    diffs = [x - y for x, y in zip(a, b, strict=True)]
    means = sorted(
        statistics.fmean([diffs[rng.randrange(53)] for _ in range(53)]) for _ in range(resamples)
    )
    result = stats.paired_bootstrap(a, b, resamples=resamples)
    assert (result.low, result.high) == (
        means[int(0.025 * resamples)],
        means[int(0.975 * resamples) - 1],
    )

    rng = random.Random(stats.SEED)
    interval_means = sorted(
        statistics.fmean([a[rng.randrange(53)] for _ in range(53)]) for _ in range(resamples)
    )
    assert stats.mean_interval(a, resamples=resamples)[1:] == (
        interval_means[int(0.025 * resamples)],
        interval_means[int(0.975 * resamples) - 1],
    )
