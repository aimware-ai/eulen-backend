"""Jordan market-sizing and adoption-scenario growth model.

Feeds Eulen's aggregate/concurrent capacity risk (aggregate.py) with a real
population anchor and the founder's own stated ambition, replacing the
"founders must supply a growth projection" gap EULEN_UNIT_ECONOMICS.md Sec 6.2
originally flagged as something research could not fill on its own.

Every population figure below is Observed and cited to a primary source.
Every adoption-curve milestone is ASSUMED/Inference -- built from real
external benchmarks that bracket what is plausible for one branded product in
a national market this size, not invented from nothing. See
EULEN_UNIT_ECONOMICS.md Sec 12 for the full citation trail and the reasoning
behind each scenario's shape. This module does not pretend to forecast real
Eulen adoption -- it turns the founder's ambition into three internally
consistent, clearly labeled scenarios so the concurrency/infrastructure
question has *something concrete* to be checked against pre-launch, exactly
the same posture EULEN_UNIT_ECONOMICS.md already takes toward every other
un-launched input in this model.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

from .aggregate import ConcurrencyEstimate, estimate_peak_concurrency
from .config import EulenEconomicConfig

# ---------------------------------------------------------------------------
# Jordan tertiary-education population (the addressable market)
# ---------------------------------------------------------------------------

# Observed: Petra (Jordan News Agency, the Kingdom's official government news
# agency), reporting the Ministry of Higher Education and Scientific
# Research's own figures, published 2026-05-14, for academic year 2025-2026.
# https://petra.gov.jo/awiki/index.php/en/news/480009-students-currently-enrolled-in-jordans-higher-education-sector-ministry
JORDAN_TOTAL_TERTIARY_ENROLLMENT = 480_009
# Observed, same source: 55,410 international students from 119 countries
# (11.5% of the total), split 36,239 in private institutions / 19,171 in
# public institutions.
JORDAN_INTERNATIONAL_TERTIARY_STUDENTS = 55_410
JORDAN_RESIDENT_TERTIARY_STUDENTS = (
    JORDAN_TOTAL_TERTIARY_ENROLLMENT - JORDAN_INTERNATIONAL_TERTIARY_STUDENTS
)  # 424,599 -- Jordanian nationals specifically
# Observed, same source: 10 public + 18 private universities (28 total), plus
# 10 public + 42 private university colleges (52 total) -- relevant to any
# future campus-by-campus go-to-market sequencing, not used numerically here.
JORDAN_UNIVERSITY_COUNT = 28
JORDAN_UNIVERSITY_COLLEGE_COUNT = 52


class AdoptionScenario(str, Enum):
    CONSERVATIVE = "conservative"
    BASE = "base"
    OPTIMISTIC = "optimistic"


class Milestone(str, Enum):
    YEAR_1 = "year_1"
    YEAR_2 = "year_2"
    YEAR_3 = "year_3"
    MATURE = "mature"  # Year 4+, steady state under each scenario's own ceiling


# ---------------------------------------------------------------------------
# Adoption-curve milestones: fraction of JORDAN_TOTAL_TERTIARY_ENROLLMENT
# that is an *active* Eulen user (not merely aware of it) by each milestone.
#
# Anchors, all Observed and cited in EULEN_UNIT_ECONOMICS.md Sec 12:
#  - Standard early-stage consumer/SaaS penetration: startups typically
#    capture 1-5% of their serviceable addressable market in the first few
#    years; a realistic 3-year benchmark is roughly 2% (statsforstartups.com /
#    shno.co market-sizing guidance). This anchors CONSERVATIVE.
#  - Khanmigo's own real, sourced engagement floor: only ~15% of students
#    *with product access* use it regularly (doc/COMPARABLE_USAGE_BENCHMARKS.md
#    Sec 2.1, Khan Academy's own redesign announcement). Eulen's direct-to-
#    student distribution (no K-12-style institutional gatekeeping) plausibly
#    clears this floor at maturity under a realistic, non-aggressive scenario
#    -- anchors BASE's mature milestone.
#  - The category-wide ceiling: UK student generative-AI usage for
#    assessments jumped from 53% to 88% in a single year (HEPI/Kortext 2025
#    Student Generative AI Survey), and a 20,000-respondent global study finds
#    over 70% of students already use ChatGPT specifically (74% in developed
#    countries). This is evidence the *behavior* (using an AI chat tool for
#    coursework) is already normalized at a 70-90% ceiling -- it is not
#    evidence any *specific branded product* reaches that share, since
#    ChatGPT's free tier and universal brand awareness are not transferable
#    advantages. Used only as the outer bound OPTIMISTIC must stay under.
#  - A single-product outlier, flagged as exactly that: Fizz, a campus social
#    app, reached 70-95% download penetration at specific US campuses within
#    roughly a year, aided by direct incentives (free food for downloads) and
#    social-network viral loops (TechCrunch, 2022-2023 reporting). Eulen's own
#    Study Groups / shared-thread feature (EULEN_UX_BLUEPRINT.md Sec 7.7) is
#    a structurally similar viral mechanism for a study tool, which is why
#    OPTIMISTIC is allowed to run meaningfully above the generic SaaS
#    benchmark -- but Fizz's numbers are a single-campus, incentivized
#    outlier, not a national-market, organic-adoption precedent, so
#    OPTIMISTIC deliberately stays well under Fizz's own figures.
#
# These are ASSUMED milestone *shapes*, not sourced numbers themselves --
# each one is this document's own reasoned interpolation between the real
# anchors above, explicitly labeled as such.
# ---------------------------------------------------------------------------

ADOPTION_MILESTONES: dict[AdoptionScenario, dict[Milestone, float]] = {
    AdoptionScenario.CONSERVATIVE: {
        Milestone.YEAR_1: 0.010,
        Milestone.YEAR_2: 0.030,
        Milestone.YEAR_3: 0.060,
        Milestone.MATURE: 0.100,
    },
    AdoptionScenario.BASE: {
        Milestone.YEAR_1: 0.030,
        Milestone.YEAR_2: 0.100,
        Milestone.YEAR_3: 0.180,
        Milestone.MATURE: 0.250,
    },
    AdoptionScenario.OPTIMISTIC: {
        Milestone.YEAR_1: 0.080,
        Milestone.YEAR_2: 0.200,
        Milestone.YEAR_3: 0.350,
        Milestone.MATURE: 0.500,
    },
}


@dataclass(frozen=True)
class GrowthMilestone:
    scenario: AdoptionScenario
    milestone: Milestone
    penetration_fraction: float
    active_users: int


def active_users_at_milestone(
    scenario: AdoptionScenario, milestone: Milestone, tam: int = JORDAN_TOTAL_TERTIARY_ENROLLMENT
) -> GrowthMilestone:
    fraction = ADOPTION_MILESTONES[scenario][milestone]
    return GrowthMilestone(
        scenario=scenario,
        milestone=milestone,
        penetration_fraction=fraction,
        active_users=round(fraction * tam),
    )


def all_growth_milestones(tam: int = JORDAN_TOTAL_TERTIARY_ENROLLMENT) -> list[GrowthMilestone]:
    return [
        active_users_at_milestone(scenario, milestone, tam)
        for scenario in AdoptionScenario
        for milestone in Milestone
    ]


# ---------------------------------------------------------------------------
# Concurrency + RunPod infrastructure sizing at each milestone
#
# NOTE (EULEN_UNIT_ECONOMICS.md Sec 13): the RunPod/Qwen self-hosting plan
# this sizing was originally written against has since been removed by
# founder decision. The RunPod pod-count/cost figures below are now a
# hypothetical capacity comparison, not a planning number -- kept because
# the concurrency/peak-session math itself is provider-independent and still
# live; only the "how many RunPod pods" translation of it is no longer
# actionable.
#
# Reuses aggregate.py's existing estimator and providers.py's existing
# RunPod proxy throughput figure exactly as-is -- deliberately no new
# throughput benchmarking here (that work stays out of scope for this pass;
# see EULEN_UNIT_ECONOMICS.md Sec 12.4). This only asks: given the *already
# modeled* per-pod effective throughput, how many pods would growth at each
# milestone require, and what would that cost -- a capacity-and-cost
# accounting question, not a performance-engineering one.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MilestoneCapacityEstimate:
    milestone: GrowthMilestone
    concurrency: ConcurrencyEstimate
    runpod_pods_needed: int | None
    runpod_monthly_infra_cost_usd: float | None


def estimate_capacity_at_milestone(
    config: EulenEconomicConfig,
    milestone: GrowthMilestone,
    fraction_active_in_peak_window: float = 0.15,
    avg_session_duration_seconds: float = 600.0,
    seasonal_multiplier_at_peak: float = 2.35,
) -> MilestoneCapacityEstimate:
    low_tokens = config.actions.low
    avg_session_total_tokens = float(low_tokens.input_tokens + low_tokens.output_tokens) * 3
    # ASSUMED: same ~3-messages/session proxy already used in
    # scenario_exam_period_concurrency, kept consistent across both.

    concurrency = estimate_peak_concurrency(
        base_active_users=milestone.active_users,
        fraction_active_in_peak_window=fraction_active_in_peak_window,
        avg_session_total_tokens=avg_session_total_tokens,
        avg_session_duration_seconds=avg_session_duration_seconds,
        seasonal_multiplier_at_peak=seasonal_multiplier_at_peak,
        assumed_capacity_tokens_per_second=None,
        # DeepInfra's own concurrency ceiling remains an unconfirmed gap
        # (doc/INFERENCE_PROVIDER_COMPARISON.md) -- not filled in by
        # assumption here, consistent with the existing exam-period scenario.
    )

    runpod_economics = config.runpod_economics
    effective_tps_per_pod = runpod_economics.effective_tokens_per_sec()
    pods_needed = None
    monthly_cost = None
    if effective_tps_per_pod > 0:
        pods_needed = max(1, math.ceil(concurrency.required_tokens_per_second / effective_tps_per_pod))
        monthly_cost = pods_needed * runpod_economics.gpu_hourly_cost_usd * 24.0 * 30.4375
        # 30.4375 = average days/month (365.25/12), a standard convention,
        # not a sourced figure.

    return MilestoneCapacityEstimate(
        milestone=milestone,
        concurrency=concurrency,
        runpod_pods_needed=pods_needed,
        runpod_monthly_infra_cost_usd=monthly_cost,
    )


def all_capacity_estimates(
    config: EulenEconomicConfig, tam: int = JORDAN_TOTAL_TERTIARY_ENROLLMENT
) -> list[MilestoneCapacityEstimate]:
    # `config.runpod_economics` is a field present regardless of which
    # provider is currently active -- pods/cost always describe "what would
    # self-hosted capacity cost at this milestone," independent of whether
    # DeepInfra or RunPod is live today, so no provider switch is needed here.
    return [estimate_capacity_at_milestone(config, m) for m in all_growth_milestones(tam)]
