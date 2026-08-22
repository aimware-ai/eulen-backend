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

No code yet: Phase 1 establishes the boundary, not the contents.
"""
