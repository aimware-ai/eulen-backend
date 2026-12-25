"""§14.2's scheduler semantics: minimum interval, DST gap rejection, DST overlap
resolving to the earlier instant (§29.2's non-optional scheduler-semantics test)."""

from __future__ import annotations

import random
import zoneinfo
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from dateutil.rrule import rrulestr

from eulen.agent import scheduling
from eulen.agent.scheduling import (
    IntervalTooShortError,
    InvalidRecurrenceError,
    InvalidTimezoneError,
    NonexistentLocalTimeError,
    NoOccurrenceError,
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


@pytest.mark.parametrize("frequency", ["DAILY", "WEEKLY", "MONTHLY", "YEARLY"])
def test_a_later_dense_occurrence_cannot_hide_behind_a_safe_prefix(frequency: str) -> None:
    with pytest.raises(InvalidRecurrenceError):
        validate_recurrence(
            f"FREQ={frequency};BYMINUTE=0,10,20,30,31",
            timezone_name="UTC",
            now=datetime(2026, 10, 14, 10, 55, tzinfo=UTC),
        )


def test_a_time_grid_with_calendar_filters_remains_provably_safe() -> None:
    validate_recurrence(
        "FREQ=MONTHLY;BYDAY=MO,TU;BYHOUR=9,10;BYMINUTE=0,10,30;BYSETPOS=1,-1",
        timezone_name="UTC",
        now=datetime(2026, 10, 14, tzinfo=UTC),
    )


def test_a_seven_minute_lattice_is_safe_in_utc_but_not_proven_across_new_york_dst() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    validate_recurrence("FREQ=MINUTELY;INTERVAL=7", timezone_name="UTC", now=now)
    with pytest.raises(InvalidRecurrenceError):
        validate_recurrence("FREQ=MINUTELY;INTERVAL=7", timezone_name=NEW_YORK, now=now)


def test_five_minute_rules_remain_safe_across_whole_and_half_hour_dst() -> None:
    for zone in (NEW_YORK, "Australia/Lord_Howe"):
        validate_recurrence(
            "FREQ=MINUTELY;INTERVAL=5", timezone_name=zone, now=datetime(2026, 1, 1, tzinfo=UTC)
        )


@pytest.mark.parametrize(
    "rule",
    [
        "FREQ=MINUTELY;INTERVAL=5;COUNT=100000000",
        "FREQ=DAILY;BYSECOND=60",
        "FREQ=YEARLY;BYSECOND=0,1;BYSETPOS=1",
        "RRULE:FREQ=DAILY\nRDATE:20261015T000000",
    ],
)
def test_unproven_or_unbounded_rules_are_refused_without_walking_them(rule: str) -> None:
    with pytest.raises(InvalidRecurrenceError):
        validate_recurrence(rule, timezone_name="UTC", now=datetime(2026, 10, 14, tzinfo=UTC))


@pytest.mark.parametrize("name", ["../UTC", "/UTC", "C:/secret", "UTC\0", "UTC\\bad", "utc"])
def test_timezone_keys_cannot_escape_the_declared_package(name: str) -> None:
    with pytest.raises(InvalidTimezoneError):
        resolve_zone(name)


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


# ----------------------------------------------------------- the cost of a lookup ---

LATTICE_RULES = (
    "FREQ=MINUTELY;INTERVAL=5",
    "FREQ=MINUTELY;INTERVAL=7;BYHOUR=9,10,11",
    "FREQ=MINUTELY;INTERVAL=15;BYMINUTE=0,15,30,45;BYHOUR=8,20",
    "FREQ=MINUTELY;INTERVAL=20;BYDAY=MO,TU,WE,TH,FR",
    "FREQ=HOURLY",
    "FREQ=HOURLY;INTERVAL=3",
    "FREQ=HOURLY;INTERVAL=2;BYDAY=MO,WE",
    "FREQ=HOURLY;INTERVAL=5;BYMINUTE=10,40",
    "FREQ=MINUTELY;INTERVAL=5;UNTIL=20271231T000000",
)
LATTICE_ZONES = (NEW_YORK, "Europe/Amsterdam", "Australia/Lord_Howe", "Asia/Amman", "UTC")


def _from_the_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lookup as it was: the walk starts at the task's anchor, wherever `after` is."""
    monkeypatch.setattr(scheduling, "_walk_start", lambda text, anchor, local_after: anchor)


def _outcome(rule: str, zone: str, anchor: datetime, after: datetime) -> datetime | str | None:
    try:
        return next_occurrence(rule, timezone_name=zone, after=after, anchor=anchor)
    except InvalidRecurrenceError:
        return "refused"


def _watch_walks(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """Record the `DTSTART` every rule is built with, and build it as usual."""
    started: list[datetime] = []
    real = rrulestr

    def watching(text: str, *, dtstart: datetime) -> object:
        started.append(dtstart)
        return real(text, dtstart=dtstart)

    monkeypatch.setattr(scheduling, "rrulestr", watching)
    return started


def test_starting_the_walk_near_the_lookup_gives_the_series_walking_from_the_anchor_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The optimisation's whole claim, checked: for minutely and hourly rules -- with their
    BY* filters, in zones with DST gaps and overlaps -- the occurrence found by starting the
    walk at the last lattice point is the one found by walking every occurrence since the
    anchor. Seeded, so a failure names the case that reproduces it."""
    generator = random.Random(14_002)
    cases: list[tuple[str, str, datetime, datetime]] = []
    for _ in range(90):
        rule = generator.choice(LATTICE_RULES)
        zone = generator.choice(LATTICE_ZONES)
        anchor = datetime(2025, 1, 1, tzinfo=UTC) + timedelta(
            minutes=generator.randrange(0, 60 * 24 * 400)
        )
        after = anchor + timedelta(minutes=generator.randrange(0, 60 * 24 * 120))
        cases.append((rule, zone, anchor, after))
    # And the instants the lattice meets a transition head on.
    for zone, day in (
        (NEW_YORK, (2026, 3, 8)),
        (NEW_YORK, (2026, 11, 1)),
        (LORD_HOWE, (2026, 4, 5)),
    ):
        for rule in LATTICE_RULES[:3] + LATTICE_RULES[4:7]:
            base = datetime(*day, 3, 0, tzinfo=UTC)
            for offset in range(-180, 181, 37):
                anchor = datetime(2026, 1, 5, 9, 45, tzinfo=UTC)
                cases.append((rule, zone, anchor, base + timedelta(minutes=offset)))

    fast = [_outcome(*case) for case in cases]
    _from_the_anchor(monkeypatch)
    reference = [_outcome(*case) for case in cases]

    mismatches = [
        (case, got, want)
        for case, got, want in zip(cases, fast, reference, strict=True)
        if got != want
    ]
    assert mismatches == []
    # Not vacuous: most cases are rules that have occurrences to find. (A BY* filter that no
    # lattice point can meet is refused by `dateutil` from the anchor and from a shifted start
    # alike; the two agree on that too, and the mismatch check above covers it.)
    assert sum(1 for outcome in fast if outcome != "refused") > len(cases) * 0.6


@pytest.mark.parametrize("rule", ["FREQ=MINUTELY;INTERVAL=5", "RRULE:FREQ=MINUTELY;INTERVAL=5"])
def test_a_dense_rule_a_year_old_walks_the_occurrences_near_now_not_every_one_since(
    monkeypatch: pytest.MonkeyPatch,
    rule: str,
) -> None:
    """The cost the audit named: a five-minute task a year old walked ~105,000 occurrences to
    find the next one, on every advance. The walk now starts within two intervals of the
    lookup, whatever the task's age."""
    started = _watch_walks(monkeypatch)
    anchor = datetime(2024, 1, 1, 9, 0, tzinfo=UTC)
    after = datetime(2026, 10, 13, 15, 3, tzinfo=UTC)

    found = next_occurrence(rule, timezone_name="UTC", after=after, anchor=anchor)

    assert found == datetime(2026, 10, 13, 15, 5, tzinfo=UTC)
    [walk_from] = started
    assert timedelta(0) <= after.replace(tzinfo=None) - walk_from <= timedelta(minutes=10)


@pytest.mark.parametrize(
    "rule",
    (
        "FREQ=MINUTELY;INTERVAL=5;COUNT=40",
        "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        "FREQ=WEEKLY;BYDAY=TU",
        "FREQ=MONTHLY;BYMONTHDAY=31",
    ),
)
def test_a_rule_whose_series_depends_on_where_it_starts_is_still_walked_from_its_anchor(
    rule: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """COUNT counts from the anchor, and a daily, weekly or monthly rule takes its defaults from
    the anchor's weekday or day of month, so none of them may be started elsewhere."""
    started = _watch_walks(monkeypatch)
    anchor = datetime(2025, 1, 6, 9, 0, tzinfo=UTC)
    after = datetime(2025, 1, 7, 10, 0, tzinfo=UTC)

    next_occurrence(rule, timezone_name="UTC", after=after, anchor=anchor)

    assert started == [anchor.replace(tzinfo=None)]


# ------------------------------------------------------------------ the zone database ---


def test_every_zone_resolves_from_the_declared_tz_database_when_the_host_has_none() -> None:
    """The audit's finding: scheduling depended on the operating system's zone files, so an
    image without them could resolve no zone. `tzdata` is a declared dependency; with the
    host's search path emptied, the zones a task can name still resolve and keep their DST
    rules."""
    zoneinfo.reset_tzpath(to=[])
    ZoneInfo.clear_cache()
    resolve_zone.cache_clear()
    try:
        zone = resolve_zone(NEW_YORK)
        assert zone.key == NEW_YORK
        assert datetime(2026, 7, 1, 12, tzinfo=zone).utcoffset() == timedelta(hours=-4)
        assert datetime(2026, 1, 1, 12, tzinfo=zone).utcoffset() == timedelta(hours=-5)
        assert resolve_zone("Asia/Amman").key == "Asia/Amman"
        with pytest.raises(InvalidTimezoneError):
            resolve_zone("Not/ARealZone")
    finally:
        zoneinfo.reset_tzpath()
        ZoneInfo.clear_cache()


# ---------------------------------------------------------------- the interval proof's edges ---


@pytest.mark.parametrize(
    ("rule", "safe"),
    [
        ("FREQ=SECONDLY;INTERVAL=600", True),
        ("FREQ=SECONDLY;INTERVAL=30", False),
        ("FREQ=HOURLY;BYMINUTE=0,30", True),
        ("FREQ=HOURLY;BYMINUTE=0,2", False),
    ],
)
def test_secondly_and_hourly_grids_are_proven_like_every_other(rule: str, safe: bool) -> None:
    def validate() -> None:
        validate_recurrence(rule, timezone_name="UTC", now=datetime(2026, 10, 14, tzinfo=UTC))

    if safe:
        validate()
    else:
        with pytest.raises(InvalidRecurrenceError, match="five minutes apart"):
            validate()


@pytest.mark.parametrize(
    "rule",
    [
        "FREQ=DAILY;BYHOUR=24",
        "FREQ=DAILY;BYHOUR=-1",
        "FREQ=DAILY;BYMINUTE=60",
        "FREQ=DAILY;BYMINUTE=-5",
        "FREQ=DAILY;BYSECOND=-1",
    ],
)
def test_a_clock_time_outside_the_day_is_refused_before_it_is_proven(rule: str) -> None:
    """The parser refuses it, so the interval proof only ever reads real clock times."""
    with pytest.raises(InvalidRecurrenceError, match="could not be parsed"):
        validate_recurrence(rule, timezone_name="UTC", now=datetime(2026, 10, 14, tzinfo=UTC))


def test_a_set_of_dates_rather_than_a_rule_is_refused() -> None:
    with pytest.raises(InvalidRecurrenceError, match="single recurrence rule"):
        validate_recurrence(
            "RDATE:20261015T000000", timezone_name="UTC", now=datetime(2026, 10, 14, tzinfo=UTC)
        )


def test_a_zone_whose_transitions_cannot_be_enumerated_in_bound_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rule is proven against every remaining offset change; a zone with more of them than
    the bound allows is refused rather than treated as safe in the years not inspected."""
    monkeypatch.setattr(scheduling, "MAX_TRANSITIONS", 3)
    scheduling._offset_quantum.cache_clear()
    try:
        with pytest.raises(InvalidRecurrenceError, match="simpler recurrence"):
            validate_recurrence(
                "FREQ=DAILY;BYHOUR=9",
                timezone_name=NEW_YORK,
                now=datetime(2026, 10, 14, tzinfo=UTC),
            )
    finally:
        scheduling._offset_quantum.cache_clear()


def test_a_lookup_within_one_interval_of_the_anchor_walks_from_the_anchor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = _watch_walks(monkeypatch)
    anchor = datetime(2026, 10, 14, 9, 0, tzinfo=UTC)

    found = next_occurrence(
        "FREQ=MINUTELY;INTERVAL=5",
        timezone_name="UTC",
        after=anchor + timedelta(minutes=3),
        anchor=anchor,
    )

    assert found == anchor + timedelta(minutes=5)
    assert started == [anchor.replace(tzinfo=None)]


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


@pytest.mark.parametrize(
    ("zone", "local"),
    [
        (NEW_YORK, datetime(2027, 3, 14, 2, 0)),
        (NEW_YORK, datetime(2027, 3, 14, 2, 30)),
        (NEW_YORK, datetime(2027, 3, 14, 2, 59, 59)),
        ("Europe/Berlin", datetime(2027, 3, 28, 2, 30)),
        ("Australia/Lord_Howe", datetime(2027, 10, 3, 2, 15)),
        # Not a clock change but a skipped calendar day: every time on it is a gap.
        ("Pacific/Apia", datetime(2011, 12, 30, 12, 0)),
    ],
)
def test_a_naive_deadline_in_a_spring_forward_gap_is_refused_not_moved(
    zone: str, local: datetime
) -> None:
    """§14.2: DST gaps are rejected. `fold=0` alone maps the missing 02:30 through the offset
    that has just ended and stores 03:30 -- a deadline the student never named."""
    with pytest.raises(NonexistentLocalTimeError) as refused:
        normalize_deadline(local, timezone_name=zone)

    assert refused.value.local == local
    assert refused.value.timezone_name == zone
    assert zone in str(refused.value)
    assert f"{local:%Y-%m-%d %H:%M}" in str(refused.value)


@pytest.mark.parametrize(
    ("local", "expected"),
    [
        (datetime(2027, 3, 14, 1, 59), datetime(2027, 3, 14, 6, 59, tzinfo=UTC)),
        (datetime(2027, 3, 14, 3, 0), datetime(2027, 3, 14, 7, 0, tzinfo=UTC)),
        (datetime(2027, 3, 14, 3, 30), datetime(2027, 3, 14, 7, 30, tzinfo=UTC)),
        # Fall-back: 01:30 happens twice, and the earlier instant (EDT) is the one named.
        (datetime(2027, 11, 7, 1, 30), datetime(2027, 11, 7, 5, 30, tzinfo=UTC)),
        (datetime(2027, 11, 7, 0, 59), datetime(2027, 11, 7, 4, 59, tzinfo=UTC)),
        (datetime(2027, 11, 7, 2, 0), datetime(2027, 11, 7, 7, 0, tzinfo=UTC)),
    ],
)
def test_a_naive_deadline_beside_a_clock_change_keeps_its_meaning(
    local: datetime, expected: datetime
) -> None:
    assert normalize_deadline(local, timezone_name=NEW_YORK) == expected


def test_an_aware_deadline_on_a_gap_reading_is_still_the_instant_it_names() -> None:
    """An explicit offset names an instant outright; there is no wall-clock reading to
    disambiguate, so the gap rule applies to naive deadlines alone."""
    aware = datetime(2027, 3, 14, 2, 30, tzinfo=timezone(timedelta(hours=-5)))

    assert normalize_deadline(aware, timezone_name=NEW_YORK) == datetime(
        2027, 3, 14, 7, 30, tzinfo=UTC
    )


@pytest.mark.parametrize(
    "deadline",
    [
        datetime(1, 1, 1),
        datetime(1, 1, 3, tzinfo=UTC),
        datetime(9999, 12, 31, 23),
        datetime(9999, 12, 31, 23, tzinfo=timezone(timedelta(hours=-10))),
    ],
)
def test_a_deadline_at_an_end_of_the_calendar_is_refused(deadline: datetime) -> None:
    """Converting it to another zone, or counting back to when its preparation starts, raised
    `OverflowError`, which no caller expects."""
    with pytest.raises(NoOccurrenceError):
        normalize_deadline(deadline, timezone_name=NEW_YORK)


@pytest.mark.parametrize(
    "rule",
    [
        "FREQ=HOURLY;INTERVAL=999999999999",
        "FREQ=MINUTELY;INTERVAL=" + "9" * 25,
        "FREQ=YEARLY;BYEASTER=99999",
    ],
)
def test_a_rule_reaching_past_the_calendar_is_refused(rule: str) -> None:
    """The library answers these with an `OverflowError` and an `IndexError`."""
    now = datetime(2026, 10, 14, tzinfo=UTC)
    with pytest.raises(InvalidRecurrenceError):
        next_occurrence(rule, timezone_name="UTC", after=now, anchor=now)


def test_a_schedule_is_finite_when_it_is_one_shot_or_bounded() -> None:
    deadline = datetime(2027, 1, 1, tzinfo=UTC)
    assert is_finite(None, deadline_at=deadline) is True
    assert is_finite("FREQ=DAILY;COUNT=3", deadline_at=None) is True
    assert is_finite("RRULE:COUNT=3;FREQ=DAILY", deadline_at=None) is True
    assert is_finite("FREQ=DAILY;UNTIL=20260101T000000Z", deadline_at=None) is True
    # A recurrence bounded by the task's own deadline ends too, so a dormant tick must not
    # consume it.
    assert is_finite("FREQ=DAILY;BYHOUR=9;BYMINUTE=0", deadline_at=deadline) is True
    assert is_finite("FREQ=DAILY;BYHOUR=9;BYMINUTE=0", deadline_at=None) is False
    assert is_finite("FREQ=DAILY;X-COUNT=3", deadline_at=None) is False
