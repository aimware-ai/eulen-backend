"""The event port: the outbox every block emits through, and the streams it feeds
(`EULEN_MODULAR_MONOLITH.md` §4.3 B3, §23.3, §4.5).

**Why it lives inside `accounts`.** Three constraints leave one position. `accounts`,
`knowledge`, `memory` and `billing` import the outbox and the cost-ledger stream, so the port
must sit beneath all four; `tinybird` types its measures with the price catalogue's `Vendor`,
so it must sit above `accounts.pricing`; and the layers contract is a total order. Inside the
kernel's lowest package is the only home that satisfies both, and `accounts` is kernel (§3.1,
D2). A new top-level package cannot take it: placed above `accounts` it re-creates the upward
edge B3 removes, and placed below it, the `Vendor` edge.

**The outbox row is written in the transaction that caused the event** (§23.3), so an event
cannot be lost between the change and the telling; delivery is at-least-once, with `event_id`
reused verbatim on every retry because a fabricated id for a logically identical event is
exactly what defeats Track A's idempotency.

**What stays in `eulen.analytics`:** delivery to Track A (`sender`, `signing`), its
reconciliation counterpart, the account export, metrics, and the jobs and router that run
them.
"""
