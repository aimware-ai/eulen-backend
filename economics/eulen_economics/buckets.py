"""The token-bucket enforcement algorithm recommended in
doc/USAGE_LIMIT_RESEARCH.md Part 1.4: two independent, continuously-
refilling buckets (5-hour, 5-day) per pool per user, checked and debited
together on every request (most-restrictive-wins), plus a separate,
non-time-based overage ledger drawn down only after a pool's own two
buckets are exhausted.

This is a direct, executable implementation of that recommendation, not a
simplification of it -- the same object model is designed to be reusable
directly in the eventual backend implementation, not thrown away after
simulation.

**Two pools, not one.** EULEN_BACKEND_ARCHITECTURE.md Sec 18.2 is
authoritative: attachments and text share one general pool, and web search
draws a separate, distinct quota, enforced by "the same token-bucket
mechanism ... over the same 5-hour and 5-day windows -- a third and fourth
bucket keyed to the same user, not a different algorithm." That is exactly
what `UserBucketAccount` now holds. This package previously modelled one
pool, which that document records as a gap in this package (its Sec 33.2
item 9) rather than in the architecture; this module closes it.

**The overage ledger is shared between the pools, and deliberately so.**
Sec 18.7 makes overage "a third, non-time-based ledger -- topped up by
purchase, never by refill", and nothing splits it per pool. A student who
has bought credits and then exhausts their web-search window keeps
searching against those credits, exactly as they keep messaging; a
per-pool overage ledger would be a second purchase decision to explain for
no protection the first one does not already give.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

FIVE_HOURS_SECONDS = 5 * 3600.0
FIVE_DAYS_SECONDS = 5 * 24 * 3600.0


class Pool(str, Enum):
    """The two independent budgets of EULEN_BACKEND_ARCHITECTURE.md Sec 18.2.

    GENERAL carries text messages, attachments, Council and Deep Research.
    WEB_SEARCH carries web-search calls and nothing else. They are surfaced
    to the student as two budgets rather than one combined bar, so a
    student who is out of web search but not out of messages is never told
    they are "out".
    """

    GENERAL = "general"
    WEB_SEARCH = "web_search"


@dataclass
class TokenBucket:
    """One rolling-window bucket. Capacity regenerates continuously (not in
    a lump at a reset instant), matching Anthropic's own stated token-bucket
    design for its Messages API (doc/USAGE_LIMIT_RESEARCH.md Part 1.3)."""

    capacity: float
    window_seconds: float
    _balance: float = field(init=False, repr=False)
    _last_refill: float = field(default=0.0, repr=False)

    def __post_init__(self) -> None:
        if self.capacity < 0:
            raise ValueError("capacity must be non-negative")
        if self.window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self._balance = self.capacity

    @property
    def refill_rate_per_second(self) -> float:
        return self.capacity / self.window_seconds

    def refill(self, now: float) -> None:
        elapsed = now - self._last_refill
        if elapsed <= 0:
            return
        self._balance = min(
            self.capacity, self._balance + elapsed * self.refill_rate_per_second
        )
        self._last_refill = now

    def can_afford(self, cost: float) -> bool:
        return self._balance >= cost

    def debit(self, cost: float) -> None:
        self._balance -= cost

    @property
    def balance(self) -> float:
        return self._balance


@dataclass
class OverageLedger:
    """A purchased-credit balance, topped up by real payment, drawn down
    only after a pool's two rolling-window buckets are exhausted. Not
    time-based -- a plain balance, per AIMWARE_CONCEPT.md Sec 4.8.3's
    overage model."""

    balance: float = 0.0

    def top_up(self, credits: float) -> None:
        if credits < 0:
            raise ValueError("cannot top up a negative amount")
        self.balance += credits

    def can_afford(self, cost: float) -> bool:
        return self.balance >= cost

    def debit(self, cost: float) -> None:
        self.balance -= cost


@dataclass
class PoolBuckets:
    """One pool's dual rolling windows: 5 hours and 5 days.

    Most-restrictive-wins is a property of the pair, so the pair is an
    object -- an account holding four loose buckets would let a caller
    check one pool's 5-hour bucket against the other pool's 5-day one, and
    that mistake is invisible in a diff.
    """

    bucket_5h: TokenBucket
    bucket_5d: TokenBucket

    def refill(self, now: float) -> None:
        self.bucket_5h.refill(now)
        self.bucket_5d.refill(now)

    def can_afford(self, cost: float) -> bool:
        return self.bucket_5h.can_afford(cost) and self.bucket_5d.can_afford(cost)

    def debit(self, cost: float) -> None:
        self.bucket_5h.debit(cost)
        self.bucket_5d.debit(cost)

    @property
    def binding_window(self) -> Literal["5h", "5d"]:
        """Which window has less balance -- i.e. which one binds first.

        Read after a refusal to say which budget the student actually ran
        out of, which is what Sec 18.8 requires the block message to name.
        """
        return "5h" if self.bucket_5h.balance <= self.bucket_5d.balance else "5d"


def make_pool(capacity_5h: float, capacity_5d: float) -> PoolBuckets:
    """One pool at the given capacities, on the standard 5h/5d windows."""
    return PoolBuckets(
        bucket_5h=TokenBucket(capacity=capacity_5h, window_seconds=FIVE_HOURS_SECONDS),
        bucket_5d=TokenBucket(capacity=capacity_5d, window_seconds=FIVE_DAYS_SECONDS),
    )


@dataclass
class SpendResult:
    allowed: bool
    source: Literal["rolling_window", "overage"] | None
    pool: Pool = Pool.GENERAL
    binding_window: Literal["5h", "5d"] | None = None


@dataclass
class UserBucketAccount:
    """One student's complete quota state: a general pool, a web-search
    pool, and one shared overage ledger.

    `try_spend` implements most-restrictive-wins within the named pool: a
    request is admitted only if BOTH of that pool's rolling-window buckets
    can afford it, falling back to the shared overage ledger if either is
    exhausted. The other pool is not consulted and is not debited -- that
    independence is the whole point of there being two.
    """

    general: PoolBuckets
    web_search: PoolBuckets
    overage: OverageLedger = field(default_factory=OverageLedger)

    def pool(self, pool: Pool) -> PoolBuckets:
        return self.web_search if pool is Pool.WEB_SEARCH else self.general

    def try_spend(
        self, now: float, cost: float, pool: Pool = Pool.GENERAL
    ) -> SpendResult:
        buckets = self.pool(pool)
        buckets.refill(now)

        if buckets.can_afford(cost):
            buckets.debit(cost)
            return SpendResult(allowed=True, source="rolling_window", pool=pool)

        if self.overage.can_afford(cost):
            self.overage.debit(cost)
            return SpendResult(allowed=True, source="overage", pool=pool)

        return SpendResult(
            allowed=False,
            source=None,
            pool=pool,
            binding_window=buckets.binding_window,
        )


def make_account(
    bucket_5h_credits: float,
    bucket_5d_credits: float,
    web_search_5h_credits: float = 0.0,
    web_search_5d_credits: float = 0.0,
) -> UserBucketAccount:
    """Convenience constructor: build a fresh UserBucketAccount at the given
    capacities, with standard 5-hour / 5-day windows in seconds.

    The web-search capacities default to zero rather than to the general
    ones. A default that silently granted a web-search allowance nobody
    configured would be exactly the invented number Sec 33.2 item 8 says
    does not exist yet; zero is refusal, which is visible.
    """
    return UserBucketAccount(
        general=make_pool(bucket_5h_credits, bucket_5d_credits),
        web_search=make_pool(web_search_5h_credits, web_search_5d_credits),
    )
