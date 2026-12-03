"""Statistical reporting for the free academic stack's evaluation (C4).

Every interval and p-value the held-out campaign reports comes from here, so the method is written
once and a record names it rather than re-deriving it.

**What is reported, and why these tools.**

- *A paired percentile bootstrap* for a difference between two arms answering the same queries —
  the method `tools.paper_retrieval_comparison.paired` already uses for the tuning campaign, kept
  so a held-out interval and a tuning interval are the same kind of number. It is extended to
  return the bootstrap p-value and the paired standard deviation, because the standard deviation is
  what turns a null result into a statement ("this design could not have seen an effect under
  0.04") instead of a shrug.
- *A discipline-clustered bootstrap* as a sensitivity check. The queries are stratified by
  discipline and questions within a discipline are not independent draws, so the clustered interval
  — resample disciplines, then queries within each — is the honest, wider one. A conclusion that
  holds only under the naive interval is reported as such.
- *Holm–Bonferroni* across the pre-registered confirmatory family. Seven tests at 0.05 each would
  let one false positive through about one time in three; Holm controls the family-wise rate
  without the loss of power a plain Bonferroni pays, and does not assume the tests are independent
  (they are not — they share queries).
- *The minimum detectable effect* at 80 % power, from the observed paired standard deviation. An
  interval that includes zero says nothing about whether an effect exists unless it also says how
  large an effect the sample could have detected.
- *Wilson score intervals* for rates (coverage, availability): correct near 0 and 1, where the
  normal approximation used elsewhere is not.
- *A bootstrap interval for a quantile*, for latency percentiles, because a p90 from 40 calls is a
  noisy number and a report that gives it without an interval invites reading it as exact.

**Deterministic.** Every routine takes its seed explicitly and uses `random.Random`, whose stream is
fixed by the language specification, so the same inputs give the same bytes on every machine.
Nothing here reads a clock or the environment.
"""

from __future__ import annotations

import functools
import math
import random
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

BOOTSTRAP: Final = 10_000
"""Resamples per interval — the tuning campaign's count."""

SEED: Final = 20260930
"""The held-out campaign's seed. The tuning campaign's was 20260919."""

ALPHA: Final = 0.05
POWER: Final = 0.8

_NORMAL: Final = statistics.NormalDist()


@dataclass(frozen=True, slots=True)
class Paired:
    """A mean paired difference `a - b` with its uncertainty."""

    n: int
    difference: float
    low: float
    high: float
    p_value: float
    sd: float
    """The standard deviation of the per-query differences — the quantity power depends on."""

    @property
    def separated(self) -> bool:
        """Whether the interval excludes zero."""
        return self.low > 0.0 or self.high < 0.0

    @property
    def minimum_detectable(self) -> float:
        """The smallest true difference this sample detects with `POWER` at `ALPHA`."""
        return minimum_detectable_effect(self.sd, self.n)


@dataclass(frozen=True, slots=True)
class Holm:
    """One test's outcome after Holm–Bonferroni adjustment."""

    p_value: float
    adjusted: float
    rejected: bool


def _differences(a: Sequence[float], b: Sequence[float]) -> list[float]:
    if len(a) != len(b):
        raise ValueError(f"paired samples differ in length ({len(a)} != {len(b)})")
    return [x - y for x, y in zip(a, b, strict=True)]


def _summarise(diffs: Sequence[float], means: list[float]) -> Paired:
    """The estimate from `diffs` and the interval and p-value from sorted bootstrap `means`."""
    n = len(diffs)
    resamples = len(means)
    at_most = sum(1 for value in means if value <= 0.0)
    at_least = sum(1 for value in means if value >= 0.0)
    p_value = min(1.0, 2.0 * (min(at_most, at_least) + 1) / (resamples + 1))
    return Paired(
        n=n,
        difference=statistics.fmean(diffs),
        low=means[int(0.025 * resamples)],
        high=means[int(0.975 * resamples) - 1],
        p_value=p_value,
        sd=statistics.stdev(diffs) if n > 1 else 0.0,
    )


