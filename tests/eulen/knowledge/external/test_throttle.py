"""§32.61's fetch posture: identification, per-host limiting, and `Retry-After` obeyed.

**`robots.txt` is not consulted** — a founder decision (§32.61) — and nothing here reinstates
it. What is tested is the four operational constraints that stand regardless, because they
protect Eulen rather than the origin: honest identification, per-host throttling with adaptive
backoff, `429`/`Retry-After` compliance, and the prohibition on bypassing authentication
(which lives in `fetch.py` and is tested there).

The `Retry-After` parser gets the most attention because it is the one place a specification
detail becomes an operational promise: the header has two legal spellings, and a parser
handling only the first would silently keep hammering a host that had asked, explicitly and
correctly, to be left alone.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from config.base import AppSettings
from eulen.data.redis import RedisConnection
from eulen.knowledge.external.throttle import (
    DEFAULT_USER_AGENT,
    HOST_FETCH_BURST,
    MAX_COOLDOWN,
    HostThrottle,
    host_of,
    identifying_headers,
    retry_after_delay,
)

NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)


def unique_host(name: str) -> str:
    """A host no earlier run has touched.

    The `redis` fixture never flushes — the instance is shared — so each test namespaces its
    own keys. A fixed host carried the previous run's cooldown and spent budget into the
    next: re-running this file within a minute failed two of its tests.
    """
    return f"{name}-{uuid.uuid4().hex[:12]}.example"


# ------------------------------------------------------------------ Retry-After ---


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
    [None, "", "   ", "not-a-number", "-30", "0", "Fri, 28 Aug 2020 12:00:00 GMT"],
)
def test_an_absent_or_useless_value_yields_nothing(value: str | None) -> None:
    """A value in the past, a negative delta or an unparseable string means "overloaded,
    duration unstated" — which the caller answers with the configured penalty rather than by
    inventing one."""
    assert retry_after_delay(value, now=NOW) is None


def test_a_naive_http_date_is_read_as_utc() -> None:
    """Some servers omit the zone. Reading a naive timestamp as local time would make the
    cooldown depend on where the container happens to run."""
    assert retry_after_delay("Fri, 28 Aug 2026 12:10:00", now=NOW) == timedelta(minutes=10)


# ------------------------------------------------------------------ the cooldown ---


async def test_a_host_that_asks_to_be_left_alone_is_left_alone(
    redis: RedisConnection,
) -> None:
    """The adaptive half of §21.4's "per-host rate limiting with adaptive throttling".

    A cooldown rather than a shrinking rate, because when a host signals overload the honest
    response is to stop talking to it — going more slowly is still traffic it said it could
    not take. A cooldown is also the only shape that can express `Retry-After` faithfully:
    the header names an instant, and a rate has no way to represent one.
    """
    throttle = HostThrottle(redis, requests_per_minute=100, penalty=timedelta(seconds=30))
    slow = unique_host("slow")

    assert (await throttle.acquire(f"https://{slow}/a")).allowed

    applied = await throttle.penalise(f"https://{slow}/a", retry_after="45")
    decision = await throttle.acquire(f"https://{slow}/b")

    assert applied == timedelta(seconds=45)
    assert not decision.allowed
    assert "cooldown" in decision.reason


async def test_a_cooldown_is_per_host(redis: RedisConnection) -> None:
    """The limit protects each origin from Eulen rather than Eulen from itself, so one slow
    university does not stop the rest of the source stack."""
    throttle = HostThrottle(redis, requests_per_minute=100, penalty=timedelta(seconds=30))

    busy, other = unique_host("busy"), unique_host("other")

    await throttle.penalise(f"https://{busy}/a")

    assert not (await throttle.acquire(f"https://{busy}/b")).allowed
    assert (await throttle.acquire(f"https://{other}/b")).allowed


async def test_an_unstated_duration_falls_back_to_the_configured_penalty(
    redis: RedisConnection,
) -> None:
    """The host said "too many" and did not say for how long, which is the common case."""
    throttle = HostThrottle(redis, requests_per_minute=100, penalty=timedelta(seconds=90))

    assert await throttle.penalise(f"https://{unique_host('terse')}/a") == timedelta(seconds=90)


async def test_an_absurd_retry_after_is_bounded(redis: RedisConnection) -> None:
    """`Retry-After` is an instruction Eulen obeys, not a lease it signs.

    A header naming three days would take a source out of §10.1.1's hierarchy for three days,
    with nothing in the telemetry saying why it had stopped being consulted — so a mistaken or
    hostile value costs one turn's coverage rather than a week's.
    """
    throttle = HostThrottle(redis, requests_per_minute=100, penalty=timedelta(seconds=30))

    rude = unique_host("rude")

    assert await throttle.penalise(f"https://{rude}/a", retry_after="864000") == MAX_COOLDOWN


async def test_the_per_minute_budget_binds(redis: RedisConnection) -> None:
    """Politeness is self-preservation: hammering a university course page is the fastest
    route to an IP block that breaks recurring monitoring (§14.3)."""
    throttle = HostThrottle(redis, requests_per_minute=2, penalty=timedelta(seconds=30))

    limited = unique_host("limited")

    first = await throttle.acquire(f"https://{limited}/1")
    second = await throttle.acquire(f"https://{limited}/2")
    third = await throttle.acquire(f"https://{limited}/3")

    assert first.allowed and second.allowed
    assert not third.allowed
    assert "budget" in third.reason


async def test_the_budget_is_a_rate_with_a_bounded_burst(redis: RedisConnection) -> None:
    """**The boundary a fixed window could not hold.**

    The budget used to be a window allowance, which admits its whole minute either side of a
    boundary — twice what was configured. It is now a bucket: a host takes at most
    `HOST_FETCH_BURST` back to back and then exactly the configured rate, whichever side of
    any boundary the calls land.
    """
    # A rate whose refill is negligible across one broker round trip. At `600/min` this broker
    # — a managed instance across the network — refills a token between two of these calls,
    # which is the bucket working correctly and the case measuring the wrong thing.
    throttle = HostThrottle(redis, requests_per_minute=12, penalty=timedelta(seconds=30))
    limited = unique_host("burst")

    burst = [await throttle.acquire(f"https://{limited}/{n}") for n in range(HOST_FETCH_BURST + 1)]

    assert all(decision.allowed for decision in burst[:HOST_FETCH_BURST])
    assert not burst[HOST_FETCH_BURST].allowed


async def test_one_turns_own_fetches_are_not_throttled(redis: RedisConnection) -> None:
    """The burst is sized to one turn's leg of the descent, not to the minute.

    §10.9's web-search rung fetches `MAX_FETCHES` (three) discovered URLs and the ladder
    consults the throttle again for each redirect hop, so a limit below that would make Eulen
    the cause of its own dropped results.
    """
    throttle = HostThrottle(redis, requests_per_minute=60, penalty=timedelta(seconds=30))
    host = unique_host("one-turn")

    decisions = [await throttle.acquire(f"https://{host}/{n}") for n in range(3)]

    assert all(decision.allowed for decision in decisions)


async def test_a_limit_below_the_burst_still_binds(redis: RedisConnection) -> None:
    """The capacity is capped at the configured figure, so a deployment that sets a limit
    below one turn's worth of fetches throttles itself rather than being quietly exempt."""
    throttle = HostThrottle(redis, requests_per_minute=1, penalty=timedelta(seconds=30))
    host = unique_host("tiny")

    first = await throttle.acquire(f"https://{host}/1")
    second = await throttle.acquire(f"https://{host}/2")

    assert first.allowed
    assert not second.allowed


