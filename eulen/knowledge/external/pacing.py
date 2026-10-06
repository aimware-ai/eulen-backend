"""Fleet-wide pacing for every outbound content API Eulen calls (§10.7, §10.9, §21.4,
§32.11, §32.73).

**One gate, one table, one decision, and every caller goes through it.** Retrieval reaches
third parties through six academic APIs, two search vendors and Firecrawl, and each of
them publishes a rate, a daily allowance, or a rule about concurrent connections. Until this
module existed none of that was enforced: `HostThrottle` lives inside `FetchLadder` and paces
*pages Eulen reads*, so a provider API call left on the shared client unpaced, and the
docstrings claiming otherwise were describing a mechanism that was not on the path.

**The distinction this module exists to keep** (§21.4, §10.7): `HostThrottle` is Eulen's
politeness to an origin it reads; this is Eulen's compliance with an API it asks. Different
promises to different parties, which is why they are two controls — and why they share one
primitive rather than one limiter. A page fetch that is refused drops a URL; a provider call
that is refused removes a whole corpus surface from a rung.

**Vendor facts live in code, not in the environment** (§30.3, §32.66). A rate limit is a
property of a vendor, like its auth scheme — `providers/__init__.py` already says as much —
and §30.3 makes vendor-named configuration a decided violation. So the ceiling is a table
below with its derivation beside it, not nine variables a deployment can drift apart from the
vendor's documentation.

**Every number is derived, and the three derivations are distinguishable**:

* `vendor` — the vendor publishes a figure and Eulen takes it, with a stated margin where the
  figure is ambiguous or the cost of being wrong is a block.
* `financial` — the vendor's limit is a price and an allowance, so the ceiling is arithmetic
  on their own published numbers (OpenAlex: $1/day ÷ $0.001/search; Springer: 500 hits/day).
* `eulen-default` — the vendor publishes no figure at all. Then the ceiling is
  `EULEN_DEFAULT_REQUESTS_PER_SECOND`, which is §21.4's own norm of one request per second —
  a number this codebase already argues for — rather than a figure invented here.

**Why this is not `security.ratelimit.TokenBucket`, which exists and is correct.** A bucket
answers one question: *is there a token?* This module's decision is five-part and must be
all-or-nothing — the vendor may be cooling down, the day's allowance may be spent, another
replica may already hold the single-flight slot, and only then does a token matter. Composing
that from separate primitives would reintroduce exactly the check-then-act windows the
pacing exists to remove, so it is one atomic evaluation of one key. The shared arithmetic is
held in step by a test that drives both against the same parameters.

**All time comes from the broker.** Every decision reads `TIME` inside Lua, so replicas
cannot disagree about when a second, a lease or a UTC day began, and nothing here depends on
a host clock. The day allowance is a day *index* derived from epoch seconds for the same
reason.

**Fail open, deliberately, and it is the same trade §21.4 already makes.** If Redis is
unreachable the gate allows everything and says so in the log. The alternative — refusing to
ask because the *pacing* is unreachable — would make Redis a hard dependency of all
retrieval, which §4.4 refuses when it says Redis is never the system of record. The cost is
stated in `OPERATIONS.md`: while Redis is down the vendor ceilings are unprotected and
arXiv's single-connection rule cannot be enforced, and Redis being down is itself the
incident being handled.

**Refusals are skips, never waits.** Every penalty in the table is longer than the whole
≤8-second descent budget — 60 seconds by default, longer where a vendor states the length of
its own block — so a wait could not succeed inside a turn even if the deadline allowed one. A
refused provider is simply not asked.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final

from redis.commands.core import AsyncScript

from eulen.accounts.fuse import SpendFuse
from eulen.analytics.vendors import billed_as
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key
from eulen.knowledge.external.providers import (
    ProviderError,
    ProviderRateLimitedError,
    ProviderRejectedError,
)
from eulen.knowledge.external.throttle import MAX_COOLDOWN, retry_after_delay
from eulen.security.ratelimit import fixed_decimal

logger = logging.getLogger(__name__)

SEGMENT: Final = "provider-pacing"
"""Key segment separating pacing state from every other cached value.

