"""§14.2's scheduler semantics: RFC 3339 UTC storage, an explicit required timezone,
DST gap rejection, DST-overlap resolution to the earlier instant, and the minimum
recurring interval (§14.2, §32.8, §32.26).

Each rule below closes a real bug class the architecture names as carried in
deliberately from a prior implementation's own scheduler:

- **Minimum recurring interval: 5 minutes** — a floor against a runaway schedule
  becoming a self-inflicted denial of service.
- **RFC-3339 UTC, explicit required timezone, never inferred** — an inferred timezone
  silently misfires for a travelling student.
- **DST gaps rejected; overlaps resolve to the earlier instant** — both are otherwise
  silent, once-a-year misfires.

**RRULE parsing is `python-dateutil`'s, not hand-rolled** — RFC 5545's `BYDAY`/
`BYMONTHDAY`/`COUNT`/`UNTIL` interaction is exactly the correctness-critical parsing
logic §21's core-component discipline says to adopt rather than reimplement.

**Occurrences are generated in local naive time, then individually validated against
the timezone.** `dateutil.rrule` has no timezone-aware occurrence semantics of its own,
so each candidate is checked by round-tripping it through UTC and back: a local time
that does not survive that round trip does not exist (a DST gap) and is skipped. An
ambiguous local time (a DST fall-back overlap) is resolved to the earlier of its two
possible instants by construction — `fold=0`, which this module never overrides, is
PEP 495's "the first, earlier occurrence" by definition.
"""

from __future__ import annotations

import datetime as datetime_module
import math
import re
from collections.abc import Callable, Iterator
from datetime import MAXYEAR, MINYEAR, UTC, datetime, timedelta
from functools import lru_cache
from importlib.resources import files
from types import FunctionType, SimpleNamespace
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import whenever
from dateutil.rrule import rrule, rrulestr

MINIMUM_RECURRING_INTERVAL: Final = timedelta(minutes=5)
"""§14.2's floor. [DECIDED]"""

MAX_COUNT: Final = 4096
MAX_TRANSITIONS: Final = 20_000

MAX_RULE_CHARACTERS: Final = 512
"""The longest recurrence rule accepted.

A rule a student means — "weekdays at 09:30", "the last Friday of each month" — is a few
dozen characters; every `BYMINUTE` value of an hour listed out is under 200. Each `BY*` list
multiplies the candidates `dateutil` builds per period, so the text is bounded rather than
every list inside it."""

HORIZON_YEARS: Final = 8
"""How many calendar years past a lookup the next occurrence is searched for.

**Why there is a horizon at all.** `dateutil` checks `UNTIL` only on a candidate it is about
to yield, and stops otherwise only past year 9999, so a rule no date satisfies
(`FREQ=MINUTELY;INTERVAL=5;BYMONTH=2;BYMONTHDAY=30`) walked every day to that year — over 45
seconds on the request that created it. With the walk ending after this many years, the
same rule is refused in milliseconds.

**Why eight.** The longest gap between occurrences of a rule a person plausibly writes is a
leap day's, and around a century year that is not a leap year it is eight years (29 February
2096 to 29 February 2104). A rule with no occurrence that close is refused when it is
created, and an existing task whose next occurrence lies further away is paused rather than
silently completed (`tasks._advance`)."""

_DATEUTIL_WALK: Final[FunctionType] = vars(rrule)["_iter"]  # `_walk_until` runs it bounded
if not {"datetime", "MAXYEAR"} <= set(_DATEUTIL_WALK.__code__.co_names):
    raise RuntimeError(
        "python-dateutil's rrule walk no longer ends at datetime.MAXYEAR; the recurrence "
        "horizon (`scheduling._walk_until`) must be re-derived for this version."
    )
# Both readers use the declared, locked tzdata package, independent of the host image.
whenever.reset_tzpath([])
_IANA_ZONES: Final = frozenset(files("tzdata").joinpath("zones").read_text().splitlines())


