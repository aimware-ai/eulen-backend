"""How long an undelivered event waits before its next attempt (§23.3).

One policy for both outbox tables — the outbound events Track A receives and the memory
events the analytics streams receive — because they back off from the same shape of
transient failure, and a deployment that tuned one would expect the other to follow.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Final

RETRY_BASE: Final = timedelta(seconds=30)
RETRY_CEILING: Final = timedelta(hours=6)
"""§23.3's exponential backoff, bounded.

Bounded because the failures being backed off from are transient — Track A deploying, a
rate limit, a network partition — and an unbounded doubling would leave a recovered
receiver waiting days for events that became due during a ten-minute outage. Six hours is
long enough that a sustained outage costs a handful of attempts a day rather than a
retry storm.
"""

MAX_BACKOFF_DOUBLINGS: Final = 12
"""How many times the backoff may double before the exponent stops growing.

The ceiling clamps the result; this clamps the arithmetic. `2 ** attempts` on a row that
has failed thousands of times is an integer `timedelta` raises on rather than clamping —
the same guard `eulen/scheduler.py` carries, for the same reason.
"""


def retry_delay(attempts: int) -> timedelta:
    """Bounded exponential backoff for an undelivered event (§23.3)."""
    doublings: int = 2 ** min(max(attempts - 1, 0), MAX_BACKOFF_DOUBLINGS)
    return min(RETRY_BASE * doublings, RETRY_CEILING)


__all__ = ["MAX_BACKOFF_DOUBLINGS", "RETRY_BASE", "RETRY_CEILING", "retry_delay"]