One key per vendor, so no script here touches two keys and there is no cross-slot problem to
reason about if the broker is ever sharded.
"""

EULEN_DEFAULT_REQUESTS_PER_SECOND: Final = 1.0
"""The ceiling used wherever a vendor publishes no rate.

§21.4's own norm — one request per second to a third party — which `config/base.py` already
justifies for page fetches. Reusing it here means no number in this module is invented; a
vendor that publishes nothing is treated exactly as an origin that publishes nothing.
"""


@dataclass(frozen=True, slots=True)
class ProviderPolicy:
    """One vendor's ceiling.

    `burst` is the bucket's capacity and is never arbitrary: it is at least one turn's own
    calls at that vendor (`requests_per_call`), so the ceiling can never make Eulen throttle
    its own request, and a test enforces that. Where a background caller exists it is one
    larger than `interactive_reserve`, so the background work can always make progress while
    a turn still always finds its token.
    """

    vendor: str
    rate_per_second: float
    burst: int
    requests_per_call: int = 1
    """How many HTTP calls one turn makes here. Two for PubMed, whose `search` is an
    `esearch` followed by an `efetch`, and one everywhere else."""

    daily_calls: int | None = None
    """Metered calls allowed per UTC day, fleet-wide, or `None` where the vendor's limit is
    a rate rather than an allowance. Only calls that cost money are counted against it."""

    single_flight: bool = False
    """Whether the vendor permits only one request in flight across all of Eulen's machines.
    arXiv is the only vendor that states this."""

    interactive_reserve: int = 1
    """Tokens a background caller may not spend. Zero where the vendor's own rule already
    admits exactly one request at a time, since a reserve there could only mean "background
    may never ask"."""

    penalty_seconds: float = 60.0
    """The cooldown applied when the vendor signals overload without saying for how long.
    Sixty seconds matches the fetch posture; a longer figure belongs here only when a vendor
    states the length of its own block."""

    failure_threshold: int = 3
    """Consecutive failures before a provider is cooled down. Explicit signals cool down
    immediately; Eulen's own failures have to repeat, so one flaky second on the network
    cannot remove a source from the stack."""

    rate_limit_penalty_seconds: float | None = None
    """The cooldown applied to a `429` that states no wait, where it differs from `penalty_seconds`.

    `None` is every row but one: a `429` means "slow down", and sixty seconds of silence is the
    honest answer. It is a number of its own for the vendor whose `429` was measured not to mean
    that — Semantic Scholar's gateway refuses a quarter to a half of requests whatever their
    spacing, 25 seconds apart as much as one (`FREE_STACK_CORE_S2_PREREGISTRATION.md` §3) — where a
    minute of silence after each would remove the source from most turns to punish a rate it
    never exceeded. A `Retry-After` the vendor *does* state is still obeyed in full, and a rejected
    credential (`401`/`403`) still takes `penalty_seconds`: only the unexplained refusal is short.
    """

    keyed_rate_per_second: float | None = None
    """The vendor's documented rate *when authenticated*, where it differs from the anonymous one.

    A second documented figure rather than a second setting, because the vendor publishes two
    numbers for two sets of credentials and the constraint that applies is a fact about the
    request, not about the deployment. NCBI is the case this exists for: 3 requests/second
    unauthenticated and 10 authenticated, both published and both confirmed by the response's
    own `X-RateLimit-Limit`. `None` means the vendor documents one rate for all callers, which
    is every other row here.
    """

    def retry_delay_seconds(self, *, authenticated: bool) -> float:
        """How long after a refusal that stated no wait the gate can admit the same vendor again.

        The longer of the cooldown that refusal earned and one token's refill, so a caller that
        retries after this long finds the gate open rather than refused for want of a token.
        """
        cooldown = (
            self.rate_limit_penalty_seconds
            if self.rate_limit_penalty_seconds is not None
            else self.penalty_seconds
        )
        return max(cooldown, 1.0 / self.rate_for(authenticated=authenticated))

    def rate_for(self, *, authenticated: bool) -> float:
        """The documented rate that applies to a caller.

        An authenticated caller is held to the authenticated figure only where the vendor
        publishes one; otherwise the anonymous figure stands, so adding a credential can never
        *lower* a ceiling by accident.
        """
        if authenticated and self.keyed_rate_per_second is not None:
            return self.keyed_rate_per_second
        return self.rate_per_second