class InvalidTimezoneError(ValueError):
    """A task named a timezone that is not a real IANA zone (§14.2)."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"{name!r} is not a recognised IANA timezone name.")


class InvalidRecurrenceError(ValueError):
    """A task's `rrule` does not parse, or produces no occurrence at all (§14.2)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)


class RecurrenceTooDenseError(InvalidRecurrenceError):
    """A rule whose occurrences cannot be proved at least `MINIMUM_RECURRING_INTERVAL` apart
    (§14.2). An `InvalidRecurrenceError`, so every reader that refuses or pauses on an invalid
    rule still does; separate so a refusal can name the floor rather than the rule's syntax."""


class NoOccurrenceError(InvalidRecurrenceError):
    """A rule still open `HORIZON_YEARS` out with no occurrence before then (§14.2), or a
    deadline at an end of the calendar. An `InvalidRecurrenceError`, for the reason
    `RecurrenceTooDenseError` is one; separate so a refusal can say the schedule has no future
    occurrence rather than that it does not parse."""


class NonexistentLocalTimeError(ValueError):
    """A one-shot deadline names a wall-clock time its timezone skips (§14.2).

    The spring-forward hour never happens, so a deadline typed inside it has no instant to
    mean. Refused rather than moved to the nearest real one: the student asked for a time
    that does not exist, and a silent shift is the once-a-year misfire §14.2 rejects.
    """

    def __init__(self, local: datetime, timezone_name: str) -> None:
        self.local = local
        self.timezone_name = timezone_name
        super().__init__(
            f"{local:%Y-%m-%d %H:%M} does not exist in {timezone_name}: the clocks move "
            "forward past it. Choose a time before or after."
        )


class IntervalTooShortError(ValueError):
    """A recurring task's own rule produces occurrences closer together than
    `MINIMUM_RECURRING_INTERVAL` (§14.2)."""

    def __init__(self, gap: timedelta) -> None:
        self.gap = gap
        super().__init__(
            f"This recurrence produces occurrences {gap} apart, below the "
            f"{MINIMUM_RECURRING_INTERVAL} floor."
        )


@lru_cache(maxsize=256)
def resolve_zone(timezone_name: str) -> ZoneInfo:
    """The IANA zone a task is evaluated in, or an honest refusal (§14.2)."""
    try:
        if timezone_name not in _IANA_ZONES:
            raise ZoneInfoNotFoundError(timezone_name)
        with files("tzdata.zoneinfo").joinpath(timezone_name).open("rb") as source:
            return ZoneInfo.from_file(source, key=timezone_name)
    except (ZoneInfoNotFoundError, FileNotFoundError, IsADirectoryError) as error:
        raise InvalidTimezoneError(timezone_name) from error


@lru_cache(maxsize=256)
def _offset_quantum(timezone_name: str, year: int) -> int:
    """GCD of all remaining UTC-offset changes in the locked TZif/POSIX definition.

    Whenever enumerates actual transitions through year 9999 using its public API.
    A bounded failure rejects the rule rather than treating uninspected years as safe.
    Calendar sampling and private dateutil/zoneinfo internals are not involved.
    """
    cursor = whenever.ZonedDateTime(
        datetime(year, 1, 1, tzinfo=UTC).astimezone(resolve_zone(timezone_name))
    )
    quantum = 0
    for _ in range(MAX_TRANSITIONS):
        following = cursor.next_transition()
        if following is None:
            return quantum
        quantum = math.gcd(quantum, int((following.offset - cursor.offset).total("seconds")))
        cursor = following
    raise InvalidRecurrenceError("Choose a simpler recurrence that can be scheduled safely.")


