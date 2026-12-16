"""`tools.cost_ceiling` (§32.107). The Stripe price guard is held by
`tests/eulen/billing/test_stripe_gateway.py`, against the configured plan prices."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from config import Environment, load_settings
from eulen.accounts.subscriptions import Tier
from tools import cost_ceiling


def test_each_plans_worst_case_is_under_its_ceiling() -> None:
    """62% for Plus and Pro, 49% for Max (founder, 2026-12-15)."""
    plans = cost_ceiling.report(
        load_settings(Environment.TEST),
        counts={Tier.PLUS: 0, Tier.MAX: 0},
        shared_bill=Decimal(0),
    )["plans"]

    ceilings = {"plus": Decimal("0.62"), "pro": Decimal("0.62"), "max": Decimal("0.49")}
    assert set(plans) == set(ceilings)
    for name, plan in plans.items():
        assert Decimal(plan["share_of_revenue"]) <= ceilings[name]
        assert Decimal(plan["total_worst_case_usd"]) <= Decimal(plan["ceiling_usd"])


@pytest.mark.parametrize(
    ("plus", "bill", "whole"),
    [(100, Decimal(400), False), (2_000, Decimal(400), True)],
)
def test_the_report_says_when_students_would_carry_the_whole_bill(
    plus: int, bill: Decimal, whole: bool
) -> None:
    shared = cost_ceiling.report(
        load_settings(Environment.TEST),
        counts={Tier.PLUS: plus, Tier.MAX: 0},
        shared_bill=bill,
    )["shared_costs"]

    assert shared["students_carry_the_whole_bill"] is whole


def test_the_command_prints_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert cost_ceiling.main(["--plus", "10", "--shared-bill", "400"]) == 0

    assert set(json.loads(capsys.readouterr().out)) == {"plans", "shared_costs"}
