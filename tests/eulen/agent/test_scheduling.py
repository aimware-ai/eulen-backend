"""§14.2's scheduler semantics: minimum interval, DST gap rejection, DST overlap
resolving to the earlier instant (§29.2's non-optional scheduler-semantics test)."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from eulen.agent.scheduling import (
    IntervalTooShortError,
    InvalidRecurrenceError,
    InvalidTimezoneError,
    next_occurrence,
    resolve_zone,
    validate_recurrence,
)

NEW_YORK = "America/New_York"


def test_an_unknown_timezone_is_refused() -> None:
    with pytest.raises(InvalidTimezoneError):
        resolve_zone("Not/ARealZone")


def test_a_daily_rule_is_well_spaced() -> None:
    validate_recurrence(
        "FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0", timezone_name="UTC", now=datetime.now(UTC)
    )


def test_a_sub_five_minute_rule_is_rejected() -> None:
    with pytest.raises(IntervalTooShortError):
        validate_recurrence("FREQ=MINUTELY;INTERVAL=1", timezone_name="UTC", now=datetime.now(UTC))


def test_an_unparsable_rule_is_rejected() -> None:
    with pytest.raises(InvalidRecurrenceError):
        validate_recurrence("not a real rrule", timezone_name="UTC", now=datetime.now(UTC))


def test_a_dst_spring_forward_gap_is_skipped_not_misfired() -> None:
    """2026-03-08, America/New_York: clocks jump from 02:00 to 03:00. A daily 02:30
    rule has no such instant on that date, and the rule must skip straight to the next
    real occurrence rather than silently landing on a nearby, wrong wall-clock time
    (§14.2: "DST gaps rejected... otherwise silent, once-a-year misfires")."""
    zone = ZoneInfo(NEW_YORK)
    after = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)
    rule = "FREQ=DAILY;BYHOUR=2;BYMINUTE=30;BYSECOND=0"

    first = next_occurrence(rule, timezone_name=NEW_YORK, after=after)
    assert first is not None
    local = first.astimezone(zone)
    # The gap day (March 8) never produces an occurrence; the next real one is March 9.
    assert local.date().isoformat() == "2026-03-09"
    assert local.hour == 2
    assert local.minute == 30


def test_a_dst_fall_back_overlap_resolves_to_the_earlier_instant() -> None:
    """2026-11-01, America/New_York: 01:30 occurs twice (once at UTC-4, once at
    UTC-5). §14.2 requires the earlier of the two."""
    zone = ZoneInfo(NEW_YORK)
    after = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
    rule = "FREQ=DAILY;BYHOUR=1;BYMINUTE=30;BYSECOND=0"

    occurrence = next_occurrence(rule, timezone_name=NEW_YORK, after=after)
    assert occurrence is not None
    # The earlier (EDT, UTC-4) occurrence, not the later (EST, UTC-5) one.
    assert occurrence == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    offset = occurrence.astimezone(zone).utcoffset()
    assert offset is not None
    assert offset.total_seconds() == -4 * 3600


def test_a_deadline_bounds_recurrence() -> None:
    """A recurring rule stops producing occurrences once the deadline has passed —
    what makes a deadline-prep task's own cadence self-terminating."""
    deadline = datetime(2026, 1, 3, 0, 0, tzinfo=UTC)
    after = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
    occurrence = next_occurrence(
        "FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0",
        timezone_name="UTC",
        after=after,
        deadline=deadline,
    )
    assert occurrence is None
