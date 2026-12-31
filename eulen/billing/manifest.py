"""The billing block's manifest (`EULEN_MODULAR_MONOLITH.md` §5).

Subscriptions, overage credits and institutional seats (§19). The payment processor in use —
Stripe or Dodo Payments, by `BILLING_PROVIDER` — is the sole source of truth for money (§19.1);
what a student is charged for their *usage* is the kernel's credit engine, so this block holds no
metered action of its own.
"""

from __future__ import annotations

from typing import Final

from eulen.billing.account_admin import router as account_admin_router
from eulen.billing.admin import router as admin_router
from eulen.billing.jobs import (
    ensure_billing_schedules,
    process_stripe_event,
    sweep_departed_plans,
    sweep_institutional_seats,
    sweep_stripe_events,
)
from eulen.billing.router import router as billing_router
from eulen.blocks import BlockManifest, JobQueue, QueuedJob

MANIFEST: Final = BlockManifest(
    name="billing",
    routes=(billing_router,),
    internal_routes=(admin_router, account_admin_router),
    jobs=(
        QueuedJob(process_stripe_event, JobQueue.POST_TURN),
        QueuedJob(sweep_stripe_events, JobQueue.SCHEDULED),
        QueuedJob(sweep_institutional_seats, JobQueue.SCHEDULED),
        QueuedJob(sweep_departed_plans, JobQueue.SCHEDULED),
    ),
    # §19.2's webhook sweeper, §32.101's seat sweep and the departure sweep (BLK-4). Seeded by
    # the scheduler rather than by the worker that runs them, because a schedule has to exist
    # before anything is due — a sweeper that only scheduled its own successor would never have
    # a first run.
    schedules=(ensure_billing_schedules,),
    settings=frozenset(
        {
            "billing_checkout_cancel_url",
            "billing_checkout_success_url",
            "billing_portal_return_url",
            "billing_price_cache_seconds",
            "billing_provider",
            "dodo_payments_api_key",
            "dodo_payments_environment",
            "dodo_payments_metadata_secrets",
            "dodo_payments_webhook_key",
            "dodo_product_max_month",
            "dodo_product_max_year",
            "dodo_product_overage_credits",
            "dodo_product_plus_month",
            "dodo_product_plus_year",
            "dodo_product_pro_month",
            "dodo_product_pro_year",
            "institutional_card_fallback_enabled",
            "overage_price_multiplier",
            "stripe_api_base",
            "stripe_price_pro_month",
            "stripe_price_pro_year",
            "stripe_price_max_month",
            "stripe_price_max_year",
            "stripe_price_plus_month",
            "stripe_price_plus_year",
            "stripe_price_overage_credits",
            "stripe_secret_key",
            "stripe_webhook_secret",
        }
    ),
    # Handed in: the notifier the seat sweep's seven-day notice goes out through, which delivers
    # in-app on chat's notification stream.
    needs=frozenset({"chat"}),
)