POLICIES: Final[Mapping[str, ProviderPolicy]] = {
    # §2.2: "max 1 request per 3 seconds ... single connection at a time, aggregated across
    # all machines under one operator's control". No margin: the figure is already a floor
    # and a violation risks access. Burst 1 because 2 would breach the per-3-second rule.
    # `interactive_reserve` is 0 because with one slot a reserve could only mean "background
    # may never call arXiv", which would silently delete it from Deep Research; first-come
    # changes nothing about the vendor's rule, which the lease and the refill already hold.
    "arxiv": ProviderPolicy(
        vendor="arxiv",
        rate_per_second=1.0 / 3.0,
        burst=1,
        single_flight=True,
        interactive_reserve=0,
    ),
    # DOAJ's own API FAQ: "a rate limit of two requests per second on all API routes", with
    # bursts of up to five queued. This row previously held 1.0/2 on the reasoning that
    # "system-wide" does not say whose system, and a probe run's `403`s were read as that limit
    # being enforced. They were not: DOAJ's edge answers `403` to any `User-Agent` containing
    # `bot` and `200` to one without it (re-measured 2026-10-06), and overrunning the rate
    # itself produces a transient `502` (`providers/doaj.py`). The limit is still real, and the
    # documented figure is used, with the documented burst.
    "doaj": ProviderPolicy(vendor="doaj", rate_per_second=2.0, burst=5),
    # NCBI's E-utilities usage guidelines: "no more than three URL requests per second" without a
    # key and "up to 10 requests per second by default" with one, each confirmed by the
    # `X-RateLimit-Limit` header on a live response (3 keyless, 10 keyed). The row previously
    # held 3.0 unconditionally, which held a keyed deployment to a third of what NCBI grants it.
    # `keyed_rate_per_second` is the documented second figure, and `ProviderPacer` selects it
    # from whether the provider is authenticated rather than from a separate setting.
    "pubmed": ProviderPolicy(
        vendor="pubmed",
        rate_per_second=3.0,
        burst=2,
        requests_per_call=2,
        keyed_rate_per_second=10.0,
    ),
    # §3.2: OpenAlex publishes 100 requests/second and Eulen is held far below it, so the
    # constraint that binds is the money: the key is mandatory and $1/day buys 1,000 search
    # calls at $0.001. So the allowance is the documented constraint and the rate is
    # §21.4's norm. 900 = 1,000 x 0.9, the margin covering counter-window differences, and
    # it caps spend at $0.90/day. Identifier lookups are free and reserve with
    # `metered=False`, so they never consume it (`openalex.py:140-145` against `:174-183`).
    "openalex": ProviderPolicy(
        vendor="openalex",
        rate_per_second=EULEN_DEFAULT_REQUESTS_PER_SECOND,
        burst=2,
        daily_calls=900,
    ),
    # §2.6: free Basic tier is "500 hits/day, throttled at 100 hits/min". 100/60 = 1.6667/s.
    # 400 = 500 x 0.8, the wider margin because the plan allowance may be shared by other
    # traffic on the same key.
    "springer": ProviderPolicy(
        vendor="springer", rate_per_second=100.0 / 60.0, burst=2, daily_calls=400
    ),
    # §3.3 found no numeric limit; Crossref's access docs now state one per pool (Public 5/s and
    # 1 concurrent, Polite 10/s and 3) and its live response headers state 1/s and 1 concurrent
    # without a `mailto`, 3/s and 3 with one (read 2026-10-06). The polite pool is entered by
    # contact address, which this provider sends when `CROSSREF_CONTACT_EMAIL` is set. §21.4's
    # norm is under every one of those. Burst 2 is derived, not
    # chosen: one token for the turn path and one the background sweep may spend, which is
    # what `interactive_reserve` means — the sweep therefore paces itself and can never take
    # a turn's token.
    "crossref": ProviderPolicy(
        vendor="crossref", rate_per_second=EULEN_DEFAULT_REQUESTS_PER_SECOND, burst=2
    ),
    # CORE publishes no rate in its v3 specification. Its responses carry `X-RateLimit-Limit: 500`
    # with a `Remaining` that falls under concurrency (500 -> 498 across ten parallel requests) and
    # recovers within seconds, and twenty sequential plus twenty parallel searches were all answered
    # `200` (2026-09-30): a window far looser than this. So the vendor's figure is not taken from
    # that header, whose window is unstated, and the ceiling is §21.4's norm. Burst 2 is the
    # `crossref` derivation: a turn's token and one the background path may spend. A search is one
    # request per rung and a consultation walks at most two, so a call is bounded by the same
    # `max_calls` ceiling as OpenAlex's.
    "core": ProviderPolicy(
        vendor="core", rate_per_second=EULEN_DEFAULT_REQUESTS_PER_SECOND, burst=2
    ),
    # "The introductory rate limit for an API key is 1 RPS on all endpoints" (the product page,
    # 2026-09-30): cumulative across endpoints, so one row for every request to the host and one
    # HTTP request per token (`semanticscholar.py` makes exactly one per search). Burst 1 because
    # any more admits two requests inside one second, which is the limit. The rate is 1/1.1 rather
    # than 1: the vendor counts in its clock and Eulen spaces in a broker's, and a request that
    # arrives 50 ms early is a violation of a figure that is already a floor. `interactive_reserve`
    # is 0 because one token cannot be shared with a background caller that may never spend it.
    #
    # The `429` penalty is the refill interval, not a minute: measured 2026-09-30, the gateway
    # refuses 27-50 % of keyed requests whatever their spacing (down to one every 25 s), from a
    # mobile address and a datacenter alike, so the refusal carries no information about Eulen's
    # rate and cooling down for a minute would only convert the vendor's load-shedding into the
    # source's absence. A rejected key (`403`) still takes the full `penalty_seconds`.
    "semanticscholar": ProviderPolicy(
        vendor="semanticscholar",
        rate_per_second=1.0 / 1.1,
        burst=1,
        interactive_reserve=0,
        rate_limit_penalty_seconds=1.1,
    ),
    # 50 req/s published on the Search plan. A tenth of it, because headroom on a call that
    # happens once per turn is free.
    # Burst is one second of the rate, matching what the rung-5 gate already derived.
    "brave": ProviderPolicy(vendor="brave", rate_per_second=5.0, burst=5),
    # Tavily publishes 100 requests a minute for a Development key and 1,000 for a Production
    # key (docs.tavily.com/documentation/rate-limits, read 2026-10-06); the conservative default
    # of 60 a minute is under both. The gap to Brave is a real consequence of the provider
    # choice and is recorded in §32.11.
    "tavily": ProviderPolicy(
        vendor="tavily", rate_per_second=EULEN_DEFAULT_REQUESTS_PER_SECOND, burst=2
    ),
    # Rung 4's vendor (§10.9). Its plan's published limit was not established when this table
    # was written, so it takes the default rather than a guess, and the row exists so that no
    # outbound content vendor is left unpaced. `requests_per_call` is 5 because one turn makes
    # one `search_papers` and up to `papers.MAX_PAPERS_READ` calls to `read_paper`, so the
    # burst has to cover all five or the rung would throttle itself.
    "firecrawl": ProviderPolicy(
        vendor="firecrawl",
        rate_per_second=EULEN_DEFAULT_REQUESTS_PER_SECOND,
        burst=5,
        requests_per_call=5,
    ),
}
"""Every outbound content vendor Eulen calls, and the ceiling it is held to."""

