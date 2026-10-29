"""The billing block's manifest (`EULEN_MODULAR_MONOLITH.md` §5).

Stripe subscriptions, overage credits and institutional seats (§19). Stripe is the sole processor
and the sole source of truth for money (§19.1); what a student is charged for their *usage* is the
kernel's credit engine, so this block holds no metered action of its own.
"""

from __future__ import annotations

from typing import Final

from eulen.billing.admin import router as admin_router
from eulen.billing.jobs import (
    ensure_billing_schedules,
    process_stripe_event,
    sweep_institutional_seats,
    sweep_stripe_events,
)
from eulen.billing.router import router as billing_router
from eulen.blocks import BlockManifest, JobQueue, QueuedJob

MANIFEST: Final = BlockManifest(
    name="billing",
    routes=(billing_router,),
    internal_routes=(admin_router,),
    jobs=(
        QueuedJob(process_stripe_event, JobQueue.POST_TURN),
        QueuedJob(sweep_stripe_events, JobQueue.SCHEDULED),
        QueuedJob(sweep_institutional_seats, JobQueue.SCHEDULED),
    ),
    # §19.2's webhook sweeper and §32.101's seat sweep. Seeded by the scheduler rather than by the
    # worker that runs them, because a schedule has to exist before anything is due — a sweeper
    # that only scheduled its own successor would never have a first run.
    schedules=(ensure_billing_schedules,),
    settings=frozenset(
        {
            "billing_checkout_cancel_url",
            "billing_checkout_success_url",
            "billing_portal_return_url",
            "billing_price_cache_seconds",
            "institutional_card_fallback_enabled",
            "overage_price_multiplier",
            # Read by `billing/admin.py`'s signed-request verifier on `agent.router`'s behalf;
            # it moves with that verifier (§4.3, B9).
            "skill_review_api_secret",
            "stripe_price_escape_month",
            "stripe_price_escape_year",
            "stripe_price_mach_month",
            "stripe_price_mach_year",
            "stripe_price_overage_credits",
            "stripe_secret_key",
            "stripe_webhook_secret",
        }
    ),
)
