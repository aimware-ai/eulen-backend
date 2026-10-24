"""Draining the outbox: the signed, at-least-once Track A feed (§23.2, §23.3, §32.63).

**The read half of §23.3's outbox.** Phase 3 shipped the write half — rows accumulate as
`pending`, written in the transaction that caused them — and this is what turns them into
delivered events. Splitting it that way was deliberate: an event written before its
sender existed is delivered once the sender arrives, whereas an event not written is
simply lost.

**`event_id` is reused verbatim on every retry, and there is nothing here that could
invent one.** The id is the row's primary key and it is already inside the stored
envelope; the sender sends `payload` as it was recorded and never rebuilds it. That is
also what makes §23.4's reconciliation meaningful — it returns "exactly what was or should
have been sent", which is only true if the bytes are fixed at creation rather than
assembled by whatever code happens to be deployed at send time.

**The four response codes are Track A's, and each means something different** (§23.2):

| Code | Meaning | What this sender does |
|---|---|---|
| `200` | Accepted | Mark `delivered`. Do not retry |
| `400` | Sender-side bug; retrying the same body fails identically | Mark `failed` **and alert** |
| `429` | Back off | Retry with backoff |
| `503` | Track A has no secret configured yet | Retry with backoff |

A `400` is the only terminal failure, and it is terminal *by contract* rather than by
policy — the contract states retrying it fails identically, so a retry loop would be a
loop that cannot succeed. It is logged at `error`, which is what puts it in front of
somebody: Sentry's logging integration captures `error` records as events, so "alerts" is
the log level rather than a second notification mechanism nobody wired up.

**Anything else — a timeout, a 5xx that is not 503, an unreachable host — is retried**,
because those are conditions that change on their own and an outbox that gave up on them
would lose events to a deploy.

**Claiming is safe under two senders.** The claim is one statement using `FOR UPDATE SKIP
LOCKED`, the same shape and for the same reason `DueWorkRepository.claim` uses it: no row
is claimed twice, and a second replica does not queue behind the first. The claim also
moves `next_attempt_at` forward by a lease, so a sender that dies between claiming and
recording an outcome delays that event by the lease rather than stranding it. A double
delivery costs nothing anyway — `event_id` is Track A's idempotency key — but a *stranded*
event costs an event.

**An unconfigured Track A is a sender that does nothing, never one that fails.** No
webhook URL and no shared secret is the ordinary state of a development deployment and of
production before the secret is exchanged out of band (§29.3), and rows resting as
`pending` is the correct outcome there — exactly the state Phase 3 left them in.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx2
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.analytics.outbox import DeliveryStatus, OutboundEvent
from eulen.analytics.signing import SIGNATURE_HEADER, signature_header

logger = logging.getLogger(__name__)

DEFAULT_BATCH: Final = 50
"""Events one drain claims.

A bound rather than a target, for the reason `DueWorkRepository`'s claim limit is one: an
unbounded claim lets one replica take the whole backlog and then delay all of it if the
process dies.
"""

DELIVERY_TIMEOUT: Final = 10.0
"""Seconds one delivery attempt may take. A slow receiver is a retry, not a hung worker."""

DEFAULT_LEASE: Final = timedelta(seconds=(DEFAULT_BATCH + 1) * DELIVERY_TIMEOUT)
"""How long a claimed event waits before another sender may take it.

