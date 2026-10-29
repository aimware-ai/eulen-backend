"""Platform analytics: the signed feed to Track A, its reconciliation, and the account export.

§1 area 11 — §23. Established in Phase 12.

**Track A owns the contract; Eulen implements it as published** (§23.2). The direction is
one-way: Eulen sends and consumes nothing back, shares no database, no auth and no
domain model (§2.3).

**The event port moved beneath every block in Phase 1** (`EULEN_MODULAR_MONOLITH.md` §4.3
B3). The outbox row, the streams and the cost ledger are in `accounts/events/`: every block
emits through them, and analytics sits above every block, so this package could not keep
them. What stays here is the half only analytics runs:

- **The outbox sender** (§23.3) — signed with §23.2's scheme over raw body bytes, at least
  once, with `event_id` reused verbatim on retry and a `400` terminal and alerted.
- **§23.4's reconciliation counterpart** — `GET /internal/v1/events`, returning outbox
  envelopes verbatim, because a reshaped summary cannot be reconciled against.
- **§23.4's reconciliation** — the invoice and the stream compared, never one trusted for
  the other.
- **§25.3's monitored metrics**, and §25.4's internal, audited, short-lived account export.

**What this module exports, and what it deliberately does not.** The signing scheme and the
sender. `account_export`, `metrics`, `jobs`, `router` and `runtime` import from `accounts`,
so exporting them here would turn a one-way dependency into an import cycle; they are
imported by their own module path, which is what every wiring site in this backend already
does.
"""

from __future__ import annotations

from eulen.analytics.sender import DrainResult, OutboxSender, envelopes
from eulen.analytics.signing import (
    SIGNATURE_HEADER,
    TOLERANCE_SECONDS,
    signature_header,
)

__all__ = [
    "SIGNATURE_HEADER",
    "TOLERANCE_SECONDS",
    "DrainResult",
    "OutboxSender",
    "envelopes",
    "signature_header",
]
