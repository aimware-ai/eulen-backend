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

Owns `stripe_events`, `overage_balances`, `overage_purchases` (§4.2).

No code yet: Phase 1 establishes the boundary, not the contents.
"""