Derived from the worst case rather than picked. One drain claims `DEFAULT_BATCH` events
and each attempt may take `DELIVERY_TIMEOUT` to answer, so a sender can legitimately still
own a row for the whole of that, plus one more timeout of slack for the claim statement and
the write that records each outcome. The minute this used to be was far shorter than a
maximal drain — fifty events at ten seconds is over eight minutes — so a second replica
polling during a slow drain re-claimed rows the first was still sending: a duplicate
delivery the lease exists to prevent. The cost of the long lease is that a sender which
dies strands its batch for its length, which §23.1's low volume and Track A's own
reconciliation (§23.4) already make acceptable.
"""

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

ACCEPTED: Final = 200
TERMINAL: Final = 400
RATE_LIMITED: Final = 429
NO_SECRET_YET: Final = 503
"""§23.2's four documented response codes, named so the code and the suite read the
contract rather than as magic numbers. `429` and `503` share the retry path with every
status the contract does not name."""


class TrackANotConfiguredError(RuntimeError):
    """A delivery was attempted with no receiver or no shared secret.

    Raised rather than silently skipped, because `drain` already checks `is_configured`
    and declines quietly — reaching here means a caller went around that, and posting an
    unsigned envelope or posting nowhere are both worse than an exception.
    """

    def __init__(self) -> None:
        super().__init__(
            "Track A is not configured. TRACK_A_WEBHOOK_URL and TRACK_A_SHARED_SECRET "
            "are both required before an event can be delivered (§23.2)."
        )


@dataclass(frozen=True, slots=True)
class DrainResult:
    """What one drain did, as the job's own result.

    Four counts rather than a single number, because "delivered nothing" has three very
    different causes — nothing was due, everything failed, or the sender is not configured
    — and a job result that could not tell them apart would make a silently broken feed
    look like a quiet one.
    """

    claimed: int = 0
    delivered: int = 0
    failed: int = 0
    """Rows Track A answered `400` to. Terminal, and alerted."""

    retrying: int = 0


class OutboxSender:
    """Claims due outbound events, signs them, and records what Track A said.

    Holds no per-event state: everything it needs is on the row, which is what lets two
    replicas run it without coordinating.
    """

    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        webhook_url: str | None,
        secret: str | None,
        batch: int = DEFAULT_BATCH,
        lease: timedelta = DEFAULT_LEASE,
    ) -> None:
        self._client = client
        self._webhook_url = webhook_url
        self._secret = secret
        self._batch = batch
        self._lease = lease

    @property
    def batch(self) -> int:
        """How many rows one drain claims.

        Published so the drain job can tell a full batch from a partial one and schedule
        an immediate successor for a backlog — a job that compared against its own copy of
        the number would be a second place the batch size is stated.
        """
        return self._batch

    @property
    def is_configured(self) -> bool:
        """Whether a receiver and a shared secret were both supplied.

        Both, not either: signing with no destination and posting with no signature are
        each half a feed, and neither is a state worth having. No I/O — the distinction
        §32.44 draws between "not configured" and "configured but failing" is answerable
        without a round trip on this side.
        """
        return self._webhook_url is not None and self._secret is not None

    async def claim(
        self, session: AsyncSession, now: datetime, *, limit: int | None = None
    ) -> Sequence[OutboundEvent]:
        """Take up to `limit` events that have come due, skipping rows others hold.

        One statement, so there is no window between selecting a row and marking it taken
        in which a second sender could select the same row. The claim is expressed by
        moving `next_attempt_at` forward rather than by a separate column, which keeps the
        table exactly as §23.3 specifies it — the sender needs a lease, not a schema.
        """
        due = (
            select(OutboundEvent.event_id)
            .where(OutboundEvent.status == DeliveryStatus.PENDING.value)
            .where(OutboundEvent.next_attempt_at <= now)
            .order_by(OutboundEvent.next_attempt_at)
            .limit(self._batch if limit is None else limit)
            .with_for_update(skip_locked=True)
        )
        claimed = (
            update(OutboundEvent)
            .where(OutboundEvent.event_id.in_(due.scalar_subquery()))
            .values(next_attempt_at=now + self._lease)
            .returning(OutboundEvent)
        )
        result = await session.execute(claimed, execution_options={"synchronize_session": False})
        return result.scalars().all()

    async def deliver(self, session: AsyncSession, event: OutboundEvent, now: datetime) -> bool:
        """Send one event and record the outcome. Returns whether it was accepted.

        `now` is the instant **this attempt** starts, not the instant its batch was
        claimed — a retry's backoff is measured from it. A full batch can run for
        `DEFAULT_BATCH` delivery timeouts, so a failure at the end of a slow drain would
        otherwise have its backoff counted from a moment minutes in the past: the row
        would come due again immediately, and possibly before the lease the claim set.

        **The body is serialised once and both signed and sent as those bytes** (§23.2).
        `json.dumps` runs here rather than being handed to the HTTP client's `json=`
        argument precisely so that the bytes under the signature and the bytes on the wire
        are the same object — passing the dict to the client would let it serialise a
        second time, with its own separators, and produce a signature that verifies
        against a body nobody sent.
        """
        if self._webhook_url is None or self._secret is None:
            raise TrackANotConfiguredError

        body = json.dumps(event.payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            SIGNATURE_HEADER: signature_header(self._secret, body),
        }

        try:
            response = await self._client.post(
                self._webhook_url,
                content=body,
                headers=headers,
                timeout=DELIVERY_TIMEOUT,
            )
        except (httpx2.HTTPError, httpx2.InvalidURL) as error:
            await self._retry(session, event, now, reason=type(error).__name__)
            return False

        if response.status_code == ACCEPTED:
            event.status = DeliveryStatus.DELIVERED.value
            event.attempts += 1
            event.last_error = None
            await session.flush()
            logger.info(
                "Outbound event delivered",
                extra={"event_id": event.event_id, "event_type": event.event_type},
            )
            return True

        if response.status_code == TERMINAL:
            event.status = DeliveryStatus.FAILED.value
            event.attempts += 1
            event.last_error = f"http_{TERMINAL}"
            await session.flush()
            # `error`, not `warning`: this is §23.3's "marks the row failed and alerts",
            # and Sentry's logging integration promotes an error record into an event. It
            # is also the only outcome here that a person has to look at -- every other
            # failure retries itself.
            logger.error(
                "Track A rejected an event as a sender-side bug; it will not be retried",
                extra={"event_id": event.event_id, "event_type": event.event_type},
            )
            return False

        await self._retry(session, event, now, reason=f"http_{response.status_code}")
        return False

    async def _retry(
        self, session: AsyncSession, event: OutboundEvent, now: datetime, *, reason: str
    ) -> None:
        """Leave the row pending, due again after a bounded exponential backoff (§23.3)."""
        event.attempts += 1
        event.last_error = reason
        event.next_attempt_at = now + retry_delay(event.attempts)
        await session.flush()
        logger.warning(
            "Outbound event delivery failed; it will be retried",
            extra={
                "event_id": event.event_id,
                "event_type": event.event_type,
                "delivery_error": reason,
                "attempts": event.attempts,
            },
        )

    async def drain(self, session: AsyncSession, now: datetime) -> DrainResult:
        """Claim and deliver one batch. Does not commit; the caller owns the transaction.

        Returns an empty result when Track A is not configured, having claimed nothing —
        which is what leaves rows resting as `pending` rather than burning their attempt
        counters against a destination that does not exist.
        """
        if not self.is_configured:
            return DrainResult()

        claimed = list(await self.claim(session, now))
        delivered = 0
        failed = 0
        for event in claimed:
            # Stamped per attempt, not per batch: see `deliver`. The claim's `now` is the
            # lease's anchor; this one is the backoff's.
            if await self.deliver(session, event, datetime.now(UTC)):
                delivered += 1
            elif event.status == DeliveryStatus.FAILED.value:
                failed += 1
        return DrainResult(
            claimed=len(claimed),
            delivered=delivered,
            failed=failed,
            retrying=len(claimed) - delivered - failed,
        )


def retry_delay(attempts: int) -> timedelta:
    """Bounded exponential backoff for an undelivered event (§23.3)."""
    doublings: int = 2 ** min(max(attempts - 1, 0), MAX_BACKOFF_DOUBLINGS)
    return min(RETRY_BASE * doublings, RETRY_CEILING)


def envelopes(events: Sequence[OutboundEvent]) -> list[dict[str, Any]]:
    """The stored envelopes, verbatim (§23.4).

    A function rather than a comprehension at the call site, so that "verbatim" is stated
    in one place: §23.4 requires the reconciliation endpoint to return exactly what was or
    should have been sent, and a reshaped summary cannot be reconciled against. Anything
    that mapped, filtered or renamed a field here would defeat the endpoint's only
    purpose.
    """
    return [dict(event.payload) for event in events]


__all__ = [
    "ACCEPTED",
    "DEFAULT_BATCH",
    "NO_SECRET_YET",
    "RATE_LIMITED",
    "TERMINAL",
    "DrainResult",
    "OutboxSender",
    "TrackANotConfiguredError",
    "envelopes",
    "retry_delay",
]
