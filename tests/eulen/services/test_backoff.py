"""`Retry-After` parsing — §21.4's one parser for the header every outbound call obeys.

The parser gets this much attention because it is the one place a specification detail becomes
an operational promise: the header has two legal spellings, and a parser handling only the first
would silently keep hammering a host that had asked, explicitly and correctly, to be left alone.
It lives on the platform tier rather than in the package of its first caller (§3.4, B4), so the
tests moved with it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from eulen.services.backoff import retry_after_delay

NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)


def test_a_delta_in_seconds_is_honoured() -> None:
    assert retry_after_delay("120", now=NOW) == timedelta(seconds=120)


def test_an_http_date_is_honoured_too() -> None:
    """**The spelling a naive parser ignores.**

    Both forms are in the specification and both appear in the wild. A parser that handled
    only the integer would treat a date as unparseable and fall back to the default penalty —
    or, worse in an implementation that returned zero, keep hammering a host that had said
    when to come back.
    """
    assert retry_after_delay("Fri, 28 Aug 2026 12:05:00 GMT", now=NOW) == timedelta(minutes=5)


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        "not-a-number",
        "-30",
        "0",
        "Fri, 28 Aug 2020 12:00:00 GMT",
        "1766534400000000",  # an epoch in microseconds: past the longest duration there is
    ],
)
def test_an_absent_or_useless_value_yields_nothing(value: str | None) -> None:
    """A value in the past, a negative delta, an unparseable string or a number too large to be
    a duration means "overloaded, duration unstated" — which the caller answers with the
    configured penalty rather than by inventing one."""
    assert retry_after_delay(value, now=NOW) is None


def test_a_naive_http_date_is_read_as_utc() -> None:
    """Some servers omit the zone. Reading a naive timestamp as local time would make the
    cooldown depend on where the container happens to run."""
    assert retry_after_delay("Fri, 28 Aug 2026 12:10:00", now=NOW) == timedelta(minutes=10)
