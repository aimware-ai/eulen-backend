"""Aggregate / concurrent demand modeling.

Per USAGE_FORECASTING_METHODOLOGY.md Part 6, this -- not per-user worst
case, which is already fully bounded by the token-bucket design -- is
Eulen's actual dominant solvency risk: how many students are simultaneously
active and near their ceiling at once during a correlated (exam-period)
spike, and whether that concurrency exceeds provider or infrastructure
capacity.

This is intentionally a lightweight, Erlang-flavored estimator, not a full
queueing-theory simulation -- its job is to turn a growth/seasonality
assumption into a concrete "tokens/sec required at peak" figure that can be
checked against a provider's (or self-hosted infrastructure's) throughput,
exactly the calculation USAGE_FORECASTING_METHODOLOGY.md Sec 6.3
recommends.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ConcurrencyEstimate:
    peak_concurrent_sessions: float
    required_tokens_per_second: float
    assumed_capacity_tokens_per_second: float | None
    within_assumed_capacity: bool | None
    utilization_fraction: float | None


def estimate_peak_concurrency(
    base_active_users: int,
    fraction_active_in_peak_window: float,
    avg_session_total_tokens: float,
    avg_session_duration_seconds: float,
    seasonal_multiplier_at_peak: float,
    assumed_capacity_tokens_per_second: float | None = None,
) -> ConcurrencyEstimate:
    """Estimate required throughput at a modeled peak (e.g. the sharpest
    point of an exam-period ramp).

    `base_active_users` and `fraction_active_in_peak_window` are business/
    growth-model inputs this package cannot supply on its own -- see
    EULEN_UNIT_ECONOMICS.md Sec 6.2, point 1. `assumed_capacity_tokens_per_second`
    is optional because, for a shared metered provider like DeepSeek, the
    documented ceiling is a count of concurrent requests (2,500 per account,
    eval/launch/deepseek_pricing.json), not a token throughput -- pass None to
    get the required figure without a (currently unverified) capacity comparison.
    """
    if base_active_users < 0:
        raise ValueError("base_active_users must be non-negative")
    if not (0.0 <= fraction_active_in_peak_window <= 1.0):
        raise ValueError("fraction_active_in_peak_window must be in [0, 1]")
    if avg_session_duration_seconds <= 0:
        raise ValueError("avg_session_duration_seconds must be positive")

    concurrent_sessions = (
        base_active_users * fraction_active_in_peak_window * seasonal_multiplier_at_peak
    )
    required_tps = (
        concurrent_sessions * avg_session_total_tokens
    ) / avg_session_duration_seconds

    within_capacity: bool | None = None
    utilization: float | None = None
    if assumed_capacity_tokens_per_second is not None and assumed_capacity_tokens_per_second > 0:
        utilization = required_tps / assumed_capacity_tokens_per_second
        within_capacity = required_tps <= assumed_capacity_tokens_per_second

    return ConcurrencyEstimate(
        peak_concurrent_sessions=concurrent_sessions,
        required_tokens_per_second=required_tps,
        assumed_capacity_tokens_per_second=assumed_capacity_tokens_per_second,
        within_assumed_capacity=within_capacity,
        utilization_fraction=utilization,
    )


def capacity_multiplier_needed(estimate: ConcurrencyEstimate) -> float | None:
    """If capacity is exceeded, how many times current assumed capacity
    would need to be provisioned to absorb this peak without queueing
    growing unboundedly (Shopify's "test to a deliberate multiple of known
    load" pattern, USAGE_FORECASTING_METHODOLOGY.md Sec 2.2/5.1)."""
    if estimate.utilization_fraction is None:
        return None
    return max(estimate.utilization_fraction, 1.0)
