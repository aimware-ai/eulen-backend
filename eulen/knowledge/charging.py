"""What a retrieval rung spends, charged to whoever caused it (§18.6, §18.9).

A rung that bills — an OpenAlex search, a Firecrawl read, a book-library page query — runs
inside a student's turn or Deep Research run but holds only the action's id
(`SourceRequest.reservation_id`). This is the one way such a rung reports a cost: to the
student's action where there is one, so they are charged exactly for it, and to Eulen where
there is not — the evaluation harness, a background sweep.

**Recording never gates the work** (§32.44). A rung that has already consulted its vendor
does not lose the student their passages to a failed ledger write; the failure is logged,
and the nightly reconciliation (`eulen.analytics.reconciliation`) is what makes a persistent
one visible.
"""

from __future__ import annotations

import logging
from datetime import datetime

from eulen.accounts.credits import CreditService, VendorUse
from eulen.accounts.ledger import ModelCall, Purpose
from eulen.accounts.pricing.vendors import Vendor
from eulen.knowledge.rerank import Charge
from eulen.knowledge.sources import SourceRequest

logger = logging.getLogger(__name__)


async def charge_vendor(
    metering: CreditService,
    request: SourceRequest,
    *,
    vendor: Vendor,
    units: int,
    at: datetime,
    step_key: str,
) -> None:
    """Charge `units` of `vendor` to the request's action, or record them as Eulen's."""
    if units <= 0:
        return
    try:
        if request.reservation_id is not None:
            await metering.record_use(
                reservation_id=request.reservation_id,
                vendor=VendorUse(
                    vendor=vendor,
                    units=units,
                    purpose=Purpose.CHAT,
                    occurred_at=at,
                    step_key=step_key,
                ),
            )
        else:
            await metering.record_vendor_call(
                vendor=vendor, units=units, purpose=Purpose.CHAT, at=at
            )
    except Exception:
        logger.warning(
            "A retrieval vendor call could not be recorded",
            exc_info=True,
            extra={"provider_vendor": vendor.value},
        )


async def charge_call(metering: CreditService, request: SourceRequest, *, call: ModelCall) -> None:
    """Charge one model call — an embedding a rung made — to the request's action, or record
    it as Eulen's."""
    try:
        if request.reservation_id is not None:
            await metering.record_use(reservation_id=request.reservation_id, call=call)
        else:
            await metering.record_platform_call(
                purpose=call.purpose, call=call, at=call.occurred_at
            )
    except Exception:
        logger.warning("A retrieval model call could not be recorded", exc_info=True)


def charger(metering: CreditService, request: SourceRequest) -> Charge:
    """Bind `request`'s action as the place each billed rerank receipt is charged.

    Handed to the rerank stage, so the receipt it receives from the provider is charged once,
    to the student who asked, exactly as `charge_call` charges a rung's own embedding.
    """

    async def charge(call: ModelCall) -> None:
        await charge_call(metering, request, call=call)

    return charge


__all__ = ["charge_call", "charge_vendor", "charger"]
