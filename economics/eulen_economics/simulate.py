"""Monte Carlo population simulation: sample a population of students over
a simulated period, run their usage through the actual token-bucket
enforcement algorithm (buckets.py), and measure cost, margin, exhaustion
frequency, and overage need.

This is where every other module in this package composes: config drives
pricing and tier economics (tiers.py derives bucket capacities), actions.py
prices each simulated turn, usage_model.py generates how many turns each
simulated student takes and of what kind, and buckets.py enforces the
real spend/block logic exactly as the production system would.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .actions import ALL_ACTION_TYPES, MESSAGE_LEVEL, ActionType, credit_cost, dollar_cost
from .buckets import Pool, make_account
from .config import EulenEconomicConfig
from .tiers import derive_bucket_capacities
from .usage_model import ActionMix, UsageDistributionParams

_ACTION_ORDER: tuple[str, ...] = tuple(a.value for a in ALL_ACTION_TYPES)
_ACTION_BY_VALUE: dict[str, ActionType] = {a.value: a for a in ALL_ACTION_TYPES}


@dataclass(frozen=True)
class SimulationResult:
    tier_name: str
    n_users: int
    simulated_days: int
    mean_daily_messages: float
    total_cost_usd: float
    mean_cost_per_user_usd: float
    mean_covered_cost_per_user_usd: float
    """What the subscription itself pays for: spend inside the rolling windows,
    i.e. the mean cost less the overage-covered part a student buys at the
    overage markup. This is the figure Aimware's per-user budget bounds
    (eval/economics/REPORT.md Sec 13), and it does not depend on whether a
    blocked student buys overage or stops -- a blocked action costs nothing
    either way."""
    p50_cost_per_user_usd: float
    p95_cost_per_user_usd: float
    p99_cost_per_user_usd: float
    exhaustion_rate: float
    general_window_exhaustion_rate: float
    """Share of attempted general-pool actions the two rolling windows could not
    cover -- the general pool's counterpart of the column below, measured the
    same way and for the same reason."""
    web_search_window_exhaustion_rate: float
    """Share of attempted web-search calls the separate quota's two rolling
    windows could not cover (EULEN_BACKEND_ARCHITECTURE.md Sec 18.2).

    Measured **before** the overage fallback, and that is the whole point of
    it. `exhaustion_rate` above counts outright refusals, which under this
    function's deliberately unlimited `overage_headroom_credits` can never
    occur -- so it reads 0% by construction and says nothing about whether a
    limit binds. This column counts the moment the *quota* ran out, which is
    the number that actually sizes the cap.

    Reported apart from the general pool rather than folded into it, because
    the two pools are two independent budgets and a combined figure would
    hide exactly the case the two-pool model exists to distinguish: a student
    out of web search who is not out of messages."""
    overage_purchase_rate: float
    mean_overage_cost_usd: float  # real $ cost of overage-covered actions (COGS)
    mean_overage_revenue_usd: float  # $ collected from selling those overage credits
    implied_margin_excluding_overage_revenue: float  # the naive, understated figure
    implied_margin: float  # the correct figure: (subscription + overage revenue - total cost) / (subscription + overage revenue). NaN for the free tier.


_HIGHEST_LEVEL: ActionType = list(MESSAGE_LEVEL)[-1]  # the levels are least to most intensive


def _tier_allowed_action_mix(
    action_mix: ActionMix,
    allow_deep_research: bool,
    allow_council: bool,
    reasoning_ceiling: str,
) -> tuple[list[ActionType], np.ndarray]:
    probs = np.array(action_mix.as_probability_list(_ACTION_ORDER), dtype=float)
    mask = np.ones(len(_ACTION_ORDER), dtype=float)
    for idx, name in enumerate(_ACTION_ORDER):
        if name == ActionType.DEEP_RESEARCH.value and not allow_deep_research:
            mask[idx] = 0.0
        if name == ActionType.COUNCIL.value and not allow_council:
            mask[idx] = 0.0
        if name == _HIGHEST_LEVEL.value and reasoning_ceiling == "below_highest":
            mask[idx] = 0.0
    adjusted = probs * mask
    total = adjusted.sum()
    if total <= 0:
        raise ValueError(
            "Tier disallows every action type with nonzero probability in "
            "this action mix -- check the ActionMix/tier configuration."
        )
    adjusted = adjusted / total
    return list(_ACTION_BY_VALUE[name] for name in _ACTION_ORDER), adjusted


def run_population_simulation(
    config: EulenEconomicConfig,
    tier_name: str,
    n_users: int,
    simulated_days: int,
    distribution: UsageDistributionParams,
    action_mix: ActionMix,
    seed: int = 42,
    overage_headroom_credits: float = 1_000_000_000.0,
) -> SimulationResult:
    """Run one population through one tier's bucket enforcement.

    `overage_headroom_credits` is set effectively unlimited by default so
    the simulation *measures* how much overage would be purchased/needed
    rather than artificially capping demand at whatever a smaller ledger
    would allow -- the point is to observe true unconstrained cost pressure,
    not to hide it.
    """
    if n_users <= 0:
        raise ValueError("n_users must be positive")
    if simulated_days <= 0:
        raise ValueError("simulated_days must be positive")

    rng = np.random.default_rng(seed)
    tier = config.tiers[tier_name]
    capacities = derive_bucket_capacities(config, tier_name)

    daily_messages = distribution.sample(n_users, rng)

    actions, probs = _tier_allowed_action_mix(
        action_mix, tier.allow_deep_research, tier.allow_council, tier.reasoning_ceiling
    )
    action_dollar_costs = {a: dollar_cost(a, config) for a in actions}
    action_credit_costs = {a: credit_cost(a, config) for a in actions}

    per_user_cost = np.zeros(n_users)
    per_user_overage_cost = np.zeros(n_users)  # real $ cost of overage-covered actions
    per_user_overage_credits = np.zeros(n_users)  # credits drawn from the overage ledger
    exhaustion_events = 0
    general_window_exhaustion_events = 0
    total_attempts = 0
    web_search_window_exhaustion_events = 0
    web_search_attempts = 0
    overage_users = 0

    window_seconds = simulated_days * 24 * 3600.0

    for u in range(n_users):
        account = make_account(
            bucket_5h_credits=capacities.bucket_5h_credits,
            bucket_5d_credits=capacities.bucket_5d_credits,
            web_search_5h_credits=capacities.web_search_5h_credits,
            web_search_5d_credits=capacities.web_search_5d_credits,
        )
        account.overage.top_up(overage_headroom_credits)

        n_messages = int(round(daily_messages[u] * simulated_days))
        if n_messages <= 0:
            continue

        message_times = np.sort(rng.uniform(0, window_seconds, size=n_messages))
        chosen_actions = rng.choice(len(actions), size=n_messages, p=probs)

        used_overage = False
        for t, action_idx in zip(message_times, chosen_actions):
            action = actions[action_idx]
            credit_amount = action_credit_costs[action]
            dollar_amount = action_dollar_costs[action]

            pool = (
                Pool.WEB_SEARCH if action is ActionType.WEB_SEARCH else Pool.GENERAL
            )
            result = account.try_spend(float(t), credit_amount, pool)
            if pool is Pool.WEB_SEARCH:
                web_search_attempts += 1
                if result.source != "rolling_window":
                    # The quota itself ran out, whether or not overage caught
                    # the call. Counting only outright refusals here would
                    # report 0% for every candidate cap, since this function
                    # grants unlimited overage headroom on purpose.
                    web_search_window_exhaustion_events += 1
            else:
                total_attempts += 1
                if result.source != "rolling_window":
                    general_window_exhaustion_events += 1
            if not result.allowed:
                if pool is Pool.GENERAL:
                    exhaustion_events += 1
                continue
            per_user_cost[u] += dollar_amount
            if result.source == "overage":
                per_user_overage_cost[u] += dollar_amount
                per_user_overage_credits[u] += credit_amount
                used_overage = True
        if used_overage:
            overage_users += 1

    mean_cost = float(np.mean(per_user_cost))
    mean_overage_cost = float(np.mean(per_user_overage_cost))
    overage_price_per_credit = capacities.cost_per_credit_usd * config.overage_pricing.price_multiplier
    mean_overage_revenue = float(np.mean(per_user_overage_credits)) * overage_price_per_credit

    naive_margin = float("nan")
    true_margin = float("nan")
    if tier.monthly_price_usd > 0:
        naive_margin = (tier.monthly_price_usd - mean_cost) / tier.monthly_price_usd
        total_revenue = tier.monthly_price_usd + mean_overage_revenue
        true_margin = (total_revenue - mean_cost) / total_revenue

    return SimulationResult(
        tier_name=tier_name,
        n_users=n_users,
        simulated_days=simulated_days,
        mean_daily_messages=float(np.mean(daily_messages)),
        total_cost_usd=float(np.sum(per_user_cost)),
        mean_cost_per_user_usd=mean_cost,
        mean_covered_cost_per_user_usd=mean_cost - mean_overage_cost,
        p50_cost_per_user_usd=float(np.percentile(per_user_cost, 50)),
        p95_cost_per_user_usd=float(np.percentile(per_user_cost, 95)),
        p99_cost_per_user_usd=float(np.percentile(per_user_cost, 99)),
        exhaustion_rate=exhaustion_events / max(total_attempts, 1),
        general_window_exhaustion_rate=general_window_exhaustion_events / max(total_attempts, 1),
        web_search_window_exhaustion_rate=(
            web_search_window_exhaustion_events / max(web_search_attempts, 1)
        ),
        overage_purchase_rate=overage_users / n_users,
        mean_overage_cost_usd=mean_overage_cost,
        mean_overage_revenue_usd=mean_overage_revenue,
        implied_margin_excluding_overage_revenue=naive_margin,
        implied_margin=true_margin,
    )
