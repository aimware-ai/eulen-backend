"""Billing.

§1 area 9 — §19. Established in Phase 4.

Stripe subscriptions, overage credits and institutional invoicing.

**Stripe is the sole processor and the sole source of truth for money** (§19.1, §19.2).
Eulen's own tables record entitlement state, never a parallel revenue figure, and the
Track A event vocabulary deliberately carries no revenue type (§23.2) — an event that
competed with Stripe as the source of truth for money is one this backend must never
emit.

The webhook persists the raw verified envelope synchronously before acknowledging, and
unknown event types are stored and acknowledged rather than rejected: refusing an
unrecognised type converts a delivery into an infinite retry (§19.2).

Owns `stripe_events` and `overage_purchases`, and §19.6's personal-card fallback —
`seat_fallback_consents` and `seat_fallback_charges` — with the seat sweep that ends
institutional seats (§4.2, §32.101).

**`overage_balances` lives with metering in `accounts`, not here**, and the split is
deliberate rather than a drift from §4.2's grouping. §18.7 puts the overage ledger
*inside the enforcement check order* — 5h bucket, then 5d bucket, then overage — so the
balance is a row the bucket engine reads on every refused request. `billing` owns the
*purchase* that tops it up, which is the half that is about money; `accounts` owns the
balance, which is the half that is about spend. Keeping them together would have meant
`accounts` importing `billing` on the hot metering path, closing the two packages into a
cycle.

**Nothing outside this package imports `stripe`.** That is what makes "Stripe is the sole
processor" checkable rather than aspirational, and it is why the capabilities endpoint
reaches its prices through the `PlanSource` protocol (§19.3) instead of through an
import: `billing` depends on `accounts`, and never the reverse.

Established in Phase 4: the webhook receiver and its worker, the four `/v1/billing`
routes, the plan catalogue, and the machine-only administrative surface institutional
seats are provisioned through (§19.6).
"""

from __future__ import annotations

from eulen.billing.catalogue import StripeCatalogue
from eulen.billing.factories import build_overage_rate, build_stripe_gateway
from eulen.billing.jobs import (
    PROCESS_STRIPE_EVENT,
    SWEEP_STRIPE_EVENTS,
    ensure_billing_schedules,
    process_stripe_event,
    sweep_stripe_events,
)
from eulen.billing.models import OveragePurchase, StripeEvent
from eulen.billing.runtime import BillingRuntime, billing_runtime
from eulen.billing.service import EventProcessor, OverageRate
from eulen.billing.stripe_gateway import Price, PriceRef, StripeGateway

__all__ = [
    "PROCESS_STRIPE_EVENT",
    "SWEEP_STRIPE_EVENTS",
    "BillingRuntime",
    "EventProcessor",
    "OveragePurchase",
    "OverageRate",
    "Price",
    "PriceRef",
    "StripeCatalogue",
    "StripeEvent",
    "StripeGateway",
    "billing_runtime",
    "build_overage_rate",
    "build_stripe_gateway",
    "ensure_billing_schedules",
    "process_stripe_event",
    "sweep_stripe_events",
]
