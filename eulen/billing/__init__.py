"""Billing.

§1 area 9 — §19. Established in Phase 4.

Subscriptions, overage credits and institutional invoicing.

**Two payment processors are supported and exactly one is in use** (founder, 2026-12-31,
§19.1): Stripe and Dodo Payments, chosen per deployment by `BILLING_PROVIDER`
(`gateway`, `factories.build_gateway`). **Whichever it is, it is the sole source of truth
for money** (§19.2). Eulen's own tables record entitlement state, never a parallel revenue
figure, and the Track A event vocabulary deliberately carries no revenue type (§23.2) — an
event that competed with the processor as the source of truth for money is one this backend
must never emit.

The tables and columns keep Stripe's name (`stripe_events`, `stripe_customer_id`, …) and
hold the identifiers and events of the processor in use: renaming them would be a migration
that changes nothing a student sees.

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

**Nothing outside this package imports `stripe` or `dodopayments`.** That is what makes
"the processor is the sole source of truth" checkable rather than aspirational, and it is
why the capabilities endpoint reaches its prices through the `PlanSource` protocol (§19.3)
instead of through an import: `billing` depends on `accounts`, and never the reverse.

Established in Phase 4: the webhook receiver and its worker, the `/v1/billing` routes,
the plan catalogue, and the machine-only administrative surface institutional
seats are provisioned through (§19.6).
"""
