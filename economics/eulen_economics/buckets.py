"""The token-bucket enforcement algorithm recommended in
doc/USAGE_LIMIT_RESEARCH.md Part 1.4: two independent, continuously-
refilling buckets (5-hour, 5-day) per user, checked and debited together on
every request (most-restrictive-wins), plus a separate, non-time-based
overage ledger drawn down only after both buckets are exhausted.

This is a direct, executable implementation of that recommendation, not a
simplification of it -- the same object model is designed to be reusable
directly in the eventual backend implementation, not thrown away after
simulation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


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
    only after both rolling-window buckets are exhausted. Not time-based --
    a plain balance, per AIMWARE_CONCEPT.md Sec 4.8.3's overage model."""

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
class SpendResult:
    allowed: bool
    source: Literal["rolling_window", "overage"] | None
    binding_window: Literal["5h", "5d"] | None = None


@dataclass
class UserBucketAccount:
    """One student's complete quota state: a 5-hour bucket, a 5-day bucket,
    and an overage ledger. `try_spend` implements most-restrictive-wins:
    a request is admitted only if BOTH rolling-window buckets can afford it
    (falling back to overage if either is exhausted)."""

    bucket_5h: TokenBucket
    bucket_5d: TokenBucket
    overage: OverageLedger = field(default_factory=OverageLedger)

    def try_spend(self, now: float, cost: float) -> SpendResult:
        self.bucket_5h.refill(now)
        self.bucket_5d.refill(now)

        if self.bucket_5h.can_afford(cost) and self.bucket_5d.can_afford(cost):
            self.bucket_5h.debit(cost)
            self.bucket_5d.debit(cost)
            return SpendResult(allowed=True, source="rolling_window")

        if self.overage.can_afford(cost):
            self.overage.debit(cost)
            return SpendResult(allowed=True, source="overage")

        binding: Literal["5h", "5d"] = (
            "5h" if not self.bucket_5h.can_afford(cost) else "5d"
        )
        return SpendResult(allowed=False, source=None, binding_window=binding)


def make_account(
    bucket_5h_credits: float, bucket_5d_credits: float
) -> UserBucketAccount:
    """Convenience constructor: build a fresh UserBucketAccount at the given
    capacities, with standard 5-hour / 5-day windows in seconds."""
    return UserBucketAccount(
        bucket_5h=TokenBucket(capacity=bucket_5h_credits, window_seconds=5 * 3600.0),
        bucket_5d=TokenBucket(
            capacity=bucket_5d_credits, window_seconds=5 * 24 * 3600.0
        ),
    )