# ------------------------------------------------------------------- degradation ---


async def test_an_unconfigured_redis_fails_open() -> None:
    """The throttle protects origins from Eulen; Redis being down is not a reason for
    retrieval to stop working.

    §4.4 already establishes that Redis is never the system of record, and the degradation
    here is that Eulen is briefly less polite — the correct direction for an infrastructure
    control, and the same posture `security/ratelimit.py` takes.
    """
    from config import Environment, load_settings

    unconfigured = RedisConnection(
        load_settings(Environment.TEST).model_copy(update={"redis_url": None})
    )
    throttle = HostThrottle(unconfigured, requests_per_minute=1, penalty=timedelta(seconds=1))

    assert (await throttle.acquire("https://example.com/a")).allowed
    assert (await throttle.acquire("https://example.com/b")).allowed
    assert await throttle.penalise("https://example.com/a") == timedelta(seconds=1)


async def test_a_url_with_no_host_is_refused() -> None:
    from config import Environment, load_settings

    unconfigured = RedisConnection(
        load_settings(Environment.TEST).model_copy(update={"redis_url": None})
    )
    throttle = HostThrottle(unconfigured, requests_per_minute=1, penalty=timedelta(seconds=1))

    decision = await throttle.acquire("not-a-url")

    assert not decision.allowed
    assert "no host" in decision.reason


