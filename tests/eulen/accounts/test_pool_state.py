"""What a pool's two balances say about starting an action (§18.4, §18.5, §18.8, §32.155).

`PoolState` is the answer the read script gives, and three questions are asked of it: has a
window nothing left, when will it have something again, and which window runs out first.
All three are arithmetic on the balances, so they are pinned here without a broker; what the
scripts themselves do is `test_buckets.py`'s.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from eulen.accounts.buckets import Capacities, PoolState
from eulen.accounts.metering import Pool, Window
from eulen.accounts.pricing.units import MICRO_CREDIT

AT = datetime(2026, 12, 29, 9, 0, tzinfo=UTC)
PLUS = Capacities(five_hour=Decimal(124), five_day=Decimal(405))


def state(
    five_hour: str,
    five_day: str,
    *,
    limits: Capacities = PLUS,
    refilled_5h: datetime = AT,
    refilled_5d: datetime = AT,
) -> PoolState:
    return PoolState(
        pool=Pool.GENERAL,
        remaining={Window.FIVE_HOURS: Decimal(five_hour), Window.FIVE_DAYS: Decimal(five_day)},
        capacity={Window.FIVE_HOURS: limits.five_hour, Window.FIVE_DAYS: limits.five_day},
        refilled_to={Window.FIVE_HOURS: refilled_5h, Window.FIVE_DAYS: refilled_5d},
    )


def test_a_window_refills_its_whole_capacity_over_its_own_length() -> None:
    assert PLUS.refill_per_second(Window.FIVE_HOURS) * 5 * 3600 == pytest.approx(Decimal(124))
    assert PLUS.refill_per_second(Window.FIVE_DAYS) * 5 * 86400 == pytest.approx(Decimal(405))
    assert PLUS.capacity(Window.FIVE_HOURS) == Decimal(124)
    assert PLUS.capacity(Window.FIVE_DAYS) == Decimal(405)


@pytest.mark.parametrize(
    ("five_hour", "five_day", "exhausted"),
    [
        ("124", "405", False),
        ("0.000001", "0.000001", False),
        ("0.000001", "405", False),
        ("0", "405", True),
        ("124", "0", True),
        ("-0.000001", "405", True),
        ("-37.5", "200", True),
        ("90", "-12", True),
        ("-5", "-5", True),
    ],
)
def test_a_pool_is_exhausted_when_either_window_has_nothing_left(
    five_hour: str, five_day: str, exhausted: bool
) -> None:
    """§18.4, §32.155: an action starts while **both** windows have something left, and
    something is the smallest amount a balance carries. Nothing is asked about how much: one
    millionth of a credit starts an action as surely as a full window does, and a window a
    charge took to zero or below starts nothing."""
    assert Decimal("0.000001") == MICRO_CREDIT
    assert state(five_hour, five_day).exhausted is exhausted


def test_a_pool_with_something_left_in_both_windows_has_no_reset_to_wait_for() -> None:
    assert state("0.000001", "3").resets(PLUS) == {}


def test_only_a_spent_window_is_given_a_reset() -> None:
    assert set(state("0", "3").resets(PLUS)) == {Window.FIVE_HOURS}
    assert set(state("3", "-1").resets(PLUS)) == {Window.FIVE_DAYS}
    assert set(state("-2", "-1").resets(PLUS)) == {Window.FIVE_HOURS, Window.FIVE_DAYS}


def test_a_window_at_exactly_zero_has_something_again_within_milliseconds() -> None:
    """It owes only the smallest amount there is: a fraction of a millisecond of refill, up
    to the bucket's own resolution, and one more so an action sent at the instant starts."""
    resets = state("0", "405").resets(PLUS)

    assert resets == {Window.FIVE_HOURS: AT + timedelta(milliseconds=2)}


def test_a_deficit_is_repaid_at_the_windows_own_rate_to_the_millisecond() -> None:
    """§18.5: nothing more starts until the refill has covered the deficit, and §18.8 says
    exactly when. Thirty-one credits below zero on Plus's 5-hour window, 124 credits per five
    hours: an hour and a quarter for the deficit, and what the smallest amount adds."""
    resets = state("-31", "405").resets(PLUS)

    covered = AT + timedelta(hours=1, minutes=15)
    assert resets == {Window.FIVE_HOURS: covered + timedelta(milliseconds=2)}
    # Counted from the deficit as it is now: half an hour of refill later the same instant.
    half_an_hour_on = state("-18.6", "405", refilled_5h=AT + timedelta(minutes=30))
    assert half_an_hour_on.resets(PLUS) == resets


def test_each_window_is_counted_from_the_instant_its_own_balance_is_accurate_at() -> None:
    """Not from a caller's clock: a bucket whose clock leads a skewed caller would otherwise
    be promised an instant it has not reached."""
    ahead = AT + timedelta(minutes=10)
    resets = state("-31", "-40.5", refilled_5h=ahead, refilled_5d=AT).resets(PLUS)

    assert resets == {
        Window.FIVE_HOURS: ahead + timedelta(hours=1, minutes=15, milliseconds=2),
        # A tenth of the 5-day capacity is half a day of its refill.
        Window.FIVE_DAYS: AT + timedelta(hours=12, milliseconds=3),
    }


def test_a_window_the_plan_gives_no_capacity_never_resets() -> None:
    """Waiting does not help, and an instant would be a promise the refill cannot keep."""
    none = Capacities(five_hour=Decimal(0), five_day=Decimal(0))
    one = Capacities(five_hour=Decimal(14), five_day=Decimal(0))

    assert state("0", "0", limits=none).resets(none) == {
        Window.FIVE_HOURS: None,
        Window.FIVE_DAYS: None,
    }
    # Fourteen credits per five hours: the smallest amount is 1.3 ms of refill, so 2, and one.
    assert state("0", "0", limits=one).resets(one) == {
        Window.FIVE_HOURS: AT + timedelta(milliseconds=3),
        Window.FIVE_DAYS: None,
    }
    assert state("0", "0", limits=none).exhausted


def test_the_binding_window_is_the_one_with_the_least_headroom_by_fraction() -> None:
    """The 5-day bucket is larger than the 5-hour one, so an absolute comparison would name
    the 5-hour window almost always, including when the 5-day budget is the one running out."""
    assert state("100", "101").binding_window is Window.FIVE_DAYS
    assert state("50", "400").binding_window is Window.FIVE_HOURS
    assert state("124", "405").binding_window is Window.FIVE_HOURS
    assert state("5", "-20").binding_window is Window.FIVE_DAYS
    assert state("-5", "-5").binding_window is Window.FIVE_HOURS
