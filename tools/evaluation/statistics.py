"""How sure the harness is of its own numbers (§10.13, §32.45).

**A mean beside a floor is half a measurement.** Tier 2's faithfulness judge moved about a tenth
between three passes over the same answers (§32.45), and §10.13 compares two generations' answer
relevancy as "about one standard error of the difference" — arithmetic done by hand, once, for
one comparison. This module is that arithmetic in code, so every evaluation number travels with
the uncertainty that says whether it moved.

Three quantities, each the standard one for its question:

- *How precisely is this mean known?* The standard error and its 95% interval (central limit
  theorem).
- *…when observations share a source?* The cluster-robust standard error, over the unit that
  was sampled.
- *Did a change move the score?* The paired difference over the samples both runs scored.

**Clustering is over what was sampled, not over what was scored.** A gold pair is one draw from
the space of questions; the several citations one answer makes are not several draws, because an
answer that misreads its source tends to misread it everywhere. Treating them as independent
understates the error, so a claim-level metric is clustered by the answer it came from. Every
gold pair has its own document, so an answer-level metric is its own cluster and the clustered
error reduces exactly to the ordinary one: the same formula serves both.

**Paired rather than two-sample.** Two runs over the same questions share each question's
difficulty, and a two-sample comparison counts that shared variation as noise. The difference is
taken question by question over the samples both runs scored; the correlation between the runs
is reported beside it, because it is what the pairing bought.

**Reported, never gated.** The floors Tier 2 gates on are founder decisions against point
estimates (§10.13). An interval is evidence about those decisions, and turning it into a gate
would change what every floor means — which is the founders' to decide, not a statistic's.
"""

from __future__ import annotations

import math
from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

Z_95: Final = 1.959963984540054
"""The two-sided 95% quantile of the standard normal distribution."""


@dataclass(frozen=True, slots=True)
class Estimate:
    """A mean, how precisely it is known, and how many independent units it rests on."""

    mean: float
    standard_error: float | None
    """`None` where fewer than two clusters make the spread unknowable."""

    observations: int
    clusters: int

    @property
    def interval(self) -> tuple[float, float] | None:
        """The 95% confidence interval, or `None` where the error is unknown.

        **`None` too where every observation was the same.** A run in which all 143 citations
        verified has a standard error of zero, and `[1.0, 1.0]` would claim the rate is known to
        be exactly one. It is not: a sample with no spread says nothing about the spread, so the
        normal interval has nothing to stand on and none is given.
        """
        if not self.standard_error:
            return None
        margin = Z_95 * self.standard_error
        return (self.mean - margin, self.mean + margin)

    def as_json(self) -> dict[str, Any]:
        interval = self.interval
        return {
            "mean": round(self.mean, 4),
            "standard_error": None
            if self.standard_error is None
            else round(self.standard_error, 4),
            "ci95": None if interval is None else [round(interval[0], 4), round(interval[1], 4)],
            "observations": self.observations,
            "clusters": self.clusters,
        }


def estimate(
    values: Sequence[float], clusters: Sequence[Hashable] | None = None
) -> Estimate | None:
    """The mean of `values` with its cluster-robust standard error, or `None` for no values.

    `clusters[i]` names the sampled unit `values[i]` came from; without them every value is its
    own. The variance is `C / (C - 1) · Σ_c (Σ_{i∈c} (x_i - x̄))² / n²` over `C` clusters, the
    cluster-robust form with its small-sample correction. With one value per cluster it is
    `s² / n`, the ordinary squared standard error, exactly.
    """
    if clusters is not None and len(clusters) != len(values):
        raise ValueError("every value needs exactly one cluster")
    count = len(values)
    if count == 0:
        return None
    mean = math.fsum(values) / count
    residuals: dict[Hashable, list[float]] = {}
    for position, value in enumerate(values):
        key = clusters[position] if clusters is not None else position
        residuals.setdefault(key, []).append(value - mean)
    groups = len(residuals)
    if groups < 2:
        return Estimate(mean=mean, standard_error=None, observations=count, clusters=groups)
    spread = math.fsum(math.fsum(group) ** 2 for group in residuals.values())
    variance = groups / (groups - 1) * spread / count**2
    return Estimate(
        mean=mean, standard_error=math.sqrt(variance), observations=count, clusters=groups
    )


