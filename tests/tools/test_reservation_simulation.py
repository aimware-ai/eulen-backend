"""The offline comparison of the two ceiling gates reproduces, and holds the ceiling (§32.108)."""

from __future__ import annotations

from tools import reservation_simulation


def test_the_committed_simulation_reproduces_from_its_seed() -> None:
    assert reservation_simulation.main(["run", "--check"]) == 0


def test_real_cost_never_passed_the_ceiling() -> None:
    plans = reservation_simulation.report()["plans"]

    assert plans
    assert all(plan["ceiling_ever_exceeded"] is False for plan in plans.values())
