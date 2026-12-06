"""The recurrence walk's horizon and the rule-length bound (§14.2, BLK-6).

`dateutil` stops a walk that yields nothing only past year 9999, so a rule no date satisfies
held the request that created it for over 45 seconds. `scheduling._walk_until` runs the
library's own walk with that stop moved to `HORIZON_YEARS` past the lookup; these tests pin
that the series it produces is the library's, that a rule with no near occurrence is refused
quickly, and that a series which genuinely ended is still answered `None`.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest
from dateutil.rrule import rrule, rrulestr

from eulen.agent import scheduling
from eulen.agent.scheduling import (
    HORIZON_YEARS,
    MAX_RULE_CHARACTERS,
    InvalidRecurrenceError,
    next_occurrence,
    validate_recurrence,
)

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
ZONE = "Europe/London"

SERIES = [
    "FREQ=MINUTELY;INTERVAL=5;BYHOUR=9,17",
    "FREQ=HOURLY;INTERVAL=3;BYDAY=MO,WE,FR",
    "FREQ=DAILY;BYHOUR=9;BYMINUTE=30",
    "FREQ=WEEKLY;BYDAY=MO,WE;BYHOUR=9;BYMINUTE=30",
    "FREQ=MONTHLY;BYDAY=FR;BYSETPOS=-1",
    "FREQ=MONTHLY;BYMONTHDAY=13;BYDAY=FR",
    "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29",
    "FREQ=YEARLY;BYWEEKNO=53;BYDAY=MO",
]


@pytest.mark.parametrize("rule_text", SERIES)
def test_the_bounded_walk_is_dateutils_series_through_the_horizon(rule_text: str) -> None:
    """Every occurrence up to the end of the last searched year is the library's own."""
    start = datetime(2026, 12, 5, 10, 0)
    last_year = start.year + 3
    end = datetime(last_year + 1, 1, 1)
    rule = rrulestr(rule_text, dtstart=start)
    assert isinstance(rule, rrule)
    bounded = [when for when in scheduling._walk_until(last_year)(rule) if when < end]
    assert bounded == list(rule.between(start, end, inc=True))
    assert bounded


@pytest.mark.parametrize(
    "rule_text",
    [
        "FREQ=MINUTELY;INTERVAL=5;BYMONTH=2;BYMONTHDAY=30",
        "FREQ=SECONDLY;INTERVAL=300;BYMONTH=4;BYMONTHDAY=31",
        "FREQ=HOURLY;BYYEARDAY=366;BYMONTH=1",
        "FREQ=DAILY;BYMONTH=6;BYMONTHDAY=31",
        "FREQ=WEEKLY;BYDAY=MO;BYSETPOS=2",
        "FREQ=MONTHLY;BYDAY=MO;BYSETPOS=6",
        "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",
    ],
)
def test_a_rule_no_date_satisfies_is_refused_in_milliseconds(rule_text: str) -> None:
    """Each of these walked to year 9999 — from a third of a second (yearly) to over 45
    seconds (minutely). The bound is a fraction of a second at every frequency."""
    validate_recurrence(rule_text, timezone_name=ZONE, now=NOW)
    started = time.perf_counter()
    with pytest.raises(InvalidRecurrenceError, match=f"next {HORIZON_YEARS} years"):
        next_occurrence(rule_text, timezone_name=ZONE, after=NOW, anchor=NOW)
    assert time.perf_counter() - started < 1.0


def test_a_rule_dateutil_finds_empty_only_mid_walk_is_a_refusal() -> None:
    """A one-day interval with a `BYHOUR` the series never reaches raised `ValueError` from
    inside the walk, which escaped the route as a `500`."""
    with pytest.raises(InvalidRecurrenceError, match="produces no occurrence"):
        next_occurrence(
            "FREQ=MINUTELY;INTERVAL=1440;BYHOUR=3", timezone_name=ZONE, after=NOW, anchor=NOW
        )


def test_a_leap_day_across_a_century_year_is_still_found() -> None:
    """The widest gap a rule people write has: 2096 to 2104, 2100 being no leap year."""
    after = datetime(2096, 3, 1, tzinfo=UTC)
    found = next_occurrence(
        "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29", timezone_name=ZONE, after=after, anchor=NOW
    )
    assert found is not None and found.date().isoformat() == "2104-02-29"


def test_a_series_that_ended_is_none_not_a_refusal() -> None:
    """`COUNT` spent, `UNTIL` passed, or a deadline before the horizon: the series is over."""
    later = datetime(2027, 1, 1, tzinfo=UTC)
    assert (
        next_occurrence("FREQ=DAILY;COUNT=3", timezone_name=ZONE, after=later, anchor=NOW) is None
    )
    assert (
        next_occurrence(
            "FREQ=DAILY;UNTIL=20261210T000000", timezone_name=ZONE, after=later, anchor=NOW
        )
        is None
    )
    assert (
        next_occurrence(
            "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",
            timezone_name=ZONE,
            after=NOW,
            anchor=NOW,
            deadline=datetime(2027, 6, 1, tzinfo=UTC),
        )
        is None
    )


def test_an_until_beyond_the_horizon_does_not_end_an_empty_walk() -> None:
    """`UNTIL` in 2090 with nothing before it is a rule with no near occurrence, not a
    finished one."""
    with pytest.raises(InvalidRecurrenceError, match="next 8 years"):
        next_occurrence(
            "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30;UNTIL=20900101T000000",
            timezone_name=ZONE,
            after=NOW,
            anchor=NOW,
        )


def test_an_over_long_rule_is_refused_by_its_length() -> None:
    long_rule = "FREQ=DAILY;BYHOUR=9;BYMINUTE=" + ",".join(["0"] * 300)
    assert len(long_rule) > MAX_RULE_CHARACTERS
    with pytest.raises(InvalidRecurrenceError, match="at most 512 characters"):
        validate_recurrence(long_rule, timezone_name=ZONE, now=NOW)
    with pytest.raises(InvalidRecurrenceError, match="at most 512 characters"):
        next_occurrence(long_rule, timezone_name=ZONE, after=NOW, anchor=NOW)