def _prove_interval(rule: rrule, zone: ZoneInfo, now: datetime) -> None:
    """Prove a lower bound for every occurrence, including after DST changes.

    All naive occurrences lie on one time grid: the frequency interval, reduced by
    differences in expanding BYHOUR/BYMINUTE/BYSECOND values. Calendar filters and
    BYSETPOS only remove points. Reducing that grid by every UTC-offset change gives
    a grid for valid UTC occurrences too. Distinct points cannot be closer than its
    quantum. A quantum below the floor is unproven and is refused, even if a filter
    might make that particular rule safe. This is the founder's bounded policy.
    """
    fields = _rule_parts(rule)
    frequency = fields["FREQ"]
    interval = int(fields.get("INTERVAL", "1"))
    count = int(fields.get("COUNT", "0"))
    if interval <= 0 or count < 0 or count > MAX_COUNT:
        raise InvalidRecurrenceError("Use a positive interval and at most 4096 occurrences.")
    if (
        frequency == "MINUTELY"
        and interval < 5
        and not fields.keys() - {"FREQ", "INTERVAL", "COUNT"}
        and count != 1
    ):
        raise IntervalTooShortError(timedelta(minutes=interval))
    expansions: tuple[tuple[str, int], ...]
    if frequency == "SECONDLY":
        quantum, expansions = interval, ()
    elif frequency == "MINUTELY":
        quantum, expansions = interval * 60, (("BYSECOND", 1),)
    elif frequency == "HOURLY":
        quantum, expansions = interval * 3600, (("BYMINUTE", 60), ("BYSECOND", 1))
    else:
        quantum, expansions = 86400, (("BYHOUR", 3600), ("BYMINUTE", 60), ("BYSECOND", 1))
    for name, multiplier in expansions:
        values = [int(value) for value in fields.get(name, "0").split(",")]
        for value in values[1:]:
            quantum = math.gcd(quantum, (value - values[0]) * multiplier)
    assert zone.key is not None
    quantum = math.gcd(quantum, _offset_quantum(zone.key, now.year))
    if quantum < MINIMUM_RECURRING_INTERVAL.total_seconds():
        raise RecurrenceTooDenseError("Choose scheduled times at least five minutes apart.")


def _exists(candidate: datetime, zone: ZoneInfo) -> bool:
    """Whether `candidate` (naive, meant as wall-clock time in `zone`) is a real
    instant rather than a DST gap (§14.2).

    A local time inside a spring-forward gap does not round-trip through UTC and back
    to itself — Python's `zoneinfo` does not raise on it, so the round trip is the
    check.
    """
    aware = candidate.replace(tzinfo=zone, fold=0)
    back = aware.astimezone(UTC).astimezone(zone)
    return back.replace(tzinfo=None) == candidate


def _to_utc(candidate: datetime, zone: ZoneInfo) -> datetime:
    """`candidate` as its earlier possible instant if ambiguous (§14.2).

    `fold=0` is never overridden here, which is PEP 495's "the first, earlier
    occurrence" for an ambiguous (DST fall-back) local time, by definition.
    """
    return candidate.replace(tzinfo=zone, fold=0).astimezone(UTC)


def _anchor(anchor: datetime, zone: ZoneInfo) -> datetime:
    """A rule's `DTSTART`: the task's own anchor, in its local wall-clock time, to the minute.

    **Fixed, and to the minute, because RFC 5545 reads everything a rule leaves unsaid from
    `DTSTART`.** A rule without `BYSECOND` fires at `DTSTART`'s second, and `COUNT` counts
    from `DTSTART`. Anchoring each lookup at the moment it was made — which this module used
    to do — therefore made "daily at 09:00" fire at 09:00 plus whatever second the task was
    created or last advanced in, drifting by the job's latency every run, and made `COUNT`
    restart at every advance, so a rule asking for five occurrences never ended. A
    human-authored recurrence has minute resolution; the seconds are truncated so the clock
    face it describes is the one it fires on.
    """
    return anchor.astimezone(zone).replace(tzinfo=None, second=0, microsecond=0)


