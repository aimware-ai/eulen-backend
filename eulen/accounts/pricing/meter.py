"""Turning measured usage into catalogued dollars and credits (§18.6, §25.2).

The one place a call's model, its tokens and the instant it started become a price. Both the
settlement path and every tool that reports a cost go through `Meter`, so a line in the
ledger and a figure in a run report cannot be priced by two pieces of arithmetic.

**A call is priced by the model that served it.** The provider names the model it actually
ran in every response (`inference.client.Usage.model_served`). Where that model is
catalogued, that is the price. A model the provider answers under its upstream's own name
(`catalog.SERVED_AS`: the gateway answers `qwen/qwen3-embedding-4b` as `Qwen/Qwen3-Embedding-4B`)
is the model asked for, and is priced as served. Where it is neither — a provider re-routing a
request to a model Eulen never priced — the call is priced at the *requested* model's rate,
flagged, and logged as an error: the student asked for, and was offered, that model's price,
and the flag is what makes the discrepancy visible to the monthly invoice reconciliation
(`tools.reconcile_invoice`) instead of silent.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from eulen.accounts.pricing.catalog import (
    ModelKey,
    ModelPrice,
    PriceCatalog,
    UnpricedModelError,
    VendorPrice,
    served_by,
)
from eulen.accounts.pricing.units import charge_credits
from eulen.accounts.pricing.vendors import Vendor

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PricedCall:
    """One model call, priced."""

    usd: Decimal
    credits: Decimal
    price_version: str
    model_served: str
    served_model_priced: bool
    """False where the provider served a model the catalog does not price, and the call was
    priced at the requested model's rate instead."""


@dataclass(frozen=True, slots=True)
class PricedVendorCall:
    """One vendor call, priced."""

    usd: Decimal
    credits: Decimal
    price_version: str


class Meter:
    """Prices model and vendor usage against the catalog, for one deployment's accounts.

    A deployment bills its models through more than one provider — the chat model through its
    own lab, every other model through the gateway — so the provider half of a price key is
    looked up per model: `providers` names the models a provider other than `provider` bills,
    and every other model is billed by `provider`.

    **A model nobody named is billed by whichever of the two accounts the catalog prices it
    under.** `providers` is built from the configured models, but a model can reach the meter
    without being one of them — a setting moved after the process wired its meter, or an
    evaluation pricing a judge. Where `provider` catalogs no rate for such a model and
    `gateway` does, the gateway bills it; where neither or both do, `provider` does, and an
    unpriced model still fails as unpriced.
    """

    def __init__(
        self,
        catalog: PriceCatalog,
        *,
        provider: str,
        service_tier: str,
        providers: Mapping[str, str] | None = None,
        gateway: str | None = None,
    ) -> None:
        self._catalog = catalog
        self._provider = provider
        self._service_tier = service_tier
        self._providers = dict(providers or {})
        self._gateway = gateway

    def provider_for(self, model: str) -> str:
        """The account that bills `model`, which is also the spend-fuse account it counts
        against (`credits.CreditService.model_account`)."""
        named = self._providers.get(model)
        if named is not None:
            return named
        if (
            self._gateway is not None
            and not self._catalogs(self._provider, model)
            and self._catalogs(self._gateway, model)
        ):
            return self._gateway
        return self._provider

    def _catalogs(self, provider: str, model: str) -> bool:
        key = ModelKey(provider=provider, model=model, service_tier=self._service_tier)
        return any(
            isinstance(entry, ModelPrice) and entry.key == key for entry in self._catalog.entries
        )

    def key(self, model: str) -> ModelKey:
        return ModelKey(
            provider=self.provider_for(model), model=model, service_tier=self._service_tier
        )

    def model_price(self, model: str, at: datetime) -> ModelPrice:
        """The catalogued rate for `model` at `at`; `UnpricedModelError` where none."""
        return self._catalog.model_price(self.key(model), at)

    def vendor_price(self, vendor: Vendor, at: datetime) -> VendorPrice:
        return self._catalog.vendor_price(vendor, at)

    def prices_vendor(self, vendor: Vendor, at: datetime) -> bool:
        return self._catalog.prices_vendor(vendor, at)

    def price_call(
        self,
        *,
        model_requested: str,
        model_served: str | None,
        at: datetime,
        input_tokens: int,
        cached_input_tokens: int,
        output_tokens: int,
    ) -> PricedCall:
        """Price one call's `usage` block at the instant it started."""
        served = model_served or model_requested
        priced_as_served = True
        try:
            price = self.model_price(
                model_requested if served_by(model_requested, served) else served, at
            )
        except UnpricedModelError:
            if served_by(model_requested, served):
                raise
            price = self.model_price(model_requested, at)
            priced_as_served = False
            logger.error(
                "The provider served a model the catalog does not price; the call was priced "
                "at the requested model's rate",
                extra={"model_requested": model_requested, "model_served": served},
            )
        usd = price.cost_usd(
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
        )
        return PricedCall(
            usd=usd,
            credits=charge_credits(usd),
            price_version=price.version,
            model_served=served,
            served_model_priced=priced_as_served,
        )

    def price_vendor(self, vendor: Vendor, units: int, at: datetime) -> PricedVendorCall:
        """Price `units` of `vendor`'s billing unit at `at`; `UnpricedVendorError` where none."""
        price = self.vendor_price(vendor, at)
        usd = price.cost_usd(units)
        return PricedVendorCall(usd=usd, credits=charge_credits(usd), price_version=price.version)


__all__ = ["Meter", "PricedCall", "PricedVendorCall"]
