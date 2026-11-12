"""Two different numbers wear the word *ceiling*, and conflating them has happened once.

`economics/`'s `target_monthly_cogs_ceiling_usd` is a **capacity-sizing constant**: the
monthly spend that reproduces a decided window when a month is counted as 4.1 five-day
windows (a student who exhausts every window draws 6.2 in a 31-day month). Aimware's
**budget** — what it is willing to spend on the average user — is a separate figure,
$1.00 / $2.50 / $6.00, derived and checked against the business in
`eval/economics/REPORT.md` §13.

They were read as one number on 2026-09-24, when re-deriving the sizing constant from the
founder-decided capacities was recorded as "the ceilings gave" and Idle's ≈$1.95 was
briefly the figure a reader would have taken for Idle's cost of acquiring a student. It is
not: the simulator puts the actual Idle student at well under a dollar a month.
`EULEN_UNIT_ECONOMICS.md` §5.1.1 — *"a ceiling is a budget or a guard, and these were being
read as both"* — is the finding these tests hold in place.

`test_canonical_capacities_match.py` guards the other half: that the sizing constant still
reproduces production's windows.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

import pytest

ECONOMICS = Path(__file__).resolve().parents[2] / "economics"

# `eval/economics/REPORT.md` §13, and `EULEN_UNIT_ECONOMICS.md` §5.1. Deliberately a
# literal: the point of this file is that these do not move when the sizing constant does.
MONTHLY_BUDGET_CEILING_USD = {"plus": 2.786, "pro": 5.756, "max": 11.696}
"""What each paid plan's ceiling leaves for a student's own usage (§32.107,
`tools.cost_ceiling`). Idle is one-time, so it has no monthly figure to average."""


@pytest.fixture(scope="module")
def economics() -> Any:
    """The package as it is committed."""
    sys.path.insert(0, str(ECONOMICS))
    try:
        return {
            name: importlib.import_module(f"eulen_economics.{name}")
            for name in ("providers", "tiers", "scenarios")
        }
    finally:
        sys.path.pop(0)


def test_the_sizing_constant_is_not_the_budget(economics: Any) -> None:
    """If a future edit sets one to the other, this is the test that says so.

    And the windows must still be a limit worth having: a student who exhausts every
    five-day window of both pools for a 31-day month -- 6.2 refills, the exact worst case
    `tests/config/test_worst_case.py` bounds -- costs more than the average budget. (The
    sizing constant itself counts only 4.1 windows a month, so it is not that worst case;
    Idle's, at $0.92, sits under its budget since 2026-11-07.)
    """
    config = economics["providers"].default_config()
    for name, budget in MONTHLY_BUDGET_CEILING_USD.items():
        sizing = config.tiers[name].target_monthly_cogs_ceiling_usd
        assert sizing != pytest.approx(budget, rel=0.01), (
            f"{name}: the sizing constant ({sizing:.4f}) has collapsed onto the budget "
            f"ceiling ({budget:.2f}) -- see this module's docstring."
        )
        caps = economics["tiers"].derive_bucket_capacities(config, name)
        absorbed = caps.bucket_5d_credits * 0.05
        worst = 7.2 * (caps.bucket_5d_credits + caps.web_search_5d_credits + absorbed)
        worst *= config.credit_usd
        assert worst <= budget, (
            f"{name}: a student exhausting every window costs ${worst:.2f} over 31 days, past "
            f"the ${budget:.2f} its ceiling leaves for usage."
        )


def test_the_average_student_stays_inside_the_budget(economics: Any) -> None:
    """§13.1's resolution of the "1.95x over the ceiling" finding, as an assertion.

    The 1.95x describes a student who exhausts every window. Total COGS follows the
    population average, and that is what has to sit inside the budget. Run at a reduced
    population because the claim is about the mean, not about a tail quantile the report's
    own 2,000-user run reports separately.

    **The budget bounds what the plan pays for**: spend inside the windows. What a student
    buys past them is overage, paid at the overage markup, and the simulator grants every
    student unlimited overage so it can measure demand -- counting that spend against the
    budget would make the budget unreachable by any window, since a smaller window only
    moves spend into overage (`test_re_deriving_the_sizing_constant_does_not_move_a_margin`
    below is that property). Idle's windows were sized against this on 2026-11-07.
    """
    scenarios = economics["scenarios"]
    config = economics["providers"].default_config()
    results = scenarios.scenario_usage_stress(config, n_users=500, simulated_days=30)
    for name, budget in MONTHLY_BUDGET_CEILING_USD.items():
        mean = results.expected[name].mean_covered_cost_per_user_usd
        assert mean < budget, (
            f"{name}: mean plan-covered cost per user is ${mean:.4f}/month against a "
            f"${budget:.2f} budget ceiling. Either costs moved or the windows or the budget "
            "need re-deriving (eval/economics/REPORT.md §13)."
        )


def test_re_deriving_the_sizing_constant_does_not_move_a_margin(economics: Any) -> None:
    """Margins come from simulated spend, never from the sizing constant.

    This is why re-deriving the constant on 2026-09-24 left every reported margin
    unchanged, and why raising it is not a concession on the business case. Doubling it
    doubles the buckets and must leave mean cost per user where it was.
    """
    providers, scenarios = economics["providers"], economics["scenarios"]
    config = providers.default_config()
    doubled = config.model_copy(
        update={
            "tiers": {
                name: tier.model_copy(
                    update={
                        "target_monthly_cogs_ceiling_usd": (
                            tier.target_monthly_cogs_ceiling_usd * 2
                        )
                    }
                )
                for name, tier in config.tiers.items()
            }
        }
    )

    before = scenarios.scenario_usage_stress(config, n_users=300, simulated_days=30)
    after = scenarios.scenario_usage_stress(doubled, n_users=300, simulated_days=30)
    for name in MONTHLY_BUDGET_CEILING_USD:
        assert after.expected[name].mean_cost_per_user_usd == pytest.approx(
            before.expected[name].mean_cost_per_user_usd, rel=1e-9
        )