@lru_cache(maxsize=64)
def _walk_until(last_year: int) -> Callable[[rrule], Iterator[datetime]]:
    """`dateutil`'s own occurrence walk, ending after `last_year` instead of year 9999.

    The walk's only unconditional stop is its comparison of the year it has reached against
    `datetime.MAXYEAR`, read from its module's globals. This is the same code object run
    with that one name resolved to a namespace whose `MAXYEAR` is `last_year`. Every
    occurrence through the end of `last_year` is the one `dateutil` itself produces — RFC
    5545's expansion stays the library's, as this module's docstring requires — and a
    period begun before the boundary may still yield past it. The import-time check above
    refuses to load against a `dateutil` whose walk no longer reads that name;
    `tests/eulen/agent/test_scheduling_horizon.py` pins the series as equal to the
    library's.
    """
    clock = SimpleNamespace(**{**vars(datetime_module), "MAXYEAR": last_year})
    walk = FunctionType(_DATEUTIL_WALK.__code__, {**_DATEUTIL_WALK.__globals__, "datetime": clock})
    return walk


def _rule_parts(rule: rrule) -> dict[str, str]:
    """The rule's own `NAME=value` parts, as `dateutil` normalises them."""
    return dict(part.split("=", 1) for part in str(rule).split("RRULE:", 1)[1].split(";"))


_FREQ: Final = re.compile(r"(?:^|;)FREQ=(MINUTELY|HOURLY)(?:;|$)", re.IGNORECASE)
_INTERVAL: Final = re.compile(r"(?:^|;)INTERVAL=(\d+)(?:;|$)", re.IGNORECASE)
_COUNT: Final = re.compile(r"(?:^|;)COUNT=", re.IGNORECASE)
_STEPS: Final = {"MINUTELY": timedelta(minutes=1), "HOURLY": timedelta(hours=1)}


def _walk_start(rrule_text: str, anchor: datetime, local_after: datetime) -> datetime:
    """Where to start walking a rule so a lookup costs the occurrences near `local_after`,
    not every one since the task was made.

    `dateutil` generates a rule from its `DTSTART` forward and has no way to jump, so a
    five-minute task a year old walked ~105,000 occurrences to find the next, on every advance
    -- a cost that grows without bound for exactly the long-lived, dense tasks that advance most
    often. A minutely or hourly rule's occurrences are the lattice `DTSTART + k * INTERVAL` (its
    `BY*` parts only filter that lattice, and the defaults it takes from `DTSTART` -- the minute
    and second -- are unchanged by a shift of whole intervals), so the same series is produced by
    starting at the last lattice point before `local_after`.

    Only those two frequencies, and only a rule without `COUNT` (which counts from `DTSTART`, so
    moving it changes the answer): a daily, weekly, monthly or yearly rule walks a few hundred
    steps a year at most, and its `BY*` defaults come from `DTSTART`'s weekday and day of
    month, which a shift would have to preserve. Anything the pattern does not plainly
    recognise (a multi-line rule, a `DTSTART` line of its own) walks from the anchor, as before.
    """
    text = rrule_text.strip()
    if text.upper().startswith("RRULE:"):
        text = text[6:]
    frequency = _FREQ.search(text)
    if frequency is None or len(text.splitlines()) > 1 or "DTSTART" in text.upper():
        return anchor
    if _COUNT.search(text):
        return anchor
    interval = _INTERVAL.search(text)
    step = _STEPS[frequency.group(1).upper()] * (int(interval.group(1)) if interval else 1)
    if step <= timedelta(0) or local_after <= anchor + step:
        return anchor
    # One lattice point back from the nearest, so the walk's first candidate is never skipped by
    # an off-by-one at the boundary.
    lattice = (local_after - anchor) // step - 1
    return anchor + step * max(0, lattice)


