"""The development-spend recorder for §18.9 Group D's offline activities (§32.72).

**§32.72's second recording path, and it lives here rather than in `eulen/` on purpose.**
The decision record says it plainly: activities that are *offline scripts* — the bake-off,
the load test, `dspy` compilation — "reach the same stream through a small
development-spend recorder rather than through the application, because they never open a
request". This is that recorder, beside the scripts that use it.

**Both paths produce identical rows, and this is why they can.** Everything reaching
§25.2's cost-ledger stream goes through one `CostEvent`, whichever caller built it — the
in-application platform-call path in `CreditService.record_platform_call`, and this. A
reader of the datasource cannot tell which wrote a row, and no aggregate has to union two
sources, which is the specific property §32.72 ruled out a per-activity datasource to
keep.

**It refuses `Activity.PRODUCT`.** A development recorder that could write `product` would
let an experiment's spend hide inside the product's, which is the one direction §18.9's
register cannot be corrected in afterwards. `CostEvent` refuses the opposite mistake — a
student-attributed row carrying a development activity — so neither path can produce the
other's rows by accident.

**Pricing comes from `eulen.accounts.pricing.Meter`, the same object the settle path uses.** A
recorder with its own arithmetic would eventually disagree with the ledger it is meant to be
summable against, and "product and development cost are one `GROUP BY` apart" is only true
if both are priced identically — by the catalog entry in force when each call started. A
vendor the catalog does not price (an evaluation arm's Exa or Tavily) is recorded with its
units and no price, never a guessed one.

**It records both cost shapes, because Group D spends in both.** Three of the eight
activities buy tokens — Tier 2's judge, the load test, the prefix-cache measurement — and
three buy vendor calls: §33.1 item 6's Exa and Firecrawl arms, item 7's Brave and Tavily
comparison, and item 1's Azure OCR bake-off, which is billed per page. Until this shipped
the second kind reached only the run's own JSON report, so `activity_totals` answered "what
did the OCR bake-off cost" with a zero that meant "never recorded" while reading as "free".
`record` takes tokens and `record_vendor` takes units; both produce the same `CostEvent`
through the same stream, and `report()` carries whichever the run actually spent.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

import httpx2

from config.base import AppSettings
from eulen.accounts.events.activity import Activity, ActivityMisattributedError
from eulen.accounts.events.tinybird import (
    CostEvent,
    CostLedgerStream,
    TokenMeasure,
    VendorMeasure,
    build_cost_ledger_stream,
)
from eulen.accounts.ledger import CallPurpose, Purpose
from eulen.accounts.pricing.catalog import (
    ModelPrice,
    PriceCatalog,
    UnpricedVendorError,
    default_catalog,
)
from eulen.accounts.pricing.meter import Meter
from eulen.accounts.pricing.routes import gateway_models
from eulen.accounts.pricing.vendors import Vendor, VendorUnit, unit_for

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Usage:
    """One offline call's token counts, as the provider reported them.

    **Reported, not estimated.** §12's own test list requires Tier 2's recorded token
    counts to equal the provider's own for the same run, and the same standard applies to
    every activity here: a figure this recorder invented would be an estimate wearing a
    measurement's clothes.
    """

    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            cached_input_tokens=self.cached_input_tokens + other.cached_input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
        )

    @property
    def empty(self) -> bool:
        return not (self.input_tokens or self.cached_input_tokens or self.output_tokens)


@dataclass(frozen=True, slots=True)
class VendorTally:
    """One vendor's consumption during an offline run, for the run's own report.

    Kept per vendor rather than as a single number, because "this run made 400 calls" is
    not a cost: four hundred Azure pages and four hundred Brave searches are different
    money, and a run that used two vendors has two figures to report. The unit travels with
    the count for the reason `VendorTotals` carries it — a bare integer is unreadable.
    """

    vendor: Vendor
    units: int = 0
    calls: int = 0
    reported_usd: Decimal = Decimal(0)
    """What the vendor itself said its calls cost, summed over the calls that said so.

    Exa returns `costDollars.total` on every response; most vendors return nothing of the
    kind. A reported figure is the invoice and a configured rate is a belief about the
    invoice, so the two are kept apart rather than added into one number whose provenance
    nobody could recover.
    """

    unreported_units: int = 0
    """Units from calls the vendor did not price, which the configured rate has to cover.

    Tracked separately so a run that mixes the two — the same vendor answering with a cost
    on some calls and not others — is priced correctly rather than approximately. That
    mixture is unlikely and it is exactly the case a single accumulator would get silently
    wrong.
    """

    @property
    def unit(self) -> VendorUnit:
        return unit_for(self.vendor)

    def plus(self, units: int, reported: Decimal | None) -> VendorTally:
        return VendorTally(
            vendor=self.vendor,
            units=self.units + units,
            calls=self.calls + 1,
            reported_usd=self.reported_usd + (reported if reported is not None else Decimal(0)),
            unreported_units=self.unreported_units + (units if reported is None else 0),
        )


class DevelopmentSpend:
    """Records one offline activity's model spend to §25.2's stream (§18.9 Group D).

    Accumulates as well as records, so a script can report its own total in its run report
    — which is what §32.72's obligation asks of any activity run before the dimension
    existed, and what makes a run's report checkable against the ledger afterwards.
    """

    def __init__(
        self,
        stream: CostLedgerStream,
        meter: Meter,
        *,
        activity: Activity,
        model: str | None,
    ) -> None:
        if activity is Activity.PRODUCT:
            raise ActivityMisattributedError(
                "The development-spend recorder cannot write `product`. §18.9's register "
                "separates development cost from product cost, and a recorder that could "
                "write the product's own value would make that separation unrecoverable."
            )
        self._stream = stream
        self._meter = meter
        self._model = model
        """The model a token call is priced as unless it names its own — the deployment's
        configured inference model, which is what every harness here calls."""
        self._activity = activity
        self._total = Usage()
        self._cost = Decimal(0)
        self._calls = 0
        self._vendors: dict[Vendor, VendorTally] = {}

    @property
    def calls(self) -> int:
        return self._calls

    @property
    def cost_usd(self) -> Decimal:
        """The run's real dollar cost: each call at the catalogued price in force when it
        started, summed — not the total re-priced, which a price change mid-run would
        misstate."""
        return self._cost

    async def record(
        self,
        usage: Usage,
        *,
        purpose: CallPurpose = Purpose.CHAT,
        at: datetime | None = None,
        model: str | None = None,
    ) -> bool:
        """Append one call's spend. Returns whether it reached the stream.

        `purpose` defaults to `chat` because that is what most Group D work *is* on the
        wire — a Tier-2 judge call is "`purpose = chat`-shaped work performed for
        `activity = retrieval_eval_tier2`", in §32.72's own words. The two axes stay
        orthogonal: the purpose says what kind of call it was, the activity says what it
        was for.

        Priced as `model`, or the recorder's default model; a call with neither cannot be
        priced, and a model call is never recorded unpriced, so that is refused.
        """
        if usage.empty:
            return False
        priced_as = model if model is not None else self._model
        if priced_as is None:
            raise ValueError("A model call needs a model to be priced as.")
        started = at if at is not None else datetime.now(UTC)
        priced = self._meter.price_call(
            model_requested=priced_as,
            model_served=priced_as,
            at=started,
            input_tokens=usage.input_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            output_tokens=usage.output_tokens,
        )
        self._total = self._total + usage
        self._cost += priced.usd
        self._calls += 1
        return await self._stream.record(
            CostEvent(
                occurred_at=started,
                purpose=purpose.value,
                activity=self._activity,
                measure=TokenMeasure(
                    input_tokens=usage.input_tokens,
                    cached_input_tokens=usage.cached_input_tokens,
                    output_tokens=usage.output_tokens,
                ),
                # No student, no reservation, no metered action — the three things a Group
                # D activity structurally does not have (§32.72).
                user_id=None,
                reservation_id=None,
                action=None,
                real_cost_usd=priced.usd,
                provider=self._meter.key(priced_as).provider,
                model=priced.model_served,
                price_version=priced.price_version,
            )
        )

    @property
    def vendor_tallies(self) -> tuple[VendorTally, ...]:
        """What each vendor consumed, in the order the vendors are declared."""
        return tuple(self._vendors[vendor] for vendor in Vendor if vendor in self._vendors)

    @property
    def vendor_cost_usd(self) -> Decimal | None:
        """The run's vendor dollars, or `None` where any of it could not be priced.

        **`None` for a partially priced run, not a partial total.** A figure that silently
        omitted the unpriced half would be the same misleading zero this mechanism exists to
        remove, one level up: a reader would take it for the run's vendor cost. The report
        below prints the per-vendor units either way, so nothing is lost by declining to
        add up what cannot be added up.
        """
        total = Decimal(0)
        for tally in self._vendors.values():
            cost = self._tally_cost(tally)
            if cost is None:
                return None
            total += cost
        return total

    def _tally_cost(self, tally: VendorTally) -> Decimal | None:
        """One vendor's dollars: what it reported, plus the configured rate for the rest.

        `None` only where the rest cannot be priced at all — a vendor that reported nothing
        and whose rate nobody configured. A tally whose calls all reported their own cost
        needs no configuration and is never `None`.
        """
        if tally.unreported_units == 0:
            return tally.reported_usd
        rate_priced = self._vendor_cost(tally.vendor, tally.unreported_units)
        return None if rate_priced is None else tally.reported_usd + rate_priced

    def _vendor_cost(self, vendor: Vendor, units: int) -> Decimal | None:
        """`units` of `vendor` at the catalogued price in force now, or `None` where the
        catalog does not price that vendor."""
        try:
            return self._meter.price_vendor(vendor, units, datetime.now(UTC)).usd
        except UnpricedVendorError:
            return None

    async def record_vendor(
        self,
        vendor: Vendor,
        units: int = 1,
        *,
        purpose: Purpose = Purpose.CHAT,
        reported_cost_usd: Decimal | None = None,
    ) -> bool:
        """Append one vendor call's spend. Returns whether it reached the stream.

        `units` defaults to one because that is what a single request is, and a request is
        what most of these vendors bill for; the OCR bake-off passes a page count instead.

        **Only a call the vendor billed for**, the same rule the in-application path
        follows: a call that never left the harness has no invoice line, and recording one
        would invent spend. A call that reached the vendor and then failed is recorded,
        because the vendor does not refund a request whose response nobody could parse.

        **`reported_cost_usd` is the vendor's own figure and it wins.** Exa returns
        `costDollars.total` on every response; where a vendor says what a call cost, that is
        the invoice and the configured rate is only this deployment's belief about it. The
        same rule the token half already follows with a `usage` block.
        """
        if units <= 0:
            return False
        tally = self._vendors.get(vendor) or VendorTally(vendor=vendor)
        self._vendors[vendor] = tally.plus(units, reported_cost_usd)
        return await self._stream.record(
            CostEvent(
                occurred_at=datetime.now(UTC),
                purpose=purpose.value,
                activity=self._activity,
                measure=VendorMeasure(vendor=vendor, units=units),
                user_id=None,
                reservation_id=None,
                action=None,
                real_cost_usd=(
                    reported_cost_usd
                    if reported_cost_usd is not None
                    else self._vendor_cost(vendor, units)
                ),
            )
        )

    def report(self) -> dict[str, Any]:
        """This run's spend, for the script's own JSON output.

        Emitted whether or not Tinybird was configured, because §32.72's obligation is
        that "any Group D activity run before the mechanism ships records its own spend in
        its run report" — and a run against an unconfigured sink is exactly that case.
        """
        vendor_cost = self.vendor_cost_usd
        return {
            "activity": self._activity.value,
            "calls": self._calls,
            "input_tokens": self._total.input_tokens,
            "cached_input_tokens": self._total.cached_input_tokens,
            "output_tokens": self._total.output_tokens,
            "real_cost_usd": str(self.cost_usd),
            "vendor_calls": sum(tally.calls for tally in self._vendors.values()),
            "vendors": [
                {
                    "vendor": tally.vendor.value,
                    "unit": tally.unit.value,
                    "units": tally.units,
                    "calls": tally.calls,
                    "real_cost_usd": (
                        None if (cost := self._tally_cost(tally)) is None else str(cost)
                    ),
                    "vendor_reported_usd": str(tally.reported_usd),
                }
                for tally in self.vendor_tallies
            ],
            # `None` where any vendor in the run is unpriced: see `vendor_cost_usd`. A
            # reader can still add the per-vendor lines that do carry a figure.
            "vendor_cost_usd": None if vendor_cost is None else str(vendor_cost),
            "recorded_to_stream": self._stream.is_configured,
        }


def evaluation_meter(settings: AppSettings, catalog: PriceCatalog | None = None) -> Meter:
    """The deployment's meter, widened to every model an evaluation may call.

    The deployment's own meter maps only its configured models to the gateway
    (`routes.gateway_models`); an evaluation also calls models nothing configures — the
    judges. Every model the catalog prices under the gateway's provider is billed by the
    gateway, so a judge is priced where it is actually served, and an uncatalogued one is
    still refused rather than priced under the chat account."""
    catalog = catalog if catalog is not None else default_catalog()
    gateway = settings.model_gateway_provider
    providers = {
        entry.key.model: gateway
        for entry in catalog.entries
        if isinstance(entry, ModelPrice) and entry.key.provider == gateway
    }
    return Meter(
        catalog,
        provider=settings.inference_provider,
        service_tier=settings.inference_service_tier,
        providers={**providers, **gateway_models(settings)},
    )


def recorder(
    settings: AppSettings, http: httpx2.AsyncClient, activity: Activity
) -> DevelopmentSpend:
    """Build a recorder for one offline activity, priced by the deployment's catalog."""
    return DevelopmentSpend(
        build_cost_ledger_stream(settings, http),
        evaluation_meter(settings),
        activity=activity,
        model=settings.inference_model,
    )


