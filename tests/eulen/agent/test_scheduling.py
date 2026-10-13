"""§14.2's scheduler semantics: minimum interval, DST gap rejection, DST overlap
resolving to the earlier instant (§29.2's non-optional scheduler-semantics test)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from eulen.agent.scheduling import (
    IntervalTooShortError,
    InvalidRecurrenceError,
    InvalidTimezoneError,
    is_finite,
    next_occurrence,
    normalize_deadline,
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

    first = next_occurrence(rule, timezone_name=NEW_YORK, after=after, anchor=after)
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

    occurrence = next_occurrence(rule, timezone_name=NEW_YORK, after=after, anchor=after)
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
        anchor=after,
        deadline=deadline,
    )
    assert occurrence is None


def test_an_occurrence_is_on_the_clock_face_the_rule_names_not_the_creation_second() -> None:
    """The regression: a rule without `BYSECOND` reads its second from `DTSTART` (RFC 5545),
    and `DTSTART` was the moment of each lookup — so "daily at 09:00" fired at 09:00:11 for
    a task created at hh:mm:11, and at a new second after every advance."""
    created = datetime(2026, 9, 24, 20, 24, 11, 123456, tzinfo=UTC)

    occurrence = next_occurrence(
        "FREQ=DAILY;BYHOUR=9;BYMINUTE=0", timezone_name="UTC", after=created, anchor=created
    )

    assert occurrence == datetime(2026, 9, 25, 9, 0, tzinfo=UTC)


def test_a_series_does_not_drift_with_the_moment_it_is_advanced_at() -> None:
    """Every lookup walks one series from the task's fixed anchor, so an hourly rule
    advanced a few seconds late still lands on the hour it was anchored to."""
    created = datetime(2026, 9, 24, 10, 17, 0, tzinfo=UTC)
    late = datetime(2026, 9, 24, 12, 17, 4, tzinfo=UTC)

    occurrence = next_occurrence("FREQ=HOURLY", timezone_name="UTC", after=late, anchor=created)

    assert occurrence == datetime(2026, 9, 24, 13, 17, tzinfo=UTC)


def test_count_is_counted_from_the_anchor_so_a_finite_rule_ends() -> None:
    """The regression: re-anchoring at every advance restarted `COUNT`, so a rule asking
    for three occurrences produced one forever."""
    created = datetime(2026, 9, 24, 8, 0, tzinfo=UTC)
    rule = "FREQ=DAILY;BYHOUR=9;BYMINUTE=0;COUNT=3"
    seen: list[datetime] = []
    after = created
    while occurrence := next_occurrence(rule, timezone_name="UTC", after=after, anchor=created):
        seen.append(occurrence)
        after = occurrence + timedelta(seconds=5)
        assert len(seen) <= 3

    assert seen == [datetime(2026, 9, day, 9, 0, tzinfo=UTC) for day in (24, 25, 26)]


def test_a_reschedule_across_the_fall_back_never_returns_an_instant_already_past() -> None:
    """The regression: `xafter` walks naive local time, and on a fall-back day a candidate can
    resolve to an absolute instant at or before `after`. Returning it re-opens an occurrence
    that already exists — `task_runs`' unique `(task_id, scheduled_instant)` rejects it — so a
    task's closing bookkeeping failed and the schedule stalled permanently on the one day of
    the year the offset moves (founder, 2026-10-13)."""
    anchor = datetime(2026, 10, 31, 0, 0, tzinfo=UTC)

    for after in (
        datetime(2026, 11, 1, 6, 1, tzinfo=UTC),
        datetime(2026, 11, 1, 5, 30, tzinfo=UTC),
    ):
        for rule in ("FREQ=MINUTELY;INTERVAL=5", "FREQ=DAILY;BYHOUR=1;BYMINUTE=30"):
            occurrence = next_occurrence(rule, timezone_name=NEW_YORK, after=after, anchor=anchor)
            assert occurrence is not None
            assert occurrence > after


def test_a_naive_deadline_is_read_as_wall_clock_time_in_the_tasks_timezone() -> None:
    """A one-shot deadline typed as wall-clock time means that time *where the student is*,
    never UTC — the same rule §14.2 gives the recurrence, arriving through the deadline."""
    amman = normalize_deadline(datetime(2026, 1, 1, 9, 0), timezone_name="Asia/Amman")

    assert amman == datetime(2026, 1, 1, 6, 0, tzinfo=UTC)


def test_an_aware_deadline_is_taken_as_the_instant_it_names() -> None:
    aware = datetime(2026, 1, 1, 9, 0, tzinfo=ZoneInfo("Asia/Amman"))

    assert normalize_deadline(aware, timezone_name="UTC") == datetime(2026, 1, 1, 6, 0, tzinfo=UTC)


def test_a_schedule_is_finite_when_it_is_one_shot_or_bounded() -> None:
    assert is_finite(None) is True
    assert is_finite("FREQ=DAILY;COUNT=3") is True
    assert is_finite("FREQ=DAILY;UNTIL=20260101T000000Z") is True
    assert is_finite("FREQ=DAILY;BYHOUR=9;BYMINUTE=0") is False
