"""The priced plan catalogue — §19.3's "computed values, not hardcoded client strings".

Implements `accounts.subscriptions.PlanSource`, which is how the capabilities endpoint
publishes real prices without `accounts` importing `billing`.

**Every price shown is Stripe's**, fetched through the gateway's cached read, but only while it
is the configured plan price (`plan_price_*`): the windows and the 49% ceiling are sized from
that figure (§32.107), so a plan priced differently in Stripe is withheld and logged rather than
offered at a price nobody sized. The gateway's `sellable_price` decides that, the same answer a
checkout and a seat's fallback charge get, so this view can never offer what they would refuse.

**A plan with no configured price id simply is not offered**, and a price Stripe will not
return is dropped rather than guessed. A pricing surface that showed a plan it could not
sell would send a student to a checkout that fails; one that invented an amount would be
worse.
"""

from __future__ import annotations

from eulen.accounts.subscriptions import PlanOffer
from eulen.billing.stripe_gateway import StripeGateway, UnsellablePriceError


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
        *presentation* decision — three tiers shown together with Plus visually central
        (§19.3) — is the client's to make from a stable order, not the server's to encode
        in one.
        """
        if not self._gateway.is_configured:
            return ()

        offers: list[PlanOffer] = []
        for reference in self._gateway.catalogue:
            try:
                price = await self._gateway.sellable_price(reference)
            except UnsellablePriceError:
                continue  # Logged where it was found; withheld here.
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