# ------------------------------------------------------------------ identification ---


def test_the_user_agent_names_the_product_and_a_contact_url() -> None:
    """§21.4's first operational constraint. An unattributable crawler is the one that gets
    blocked wholesale, which costs Eulen retrieval coverage."""
    headers = identifying_headers("Eulen/1.0 (+https://eulen.ai)")

    assert "Eulen" in headers["User-Agent"]
    assert "https://" in headers["User-Agent"]


def test_the_identity_avoids_the_substring_doajs_edge_rejects() -> None:
    """**C1's root cause, held as a regression guard** (measured 2026-09-29).

    DOAJ's edge answers a plain `403` to any `User-Agent` carrying the case-insensitive
    substring `bot` — the previous identity contained it twice, which turned into fifty
    refused calls per campaign arm and was misread as a network block. Both the configured
    default and this module's fallback must keep naming Eulen *and* stay clear of it: a
    later edit that reintroduces the substring is a silent, total loss of the one *positive*
    legitimacy signal in the credibility stack (`credibility.py`'s `DOAJ_BOOST`).
    """
    configured = str(AppSettings.model_fields["fetch_user_agent"].default)

    for user_agent in (configured, DEFAULT_USER_AGENT):
        assert "bot" not in user_agent.casefold()
        assert "Eulen" in user_agent
        assert "https://" in user_agent


def test_a_blank_user_agent_falls_back_to_an_identifying_one() -> None:
    """There is no honest "unset" state: a fetch without a `User-Agent` does not identify
    itself less, it identifies itself as nobody."""
    assert identifying_headers("   ")["User-Agent"] == DEFAULT_USER_AGENT


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://Example.COM/a", "example.com"),
        ("https://sub.example.com:8443/a", "sub.example.com"),
        ("not-a-url", ""),
    ],
)
def test_the_throttle_key_is_the_host(url: str, expected: str) -> None:
    """Host rather than registrable domain: it is the unit rate limits and `Retry-After` are
    actually issued against, and a public-suffix computation would over-throttle the many
    academic hosts that genuinely are separate services under one university's domain."""
    assert host_of(url) == expected


def test_a_url_that_cannot_be_parsed_names_no_host_rather_than_raising() -> None:
    """**The throttle runs before the guard, so it has to be total for the same reason the
    guard does.** `urlsplit` raises a bare `ValueError` for the malformed bracketed forms,
    and an error escaping here would reach callers that catch only the ladder's own refusal
    types. A URL with no parseable host is answered exactly as `not-a-url` is — the refusal
    `the URL names no host`, recorded before any rung is reached — rather than by a parse
    error climbing out of the walk."""
    assert host_of("http://[::1") == ""