KNOWN_VENDORS: Final[frozenset[str]] = frozenset(POLICIES)
"""The closed set, so a disabled-vendor list can be validated and a new provider cannot be
added without a policy."""


class UnknownProviderError(ValueError):
    """A vendor was asked for that has no policy.

    Raised at construction rather than at request time: a provider added to the stack without
    a row here would otherwise be unpaced, which is the defect this module exists to close,
    and it would be invisible until a vendor complained.
    """

    def __init__(self, vendor: str) -> None:
        self.vendor = vendor
        super().__init__(
            f"No pacing policy for {vendor!r}. Every provider in the stack needs a row in "
            f"POLICIES; known vendors are {sorted(KNOWN_VENDORS)}."
        )


class PacingRefusal(StrEnum):
    """Why a call was not made. A reason code, not free text, because §25.3 monitors it."""

    COOLDOWN = "cooldown"
    """The vendor signalled overload and Eulen is leaving it alone until a stated time."""

    RATE = "rate"
    """The vendor's configured rate for this instant is spent."""

    DAILY_BUDGET = "daily_budget"
    """The vendor's allowance for this UTC day is spent — its call allowance, or its
    account's spend ceiling (`eulen.accounts.fuse`). A financial ceiling, not a load one, and
    the only refusal that will not clear within the hour."""

    SINGLE_FLIGHT = "single_flight"
    """The vendor permits one request at a time and another replica is holding it."""


