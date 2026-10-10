"""The statistics every capacity figure is reported with — each a standard method, named.

- **Percentiles** are type-7 sample quantiles (Hyndman & Fan 1996; numpy's default).
- **A percentile's interval** is a percentile bootstrap that resamples *sessions*, not turns
  (`cluster_bootstrap`): a session's turns share a student, a thread and a moment of load, so
  they are not independent, and resampling turns would understate the interval.
- **A rate's interval** (throughput) is the batch-means method (Law & Kelton, *Simulation
  Modeling and Analysis*, ch. 9): the measurement window cut into equal batches, the batch
  counts treated as approximately independent, and a Student-t interval on their mean.
- **A proportion's interval** (error rate) is Wilson's score interval, which stays inside [0, 1]
  and behaves at small counts where the normal approximation does not; with zero events the
  one-sided 95% upper bound `1 - 0.05^(1/n)` (≈ 3/n, the rule of three) is reported too.
- **Warm-up** is checked with MSER-5 (White 1997): the truncation point that minimises the
  marginal standard error of the batch-of-five means. A phase whose MSER-5 point falls after
  its fixed warm-up is reported as such rather than silently re-truncated.
- **A trend** (memory growth, latency drift) is an ordinary least-squares slope with a
  Student-t interval on its standard error.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from statistics import fmean, stdev
from typing import Final

from tools.capacity_sim.evidence import quantile

T_975: Final[Mapping[int, float]] = {
    1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306,
    9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145, 15: 2.131, 16: 2.120,
    17: 2.110, 18: 2.101, 19: 2.093, 20: 2.086, 25: 2.060, 30: 2.042, 40: 2.021, 60: 2.000,
    120: 1.980,
}  # fmt: skip
"""Two-sided 95% Student-t critical values by degrees of freedom (standard tables)."""

Z_975: Final = 1.959964


def t_critical(degrees: int) -> float:
    """The 97.5th percentile of Student's t; the nearest tabulated value at or below `degrees`."""
    if degrees < 1:
        raise ValueError("Student's t needs at least one degree of freedom.")
    if degrees > 120:
        return Z_975
    eligible = [tabled for tabled in T_975 if tabled <= degrees]
    return T_975[max(eligible)]


@dataclass(frozen=True, slots=True)
class Interval:
    estimate: float
    low: float
    high: float

    def as_dict(self, digits: int = 3) -> dict[str, float]:
        return {
            "estimate": round(self.estimate, digits),
            "low": round(self.low, digits),
            "high": round(self.high, digits),
        }


def cluster_bootstrap(
    clusters: Mapping[object, Sequence[float]],
    statistic: Callable[[Sequence[float]], float],
    *,
    resamples: int = 1000,
    seed: int = 0,
) -> Interval:
    """`statistic` over every value, with a 95% percentile interval from resampled clusters."""
    groups = [list(values) for values in clusters.values() if values]
    if not groups:
        raise ValueError("No observations to bootstrap.")
    pooled = [value for group in groups for value in group]
    estimate = statistic(pooled)
    if len(groups) == 1:
        return Interval(estimate, estimate, estimate)
    rng = random.Random(seed)
    draws: list[float] = []
    for _ in range(resamples):
        sample = [value for _ in groups for value in groups[rng.randrange(len(groups))]]
        draws.append(statistic(sample))
    return Interval(estimate, quantile(draws, 0.025), quantile(draws, 0.975))


def percentile_of(probability: float) -> Callable[[Sequence[float]], float]:
    def statistic(values: Sequence[float]) -> float:
        return quantile(values, probability)

    return statistic


def batch_means(values: Sequence[float]) -> Interval:
    """Mean of per-batch values with a Student-t 95% interval (batch means)."""
    if not values:
        raise ValueError("No batches.")
    centre = fmean(values)
    if len(values) < 2:
        return Interval(centre, centre, centre)
    half = t_critical(len(values) - 1) * stdev(values) / math.sqrt(len(values))
    return Interval(centre, centre - half, centre + half)


def wilson(events: int, trials: int) -> Interval:
    """Wilson score 95% interval for a proportion."""
    if trials <= 0:
        raise ValueError("A proportion needs at least one trial.")
    if not 0 <= events <= trials:
        raise ValueError("Events must be between zero and the number of trials.")
    share = events / trials
    z2 = Z_975**2
    centre = (share + z2 / (2 * trials)) / (1 + z2 / trials)
    half = (Z_975 / (1 + z2 / trials)) * math.sqrt(
        share * (1 - share) / trials + z2 / (4 * trials**2)
    )
    return Interval(share, max(0.0, centre - half), min(1.0, centre + half))


def zero_event_upper_bound(trials: int, confidence: float = 0.95) -> float:
    """One-sided upper bound on a rate after observing no events in `trials` (exact binomial)."""
    if trials <= 0:
        raise ValueError("A bound needs at least one trial.")
    return float(1.0 - (1.0 - confidence) ** (1.0 / trials))


def mser5(series: Sequence[float]) -> int:
    """MSER-5 truncation point, in observations of `series` (not in batches)."""
    batches = [fmean(series[i : i + 5]) for i in range(0, len(series) - len(series) % 5, 5)]
    if len(batches) < 4:
        return 0
    best_d, best = 0, math.inf
    for d in range(0, len(batches) // 2 + 1):
        kept = batches[d:]
        centre = fmean(kept)
        score = sum((value - centre) ** 2 for value in kept) / len(kept) ** 2
        if score < best:
            best_d, best = d, score
    return best_d * 5


def ols_slope(points: Sequence[tuple[float, float]]) -> Interval:
    """OLS slope of y on x with a 95% Student-t interval."""
    if len(points) < 3:
        raise ValueError("A slope with an interval needs at least three points.")
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    mean_x, mean_y = fmean(xs), fmean(ys)
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if sxx == 0:
        raise ValueError("x does not vary.")
    slope = sum((x - mean_x) * (y - mean_y) for x, y in points) / sxx
    intercept = mean_y - slope * mean_x
    residual = sum((y - intercept - slope * x) ** 2 for x, y in points)
    error = math.sqrt(residual / (len(points) - 2) / sxx)
    half = t_critical(len(points) - 2) * error
    return Interval(slope, slope - half, slope + half)


__all__ = [
    "Interval",
    "batch_means",
    "cluster_bootstrap",
    "mser5",
    "ols_slope",
    "percentile_of",
    "t_critical",
    "wilson",
    "zero_event_upper_bound",
]