def paired_bootstrap_many(
    pairs: Mapping[str, tuple[Sequence[float], Sequence[float]]],
    *,
    seed: int = SEED,
    resamples: int = BOOTSTRAP,
) -> dict[str, Paired]:
    """`paired_bootstrap` for several metrics of the same queries, on shared resamples.

    Every metric is resampled with the *same* draw of queries in each replicate, so the intervals
    describe one set of resamples rather than several independent ones — and the cost of drawing is
    paid once. All the metrics must be over the same queries in the same order.
    """
    columns: dict[str, list[float]] = {name: _differences(a, b) for name, (a, b) in pairs.items()}
    lengths = {len(values) for values in columns.values()}
    if len(lengths) != 1:
        raise ValueError("every metric must be over the same queries")
    n = lengths.pop()
    if n == 0:
        raise ValueError("a paired comparison needs at least one pair")
    names = list(columns)
    means: dict[str, list[float]] = {name: [] for name in names}
    for drawn in _resamples(seed, n, resamples):
        for name in names:
            values = columns[name]
            means[name].append(statistics.fmean([values[i] for i in drawn]))
    return {name: _summarise(columns[name], sorted(means[name])) for name in names}


@functools.lru_cache(maxsize=16)
def _resamples(seed: int, n: int, resamples: int) -> tuple[tuple[int, ...], ...]:
    """The indices every resample of `n` values draws, for `seed`: drawn once, reused.

    Every bootstrap here starts a fresh `random.Random(seed)` and draws `n` indices per resample,
    so two bootstraps over the same number of queries draw exactly the same indices — a decision
    runs sixty-six of them over a handful of sizes (`decide.build`), and drew 66 million numbers to
    say the same thing again and again. Cached by `(seed, n, resamples)`, which is everything the
    draws depend on; a tuple, so no caller can change what the next one is given.
    """
    draw = _draws(random.Random(seed), n)
    return tuple(tuple(draw() for _ in range(n)) for _ in range(resamples))


def _draws(rng: random.Random, n: int) -> Callable[[], int]:
    """`rng.randrange(n)`, drawing exactly the numbers it draws, in the same order, faster.

    `randrange(n)` for a positive `n` is `_randbelow(n)`, which takes `n.bit_length()` random bits
    and rejects a value of `n` or more (CPython's `random.py`, `_randbelow_with_getrandbits`). Here
    that loop is written once with the bit length and the bound method hoisted, so a resample of
    thousands of queries pays for the draws and not for `randrange`'s argument checks each time —
    which were most of `paired_bootstrap_many`'s cost (measured: 66 million calls, about 110 s of a
    300 s `decide.build`, before `_resamples` drew each size once). The stream is the same, so
    every committed interval is reproduced;
    `test_a_draw_is_randrange_s_draw` holds that against `randrange` itself.
    """
    if n <= 0:
        raise ValueError("a draw needs at least one value to draw from")
    getrandbits = rng.getrandbits
    bits = n.bit_length()

    def draw() -> int:
        value = getrandbits(bits)
        while value >= n:
            value = getrandbits(bits)
        return value

    return draw


def paired_bootstrap(
    a: Sequence[float],
    b: Sequence[float],
    *,
    seed: int = SEED,
    resamples: int = BOOTSTRAP,
) -> Paired:
    """Mean of `a - b`, its percentile bootstrap interval and two-sided bootstrap p-value.

    The p-value is the smaller tail of the bootstrap distribution of the mean around zero, doubled,
    with one added to numerator and denominator so it is never reported as exactly zero — a
    resampling estimate cannot resolve below `1 / (resamples + 1)`.
    """
    return paired_bootstrap_many({"metric": (a, b)}, seed=seed, resamples=resamples)["metric"]


def clustered_bootstrap(
    a: Sequence[float],
    b: Sequence[float],
    clusters: Sequence[str],
    *,
    seed: int = SEED,
    resamples: int = BOOTSTRAP,
) -> Paired:
    """The same estimate with a two-stage bootstrap: resample clusters, then pairs within each.

    For queries grouped by discipline this treats the disciplines themselves as a sample, which is
    the more conservative reading of a design that is stratified but not exhaustive.
    """
    diffs = _differences(a, b)
    if len(clusters) != len(diffs):
        raise ValueError("every pair needs a cluster")
    if not diffs:
        raise ValueError("a paired comparison needs at least one pair")
    grouped: dict[str, list[float]] = {}
    for cluster, value in zip(clusters, diffs, strict=True):
        grouped.setdefault(cluster, []).append(value)
    groups = [grouped[name] for name in sorted(grouped)]
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(resamples):
        drawn: list[float] = []
        for _ in groups:
            chosen = groups[rng.randrange(len(groups))]
            drawn.extend(chosen[rng.randrange(len(chosen))] for _ in chosen)
        means.append(statistics.fmean(drawn))
    means.sort()
    return _summarise(diffs, means)