@dataclass(frozen=True, slots=True)
class PacingDecision:
    """Whether one call may be made now."""

    allowed: bool
    refusal: PacingRefusal | None = None
    retry_in_ms: int | None = None
    """How long until the refusal could clear, where the broker knows. **Diagnostic only**:
    nothing waits on it, because every penalty exceeds the descent budget (see the module
    docstring) and a wait inside a turn is charged to the rungs below it."""


class _Report(StrEnum):
    """What happened to a call that was allowed, for the adaptive half."""

    SUCCESS = "success"
    FAILURE = "failure"
    SIGNAL = "signal"
    REJECTED = "rejected"
    """A `401`/`403`. Recorded to the broker as a `signal`; kept apart here so its cooldown is
    `penalty_seconds` even where a bare `429` earns a shorter one."""
    CANCELLED = "cancelled"


_RESERVE: Final = """
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local daily_cap = tonumber(ARGV[3])
local lease_ms = tonumber(ARGV[4])
local metered = tonumber(ARGV[5])
local background = tonumber(ARGV[6])
local reserve = tonumber(ARGV[7])

local t = redis.call('TIME')
local seconds = tonumber(t[1])
local now = seconds * 1000 + math.floor(tonumber(t[2]) / 1000)
local day = math.floor(seconds / 86400)

local state = redis.call(
  'HMGET', KEYS[1],
  'tokens', 'at', 'day', 'used', 'lease_until', 'cooldown_until', 'fails'
)
local tokens = tonumber(state[1])
local at = tonumber(state[2])
local stored_day = tonumber(state[3])
local used = tonumber(state[4]) or 0
local lease_until = tonumber(state[5]) or 0
local cooldown_until = tonumber(state[6]) or 0
local fails = tonumber(state[7]) or 0

if stored_day == nil or stored_day ~= day then
  stored_day = day
  used = 0
end

if tokens == nil then
  tokens = capacity
  at = now
elseif now > at then
  tokens = math.min(capacity, tokens + (now - at) * refill)
  at = now
end

local allowed = 0
local reason = 'ok'
local hint = 0

if cooldown_until > now then
  reason = 'cooldown'
  hint = cooldown_until - now
elseif lease_ms > 0 and lease_until > now then
  reason = 'single_flight'
  hint = lease_until - now
elseif metered == 1 and daily_cap > 0 and used >= daily_cap then
  reason = 'daily_budget'
else
  local floor = 0
  if background == 1 then
    floor = reserve
  end
  if tokens < floor + 1 then
    reason = 'rate'
  else
    allowed = 1
    tokens = tokens - 1
    if metered == 1 and daily_cap > 0 then
      used = used + 1
    end
    if lease_ms > 0 then
      lease_until = now + lease_ms
    end
  end
end

redis.call(
  'HSET', KEYS[1],
  'tokens', string.format('%.9f', tokens),
  'at', at, 'day', stored_day, 'used', used,
  'lease_until', lease_until, 'cooldown_until', cooldown_until, 'fails', fails
)

local ttl = math.max(
  (day + 1) * 86400000 - now + 60000,
  cooldown_until - now + 1000,
  lease_until - now + 1000,
  60000
)
redis.call('PEXPIRE', KEYS[1], ttl)

return {allowed, reason, hint}
"""
"""The whole decision, evaluated atomically against one key.

**A refusal spends nothing.** No token, no unit of the day's allowance, no lease — so a
cooled-down provider does not creep towards its daily cap while it is not being called.

**`string.format('%.9f', …)` on the way out, and a fixed-notation string on the way in, and
both halves are load-bearing.** Redis's Lua reads numbers with `tonumber`, which **does not
understand exponent notation** — `tonumber('1e-06')` is `nil` while `tonumber('0.000001')` is
not — and writes them with `tostring`, which *uses* exponent notation for small magnitudes. A
balance of a millionth of a token would therefore round-trip to `1e-06`, `tonumber` would find
`nil`, and this script would read that as a fresh bucket and refill it to full: the limit
over-granting silently instead of holding. Formatting with `%.9f` removes the notation from the
balance entirely, and `ProviderPacer._take` formats the refill rate the same way for the same
reason — Python's own `repr` switches to exponent notation below `1e-4`, which is a vendor rate
of `0.1/s` and below. Both were found by running this against a real broker; an in-process fake
sharing a general-purpose Lua interpreter parses `1e-06` happily, which is why the notation is
eliminated rather than relied on.

**The expiry is derived, never a fixed window.** It covers the longest of: the rest of the
UTC day (so an allowance cannot silently reset early), any active cooldown and any held
lease, and a minute of slack for an idle vendor. `PEXPIRE` is refreshed on every call, so an
idle key survives exactly as long as its longest-lived piece of state deserves.
"""

