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

import itertools
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.rrule import rrulestr

MINIMUM_RECURRING_INTERVAL: Final = timedelta(minutes=5)
"""§14.2's floor. [DECIDED]"""

_PROBE_COUNT: Final = 3
"""How many of a rule's own occurrences are compared to check the minimum interval.

One gap is not enough to trust — a rule with an irregular `BYDAY` set can produce one
short gap between two otherwise-spaced days — so this checks every consecutive pair
across a small run of real occurrences rather than the first two alone.
"""


class InvalidTimezoneError(ValueError):
    """A task named a timezone that is not a real IANA zone (§14.2)."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"{name!r} is not a recognised IANA timezone name.")


class InvalidRecurrenceError(ValueError):
    """A task's `rrule` does not parse, or produces no occurrence at all (§14.2)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)


class IntervalTooShortError(ValueError):
    """A recurring task's own rule produces occurrences closer together than
    `MINIMUM_RECURRING_INTERVAL` (§14.2)."""

    def __init__(self, gap: timedelta) -> None:
        self.gap = gap
        super().__init__(
            f"This recurrence produces occurrences {gap} apart, below the "
            f"{MINIMUM_RECURRING_INTERVAL} floor."
        )


def resolve_zone(timezone_name: str) -> ZoneInfo:
    """The IANA zone a task is evaluated in, or an honest refusal (§14.2)."""
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as error:
        raise InvalidTimezoneError(timezone_name) from error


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
    """
    zone = resolve_zone(timezone_name)
    local_after = after.astimezone(zone).replace(tzinfo=None)
    try:
        rule = rrulestr(rrule_text, dtstart=_anchor(anchor, zone))
    except (ValueError, TypeError) as error:
        raise InvalidRecurrenceError(f"'{rrule_text}' could not be parsed: {error}") from error

    for candidate in rule.xafter(local_after, inc=False):
        instant = _to_utc(candidate, zone)
        if instant <= after:
            # **Strictly after `after`, in the absolute instant the rule resolves to, not
            # only in the local wall-clock time `xafter` walks.** On a fall-back day a
            # rule's naive local candidate can resolve to an instant at or before `after`
            # — the repeated hour, or a wall-clock time the offset shift has just re-placed
            # — and a lookup that returned it would hand back an occurrence that has already
            # happened. Rescheduling a run at such an instant re-opens an occurrence that
            # already exists, which `task_runs`' unique `(task_id, scheduled_instant)` then
            # rejects, and the task's `_conclude` fails with it: a schedule that stalls
            # permanently on the one day of the year the offset moves (founder, 2026-10-13).
            continue
        if deadline is not None and instant > deadline:
            return None
        if not _exists(candidate, zone):
            # A DST gap: this exact wall-clock time never happens. Skipped rather
            # than nudged forward, since dateutil's own iterator already knows the
            # next real occurrence the rule intends.
            continue
        return instant
    return None


def normalize_deadline(deadline_at: datetime, *, timezone_name: str) -> datetime:
    """A one-shot deadline as the RFC-3339 UTC instant it names (§14.2).

    **A naive deadline is read as wall-clock time in the task's own timezone**, which is
    what a student typing a date means and what §14.2's explicit-timezone rule exists to
    make unambiguous — never as UTC, which would silently misfire for anyone not on it.
    An aware deadline is already an absolute instant and is converted as-is. Both are
    returned in UTC, the only form this backend stores (§14.2).
    """
    zone = resolve_zone(timezone_name)
    if deadline_at.tzinfo is None:
        return deadline_at.replace(tzinfo=zone, fold=0).astimezone(UTC)
    return deadline_at.astimezone(UTC)


def is_finite(rrule_text: str | None) -> bool:
    """Whether a task's schedule produces a bounded number of occurrences (§14.5).

    A one-shot deadline (`rrule` absent) and a recurrence bounded by `COUNT` or `UNTIL`
    end of their own accord; an unbounded recurrence does not. The distinction is what
    dormancy turns on: an unbounded rule can be advanced past a dormant tick and lose
    nothing, while a finite or one-shot one that is advanced loses an occurrence it will
    never get back, and so is frozen instead (`eulen.agent.tasks`).

    Parsed from the rule text rather than asking `dateutil` for the series, because the
    answer is a property of the rule's own terms and a `COUNT=1` rule is finite however far
    in the future its first occurrence sits.
    """
    if rrule_text is None:
        return True
    upper = rrule_text.upper()
    return "COUNT=" in upper or "UNTIL=" in upper


def validate_recurrence(rrule_text: str, *, timezone_name: str, now: datetime) -> None:
    """Refuse a recurrence whose own occurrences would violate §14.2's floor.

    Probes a handful of real occurrences rather than trusting the rule's `FREQ` alone,
    because an hourly rule with a narrow `BYDAY`/`BYHOUR` filter can still be
    well-spaced in practice, and a rule that merely *looks* dense on paper should not
    be refused for a floor it never actually crosses.
    """
    zone = resolve_zone(timezone_name)
    try:
        # The anchor a task created `now` walks its series from (`_anchor`), so the
        # occurrences probed here are the ones it will actually fire on.
        rule = rrulestr(rrule_text, dtstart=_anchor(now, zone))
    except (ValueError, TypeError) as error:
        raise InvalidRecurrenceError(f"'{rrule_text}' could not be parsed: {error}") from error

    occurrences: list[datetime] = []
    for candidate in rule:
        if len(occurrences) >= _PROBE_COUNT + 1:
            break
        if _exists(candidate, zone):
            occurrences.append(_to_utc(candidate, zone))

    for earlier, later in itertools.pairwise(occurrences):
        gap = later - earlier
        if gap < MINIMUM_RECURRING_INTERVAL:
            raise IntervalTooShortError(gap)


@dataclass(frozen=True, slots=True)
class DeadlineWindow:
    """A one-shot `deadline` task's own schedule (§14.2): due once, never recurring.

    `lead` is how far before `deadline_at` the single occurrence fires — the prep runs ahead of
    the date, not on it, so the student has the material before the exam (founder, 2026-10-13,
    §14.1 item 2). A lead of zero reproduces the original behaviour: due at the deadline exactly.
    """

    deadline_at: datetime
    lead: timedelta = timedelta(0)

    def next_run(self, *, after: datetime) -> datetime | None:
        occurrence = self.deadline_at - self.lead
        return occurrence if occurrence > after else None


__all__ = [
    "MINIMUM_RECURRING_INTERVAL",
    "DeadlineWindow",
    "IntervalTooShortError",
    "InvalidRecurrenceError",
    "InvalidTimezoneError",
    "is_finite",
    "next_occurrence",
    "normalize_deadline",
    "resolve_zone",
    "validate_recurrence",
]
