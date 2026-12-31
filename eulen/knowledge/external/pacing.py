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

**Every number is derived, and the four derivations are distinguishable**:

* `vendor` — the vendor publishes a figure and Eulen takes it, with a stated margin where the
  figure is ambiguous or the cost of being wrong is a block.
* `financial` — the vendor's limit is a price and an allowance, so the ceiling is arithmetic
  on their own published numbers (OpenAlex: $1/day ÷ $0.001/search; Springer: 500 hits/day).
* `eulen-default` — the vendor publishes no figure at all. Then the ceiling is
  `EULEN_DEFAULT_REQUESTS_PER_SECOND`, which is §21.4's own norm of one request per second —
  a number this codebase already argues for — rather than a figure invented here.
* `conservative` — the vendor's limit depends on a plan or a tier Eulen does not rely on, so the
  ceiling is the lowest figure the vendor documents for any plan or registered tier (Firecrawl's
  Free plan, CORE's lowest registered tiers) and moves only when a decision names the tier.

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

**Inside a turn a refusal is a skip, never a wait.** Every penalty in the table is longer than
the whole ≤8-second descent budget — 60 seconds by default, longer where a vendor states the
length of its own block — so a wait could not succeed even if the deadline allowed one. A
refused provider is simply not asked. Only the retraction sweep (`jobs._slot`), which nobody
waits for, waits, and only for a spent rate to refill.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final

from redis.commands.core import AsyncScript

from eulen.accounts.fuse import SpendFuse
from eulen.accounts.pricing.vendors import billed_as
from eulen.data.redis import KeyRole, RedisConnection, namespaced_key
from eulen.knowledge.external.providers import (
    ProviderError,
    ProviderRateLimitedError,
    ProviderRejectedError,
)
from eulen.knowledge.external.throttle import MAX_COOLDOWN
from eulen.security.ratelimit import fixed_decimal
from eulen.services.backoff import retry_after_delay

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

    max_in_flight: int = 0
    """How many requests may be in flight at once across all of Eulen's machines, or `0` for no
    bound. The general form of `single_flight` for a vendor whose plan states a number of
    concurrent browsers or connections: each admitted call holds one slot until its context
    exits, and a slot a dead process stranded expires with the call's own timeout. A refusal is
    `CONCURRENCY` and, like every refusal here, spends nothing."""

    monthly_credits: int | None = None
    """Vendor credits Eulen may spend per UTC calendar month, fleet-wide, or `None`. Counted in
    the vendor's own unit rather than in calls, because a call's price varies: a reservation
    holds the credits it could consume (`reserve(credit_hold=…)`) and `refund` returns what the call
    did not use. A call that holds no credits is never refused for the month's sake."""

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
    never exceeded. A `Retry-After` the vendor *does* state is still obeyed in full, and a refused
    account (`401`, `402`, `403`) still takes `penalty_seconds`: only the unexplained refusal is
    short.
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
    # it caps spend at $0.90/day.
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
    # DataCite's documentation states no numeric rate at all. Its only operational request is
    # that a client identify itself with a `User-Agent` and a contact URL, which the shared
    # client already sends (`config.fetch_user_agent`); measured 2026-10-18, its responses
    # carried no `X-RateLimit-*` headers either, so there is no vendor-reported figure to take.
    # This row is therefore the `eulen-default` derivation — §21.4's own norm rather than a
    # number invented here — and it is deliberately equal to Crossref's: the two are consulted
    # as one pair of lookups about the same work (`external.preprint_resolution`), so a tighter
    # ceiling on the second would be a limit on the one answer Eulen has no other route to.
    # Burst 2 for Crossref's stated reason: one token for the turn path, one a background
    # caller may spend under `interactive_reserve`.
    "datacite": ProviderPolicy(
        vendor="datacite", rate_per_second=EULEN_DEFAULT_REQUESTS_PER_SECOND, burst=2
    ),
    # CORE's API documentation (api.core.ac.uk/docs/v3, "Rate limits", read 2026-10-06) states a
    # token allowance per registration tier: anonymous 100 a day and 10 a minute, a registered
    # personal user 1,000 a day and 25 a minute, a registered academic user outside a supporting
    # institution 5,000 a day and 10 a minute, and a supporting institution or a non-academic
    # organisation "about 200k" a day on average. Which tier Eulen's key is on is not established,
    # so the row holds to the **lowest figure the documentation gives each way**, and moves only
    # when the tier is named: 10 a minute (the anonymous and the non-supporting academic tier) and
    # 1,000 a day (the personal tier).
    #
    # **The unit is tokens, and one of Eulen's searches costs one.** A `200` from a field-expression
    # search of exactly this shape cost one token in the `x-ratelimit-remaining` header (measured
    # 2026-10-06, an AND of two `(title:… OR abstract:…)` clauses and a three-way OR), against the
    # documentation's "3 to 5" for a complex call, so a call is counted as one and the daily figure
    # is halved rather than the call weighted: a vendor that states its day in tokens without
    # saying where the day starts may count a rolling 24 hours, and two consecutive UTC days of 500
    # can never exceed 1,000 in any 24 hours. Burst 1, because a bucket that held two would admit
    # twelve calls inside one minute. The rate is one per 6.6 s rather than one per 6: the vendor
    # counts in its clock and Eulen spaces in a broker's, and a call that arrives early is a
    # violation of a figure that is already a floor. `interactive_reserve` is 0 because one token
    # cannot be shared with a background caller that may never spend it.
    "core": ProviderPolicy(
        vendor="core",
        rate_per_second=1.0 / 6.6,
        burst=1,
        daily_calls=500,
        interactive_reserve=0,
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
    # The chat provider's Search API publishes 100 searches a second per account
    # (api-docs.deepseek.com/guides/search.md). A tenth of it, for the reason Brave's row gives.
    "deepseek": ProviderPolicy(vendor="deepseek", rate_per_second=10.0, burst=10),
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
    # Firecrawl, held to its **Free** plan whatever plan the account is on (founder decision,
    # 2026-10-06; the account is Standard — 100,000 credits a month, 25 concurrent browsers).
    # The Free plan is the conservative ceiling: a plan lapsing or being downgraded, or a loop
    # nobody has found, then meets a limit Eulen already keeps rather than a `429` or a `402`
    # from the vendor, and the figures below are what docs.firecrawl.dev/rate-limits and
    # docs.firecrawl.dev/billing publish for Free (read 2026-10-06). Rung 4's `search_papers` and
    # `read_paper`, the fetch ladder's rung-2 scrape and §14.3's monitoring all pass this one row.
    #
    # * **Rate.** Free allows 10 requests a minute on `/scrape` and on `/search`, and publishes
    #   no figure for the research index, so every call is counted against one bucket of 10. A
    #   bucket of capacity `burst` that refills at `r` admits `burst + 60 r` calls in a minute, so
    #   to never exceed 10 in any minute with a burst of 5 the refill is (10 - 5) / 60: five calls
    #   at once for one turn's own `search_papers` and `read_paper` calls, then one every 12 s.
    #   `requests_per_call` is 5 for that reason, and the burst may not be lower.
    # * **Concurrency.** Free allows 2 concurrent browsers; a job past that waits in Firecrawl's
    #   queue and the wait counts against the request's own timeout, so Eulen holds two slots
    #   fleet-wide and skips rather than queues, like every other refusal here.
    # * **Credits.** Free carries 1,000 credits a month. A scrape holds its worst case — the page
    #   plus one per parseable PDF page (`FirecrawlClient.scrape_credit_bound`) — and gives back
    #   what the response says it did not use; the research index bills nothing (measured at zero
    #   across 500 calls, `eval/launch/price_catalog_evidence.json`) so it holds none. The month is
    #   the UTC calendar month, not the account's billing cycle: this is Eulen's own ceiling, not
    #   a reading of the vendor's meter, and on a Standard account nothing here is a vendor limit.
    "firecrawl": ProviderPolicy(
        vendor="firecrawl",
        rate_per_second=(10 - 5) / 60.0,
        burst=5,
        requests_per_call=5,
        max_in_flight=2,
        monthly_credits=1000,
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

    CONCURRENCY = "concurrency"
    """Every slot of the vendor's concurrent-request allowance (`max_in_flight`) is held."""

    COST_CEILING = "cost_ceiling"
    """This student has reached what their plan's ceiling leaves for usage (§32.108)."""

    MONTHLY_BUDGET = "monthly_budget"
    """The credits this call would hold do not fit in what is left of the UTC month's allowance
    (`monthly_credits`). Like `DAILY_BUDGET`, it will not clear within the hour."""


@dataclass(frozen=True, slots=True)
class PacingDecision:
    """Whether one call may be made now."""

    allowed: bool
    refusal: PacingRefusal | None = None
    retry_in_ms: int | None = None
    """How long until the refusal could clear, where the broker knows. **Diagnostic only**:
    nothing waits on it, because every penalty exceeds the descent budget (see the module
    docstring)."""


class _Report(StrEnum):
    """What happened to a call that was allowed, for the adaptive half."""

    SUCCESS = "success"
    FAILURE = "failure"
    SIGNAL = "signal"
    REJECTED = "rejected"
    """A `401`, `402` or `403`. Recorded to the broker as a `signal`; kept apart here so its
    cooldown is `penalty_seconds` even where a bare `429` earns a shorter one."""
    CANCELLED = "cancelled"


_MONTH_OF: Final = """
local function month_of(seconds)
  local z = math.floor(seconds / 86400) + 719468
  local era = math.floor(z / 146097)
  local doe = z - era * 146097
  local yoe = math.floor((doe - math.floor(doe / 1460) + math.floor(doe / 36524)
    - math.floor(doe / 146096)) / 365)
  local doy = doe - (365 * yoe + math.floor(yoe / 4) - math.floor(yoe / 100))
  local mp = math.floor((5 * doy + 2) / 153)
  local month = mp + 3
  if mp >= 10 then
    month = mp - 9
  end
  local year = yoe + era * 400
  if month <= 2 then
    year = year + 1
  end
  return year * 12 + month
end
"""
"""A UTC calendar month as one integer (`year * 12 + month`), computed from the broker's own
epoch seconds with Hinnant's civil-from-days arithmetic.

Lua has no calendar, and a month is the one window here that is neither a fixed length nor
aligned to a day index, so it is derived rather than approximated as 30 days: an allowance
that reset on the wrong day would be a limit that is wrong by up to a month's worth of
drift. Every operation is integer floor division on non-negative numbers, which Lua's doubles
carry exactly.
"""

_RESERVE: Final = """
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local daily_cap = tonumber(ARGV[3])
local lease_ms = tonumber(ARGV[4])
local background = tonumber(ARGV[5])
local reserve = tonumber(ARGV[6])
local slots = tonumber(ARGV[7])
local slot_id = ARGV[8]
local slot_ms = tonumber(ARGV[9])
local monthly_cap = tonumber(ARGV[10])
local credits = tonumber(ARGV[11])

local t = redis.call('TIME')
local seconds = tonumber(t[1])
local now = seconds * 1000 + math.floor(tonumber(t[2]) / 1000)
local day = math.floor(seconds / 86400)
@@MONTH@@
local state = redis.call(
  'HMGET', KEYS[1],
  'tokens', 'at', 'day', 'used', 'lease_until', 'cooldown_until', 'fails',
  'month', 'month_used'
)
local tokens = tonumber(state[1])
local at = tonumber(state[2])
local stored_day = tonumber(state[3])
local used = tonumber(state[4]) or 0
local lease_until = tonumber(state[5]) or 0
local cooldown_until = tonumber(state[6]) or 0
local fails = tonumber(state[7]) or 0
local stored_month = tonumber(state[8])
local month_used = tonumber(state[9]) or 0

if stored_day == nil or stored_day ~= day then
  stored_day = day
  used = 0
end

local month = 0
if monthly_cap > 0 then
  month = month_of(seconds)
  if stored_month == nil or stored_month ~= month then
    stored_month = month
    month_used = 0
  end
end

local in_flight = 0
local soonest_slot = 0
if slots > 0 then
  local everything = redis.call('HGETALL', KEYS[1])
  for i = 1, #everything, 2 do
    if string.sub(everything[i], 1, 5) == 'slot:' then
      local until_ms = tonumber(everything[i + 1])
      if until_ms > now then
        in_flight = in_flight + 1
        if soonest_slot == 0 or until_ms < soonest_slot then
          soonest_slot = until_ms
        end
      else
        redis.call('HDEL', KEYS[1], everything[i])
      end
    end
  end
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
elseif slots > 0 and in_flight >= slots then
  reason = 'concurrency'
  hint = soonest_slot - now
elseif monthly_cap > 0 and credits > 0 and month_used + credits > monthly_cap then
  reason = 'monthly_budget'
elseif daily_cap > 0 and used >= daily_cap then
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
    if daily_cap > 0 then
      used = used + 1
    end
    if lease_ms > 0 then
      lease_until = now + lease_ms
    end
    if slots > 0 then
      redis.call('HSET', KEYS[1], 'slot:' .. slot_id, now + slot_ms)
    end
    if monthly_cap > 0 and credits > 0 then
      month_used = month_used + credits
    end
  end
end

redis.call(
  'HSET', KEYS[1],
  'tokens', string.format('%.9f', tokens),
  'at', at, 'day', stored_day, 'used', used,
  'lease_until', lease_until, 'cooldown_until', cooldown_until, 'fails', fails
)
if monthly_cap > 0 then
  redis.call('HSET', KEYS[1], 'month', stored_month, 'month_used', month_used)
end

local ttl = math.max(
  (day + 1) * 86400000 - now + 60000,
  cooldown_until - now + 1000,
  lease_until - now + 1000,
  60000
)
if monthly_cap > 0 then
  ttl = math.max(ttl, 32 * 86400000)
end
redis.call('PEXPIRE', KEYS[1], ttl)

return {allowed, reason, hint}
""".replace("@@MONTH@@", _MONTH_OF)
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
UTC day, or the longest month for a vendor with a monthly allowance (so an allowance cannot
silently reset early), any active cooldown and any held lease, and a minute of slack for an idle
vendor. `PEXPIRE` is refreshed on every call, so an idle key survives exactly as long as its
longest-lived piece of state deserves.
"""

_REPORT: Final = """
local penalty_ms = tonumber(ARGV[1])
local threshold = tonumber(ARGV[2])
local kind = ARGV[3]
local release = tonumber(ARGV[4])
local slot_id = ARGV[5]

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
if slot_id ~= '' then
  redis.call('HDEL', KEYS[1], 'slot:' .. slot_id)
end

redis.call(
  'HSET', KEYS[1],
  'cooldown_until', cooldown_until, 'fails', fails, 'lease_until', lease_until,
  'day', stored_day, 'used', used
)

local ttl = math.max(
  redis.call('PTTL', KEYS[1]),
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

**The expiry is only ever lengthened.** `_RESERVE` set one that outlives a monthly allowance,
which this script is not told of.
"""


_REFUND: Final = """
@@MONTH@@
local credits = tonumber(ARGV[1])

local t = redis.call('TIME')
local month = month_of(tonumber(t[1]))
local state = redis.call('HMGET', KEYS[1], 'month', 'month_used')

if tonumber(state[1]) ~= month then
  return 0
end

local used = math.max(0, (tonumber(state[2]) or 0) - credits)
redis.call('HSET', KEYS[1], 'month_used', used)
return used
""".replace("@@MONTH@@", _MONTH_OF)
"""Gives credits back to this UTC month's allowance, never below zero.

**Only within the month they were taken in.** A refund that lands after the month turned says
nothing about the new month's allowance, so it is dropped rather than subtracted from credits
it never held.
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
        self._refund_script: AsyncScript | None = None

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
        background: bool = False,
        authenticated: bool = False,
        credit_hold: int = 0,
        unanswered: set[str] | None = None,
    ) -> AsyncIterator[PacingDecision]:
        """Reserve the right to make one call, and report what happened to it.

        **A context manager rather than a pair of calls, so nothing can be forgotten.** A
        lease that has to be released by hand and a failure that has to be reported by hand
        are two obligations every call site would have to remember on its exception path;
        `async with` discharges both on success, on failure and on cancellation.

        `timeout_seconds` is the caller's own bound on the call — its slice of the descent
        deadline, or a job's per-request timeout. It sizes the single-flight lease, which is
        why the lease cannot expire while a request is still running.

        `credit_hold` is what the call could consume of the vendor's monthly allowance
        (`ProviderPolicy.monthly_credits`), held now and returned by `refund` for whatever the
        call turned out not to use. It is ignored for a vendor with no monthly allowance.

        `background` marks work that no student is waiting on: the retraction sweep, §14.3's
        recurring monitoring, Deep Research's many batches. It may not spend
        `interactive_reserve`, so background work can never take the last token a turn needs
        — which is also how Deep Research's amplification is stopped from starving the core
        path without any second mechanism.

        **Only the provider-error family is read as a verdict on the vendor.** A `429` or a
        rejected credential is a signal and cools the vendor down at once; a transport
        failure or one of our own slice timeouts counts towards `failure_threshold`, once for
        each turn: `unanswered` is the vendors that have failed the caller's turn, and a second
        failure of one of them says nothing new about it to everybody else; anything
        else — a bug in this process, a database failure on the way to the call, a cancelled
        turn — leaves the vendor's state exactly as it was. That last rule is why a
        credit-reservation failure can sit inside the manager without being misread as a
        vendor outage.
        """
        policy = self.policy(vendor)
        slot_id = uuid.uuid4().hex if policy.max_in_flight > 0 else ""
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
            background=background,
            authenticated=authenticated,
            credit_hold=credit_hold,
            slot_id=slot_id,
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
            if unanswered is not None:
                if vendor in unanswered:
                    outcome = _Report.CANCELLED
                unanswered.add(vendor)
            raise
        except Exception:
            outcome = _Report.CANCELLED
            raise
        finally:
            await self._report(policy, outcome, retry_after=retry_after, slot_id=slot_id)

    async def _take(
        self,
        policy: ProviderPolicy,
        *,
        timeout_seconds: float,
        background: bool,
        authenticated: bool,
        credit_hold: int,
        slot_id: str,
    ) -> PacingDecision:
        if not self._connection.is_configured:
            return PacingDecision(allowed=True)

        call_ms = max(1000, int(timeout_seconds * 1000))
        lease_ms = call_ms if policy.single_flight else 0
        try:
            allowed, reason, hint = await self._taker()(
                keys=[self._key(policy.vendor)],
                args=[
                    policy.burst,
                    fixed_decimal(policy.rate_for(authenticated=authenticated) / 1000.0),
                    policy.daily_calls or 0,
                    lease_ms,
                    1 if background else 0,
                    policy.interactive_reserve,
                    policy.max_in_flight,
                    slot_id,
                    call_ms,
                    policy.monthly_credits or 0,
                    max(0, credit_hold),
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
        slot_id: str,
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
                    slot_id,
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

    async def refund(self, vendor: str, unused: int) -> None:
        """Return credits a call held but did not use to the vendor's monthly allowance.

        Fails open and never raises, for `_report`'s reason: it runs after the call, and a broker
        that cannot be reached must not turn a finished scrape into an error. The cost of a lost
        refund is an allowance that is spent slightly early, which is the safe direction.
        """
        policy = self.policy(vendor)
        if unused <= 0 or policy.monthly_credits is None or not self._connection.is_configured:
            return
        try:
            await self._refunder()(keys=[self._key(vendor)], args=[unused])
        except Exception:
            logger.warning(
                "A provider's unused credits could not be returned to its monthly allowance",
                exc_info=True,
                extra={"provider_vendor": vendor},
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

    def _refunder(self) -> AsyncScript:
        if self._refund_script is None:
            self._refund_script = self._connection.client.register_script(_REFUND)
        return self._refund_script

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
