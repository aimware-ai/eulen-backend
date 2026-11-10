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
from dataclasses import dataclass
from datetime import datetime

from eulen.accounts.credits import CallClearance, CreditService, VendorUse
from eulen.accounts.ledger import ModelCall, Purpose
from eulen.accounts.pricing.vendors import Vendor
from eulen.knowledge.rerank import Charge
from eulen.knowledge.sources import SourceRequest, principal

logger = logging.getLogger(__name__)


async def clear_vendor(
    metering: CreditService,
    request: SourceRequest,
    *,
    vendor: Vendor,
    units: int,
    at: datetime,
) -> CallClearance:
    """Whether a billed call may leave on this request's behalf (§32.108).

    Before the call, unlike everything else here: what a vendor has already been paid cannot be
    taken back. Work with no student behind it has no ceiling to reach.
    """
    user_id = principal(request)
    if request.reservation_id is None or user_id is None:
        return CallClearance(allowed=True)
    return await metering.open_vendor_call(
        user_id=user_id, reservation_id=request.reservation_id, vendor=vendor, units=units, now=at
    )


async def conclude_vendor(
    metering: CreditService, request: SourceRequest, clearance: CallClearance, *, billed: bool
) -> None:
    """Close a clearance whose call reported no charge. `billed`: it may have cost something."""
    if clearance.exposure is None or request.reservation_id is None:
        return
    try:
        await metering.conclude_call(
            reservation_id=request.reservation_id, exposure=clearance.exposure, billed=billed
        )
    except Exception:
        logger.warning("A retrieval vendor call could not be concluded", exc_info=True)


async def clear_compute(
    metering: CreditService,
    request: SourceRequest,
    *,
    model: str,
    estimated_input_tokens: int,
    at: datetime,
) -> CallClearance:
    """Whether an embedding or a rerank may leave on this request's behalf (§32.108)."""
    user_id = principal(request)
    if request.reservation_id is None or user_id is None:
        return CallClearance(allowed=True)
    return await metering.open_compute_call(
        user_id=user_id,
        reservation_id=request.reservation_id,
        model=model,
        estimated_input_tokens=estimated_input_tokens,
        now=at,
    )


async def charge_vendor(
    metering: CreditService,
    request: SourceRequest,
    *,
    vendor: Vendor,
    units: int,
    at: datetime,
    step_key: str,
    clearance: CallClearance | None = None,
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
                resolved=()
                if clearance is None or clearance.exposure is None
                else (clearance.exposure,),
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


async def charge_call(
    metering: CreditService,
    request: SourceRequest,
    *,
    call: ModelCall,
    clearance: CallClearance | None = None,
) -> None:
    """Charge one model call — an embedding a rung made — to the request's action, or record
    it as Eulen's. `clearance` is what `clear_compute` gave it, closed with the cost."""
    try:
        if request.reservation_id is not None:
            await metering.record_use(
                reservation_id=request.reservation_id,
                call=call,
                resolved=()
                if clearance is None or clearance.exposure is None
                else (clearance.exposure,),
            )
        else:
            await metering.record_platform_call(
                purpose=call.purpose, call=call, at=call.occurred_at
            )
    except Exception:
        logger.warning("A retrieval model call could not be recorded", exc_info=True)


@dataclass(frozen=True, slots=True)
class RequestCharge:
    """Where a rerank's receipts are charged, and who clears each request before it leaves."""

    metering: CreditService
    request: SourceRequest

    async def __call__(self, call: ModelCall) -> None:
        await charge_call(self.metering, self.request, call=call)

    async def clear(
        self, *, model: str, estimated_input_tokens: int, at: datetime
    ) -> CallClearance:
        return await clear_compute(
            self.metering,
            self.request,
            model=model,
            estimated_input_tokens=estimated_input_tokens,
            at=at,
        )

    async def conclude(self, clearance: CallClearance, *, billed: bool) -> None:
        await conclude_vendor(self.metering, self.request, clearance, billed=billed)


def charger(metering: CreditService, request: SourceRequest) -> Charge:
    """Bind `request`'s action as the place each billed rerank receipt is charged.

    Handed to the rerank stage, so the receipt it receives from the provider is charged once,
    to the student who asked, exactly as `charge_call` charges a rung's own embedding, and so
    each request is cleared against that student's ceiling before it leaves.
    """
    return RequestCharge(metering, request)


__all__ = [
    "RequestCharge",
    "charge_call",
    "charge_vendor",
    "charger",
    "clear_compute",
    "clear_vendor",
    "conclude_vendor",
]
