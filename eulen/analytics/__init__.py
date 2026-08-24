"""Platform analytics.

§1 area 11 — §23. Established in Phase 12.

Tinybird ingestion, and the one-way signed feed to Track A.

**Track A owns the contract; Eulen implements it as published** (§23.2). The direction is
one-way: Eulen sends and consumes nothing back, shares no database, no auth and no
domain model (§2.3).

Delivery is at-least-once through a durable outbox, never a fire-and-forget call inside
a request handler (§23.3, §32.63). Two properties make that work and both are easy to
break: `event_id` is reused verbatim on every retry, because fabricating a new id for a
logically identical event is exactly what defeats Track A's idempotency; and the outbox
row is written in the same transaction as the state change that caused it, so an event
cannot be lost between the change and the telling.

Owns `outbound_events` (§4.2).

**Phase 4 adds the Tinybird half.** §25.2's cost-ledger stream is this package's other
sink (§4.5, §23.1) and arrives with the ledger that feeds it, because a ledger written
before its sink existed would be a measurement nobody can sum by `purpose`. Signing and
delivery of the *Track A* feed remain Phase 12's; the two sinks are independent.

**Phase 3 ships the outbox write half only.** The events this backend owes Track A are caused
by the phases that change the state -- `user.registered` and `abuse.flag_raised` are
caused in Phase 3 -- and §23.3 requires the row to be written in the transaction that
caused it, so the table and `Outbox.record` arrive with the first cause rather than with
the sender. Signing, delivery, backoff and §23.4's reconciliation endpoint are Phase
12's. Rows therefore rest as `pending` until that sender exists, which is the correct
state for an outbox with no drain: an event written before its sender is delivered once
the sender arrives, and an event not written is lost.
"""

from __future__ import annotations

from eulen.analytics.outbox import (
    SCHEMA_VERSION,
    DeliveryStatus,
    EventType,
    OutboundEvent,
    Outbox,
)
from eulen.analytics.tinybird import CostEvent, CostLedgerStream, DailyTotals

__all__ = [
    "SCHEMA_VERSION",
    "CostEvent",
    "CostLedgerStream",
    "DailyTotals",
    "DeliveryStatus",
    "EventType",
    "OutboundEvent",
    "Outbox",
]