@dataclass(frozen=True, slots=True)
class Difference:
    """`after` minus `before`, question by question, over the samples both scored."""

    difference: Estimate
    before: float
    after: float
    correlation: float | None
    """Pearson's correlation between the two runs' scores. `None` where either is constant."""

    unmatched: int
    """Samples only one run scored. They are left out rather than imputed, and counted so a
    comparison over a fraction of the set says so."""

    @property
    def distinguishable(self) -> bool:
        """Whether the 95% interval of the difference excludes zero."""
        interval = self.difference.interval
        return interval is not None and (interval[0] > 0 or interval[1] < 0)

    def as_json(self) -> dict[str, Any]:
        return {
            **self.difference.as_json(),
            "before": round(self.before, 4),
            "after": round(self.after, 4),
            "correlation": None if self.correlation is None else round(self.correlation, 4),
            "unmatched": self.unmatched,
            "distinguishable": self.distinguishable,
        }


def _correlation(left: Sequence[float], right: Sequence[float]) -> float | None:
    count = len(left)
    left_mean, right_mean = math.fsum(left) / count, math.fsum(right) / count
    covariance = math.fsum(
        (a - left_mean) * (b - right_mean) for a, b in zip(left, right, strict=True)
    )
    left_spread = math.fsum((a - left_mean) ** 2 for a in left)
    right_spread = math.fsum((b - right_mean) ** 2 for b in right)
    if left_spread == 0 or right_spread == 0:
        return None
    return covariance / math.sqrt(left_spread * right_spread)


def paired(
    before: Mapping[str, float],
    after: Mapping[str, float],
    clusters: Mapping[str, Hashable] | None = None,
) -> Difference | None:
    """The paired difference between two runs' per-sample scores, or `None` with none in common.

    `clusters` maps a sample id to its sampled unit, as in `estimate`; a claim-level comparison
    passes each claim's answer.
    """
    common = sorted(before.keys() & after.keys())
    if not common:
        return None
    left = [before[key] for key in common]
    right = [after[key] for key in common]
    difference = estimate(
        [b - a for a, b in zip(left, right, strict=True)],
        None if clusters is None else [clusters.get(key, key) for key in common],
    )
    assert difference is not None  # `common` is not empty
    return Difference(
        difference=difference,
        before=math.fsum(left) / len(left),
        after=math.fsum(right) / len(right),
        correlation=_correlation(left, right) if len(common) > 1 else None,
        unmatched=len(before.keys() ^ after.keys()),
    )


PER_SAMPLE: Final = "per_sample"
"""Where a report keeps each language's per-sample scores: `per_language.<language>.per_sample.
<metric>.<sample id>`. Tier 2's report and the citation-alignment report both write it, which is
what lets one comparison read either."""

CLUSTERS: Final = "clusters"
"""Beside `per_sample`, where a report maps a sample id to its cluster when samples share one."""


def compare(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """Every metric two reports both scored, compared per language (§22.1).

    A report written before per-sample scores were kept has nothing to pair, and that is
    refused rather than compared on means: a difference of means with no paired error is the
    hand arithmetic this module replaces.
    """
    result: dict[str, Any] = {}
    for language in sorted(
        set(before.get("per_language", {})) & set(after.get("per_language", {}))
    ):
        old = before["per_language"][language]
        new = after["per_language"][language]
        if PER_SAMPLE not in old or PER_SAMPLE not in new:
            raise ValueError(
                f"{language} has no per-sample scores in both reports, so nothing can be paired"
            )
        clusters = {**old.get(CLUSTERS, {}), **new.get(CLUSTERS, {})} or None
        metrics: dict[str, Any] = {}
        for metric in sorted(set(old[PER_SAMPLE]) & set(new[PER_SAMPLE])):
            difference = paired(old[PER_SAMPLE][metric], new[PER_SAMPLE][metric], clusters)
            if difference is not None:
                metrics[metric] = difference.as_json()
        result[language] = metrics
    return result


__all__ = [
    "CLUSTERS",
    "PER_SAMPLE",
    "Z_95",
    "Difference",
    "Estimate",
    "compare",
    "estimate",
    "paired",
]
