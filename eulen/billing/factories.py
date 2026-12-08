"""Building the billing collaborators from the configuration surface (§19.1, §30.3).

Here rather than in `eulen/main.py`, because **two process roles build them**: the `api`
role serves the billing routes and the `worker` role applies the events they produce.
A plan change written by a worker and one written on a request have to be the same code
reading the same configuration — a second, slightly different assembly in the worker is
how a price id or a cache TTL comes to mean one thing on one process and another thing on
the next.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from config.base import AppSettings
from eulen.accounts.pricing.units import CREDIT_USD
from eulen.accounts.subscriptions import BillingInterval, Tier, plan_price_usd
from eulen.billing.service import OverageRate
from eulen.billing.stripe_gateway import PriceRef, StripeGateway
from eulen.data.redis import Cache, RedisConnection


def build_overage_rate(settings: AppSettings) -> OverageRate:
    """What one overage credit sells for (§18.7).

    Derived rather than declared: the credit's fixed cost
    (`eulen.accounts.pricing.units.CREDIT_USD`) times the configured 1.4x markup. A price
    written down separately would be a number that can disagree with the two it is the product of.

    The multiplier via `str`, never `Decimal(float)`: `Decimal(1.4)` carries the float's
    full binary expansion, and this is the divisor that decides how many credits a
    student's payment buys.
    """
    return OverageRate(
        credit_cost_usd=CREDIT_USD,
        multiplier=Decimal(str(settings.overage_price_multiplier)),
    )


def build_stripe_gateway(settings: AppSettings, redis: RedisConnection) -> StripeGateway:
    """Assemble the processor boundary from the configuration surface (§19.1, §19.3).

    **A plan with no configured price id is simply not in the catalogue.** A deployment
    that has created only monthly prices advertises only monthly, and one with no Stripe
    at all advertises nothing — which is the honest state rather than an error (§32.44).

    Only Plus, Pro and Max appear. Idle is free, so there is no price to configure and
    nothing to sell; a price id for it would be a checkout that charges zero, which is a
    confusing way to say "you already have this".

    Each id carries the configured plan price it must be sold at (`plan_price_*`), because
    that figure, not Stripe's, is what the plan's windows and ceiling are sized from
    (§32.107): the gateway sells the id only while Stripe charges it (`sellable_price`).
    """
    configured = (
        (Tier.PLUS, BillingInterval.MONTH, settings.stripe_price_plus_month),
        (Tier.PLUS, BillingInterval.YEAR, settings.stripe_price_plus_year),
        (Tier.PRO, BillingInterval.MONTH, settings.stripe_price_pro_month),
        (Tier.PRO, BillingInterval.YEAR, settings.stripe_price_pro_year),
        (Tier.MAX, BillingInterval.MONTH, settings.stripe_price_max_month),
        (Tier.MAX, BillingInterval.YEAR, settings.stripe_price_max_year),
    )
    return StripeGateway(
        secret_key=settings.stripe_secret_key,
        webhook_secret=settings.stripe_webhook_secret,
        api_base=settings.stripe_api_base,
        cache=Cache(redis),
        cache_ttl=timedelta(seconds=settings.billing_price_cache_seconds),
        prices=tuple(
            PriceRef(
                tier=tier,
                interval=interval,
                price_id=price_id,
                amount_usd=plan_price_usd(settings, tier, interval),
            )
            for tier, interval, price_id in configured
            if price_id is not None
        ),
        overage_price_id=settings.stripe_price_overage_credits,
        checkout_success_url=settings.billing_checkout_success_url,
        checkout_cancel_url=settings.billing_checkout_cancel_url,
        portal_return_url=settings.billing_portal_return_url,
    )
