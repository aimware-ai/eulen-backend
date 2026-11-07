"""Per-user usage distribution, seasonal demand curve, and action mix.

Source: USAGE_FORECASTING_METHODOLOGY.md Part 7.1's recommended
three-layer construction:

  1. Distribution shape -- heavy right-skewed (log-normal), calibrated to a
     P95:P50 ratio in the Enterprise-SaaS-comparable 8x-15x range, NOT a
     normal distribution (which the sourced evidence directly contradicts).
  2. Baseline volume -- anchored to the NBER/OpenAI-measured ChatGPT
     population average of ~3.7 messages/user/day as an outside-view floor.
  3. Seasonal shape -- a Quizlet/Google-Trends-sourced exam-prep ramp,
     climbing 128%-141% over the 30 days before an exam, consistent across
     four measured academic years.

Every numeric default here is either Observed (cited) or ASSUMED (labeled)
per that document -- see providers.py-equivalent citations inline.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

_Z_95 = 1.6448536269514722  # standard-normal 95th-percentile z-score


@dataclass(frozen=True)
class UsageDistributionParams:
    """Log-normal per-user daily-message-count distribution, calibrated by
    (median, P95:P50 ratio) rather than by (mu, sigma) directly, since the
    former are the quantities the source research actually measured/
    recommended.
    """

    median_messages_per_day: float
    p95_to_p50_ratio: float

    def __post_init__(self) -> None:
        if self.median_messages_per_day <= 0:
            raise ValueError("median_messages_per_day must be positive")
        if self.p95_to_p50_ratio <= 1.0:
            raise ValueError("p95_to_p50_ratio must be greater than 1.0")

    @property
    def sigma(self) -> float:
        # For X ~ LogNormal(mu, sigma): P95 / median = exp(sigma * z_0.95)
        return math.log(self.p95_to_p50_ratio) / _Z_95

    @property
    def mu(self) -> float:
        return math.log(self.median_messages_per_day)

    def sample(self, n: int, rng: np.random.Generator) -> np.ndarray:
        return rng.lognormal(mean=self.mu, sigma=self.sigma, size=n)

    def percentile(self, p: float) -> float:
        """Analytic percentile (0 < p < 100) of this log-normal, for
        validation against the calibration target without sampling."""
        from scipy.stats import norm

        z = float(norm.ppf(p / 100.0))
        return math.exp(self.mu + self.sigma * z)


# Recommended default: EULEN_UNIT_ECONOMICS.md Sec 3, midpoint of the
# ASSUMED 8x-15x Enterprise-SaaS-comparable band.
DEFAULT_P95_TO_P50_RATIO = 11.0

# Observed (USAGE_FORECASTING_METHODOLOGY.md Sec 3.1, NBER/OpenAI):
# ~3.7 messages/user/day population AVERAGE for a general AI chat product --
# used here as an anchor for Eulen's off-peak MEDIAN, per that document's
# explicit instruction not to treat it as Eulen's expected steady-state
# figure directly. Treated as an ASSUMED anchor for Eulen specifically.
DEFAULT_BASELINE_MEDIAN_MESSAGES_PER_DAY = 3.7


def seasonal_multiplier(
    days_before_exam: float,
    ramp_days: float = 30.0,
    peak_multiplier: float = 2.35,
) -> float:
    """The Quizlet/Google-Trends exam-prep ramp: 1.0x at `ramp_days` or more
    before an exam, climbing linearly to `peak_multiplier` at the exam date,
    flat at 1.0x after (or for any day outside the ramp window).

    `peak_multiplier` defaults to 2.35 -- the midpoint of the sourced
    128%-141% climb (i.e. ~2.28x-2.41x of baseline),
    USAGE_FORECASTING_METHODOLOGY.md Sec 3.2/Sec 5.2.
    """
    if days_before_exam < 0 or days_before_exam > ramp_days:
        return 1.0
    progress = 1.0 - (days_before_exam / ramp_days)
    return 1.0 + (peak_multiplier - 1.0) * progress


@dataclass(frozen=True)
class ActionMix:
    """Probability that a given user turn is each action type. Must sum to
    1.0. ASSUMED throughout -- no real Eulen traffic exists yet; this is a
    reasonable illustrative mix, not a sourced figure, and is exactly the
    kind of input EULEN_UNIT_ECONOMICS.md Sec 9 flags as needing real data.

    The default level (`high`, config/base.py's
    `inference_default_reasoning_level`) carries most messages, because a
    student who never opens the dial sends every message at it; the other
    levels are opt-in. A tier whose ceiling excludes `max` has that share
    redistributed (`simulate.py`).
    """

    p_none: float = 0.04
    p_low: float = 0.08
    p_high: float = 0.80
    p_max: float = 0.04
    p_web_search: float = 0.015
    p_attachment: float = 0.015
    p_deep_research: float = 0.006
    p_council: float = 0.004

    def __post_init__(self) -> None:
        total = (
            self.p_none
            + self.p_low
            + self.p_high
            + self.p_max
            + self.p_web_search
            + self.p_attachment
            + self.p_deep_research
            + self.p_council
        )
        if not math.isclose(total, 1.0, abs_tol=1e-6):
            raise ValueError(
                f"ActionMix probabilities must sum to 1.0, got {total!r}"
            )

    def as_probability_list(
        self, action_order: tuple[str, ...]
    ) -> list[float]:
        mapping = {
            "reasoning_message_none": self.p_none,
            "reasoning_message_low": self.p_low,
            "reasoning_message_high": self.p_high,
            "reasoning_message_max": self.p_max,
            "web_search_call": self.p_web_search,
            "attachment_processing": self.p_attachment,
            "deep_research_call": self.p_deep_research,
            "council_deliberation": self.p_council,
        }
        return [mapping[a] for a in action_order]


@dataclass(frozen=True)
class UsageProfile:
    """A named, complete usage scenario: a distribution + an action mix +
    a human-readable label, so scenarios.py can run "expected", "heavy",
    and "worst-case" profiles without duplicating parameters."""

    label: str
    distribution: UsageDistributionParams
    action_mix: ActionMix = field(default_factory=ActionMix)


def expected_usage_profile() -> UsageProfile:
    return UsageProfile(
        label="expected",
        distribution=UsageDistributionParams(
            median_messages_per_day=DEFAULT_BASELINE_MEDIAN_MESSAGES_PER_DAY,
            p95_to_p50_ratio=DEFAULT_P95_TO_P50_RATIO,
        ),
    )


def heavy_usage_profile() -> UsageProfile:
    """A heavier action mix (more `max` and expensive actions), same
    distribution shape -- models a power-user population segment rather
    than a different volume distribution."""
    return UsageProfile(
        label="heavy",
        distribution=UsageDistributionParams(
            median_messages_per_day=DEFAULT_BASELINE_MEDIAN_MESSAGES_PER_DAY,
            p95_to_p50_ratio=DEFAULT_P95_TO_P50_RATIO,
        ),
        action_mix=ActionMix(
            p_none=0.04,
            p_low=0.06,
            p_high=0.55,
            p_max=0.25,
            p_web_search=0.03,
            p_attachment=0.03,
            p_deep_research=0.025,
            p_council=0.015,
        ),
    )


def exam_period_usage_profile(peak_multiplier: float = 2.35) -> UsageProfile:
    """Baseline action mix, but a higher median volume reflecting a student
    fully inside the exam-period ramp (see seasonal_multiplier)."""
    return UsageProfile(
        label="exam_period_peak",
        distribution=UsageDistributionParams(
            median_messages_per_day=DEFAULT_BASELINE_MEDIAN_MESSAGES_PER_DAY
            * peak_multiplier,
            p95_to_p50_ratio=DEFAULT_P95_TO_P50_RATIO,
        ),
    )
