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

Owns `outbound_events` and `account_exports` (§4.2, §25.4).

**Phase 4 added the Tinybird half.** §25.2's cost-ledger stream is this package's first
sink (§4.5, §23.1) and arrived with the ledger that feeds it, because a ledger written
before its sink existed would be a measurement nobody can sum by `purpose`.

**Phase 3 shipped the outbox write half only.** The events this backend owes Track A are
caused by the phases that change the state -- `user.registered` and `abuse.flag_raised`
are caused in Phase 3 -- and §23.3 requires the row to be written in the transaction that
caused it, so the table and `Outbox.record` arrived with the first cause rather than with
the sender.

**Phase 12 completes the package**, and it is the read and send half of everything above:

- **The `activity` dimension** (§32.72) — a second, independent axis on the cost-ledger
  stream, so §18.9's register of platform-borne and development spend is one `GROUP BY`
  rather than two systems.
- **The vendor cost shape** (§25.2, §18.9 Groups C and F) — a row's `cost_kind` says whether
  it is measured in tokens or in a vendor's own billing unit, so a page read by the OCR
  service and a Firecrawl request are in the register rather than reported as zero. See
  `vendors.py` for why the vendor taxonomy may grow where `Activity` and `Purpose` may not.
- **The outbox sender** (§23.3) — signed with §23.2's scheme over raw body bytes, at
  least once, with `event_id` reused verbatim on retry and a `400` terminal and alerted.
- **§23.4's reconciliation counterpart** — `GET /internal/v1/events`, returning outbox
  envelopes verbatim, because a reshaped summary cannot be reconciled against.
- **§4.5's three remaining streams** — the memory event log, retrieval telemetry and
  usage rollups.
- **§25.3's monitored metrics**, and §25.4's internal, audited, short-lived account
  export.

**What this module exports, and what it deliberately does not.** Only the leaf modules
are re-exported here — the outbox, the cost stream, the `activity` dimension, the signing
scheme and the sender. `account_export`, `metrics`, `jobs`, `router` and `runtime` import
from `accounts`, and `accounts` imports this package's outbox and cost stream; exporting
them here would turn a one-way dependency into an import cycle. They are imported by their
own module path, which is what every wiring site in this backend already does.
"""

from __future__ import annotations

from eulen.analytics.activity import (
    DEVELOPMENT_ACTIVITIES,
    Activity,
    ActivityMisattributedError,
)
from eulen.analytics.outbox import (
    SCHEMA_VERSION,
    DeliveryStatus,
    EventType,
    OutboundEvent,
    Outbox,
)
from eulen.analytics.sender import DrainResult, OutboxSender, envelopes, retry_delay
from eulen.analytics.signing import (
    SIGNATURE_HEADER,
    TOLERANCE_SECONDS,
    signature_header,
    verify,
)
from eulen.analytics.streams import (
    AnalyticsStreams,
    MemoryEvent,
    RetrievalTelemetry,
    TinybirdStream,
    UsageRollup,
    build_streams,
)
from eulen.analytics.tinybird import (
    ActivityTotals,
    AuxiliaryShare,
    CostEvent,
    CostKind,
    CostLedgerStream,
    DailyTotals,
    TokenMeasure,
    VendorMeasure,
    VendorTotals,
)
from eulen.analytics.vendors import Vendor, VendorUnit, billed_as, unit_for

__all__ = [
    "DEVELOPMENT_ACTIVITIES",
    "SCHEMA_VERSION",
    "SIGNATURE_HEADER",
    "TOLERANCE_SECONDS",
    "Activity",
    "ActivityMisattributedError",
    "ActivityTotals",
    "AnalyticsStreams",
    "AuxiliaryShare",
    "CostEvent",
    "CostKind",
    "CostLedgerStream",
    "DailyTotals",
    "DeliveryStatus",
    "DrainResult",
    "EventType",
    "MemoryEvent",
    "OutboundEvent",
    "Outbox",
    "OutboxSender",
    "RetrievalTelemetry",
    "TinybirdStream",
    "TokenMeasure",
    "UsageRollup",
    "Vendor",
    "VendorMeasure",
    "VendorTotals",
    "VendorUnit",
    "billed_as",
    "build_streams",
    "envelopes",
    "retry_delay",
    "signature_header",
    "unit_for",
    "verify",
]
