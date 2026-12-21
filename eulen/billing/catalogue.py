"""The priced plan catalogue — §19.3's "computed values, not hardcoded client strings".

Implements `accounts.subscriptions.PlanSource`, which is how the capabilities endpoint
publishes real prices without `accounts` importing `billing`.

**Every price shown is Stripe's**, fetched through the gateway's cached read, but only while it
is the configured plan price (`plan_price_*`): the windows and the ceiling are sized from
that figure (§32.107), so a plan priced differently in Stripe is withheld and logged rather than
offered at a price nobody sized. The gateway's `sellable_price` decides that, the same answer a
checkout and a seat's fallback charge get, so this view can never offer what they would refuse.

**A plan with no configured price id simply is not offered**, and a price Stripe will not
return is dropped rather than guessed. A pricing surface that showed a plan it could not
sell would send a student to a checkout that fails; one that invented an amount would be
worse.

**One answer per process per `PLANS_REUSE`, whoever asks.** `GET /v1/plans` reads no credential,
so the price cache alone would leave anonymous traffic able to reach Stripe on every request
whenever a price is not cached — after it expires, and on every request while Stripe is failing,
because a failed read is not cached. The answer, empty or partial included, is therefore reused
for `PLANS_REUSE`, and one lock makes the requests that arrive while it is being read wait for
that read rather than start their own.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from eulen.accounts.subscriptions import PLANS_REUSE, PlanOffer
from eulen.billing.stripe_gateway import StripeGateway, UnsellablePriceError


class StripeCatalogue:
    """`PlanSource` backed by the Stripe gateway."""

    def __init__(
        self, gateway: StripeGateway, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._gateway = gateway
        self._clock = clock
        self._lock = asyncio.Lock()
        self._held: tuple[float, tuple[PlanOffer, ...]] | None = None

    async def offers(self) -> tuple[PlanOffer, ...]:
        """Every configured plan, priced from Stripe, reused for `PLANS_REUSE` (§19.3).

        Returns an empty tuple when Stripe is unconfigured — the honest state, and the
        one the capabilities endpoint renders as a pricing surface with no prices rather
        than as an error (§32.44). A read that raised (the price cache's broker is down) is
        not held: it reached no processor, and the next request asks again.
        """
        if not self._gateway.is_configured:
            return ()
        async with self._lock:
            if self._held is not None:
                read_at, held = self._held
                if self._clock() - read_at < PLANS_REUSE.total_seconds():
                    return held
            offers = await self._read()
            self._held = (self._clock(), offers)
            return offers

    async def _read(self) -> tuple[PlanOffer, ...]:
        """Every configured plan, priced from Stripe through the price cache (§19.3).

        Ordering follows the configured catalogue, which follows the tier ladder. The
        *presentation* decision — three tiers shown together with Plus visually central
        (§19.3) — is the client's to make from a stable order, not the server's to encode
        in one.
        """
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
                    monthly_equivalent_usd=price.monthly_equivalent_usd,
                )
            )
        return tuple(offers)
