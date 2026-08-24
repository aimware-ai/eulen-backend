"""The priced plan catalogue — §19.3's "computed values, not hardcoded client strings".

Implements `accounts.subscriptions.PlanSource`, which is how the capabilities endpoint
publishes real prices without `accounts` importing `billing`.

**Every price is Stripe's.** Nothing here holds an amount; each is fetched through the
gateway's cached read, so a price changed in the Stripe dashboard is live everywhere
within the cache TTL and needs no release on either side. That is the whole of what §19.3
asks the backend to do about pricing.

**A plan with no configured price id simply is not offered**, and a price Stripe will not
return is dropped rather than guessed. A pricing surface that showed a plan it could not
sell would send a student to a checkout that fails; one that invented an amount would be
worse.
"""

from __future__ import annotations

import logging

from eulen.accounts.subscriptions import PlanOffer
from eulen.billing.stripe_gateway import StripeGateway

logger = logging.getLogger(__name__)


class StripeCatalogue:
    """`PlanSource` backed by the Stripe gateway."""

    def __init__(self, gateway: StripeGateway) -> None:
        self._gateway = gateway

    async def offers(self) -> tuple[PlanOffer, ...]:
        """Every configured plan, priced from Stripe (§19.3).

        Returns an empty tuple when Stripe is unconfigured — the honest state, and the
        one the capabilities endpoint renders as a pricing surface with no prices rather
        than as an error (§32.44).

        Ordering follows the configured catalogue, which follows the tier ladder. The
        *presentation* decision — three tiers shown together with Mach visually central
        (§19.3) — is the client's to make from a stable order, not the server's to encode
        in one.
        """
        if not self._gateway.is_configured:
            return ()

        offers: list[PlanOffer] = []
        for reference in self._gateway.catalogue:
            price = await self._gateway.price(reference)
            if price is None:
                continue
            offers.append(
                PlanOffer(
                    tier=price.tier,
                    interval=price.interval,
                    amount_usd=price.amount_usd,
                    currency=price.currency,
                    daily_equivalent_usd=price.daily_equivalent_usd,
                )
            )
        return tuple(offers)
