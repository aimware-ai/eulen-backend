"""`tools/capacity_sim/stats.py`: each method against a value its literature gives."""

from __future__ import annotations

import random
from statistics import fmean

import pytest

from tools.capacity_sim.stats import (
    batch_means,
    cluster_bootstrap,
    mser5,
    ols_slope,
    percentile_of,
    t_critical,
    wilson,
    zero_event_upper_bound,
)


def test_wilson_matches_the_published_interval() -> None:
    # Newcombe (1998), Table I: 0/10 → [0, 0.2775]; 1/10 → [0.0179, 0.4042].
    none = wilson(0, 10)
    assert (none.low, round(none.high, 4)) == (0.0, 0.2775)
    one = wilson(1, 10)
    assert (round(one.low, 4), round(one.high, 4)) == (0.0179, 0.4042)


@pytest.mark.parametrize(("events", "trials"), [(-1, 10), (11, 10), (0, 0)])
def test_wilson_refuses_an_impossible_proportion(events: int, trials: int) -> None:
    with pytest.raises(ValueError):
        wilson(events, trials)


def test_zero_events_bound_is_about_the_rule_of_three() -> None:
    assert zero_event_upper_bound(100) == pytest.approx(0.0295, abs=1e-4)
    assert zero_event_upper_bound(1000) == pytest.approx(3 / 1000, rel=0.01)
    with pytest.raises(ValueError):
        zero_event_upper_bound(0)


@pytest.mark.parametrize(("degrees", "value"), [(1, 12.706), (9, 2.262), (35, 2.042), (500, 1.96)])
def test_t_critical_reads_the_table_conservatively(degrees: int, value: float) -> None:
    assert t_critical(degrees) == pytest.approx(value, abs=1e-3)


def test_t_critical_refuses_no_degrees_of_freedom() -> None:
    with pytest.raises(ValueError):
        t_critical(0)


def test_batch_means_interval() -> None:
    interval = batch_means([10.0, 12.0, 11.0, 9.0, 13.0])
    assert interval.estimate == 11.0
    # sd = 1.5811; t(4) = 2.776; half = 2.776 × 1.5811 / √5 = 1.963
    assert interval.high - interval.estimate == pytest.approx(1.963, abs=1e-3)
    single = batch_means([4.0])
    assert single.low == single.high == 4.0
    with pytest.raises(ValueError):
        batch_means([])


def test_cluster_bootstrap_is_deterministic_and_brackets_its_estimate() -> None:
    rng = random.Random(1)
    clusters = {session: [rng.gauss(100, 20) for _ in range(3)] for session in range(200)}
    first = cluster_bootstrap(clusters, percentile_of(0.95), seed=3)
    second = cluster_bootstrap(clusters, percentile_of(0.95), seed=3)
    assert first == second
    assert first.low <= first.estimate <= first.high
    assert first.high - first.low < 20


def test_cluster_bootstrap_with_one_cluster_has_no_spread() -> None:
    interval = cluster_bootstrap({"only": [1.0, 2.0, 3.0]}, fmean)
    assert interval.low == interval.estimate == interval.high == 2.0
    with pytest.raises(ValueError):
        cluster_bootstrap({}, fmean)


def test_mser5_finds_an_initial_transient() -> None:
    rng = random.Random(2)
    ramp = [float(value) for value in range(0, 200, 2)]
    steady = [200 + rng.gauss(0, 3) for _ in range(400)]
    truncation = mser5(ramp + steady)
    assert 80 <= truncation <= 120
    assert mser5([1.0] * 12) == 0
    assert mser5([1.0, 2.0]) == 0


def test_ols_slope_recovers_a_known_trend() -> None:
    rng = random.Random(4)
    points = [(x / 10, 3.0 * x / 10 + 1 + rng.gauss(0, 0.1)) for x in range(100)]
    slope = ols_slope(points)
    assert slope.low < 3.0 < slope.high
    with pytest.raises(ValueError):
        ols_slope([(0.0, 0.0), (1.0, 1.0)])
    with pytest.raises(ValueError):
        ols_slope([(1.0, 0.0), (1.0, 1.0), (1.0, 2.0)])