def next_occurrence(
    rrule_text: str,
    *,
    timezone_name: str,
    after: datetime,
    anchor: datetime,
    deadline: datetime | None = None,
) -> datetime | None:
    """The next valid RFC-3339 UTC instant this rule produces strictly after `after`
    (§14.2), or `None` if the rule has no further occurrence.

    `after`, `anchor` and the return value are all UTC; the rule itself is walked in the
    task's own local wall-clock time, because that is what a human-authored recurrence means
    — "every Tuesday at 9pm" is a statement about a clock face, not an offset from UTC.
    `anchor` is the task's fixed `DTSTART` (see `_anchor`): the same value on every lookup,
    so every lookup walks the same series.

    **The result is strictly later than `after` in UTC, whatever the clock did in between.**
    The rule is walked in naive local time, and local time is not monotonic across a DST
    fall-back: a lookup made during the *second* pass of the repeated hour starts its walk at
    a wall-clock reading that the *first* pass already went through, so the first candidate can
    map (at `fold=0`, the earlier instant §14.2 requires) to an instant that is already in the
    past — in the worst case the very occurrence that is being advanced from, which `task_runs`
    would then refuse as a duplicate `(task_id, scheduled_instant)` and strand the task. A
    candidate at or before `after` is therefore skipped, never returned; the series stays
    strictly increasing and no instant is produced twice.

    **The search ends `HORIZON_YEARS` calendar years past `after`.** A rule still open at
    that point — no `UNTIL` or `COUNT` that ended it, no `deadline` before it — is refused
    with `InvalidRecurrenceError` rather than answered `None`, because `None` means the
    series is over and would complete a task whose rule simply has no occurrence that soon.
    """
    zone = resolve_zone(timezone_name)
    after_utc = after.astimezone(UTC)
    local_after = after_utc.astimezone(zone).replace(tzinfo=None)
    fixed = _anchor(anchor, zone)
    if len(rrule_text) > MAX_RULE_CHARACTERS:
        raise InvalidRecurrenceError(
            f"Use a recurrence rule of at most {MAX_RULE_CHARACTERS} characters."
        )
    try:
        rule = rrulestr(rrule_text, dtstart=_walk_start(rrule_text, fixed, local_after))
    except (ValueError, TypeError, OverflowError) as error:
        raise InvalidRecurrenceError(f"'{rrule_text}' could not be parsed: {error}") from error
    if not isinstance(rule, rrule):
        raise InvalidRecurrenceError("Use a single recurrence rule.")

    last_year = local_after.year + HORIZON_YEARS
    walked = 0
    try:
        for candidate in _walk_until(last_year)(rule):
            walked += 1
            if candidate <= local_after:
                continue
            instant = _to_utc(candidate, zone)
            if deadline is not None and instant > deadline:
                return None
            if not _exists(candidate, zone):
                # A DST gap: this exact wall-clock time never happens. Skipped rather
                # than nudged forward, since dateutil's own iterator already knows the
                # next real occurrence the rule intends.
                continue
            if instant <= after_utc:
                # The repeated hour's second pass: this reading already happened, at its
                # earlier instant, before `after`.
                continue
            return instant
    except (ValueError, IndexError) as error:
        # `dateutil` finds some interval and `BYHOUR` combinations empty, and a `BYEASTER` past
        # the year's end, only while walking.
        raise InvalidRecurrenceError(f"'{rrule_text}' produces no occurrence: {error}") from error

    parts = _rule_parts(rule)
    horizon = datetime(last_year + 1, 1, 1)
    ended = (
        ("UNTIL" in parts and int(parts["UNTIL"][:4]) <= last_year)
        or ("COUNT" in parts and walked >= int(parts["COUNT"]))
        or (deadline is not None and deadline.astimezone(zone).replace(tzinfo=None) < horizon)
    )
    if ended:
        return None
    raise NoOccurrenceError(f"This recurrence has no occurrence in the next {HORIZON_YEARS} years.")