_REPORT: Final = """
local penalty_ms = tonumber(ARGV[1])
local threshold = tonumber(ARGV[2])
local kind = ARGV[3]
local release = tonumber(ARGV[4])

local t = redis.call('TIME')
local seconds = tonumber(t[1])
local now = seconds * 1000 + math.floor(tonumber(t[2]) / 1000)
local day = math.floor(seconds / 86400)

local state = redis.call(
  'HMGET', KEYS[1], 'cooldown_until', 'fails', 'lease_until', 'day', 'used'
)
local cooldown_until = tonumber(state[1]) or 0
local fails = tonumber(state[2]) or 0
local lease_until = tonumber(state[3]) or 0
local stored_day = tonumber(state[4])
local used = tonumber(state[5]) or 0

if stored_day == nil or stored_day ~= day then
  stored_day = day
  used = 0
end

if kind == 'success' then
  fails = 0
elseif kind == 'cancelled' then
  fails = fails
elseif kind == 'failure' then
  fails = fails + 1
  if threshold > 0 and fails >= threshold then
    fails = 0
    if penalty_ms > 0 then
      cooldown_until = math.max(cooldown_until, now + penalty_ms)
    end
  end
else
  fails = 0
  if penalty_ms > 0 then
    cooldown_until = math.max(cooldown_until, now + penalty_ms)
  end
end

if release == 1 then
  lease_until = 0
end

redis.call(
  'HSET', KEYS[1],
  'cooldown_until', cooldown_until, 'fails', fails, 'lease_until', lease_until,
  'day', stored_day, 'used', used
)

local ttl = math.max(
  (day + 1) * 86400000 - now + 60000,
  cooldown_until - now + 1000,
  lease_until - now + 1000,
  60000
)
redis.call('PEXPIRE', KEYS[1], ttl)

return cooldown_until
"""
"""The adaptive half: what a call that *was* allowed taught Eulen about the vendor.

**`math.max` on the cooldown, so a shorter penalty can never cut a longer one short.** A
`Retry-After` of five seconds arriving while a three-hundred-second cooldown is running must
not release the vendor early.

**`cancelled` neither counts nor clears.** A turn that was cancelled mid-request says nothing
about the vendor, and it is not a success either — so the only thing it does is release the
lease below, which is what makes cancellation safe for arXiv.
"""


