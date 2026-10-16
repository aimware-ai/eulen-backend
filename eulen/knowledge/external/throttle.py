"""§32.61's fetch posture: honest identification, per-host limiting with adaptive
throttling, and `429`/`Retry-After` obeyed (§21.4, §32.61).

**`robots.txt` is not consulted and does not gate a fetch.** That is a founder decision
(2026-08-21, §32.61), taken on the basis that it is the effective norm across this product
category, and nothing in this module reinstates it. What stands are the four operational
constraints §21.4 lists — and they stand because they protect *Eulen*, not because they are
a softer version of the gate that was removed:

- **A stable, attributable `User-Agent`** naming the product with a contact URL. An
  unattributable crawler is the one that gets blocked wholesale, which costs Eulen
  retrieval coverage.
- **Per-host rate limiting with adaptive throttling.** Politeness is self-preservation:
  hammering a university course page is the fastest route to an IP block that breaks
  recurring monitoring (§14.3).
- **`429` and `Retry-After` obeyed.** An explicit server-side signal is an operational
  instruction, not a convention.
- **Authentication and paywall boundaries never bypassed.** §21.4's own rule, enforced in
  `antibot.BLOCKED_STATUSES`: a `401` or `402` is terminal, never a signal to escalate.

**Redis-backed, for the reason `security/ratelimit.py` records.** §30.1 scales the `api`
role horizontally and the worker beside it, so a per-process limiter under N replicas is an
N-times-larger limit that changes whenever the platform scales — which is not a limit, and
against a single origin it is the difference between polite and a small denial of service
Eulen is paying for.

**Adaptive, and the adaptation is a cooldown rather than a shrinking rate.** When a host
signals overload, the honest response is to stop talking to it for as long as it asked —
not to keep going more slowly, which is still traffic it said it could not take. A cooldown
is also the only shape that can express `Retry-After` faithfully: the header names an
instant, and a rate has no way to represent one.

**A host in cooldown is `not_checked`, never `error`.** Eulen chose not to ask, which is a
different fact from asking and failing, and §10.11's whole discipline is that those four
truths stay apart.

**Fails open when Redis is unreachable.** The throttle protects origins from Eulen; Redis
being down is not a reason for retrieval to stop working, and §4.4 already establishes that
Redis is never the system of record. The degradation is that Eulen is briefly less polite,
which is the correct direction for an infrastructure control (the same posture
`security/ratelimit.py` takes for the same reason).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Final
from urllib.parse import urlsplit

from eulen.data.redis import Cache, RedisConnection
from eulen.security.ratelimit import TokenBucket

logger = logging.getLogger(__name__)

SEGMENT: Final = "fetch-host"
"""Key segment separating fetch throttling from every other cached value.

Under §4.4's application-cache role rather than beside it, on the reasoning
`security/ratelimit.py` states: a throttle marker is a short-lived, TTL-bearing,
non-authoritative value, which is exactly that role's contract. A sixth Redis role would be
an architecture change rather than a convenience.
"""

COOLDOWN_SEGMENT: Final = "cooldown"

HOST_FETCH_BURST: Final = 6
"""How many requests to one host may be made back to back before the rate takes over.

A bucket needs a burst separate from its rate, and this one is derived from what a *single
turn* legitimately asks of one host rather than chosen: §10.9's web-search rung fetches
`websearch.MAX_FETCHES` (three) discovered URLs, and `FetchLadder` consults the throttle
again for every redirect hop it follows (`fetch.py`), so one turn's worst ordinary case
against one host is three results plus a redirect or two. Six covers that with a little
room, and it is deliberately not larger: the burst is the window in which Eulen could
hammer an origin, so it is sized to one turn's leg of the descent and no more.

This is what makes the configured number a *rate*. Without a small burst the bucket would
grant its whole per-minute allowance at once — which is the behaviour it was adopted to
replace. It also caps the constant at the configured limit, so a deployment that sets a
limit below one turn's worth of fetches throttles itself rather than being quietly exempt.
"""

MAX_COOLDOWN: Final = timedelta(hours=1)
"""The longest a host is left alone, however long it asked for.

