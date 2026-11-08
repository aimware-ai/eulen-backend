"""`tools.cost_ceiling` and the Stripe price guard (§32.107)."""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from config import Environment, load_settings
from eulen.accounts.subscriptions import BillingInterval, Tier
from eulen.billing.catalogue import StripeCatalogue
from tools import cost_ceiling


def test_each_plans_worst_case_is_under_49_percent() -> None:
    plans = cost_ceiling.report(
        load_settings(Environment.TEST),
        counts={Tier.PLUS: 0, Tier.PRO: 0},
        shared_bill=Decimal(0),
    )["plans"]

    for plan in plans.values():
        assert Decimal(plan["share_of_revenue"]) <= Decimal("0.49")
        assert Decimal(plan["total_worst_case_usd"]) <= Decimal(plan["ceiling_usd"])


@pytest.mark.parametrize(
    ("plus", "bill", "whole"),
    [(100, Decimal(400), False), (1_000, Decimal(400), True)],
)
def test_the_report_says_when_students_would_carry_the_whole_bill(
    plus: int, bill: Decimal, whole: bool
) -> None:
    shared = cost_ceiling.report(
        load_settings(Environment.TEST),
        counts={Tier.PLUS: plus, Tier.PRO: 0},
        shared_bill=bill,
    )["shared_costs"]

    assert shared["students_carry_the_whole_bill"] is whole


def test_the_command_prints_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert cost_ceiling.main(["--plus", "10", "--shared-bill", "400"]) == 0

    assert set(json.loads(capsys.readouterr().out)) == {"plans", "shared_costs"}


class _Gateway:
    """A catalogue of one plan, at whatever price the test states."""

    is_configured = True
    catalogue = ("plus-year",)

    def __init__(self, amount: Decimal) -> None:
        self.amount = amount

    async def price(self, _reference: Any) -> SimpleNamespace:
        return SimpleNamespace(
            tier=Tier.PLUS,
            interval=BillingInterval.YEAR,
            amount_usd=self.amount,
            currency="USD",
            daily_equivalent_usd=Decimal("0.55"),
        )


@pytest.mark.parametrize(("amount", "offered"), [(Decimal(200), 1), (Decimal(96), 0)])
async def test_a_plan_priced_differently_in_stripe_is_withheld(
    amount: Decimal, offered: int
) -> None:
    settings = load_settings(Environment.TEST)
    catalogue = StripeCatalogue(_Gateway(amount), settings)  # type: ignore[arg-type]

    assert len(await catalogue.offers()) == offered
