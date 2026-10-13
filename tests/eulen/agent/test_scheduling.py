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


# ------------------------------------------------- strictly increasing across a fall-back ---

LORD_HOWE = "Australia/Lord_Howe"
"""A zone whose DST shift is thirty minutes, not an hour — its repeated and skipped spans are
half the length every other zone's are, and a walk that only survives whole hours would not
survive it."""

FALL_BACK_ZONES = (
    (NEW_YORK, datetime(2026, 11, 1, 5, 0, tzinfo=UTC)),
    ("Europe/London", datetime(2026, 10, 25, 0, 0, tzinfo=UTC)),
    ("Australia/Sydney", datetime(2026, 4, 4, 15, 0, tzinfo=UTC)),
    (LORD_HOWE, datetime(2026, 4, 4, 14, 0, tzinfo=UTC)),
    ("America/Santiago", datetime(2026, 4, 5, 2, 0, tzinfo=UTC)),
)
"""`(zone, an instant shortly before its autumn clock change)`."""


def test_a_late_advance_in_the_repeated_hour_never_returns_the_occurrence_it_advanced_from() -> (
    None
):
    """The audit's F4, as it was demonstrated: a daily 01:30 job due at 05:30Z (01:30 EDT)
    that finishes at 06:10Z (01:10 EST, the repeated hour's second pass) asked for "the next
    one" and was handed 05:30Z again — the instant it had just run, which `task_runs`
    refuses as a duplicate and which left the task with no next occurrence."""
    anchor = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    rule = "FREQ=DAILY;BYHOUR=1;BYMINUTE=30"
    occurred = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    finished = datetime(2026, 11, 1, 6, 10, tzinfo=UTC)

    following = next_occurrence(rule, timezone_name=NEW_YORK, after=finished, anchor=anchor)

    assert following is not None
    assert following > finished
    assert following != occurred
    # The next real 01:30 is the following night's, in EST.
    assert following == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)


def test_a_sub_hour_rule_advanced_in_the_repeated_hour_is_not_sent_back_into_the_first_pass() -> (
    None
):
    """A five-minute rule whose job finishes at 06:01Z used to be answered with 05:05Z — fifty-six
    minutes in the past, and an instant that already has a run."""
    anchor = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    after = datetime(2026, 11, 1, 6, 1, tzinfo=UTC)

    following = next_occurrence(
        "FREQ=MINUTELY;INTERVAL=5", timezone_name=NEW_YORK, after=after, anchor=anchor
    )

    assert following is not None
    assert following > after
    # 02:00 EST is the first reading after the repeated hour that was not already lived.
    assert following == datetime(2026, 11, 1, 7, 0, tzinfo=UTC)


@pytest.mark.parametrize(("zone_name", "around"), FALL_BACK_ZONES)
@pytest.mark.parametrize(
    ("rule", "span_hours"),
    [
        ("FREQ=MINUTELY;INTERVAL=5", 4),
        ("FREQ=MINUTELY;INTERVAL=15", 4),
        ("FREQ=HOURLY;BYMINUTE=30", 8),
        ("FREQ=DAILY;BYHOUR=1,2;BYMINUTE=15,45", 30),
    ],
)
@pytest.mark.parametrize("lateness_minutes", [0, 7, 29, 31, 61, 125])
def test_a_series_advanced_late_across_a_fall_back_is_strictly_increasing_and_never_repeats(
    zone_name: str, around: datetime, rule: str, span_hours: int, lateness_minutes: int
) -> None:
    """Walk a rule through its zone's autumn change the way the dispatcher does — each
    occurrence's job finishes `lateness_minutes` after it was due, and the next is asked for
    after `max(finished, occurred)` — and require what `task_runs`' unique constraint requires:
    every instant later than the last, none twice."""
    anchor = around - timedelta(days=2)
    occurrence = next_occurrence(
        rule, timezone_name=zone_name, after=around - timedelta(hours=3), anchor=anchor
    )
    seen: list[datetime] = []
    horizon = around + timedelta(hours=span_hours)
    while occurrence is not None and occurrence < horizon:
        assert not seen or occurrence > seen[-1]
        seen.append(occurrence)
        finished = occurrence + timedelta(minutes=lateness_minutes)
        occurrence = next_occurrence(
            rule, timezone_name=zone_name, after=max(finished, occurrence), anchor=anchor
        )
        if occurrence is not None:
            assert occurrence > max(finished, seen[-1])

    assert len(seen) == len(set(seen))
    assert len(seen) >= 2


def test_a_deadline_still_bounds_a_series_that_skipped_the_repeated_hour() -> None:
    anchor = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    deadline = datetime(2026, 11, 1, 5, 40, tzinfo=UTC)
    after = datetime(2026, 11, 1, 5, 36, tzinfo=UTC)

    following = next_occurrence(
        "FREQ=MINUTELY;INTERVAL=5",
        timezone_name=NEW_YORK,
        after=after,
        anchor=anchor,
        deadline=deadline,
    )

    assert following == datetime(2026, 11, 1, 5, 40, tzinfo=UTC)
    assert (
        next_occurrence(
            "FREQ=MINUTELY;INTERVAL=5",
            timezone_name=NEW_YORK,
            after=following,
            anchor=anchor,
            deadline=deadline,
        )
        is None
    )


def test_the_lord_howe_half_hour_gap_is_skipped_and_its_overlap_takes_the_earlier_instant() -> None:
    """Spring (2026-10-04 02:00 → 02:30) loses half an hour; autumn (2026-04-05 02:00 → 01:30)
    repeats one. The rules of §14.2 hold at thirty minutes as at sixty."""
    zone = ZoneInfo(LORD_HOWE)
    anchor = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

    gap = next_occurrence(
        "FREQ=DAILY;BYHOUR=2;BYMINUTE=15",
        timezone_name=LORD_HOWE,
        after=datetime(2026, 10, 3, 12, 0, tzinfo=UTC),
        anchor=datetime(2026, 9, 1, 12, 0, tzinfo=UTC),
    )
    assert gap is not None
    assert gap.astimezone(zone).date().isoformat() == "2026-10-05"

    overlap = next_occurrence(
        "FREQ=DAILY;BYHOUR=1;BYMINUTE=45",
        timezone_name=LORD_HOWE,
        after=datetime(2026, 4, 4, 12, 0, tzinfo=UTC),
        anchor=anchor,
    )
    assert overlap is not None
    local = overlap.astimezone(zone)
    assert local.date().isoformat() == "2026-04-05"
    assert local.utcoffset() == timedelta(hours=11)  # LHDT, the first pass