def usage_from(block: Any) -> Usage:
    """The provider's own `usage` block, as a `Usage`.

    Written against the OpenAI-compatible response shape the route speaks (§9.2), reading
    `prompt_tokens_details.cached_tokens` where it is present — §33.1 item 4 settled that
    the route does report cached input separately, in whole 1,024-token blocks, so a
    measurement that ignored it would overstate uncached input on every replayed prefix.

    A missing or unparseable block yields an empty `Usage` rather than a guess. §12's test
    list requires these counts to *equal* the provider's own, and a fabricated number is
    the one thing that cannot satisfy that.

    **Either shape the block arrives in**: the SDK's typed object, or the decoded JSON a
    harness that speaks raw HTTP holds. One reader for both, so the uncached-remainder rule
    below cannot be applied in one place and forgotten in another.
    """
    if block is None:
        return Usage()
    prompt = int(_field(block, "prompt_tokens") or 0)
    completion = int(_field(block, "completion_tokens") or 0)
    details = _field(block, "prompt_tokens_details")
    cached = int(_field(details, "cached_tokens") or 0) if details is not None else 0
    return Usage(
        # `prompt_tokens` is the total; the ledger's `input_tokens` is the **uncached
        # remainder**, because adding the two would bill the cached portion twice
        # (`ModelPrice.cost_usd`).
        input_tokens=max(prompt - cached, 0),
        cached_input_tokens=cached,
        output_tokens=completion,
    )


def _field(block: Any, name: str) -> Any:
    """One field of a usage block, whether it is a mapping or an attribute-bearing object."""
    if isinstance(block, Mapping):
        return block.get(name)
    return getattr(block, name, None)


CACHE_BLOCK_TOKENS: Final = 1024
"""The block size the route reports cached input in (§33.1 item 4).

Settled 2026-08-25: "an identical 1,332-token prefix replayed came back as 308 uncached +
1,024 cached". A prefix *below* one block reports zero however often it is replayed, which
is a threshold rather than an absence — and a measurement taken under it answers nothing,
which is why `tools/prefix_cache.py` sizes its prefix above it.
"""


__all__ = [
    "CACHE_BLOCK_TOKENS",
    "DevelopmentSpend",
    "Usage",
    "Vendor",
    "VendorTally",
    "recorder",
    "usage_from",
]