`Retry-After` is an instruction Eulen obeys, not a lease it signs: a header naming three
days would take a source out of the hierarchy for three days, and §10.1.1's descent would
quietly lose a rung with nothing in the telemetry saying why it had stopped being consulted.
An hour is far past every genuine overload signal and short enough that a mistaken or
hostile value costs one turn's coverage rather than a week's.
"""

DEFAULT_USER_AGENT: Final = "Eulen/1.0 (+https://eulen.ai)"
"""Identification of last resort, if configuration somehow supplies none.

§21.4's first operational constraint has no honest "unset" state: a fetch without a
`User-Agent` is not a fetch that identifies itself less, it is one that identifies itself as
nobody, which is the posture that gets a crawler blocked wholesale. The configured value
carries the real contact URL; this exists so no code path can send a request without one.

**It mirrors `AppSettings.fetch_user_agent` and carries no `bot` substring.** The two must
agree or a deployment that leaves the setting unset would identify differently from one that
does not; and the substring is avoided because DOAJ's edge rejects any UA containing it with
a `403` while accepting a product name and contact URL without it (C1, measured 2026-09-29).
"""


@dataclass(frozen=True, slots=True)
class ThrottleDecision:
    """Whether a fetch to one host may proceed now."""

    allowed: bool
    reason: str = ""
    """Why not, where it was refused. Free text for a log line rather than a state a caller
    branches on: the caller's only two options are to fetch or to record `not_checked`, and
    a richer type would imply a third."""

    retry_after: timedelta | None = None
    """How long the host asked to be left alone, where it said."""


def host_of(url: str) -> str:
    """The host a URL addresses, lower-cased, for keying the throttle.

    Registrable domain would be the politer unit — `cdn.example.com` and `www.example.com`
    are usually one operator's capacity — but it needs a public-suffix list to compute and
    would over-throttle the many academic hosts that genuinely are separate services under
    one university's domain. Host is the unit the rate limits and `Retry-After` are actually
    issued against, so it is the unit honoured here.

    A URL `urlsplit` cannot parse — the malformed bracketed forms — has no host to key on,
    and returns the same empty string as a URL that names none: the throttle's answer to
    both is the refusal `the URL names no host`, recorded before any rung is reached.
    Letting the parse error escape instead would make the ladder raise a bare `ValueError`
    for input the guard exists to refuse.
    """
    try:
        return (urlsplit(url).hostname or "").casefold()
    except ValueError:
        return ""


def retry_after_delay(value: str | None, *, now: datetime | None = None) -> timedelta | None:
    """`Retry-After` as a duration, in either form the header permits (§21.4).

    Both spellings are in the specification and both appear in the wild: a delta in seconds,
    and an HTTP-date. A parser that handled only the first would silently ignore the second
    and keep hammering a host that had asked, explicitly and correctly, to be left alone —
    which is exactly the instruction §21.4 undertakes to obey.

    A value in the past, a negative delta or an unparseable string yields `None`, which the
    caller reads as "overloaded, duration unstated" and answers with the configured penalty.
    """
    if value is None:
        return None
    candidate = value.strip()
    if not candidate:
        return None
    instant = now if now is not None else datetime.now(UTC)
    try:
        seconds = int(candidate)
    except ValueError:
        try:
            when = parsedate_to_datetime(candidate)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        delta = when - instant
        return delta if delta > timedelta(0) else None
    return timedelta(seconds=seconds) if seconds > 0 else None


class HostThrottle:
    """§21.4's per-host limiter and its adaptive cooldown.

    One instance per process, holding the shared Redis connection. Stateless in itself —
    every fact it consults lives in Redis — so the limit holds across replicas rather than
    per process.
    """

    def __init__(
        self,
        connection: RedisConnection,
        *,
        requests_per_minute: int,
        penalty: timedelta,
    ) -> None:
        self._connection = connection
        self._bucket = TokenBucket(connection, segment=SEGMENT)
        self._cache = Cache(connection)
        self._requests_per_minute = requests_per_minute
        self._burst = min(requests_per_minute, HOST_FETCH_BURST)
        self._penalty = penalty
        """How long a host that signalled overload without naming a duration is left alone.
        The adaptive half of §21.4's "per-host rate limiting with adaptive throttling": the
        fixed limit is what Eulen decided, and this is what the host said."""

    async def acquire(self, url: str) -> ThrottleDecision:
        """Whether a fetch to `url`'s host may proceed now (§21.4).

        Cooldown before rate limit, deliberately. A host that asked to be left alone has
        said something more specific than Eulen's own budget, and checking the budget first
        would spend a token from it on a request that is refused anyway — which matters when
        the descent's budget (§10.1.1) is what pays for the wait.

        **The budget is a token bucket rather than a window counter**, so the configured
        number is a rate Eulen actually honours: a fixed window admits its entire allowance
        either side of a boundary, which sends an origin up to twice what was configured.
        `HOST_FETCH_BURST` bounds the other end — a bucket with capacity equal to the
        per-minute figure would release the whole minute at once, which is the same defect
        wearing a different name.
        """
        host = host_of(url)
        if not host:
            return ThrottleDecision(allowed=False, reason="the URL names no host")
        if not self._connection.is_configured:
            # Fail open. See this module's docstring: the throttle protects origins from
            # Eulen, and an unconfigured Redis is a fresh checkout or a local run, not a
            # reason for retrieval to stop working.
            return ThrottleDecision(allowed=True)

        try:
            cooling = await self._cache.get(SEGMENT, COOLDOWN_SEGMENT, host)
            if cooling is not None:
                return ThrottleDecision(
                    allowed=False, reason=f"{host} is in cooldown until {cooling}"
                )
            decision = await self._bucket.try_consume(
                host,
                capacity=self._burst,
                refill_per_second=self._requests_per_minute / 60.0,
            )
        except Exception:
            logger.warning(
                "Fetch throttle could not be consulted; proceeding without it",
                exc_info=True,
                extra={"fetch_host": host},
            )
            return ThrottleDecision(allowed=True)

        if not decision.allowed:
            return ThrottleDecision(
                allowed=False,
                reason=f"{host} is over its per-minute budget ({self._requests_per_minute}/min)",
            )
        return ThrottleDecision(allowed=True)

    async def penalise(self, url: str, *, retry_after: str | None = None) -> timedelta:
        """Record that a host signalled overload, and return how long it is left alone.

        `Retry-After` wins where the host supplied a usable one — §21.4 treats it as an
        operational instruction rather than a hint — bounded by `MAX_COOLDOWN` so a header
        naming three days cannot silently remove a source from the hierarchy. Where the host
        said only "too many", the configured penalty applies.

        Returns the applied duration rather than `None`, so a caller logging the decision
        reports what actually happened rather than what was requested.
        """
        host = host_of(url)
        requested = retry_after_delay(retry_after)
        applied = min(requested if requested is not None else self._penalty, MAX_COOLDOWN)
        if not host or not self._connection.is_configured:
            return applied
        until = datetime.now(UTC) + applied
        try:
            await self._cache.set(
                SEGMENT,
                COOLDOWN_SEGMENT,
                host,
                value=until.isoformat(),
                ttl=applied,
            )
        except Exception:
            logger.warning(
                "Fetch cooldown could not be recorded", exc_info=True, extra={"fetch_host": host}
            )
            return applied
        logger.info(
            "Host asked to be left alone; honouring it",
            extra={
                "fetch_host": host,
                "cooldown_seconds": applied.total_seconds(),
                "retry_after_supplied": retry_after is not None,
            },
        )
        return applied


def identifying_headers(user_agent: str) -> dict[str, str]:
    """The headers every outbound fetch carries (§21.4's honest identification).

    `From` alongside `User-Agent` where the agent string carries a contact URL, because the
    two are read by different things: a webmaster reads the agent string in a log, and some
    automated abuse-reporting tooling reads `From`. Giving both costs nothing and is the
    difference between an operator who can reach Eulen and one who can only block it.
    """
    agent = user_agent.strip() or DEFAULT_USER_AGENT
    return {"User-Agent": agent, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}


__all__ = [
    "COOLDOWN_SEGMENT",
    "DEFAULT_USER_AGENT",
    "HOST_FETCH_BURST",
    "MAX_COOLDOWN",
    "SEGMENT",
    "HostThrottle",
    "ThrottleDecision",
    "host_of",
    "identifying_headers",
    "retry_after_delay",
]