def mean_interval(
    values: Sequence[float], *, seed: int = SEED, resamples: int = BOOTSTRAP
) -> tuple[float, float, float]:
    """A mean with its percentile bootstrap interval: `(mean, low, high)`."""
    if not values:
        raise ValueError("an interval needs at least one value")
    means = sorted(
        statistics.fmean([values[i] for i in drawn])
        for drawn in _resamples(seed, len(values), resamples)
    )
    return (
        statistics.fmean(values),
        means[int(0.025 * resamples)],
        means[int(0.975 * resamples) - 1],
    )


def quantile(values: Sequence[float], q: float) -> float:
    """The `q`-quantile by linear interpolation between order statistics (the common default)."""
    if not values:
        raise ValueError("a quantile needs at least one value")
    if not 0.0 <= q <= 1.0:
        raise ValueError(f"quantile {q} is outside [0, 1]")
    ordered = sorted(values)
    position = q * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def quantile_interval(
    values: Sequence[float], q: float, *, seed: int = SEED, resamples: int = BOOTSTRAP
) -> tuple[float, float, float]:
    """A quantile with its percentile bootstrap interval: `(estimate, low, high)`."""
    rng = random.Random(seed)
    n = len(values)
    estimates = sorted(
        quantile([values[rng.randrange(n)] for _ in range(n)], q) for _ in range(resamples)
    )
    return (
        quantile(values, q),
        estimates[int(0.025 * resamples)],
        estimates[int(0.975 * resamples) - 1],
    )


def wilson(successes: int, trials: int, *, z: float = 1.96) -> tuple[float, float, float]:
    """A proportion with its Wilson score interval: `(rate, low, high)`.

    Zero trials is not a rate of zero, so it raises: a caller with nothing to count has nothing to
    report, and a `0.0` would be read as "never succeeded".
    """
    if trials <= 0:
        raise ValueError("a rate needs at least one trial")
    if not 0 <= successes <= trials:
        raise ValueError(f"{successes} successes in {trials} trials")
    rate = successes / trials
    denominator = 1.0 + z * z / trials
    centre = (rate + z * z / (2 * trials)) / denominator
    margin = z * math.sqrt(rate * (1 - rate) / trials + z * z / (4 * trials * trials)) / denominator
    return rate, max(0.0, centre - margin), min(1.0, centre + margin)


def holm(p_values: Mapping[str, float], *, alpha: float = ALPHA) -> dict[str, Holm]:
    """Holm–Bonferroni over a family of tests, in the order the tests were given.

    Sorts ascending by p-value, scales the smallest by `m`, the next by `m - 1`, and so on, and
    enforces monotonicity so an adjusted p-value never falls below a smaller test's. A test is
    rejected when its adjusted p-value is at most `alpha`.
    """
    ordered = sorted(p_values.items(), key=lambda item: (item[1], item[0]))
    family = len(ordered)
    adjusted: dict[str, float] = {}
    running = 0.0
    for index, (name, p_value) in enumerate(ordered):
        running = max(running, min(1.0, (family - index) * p_value))
        adjusted[name] = running
    return {
        name: Holm(p_value=p_value, adjusted=adjusted[name], rejected=adjusted[name] <= alpha)
        for name, p_value in p_values.items()
    }


def minimum_detectable_effect(
    sd: float, n: int, *, alpha: float = ALPHA, power: float = POWER
) -> float:
    """The smallest true mean difference a paired sample of `n` detects, given its `sd`.

    `(z_{1-alpha/2} + z_{power}) * sd / sqrt(n)` — the normal approximation, which is what a
    bootstrap interval of a mean converges to at these sample sizes.
    """
    if n <= 0:
        raise ValueError("a sample needs at least one pair")
    return (_NORMAL.inv_cdf(1 - alpha / 2) + _NORMAL.inv_cdf(power)) * sd / math.sqrt(n)


def non_inferior(result: Paired, margin: float) -> bool:
    """Whether the interval's lower bound clears `-margin` — the arm is no worse than `margin`."""
    return result.low > -abs(margin)


__all__ = [
    "ALPHA",
    "BOOTSTRAP",
    "POWER",
    "SEED",
    "Holm",
    "Paired",
    "clustered_bootstrap",
    "holm",
    "mean_interval",
    "minimum_detectable_effect",
    "non_inferior",
    "paired_bootstrap",
    "paired_bootstrap_many",
    "quantile",
    "quantile_interval",
    "wilson",
]