def normalize_deadline(deadline_at: datetime, *, timezone_name: str) -> datetime:
    """A one-shot deadline as the RFC-3339 UTC instant it names (§14.2).

    **A naive deadline is read as wall-clock time in the task's own timezone**, which is
    what a student typing a date means and what §14.2's explicit-timezone rule exists to
    make unambiguous — never as UTC, which would silently misfire for anyone not on it.
    An aware deadline is already an absolute instant and is converted as-is. Both are
    returned in UTC, the only form this backend stores (§14.2).

    **A naive deadline inside a spring-forward gap is refused** (`NonexistentLocalTimeError`),
    the rule `next_occurrence` applies to a recurrence by skipping and a one-shot has no
    later occurrence to skip to. An ambiguous (fall-back) time resolves to the earlier
    instant, as everywhere else in this module.

    **A deadline in the calendar's first or last year is refused** (`NoOccurrenceError`): it may
    have no instant in another zone, nor one before it to prepare at.
    """
    zone = resolve_zone(timezone_name)
    if deadline_at.year in (MINYEAR, MAXYEAR):
        raise NoOccurrenceError("Choose a deadline within the years a schedule can reach.")
    if deadline_at.tzinfo is None:
        if not _exists(deadline_at, zone):
            raise NonexistentLocalTimeError(deadline_at, timezone_name)
        return _to_utc(deadline_at, zone)
    return deadline_at.astimezone(UTC)


_FINITE_RULE: Final = re.compile(r"(?:^|[;:\n])(COUNT|UNTIL)=", re.IGNORECASE)
"""An rrule part that ends the series: `COUNT` bounds its occurrences, `UNTIL` its last one.
Matched as a whole part — after the start, a `;`, an `RRULE:` prefix or a line break — so a
part that merely ends in the same letters is not read as one."""


def is_finite(rrule_text: str | None, *, deadline_at: datetime | None) -> bool:
    """Whether a task's schedule produces a bounded number of occurrences (§14.5).

    A one-shot deadline (`rrule` absent), a recurrence bounded by `COUNT` or `UNTIL`, and a
    recurrence bounded by the task's own `deadline_at` all end of their own accord; an
    unbounded recurrence does not. The distinction is what dormancy turns on: an unbounded
    rule can be advanced past a dormant tick and lose nothing, while a finite or one-shot one
    that is advanced loses an occurrence it will never get back — ending the task at a date
    the student never chose — and so is frozen instead (`eulen.agent.tasks`).

    Parsed from the rule text rather than asking `dateutil` for the series, because the
    answer is a property of the rule's own terms and a `COUNT=1` rule is finite however far
    in the future its first occurrence sits.
    """
    if rrule_text is None or deadline_at is not None:
        return True
    return _FINITE_RULE.search(rrule_text) is not None


def validate_recurrence(rrule_text: str, *, timezone_name: str, now: datetime) -> None:
    """Refuse a recurrence whose own occurrences would violate §14.2's floor.

    Proves the complete UTC time grid rather than trusting a short prefix. Rules
    outside the bounded proof are refused; no occurrence is silently skipped to
    compensate for a rule whose interval has not been established.
    """
    zone = resolve_zone(timezone_name)
    if len(rrule_text) > MAX_RULE_CHARACTERS:
        raise InvalidRecurrenceError(
            f"Use a recurrence rule of at most {MAX_RULE_CHARACTERS} characters."
        )
    try:
        # The anchor a task created `now` walks its series from (`_anchor`), so the
        # occurrences probed here are the ones it will actually fire on.
        if len(rrule_text.splitlines()) != 1 or "DTSTART" in rrule_text.upper():
            raise ValueError("Use a single recurrence rule.")
        rule = rrulestr(rrule_text, dtstart=_anchor(now, zone))
        if not isinstance(rule, rrule):
            raise ValueError("Use a single recurrence rule.")
    except (ValueError, TypeError) as error:
        raise InvalidRecurrenceError(f"'{rrule_text}' could not be parsed: {error}") from error

    _prove_interval(rule, zone, now)


__all__ = [
    "HORIZON_YEARS",
    "MAX_RULE_CHARACTERS",
    "MINIMUM_RECURRING_INTERVAL",
    "IntervalTooShortError",
    "InvalidRecurrenceError",
    "InvalidTimezoneError",
    "NoOccurrenceError",
    "NonexistentLocalTimeError",
    "RecurrenceTooDenseError",
    "is_finite",
    "next_occurrence",
    "normalize_deadline",
    "resolve_zone",
    "validate_recurrence",
]