class ProviderPacer:
    """The one gate every outbound content API call passes through.

    Constructed once per process and shared by every rung and job (§32.73), because the
    ceiling it enforces belongs to the fleet rather than to a request: two replicas each
    holding to half a limit between them is exactly the state a vendor's limit forbids, and
    §30.1 scales the `api` role horizontally.
    """

    def __init__(
        self,
        connection: RedisConnection,
        *,
        policies: Mapping[str, ProviderPolicy] = POLICIES,
        fuse: SpendFuse | None = None,
    ) -> None:
        self._connection = connection
        self._policies = dict(policies)
        self._fuse = fuse
        """The company-wide spend fuse (`eulen.accounts.fuse`): a vendor whose account has
        reached its daily ceiling is refused as `DAILY_BUDGET`, like one whose call allowance
        is spent, before the rate is even consulted."""
        self._take_script: AsyncScript | None = None
        self._record_script: AsyncScript | None = None

    def policy(self, vendor: str) -> ProviderPolicy:
        """One vendor's ceiling. Raises rather than defaulting, for `UnknownProviderError`'s
        reason: an unpaced provider is the defect, and a silent default would hide it."""
        try:
            return self._policies[vendor]
        except KeyError:
            raise UnknownProviderError(vendor) from None

    @asynccontextmanager
    async def reserve(
        self,
        vendor: str,
        *,
        timeout_seconds: float,
        metered: bool = True,
        background: bool = False,
        authenticated: bool = False,
    ) -> AsyncIterator[PacingDecision]:
        """Reserve the right to make one call, and report what happened to it.

        **A context manager rather than a pair of calls, so nothing can be forgotten.** A
        lease that has to be released by hand and a failure that has to be reported by hand
        are two obligations every call site would have to remember on its exception path;
        `async with` discharges both on success, on failure and on cancellation.

        `timeout_seconds` is the caller's own bound on the call — its slice of the descent
        deadline, or a job's per-request timeout. It sizes the single-flight lease, which is
        why the lease cannot expire while a request is still running.

        `background` marks work that no student is waiting on: the retraction sweep, §14.3's
        recurring monitoring, Deep Research's many batches. It may not spend
        `interactive_reserve`, so background work can never take the last token a turn needs
        — which is also how Deep Research's amplification is stopped from starving the core
        path without any second mechanism.

        **Only the provider-error family is read as a verdict on the vendor.** A `429` or a
        rejected credential is a signal and cools the vendor down at once; a transport
        failure or one of our own slice timeouts counts towards `failure_threshold`; anything
        else — a bug in this process, a database failure on the way to the call, a cancelled
        turn — leaves the vendor's state exactly as it was. That last rule is why a
        credit-reservation failure can sit inside the manager without being misread as a
        vendor outage.
        """
        policy = self.policy(vendor)
        account = billed_as(vendor)
        if (
            self._fuse is not None
            and account is not None
            and await self._fuse.closed(account.value, datetime.now(UTC))
        ):
            yield PacingDecision(allowed=False, refusal=PacingRefusal.DAILY_BUDGET)
            return
        decision = await self._take(
            policy,
            timeout_seconds=timeout_seconds,
            metered=metered,
            background=background,
            authenticated=authenticated,
        )
        if not decision.allowed:
            yield decision
            return

        outcome = _Report.SUCCESS
        retry_after: str | None = None
        try:
            yield decision
        except asyncio.CancelledError:
            outcome = _Report.CANCELLED
            raise
        except ProviderRateLimitedError as error:
            outcome = _Report.SIGNAL
            retry_after = error.retry_after
            raise
        except ProviderRejectedError:
            outcome = _Report.REJECTED
            raise
        except ProviderError:
            outcome = _Report.FAILURE
            raise
        except Exception:
            outcome = _Report.CANCELLED
            raise
        finally:
            await self._report(policy, outcome, retry_after=retry_after)

    async def _take(
        self,
        policy: ProviderPolicy,
        *,
        timeout_seconds: float,
        metered: bool,
        background: bool,
        authenticated: bool,
    ) -> PacingDecision:
        if not self._connection.is_configured:
            return PacingDecision(allowed=True)

        lease_ms = max(1000, int(timeout_seconds * 1000)) if policy.single_flight else 0
        try:
            allowed, reason, hint = await self._taker()(
                keys=[self._key(policy.vendor)],
                args=[
                    policy.burst,
                    fixed_decimal(policy.rate_for(authenticated=authenticated) / 1000.0),
                    policy.daily_calls or 0,
                    lease_ms,
                    1 if metered else 0,
                    1 if background else 0,
                    policy.interactive_reserve,
                ],
            )
        except Exception:
            # Fail open, with the reason named. §21.4 makes the same trade for the same
            # argument: pacing protects third parties from Eulen, and a broker that cannot
            # be reached is not a reason for retrieval to stop.
            logger.warning(
                "Provider pacing could not be evaluated; the call proceeds unpaced",
                exc_info=True,
                extra={"provider_vendor": policy.vendor},
            )
            return PacingDecision(allowed=True)

        if int(allowed) == 1:
            return PacingDecision(allowed=True)
        decision = PacingDecision(
            allowed=False,
            refusal=PacingRefusal(str(reason)),
            retry_in_ms=int(hint) if int(hint) > 0 else None,
        )
        # One line here and one per fan-out in rung 3, at different levels: this is the
        # diagnostic that says *why* a vendor was not asked, and it is DEBUG because a
        # refusal inside a fan-out is already reported by the caller that had to cope with it.
        logger.debug(
            "A provider call was refused by Eulen's own pacing",
            extra={
                "provider_vendor": policy.vendor,
                "provider_refusal": decision.refusal.value if decision.refusal else "",
                "provider_retry_in_ms": decision.retry_in_ms,
            },
        )
        return decision

    async def _report(
        self,
        policy: ProviderPolicy,
        outcome: _Report,
        *,
        retry_after: str | None,
    ) -> None:
        if not self._connection.is_configured:
            return

        penalty = policy.penalty_seconds
        if outcome is _Report.SIGNAL:
            if policy.rate_limit_penalty_seconds is not None:
                penalty = policy.rate_limit_penalty_seconds
            if retry_after is not None:
                delay = retry_after_delay(retry_after)
                if delay is not None:
                    # The header is an instruction: obey it rather than the default, and cap it
                    # so a hostile or mistaken value costs one turn's coverage, not a week's
                    # (throttle.MAX_COOLDOWN).
                    penalty = delay.total_seconds()
        penalty = min(penalty, MAX_COOLDOWN.total_seconds())
        # The broker knows two verdicts on a vendor's behaviour; a rejection is the second kind.
        kind = _Report.SIGNAL if outcome is _Report.REJECTED else outcome

        try:
            await self._recorder()(
                keys=[self._key(policy.vendor)],
                args=[
                    int(penalty * 1000),
                    policy.failure_threshold,
                    kind.value,
                    1 if policy.single_flight else 0,
                ],
            )
        except Exception:
            # Reporting cannot be allowed to raise: it runs inside a `finally`, and raising
            # there would replace a provider's real error with a broker error. The lease has
            # its own expiry precisely so that a lost report is a delay rather than a lock.
            logger.warning(
                "A provider outcome could not be recorded against its pacing state",
                exc_info=True,
                extra={"provider_vendor": policy.vendor, "provider_outcome": outcome.value},
            )

    def _key(self, vendor: str) -> str:
        return namespaced_key(KeyRole.CACHE, SEGMENT, vendor)

    def _taker(self) -> AsyncScript:
        """The reservation script, registered on first use.

        Lazy because `register_script` performs a `SCRIPT LOAD` round trip, and a process
        that never calls a vendor should never touch the broker for this.
        """
        if self._take_script is None:
            self._take_script = self._connection.client.register_script(_RESERVE)
        return self._take_script

    def _recorder(self) -> AsyncScript:
        if self._record_script is None:
            self._record_script = self._connection.client.register_script(_REPORT)
        return self._record_script


def policy_for(vendor: str) -> ProviderPolicy:
    """One vendor's policy, for callers that need the number rather than the gate.

    The §33.1 evaluation harness reads its own pacing from here rather than from a setting of
    its own, which is what keeps a benchmark from measuring a limit the product does not have.
    """
    try:
        return POLICIES[vendor]
    except KeyError:
        raise UnknownProviderError(vendor) from None


__all__ = [
    "EULEN_DEFAULT_REQUESTS_PER_SECOND",
    "KNOWN_VENDORS",
    "POLICIES",
    "SEGMENT",
    "PacingDecision",
    "PacingRefusal",
    "ProviderPacer",
    "ProviderPolicy",
    "UnknownProviderError",
    "policy_for",
]
