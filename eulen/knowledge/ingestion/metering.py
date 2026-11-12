"""What a student's upload costs to read, held before it is spent and charged exactly
(§7.7, §18.5, §18.6, §18.9).

One implementation for both doors a student's file comes through — a chat attachment and a
Library upload — because both reserve the same action (`ATTACHMENT_PROCESSING`) and both
run the same pipeline, so what reading a file costs is one fact with one arithmetic.

**Held in steps, because the bytes arrive after the hold.** The upload endpoint holds a
one-page bound: nothing else can be known before the file exists. Once it does, and before
anything is billed, the hold is topped up to the most the file can cost to read — every page
a billed OCR engine could be asked for, every second of audio a transcription could be
billed for (`Pipeline.billing_bound`). Once its chunks exist, it is topped up again to what
embedding them costs. A top-up the student's window cannot hold ends the work there, and
nothing that cannot be charged is spent.

**Charged exactly what was billed.** The pages the OCR engine read, the seconds the provider
reports transcribing, the tokens the embeddings consumed — each at its catalogued price. A
run that fails is released in full, and what it had been billed is recorded as Eulen's.

**What was billed is recorded as it is billed**, against the upload's hold, rather than
carried back in a result: a run that dies between the OCR call and its chunks' write — a
database error, a cancelled worker — has still been billed for those pages, and closing its
hold must still find them to record as Eulen's (§18.9).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from eulen.accounts.credits import AudioUse, CreditService, Recorded, VendorUse
from eulen.accounts.ledger import ModelCall, Purpose, Reservation
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.catalog import UnpricedVendorError
from eulen.accounts.pricing.units import charge_credits, hold_credits, usd_of
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.pipeline import BillingBound, Extraction
from eulen.knowledge.ingestion.runtime import BILLED_OCR_ENGINES
from eulen.knowledge.ingestion.transcribe import TRANSCRIPTION_ENGINE


def one_page_hold(metering: CreditService, ocr_engine: str | None, at: datetime) -> Decimal:
    """What an upload holds before its bytes exist: one page of billed OCR, or one credit.

    The smallest honest bound — the file may be a single image — and the one the job tops up
    from once it can measure the file. Never less than one credit, because a hold is positive
    and an upload that bills no page still embeds its chunks.
    """
    vendor = BILLED_OCR_ENGINES.get(ocr_engine) if ocr_engine is not None else None
    if vendor is None:
        return Decimal(1)
    return max(Decimal(1), hold_credits(usd_of(metering.vendor_credits(vendor, 1, at))))


@dataclass(slots=True)
class _Billed:
    """Everything one upload's run has been billed so far, for its settlement."""

    vendor: list[VendorUse] = field(default_factory=list)
    audio: list[AudioUse] = field(default_factory=list)
    calls: list[ModelCall] = field(default_factory=list)


@dataclass(slots=True)
class UploadMetering:
    """Holds and charges for one process's uploads."""

    credits: CreditService
    database: Database
    ocr_engine: str | None
    transcription_model: str | None
    _held: dict[uuid.UUID, Decimal] = field(default_factory=dict)
    """Each in-flight upload's hold after its top-ups, so a later top-up adds only what the
    earlier ones did not already hold."""

    _billed: dict[uuid.UUID, _Billed] = field(default_factory=dict)
    """Each in-flight upload's billed work, recorded the moment it is billed."""

    def __post_init__(self) -> None:
        """Refuse to exist beside a billed OCR engine the catalog cannot price (§18.3).

        The same fail-closed rule `eulen.accounts.pricing.readiness` applies to a configured
        model: a per-page engine is configured deliberately, every scan it reads is billed, and a
        process that could not charge for those pages would either guess or give them away.
        Built at startup in both the API and the worker, so the refusal is a boot failure.
        """
        vendor = BILLED_OCR_ENGINES.get(self.ocr_engine) if self.ocr_engine is not None else None
        now = datetime.now(UTC)
        if vendor is not None and not self.credits.prices_vendor(vendor, now):
            raise UnpricedVendorError(vendor, now)

    def bound_credits(self, bound: BillingBound) -> Decimal:
        """What reading a file at `bound` can at most cost, in credits, at current prices."""
        now = datetime.now(UTC)
        total = Decimal(0)
        vendor = BILLED_OCR_ENGINES.get(self.ocr_engine) if self.ocr_engine is not None else None
        if vendor is not None and bound.ocr_pages:
            total += self.credits.vendor_credits(vendor, bound.ocr_pages, now)
        if bound.audio_seconds and self.transcription_model is not None:
            price = self.credits.meter.model_price(self.transcription_model, now)
            total += charge_credits(price.cost_usd_for_audio(bound.audio_seconds))
        return total

    async def hold_embedding(
        self,
        subscription: Subscription | None,
        reservation: Reservation | None,
        model: str,
        token_counts: Sequence[int],
    ) -> bool:
        """Add what embedding chunks of `token_counts` can at most cost to the upload's hold —
        or refuse, where the embedding provider's account is over its daily spend ceiling
        (`eulen.accounts.fuse`); the upload is then indexed lexically, as for any refusal."""
        if subscription is None or reservation is None:
            return True
        if await self.credits.fuse.closed(self.credits.model_account(model), datetime.now(UTC)):
            return False
        price = self.credits.meter.model_price(model, datetime.now(UTC))
        # Every attempt may be recorded (§32.110), so every attempt is held.
        attempts = self.credits.settings.inference_max_retries + 1
        cost = charge_credits(
            price.cost_usd(input_tokens=input_bound(sum(token_counts)) * attempts)
        )
        return await self.hold(subscription, reservation, self._current(reservation) + cost)

    def _current(self, reservation: Reservation) -> Decimal:
        return self._held.get(reservation.id, reservation.credits)

    async def paused(self, reservation: Reservation | None, bound: BillingBound) -> bool:
        """Whether a billed engine this file needs has reached its account's daily spend
        ceiling (§18.9, `eulen.accounts.fuse`) — the route is then unavailable for the rest
        of the UTC day, exactly as an unconfigured engine's is (§32.44).

        Without a hold — a test driving the pipeline alone — nothing is billed to anyone,
        so nothing is paused: `hold`'s own contract."""
        if reservation is None:
            return False
        now = datetime.now(UTC)
        fuse = self.credits.fuse
        vendor = BILLED_OCR_ENGINES.get(self.ocr_engine) if self.ocr_engine is not None else None
        if bound.ocr_pages and vendor is not None and await fuse.closed(vendor.value, now):
            return True
        return (
            bool(bound.audio_seconds)
            and self.transcription_model is not None
            and await fuse.closed(self.credits.model_account(self.transcription_model), now)
        )

    async def hold(
        self,
        subscription: Subscription | None,
        reservation: Reservation | None,
        needed: Decimal,
    ) -> bool:
        """Top the upload's hold up to `needed`, or say the student's window cannot (§18.5).

        Without a hold — a test driving the pipeline alone — there is nothing to top up.
        """
        if subscription is None or reservation is None:
            return True
        current = self._current(reservation)
        if needed <= current:
            return True
        at = datetime.now(UTC)
        extended = await self.credits.top_up(
            subscription,
            reservation=reservation,
            amount=hold_credits(usd_of(needed - current)),
            # The bound, not the step that asked for it: a job resumed after a crash holds
            # for the same file to the same bound, and finds the extension it already took
            # rather than holding for the same pages twice.
            step=f"bound:{needed:.6f}",
            now=at,
        )
        if extended is None:
            return False
        self._held[reservation.id] = extended.credits
        return True

    def record_extraction(self, reservation: Reservation | None, extraction: Extraction) -> None:
        """Record the billed units one extraction consumed: OCR pages and transcribed seconds."""
        if reservation is None:
            return
        now = datetime.now(UTC)
        vendor: Vendor | None = BILLED_OCR_ENGINES.get(extraction.ocr_engine)
        pages = (
            (
                VendorUse(
                    vendor=vendor,
                    units=extraction.ocr_billed,
                    purpose=Purpose.CHAT,
                    occurred_at=now,
                    step_key=uuid.uuid4().hex,
                ),
            )
            if vendor is not None and extraction.ocr_billed
            else ()
        )
        model = extraction.document.billed_model
        audio = (
            (
                AudioUse(
                    model=model,
                    seconds=extraction.audio_seconds,
                    occurred_at=now,
                    step_key=uuid.uuid4().hex,
                ),
            )
            if model is not None and extraction.audio_seconds
            else ()
        )
        if vendor is not None and extraction.ocr_estimated:
            pages = (
                *pages,
                VendorUse(
                    vendor=vendor,
                    units=extraction.ocr_estimated,
                    purpose=Purpose.CHAT,
                    occurred_at=now,
                    step_key=uuid.uuid4().hex,
                    estimated=True,
                ),
            )
        if model is not None and extraction.estimated_audio_seconds:
            audio = (
                *audio,
                AudioUse(
                    model=model,
                    seconds=extraction.estimated_audio_seconds,
                    occurred_at=now,
                    step_key=uuid.uuid4().hex,
                    estimated=True,
                ),
            )
        billed = self._billed.setdefault(reservation.id, _Billed())
        billed.vendor.extend(pages)
        billed.audio.extend(audio)

    def record_failure(self, reservation: Reservation | None, failure: DocumentParseError) -> None:
        """Record the pages an engine had already been paid for when it failed.

        A hosted OCR service bills the pages it read before the one that failed, and a failed
        run is released in full to the student — so this is Eulen's cost, and the only record
        of it. `close(succeeded=False)` files whatever was recorded here as the platform's.
        """
        if reservation is None:
            return
        now = datetime.now(UTC)
        if failure.engine == TRANSCRIPTION_ENGINE:
            if failure.estimated_units and self.transcription_model is not None:
                self._billed.setdefault(reservation.id, _Billed()).audio.append(
                    AudioUse(
                        model=self.transcription_model,
                        seconds=failure.estimated_units,
                        occurred_at=now,
                        step_key=uuid.uuid4().hex,
                        estimated=True,
                    )
                )
            return
        vendor = BILLED_OCR_ENGINES.get(failure.engine)
        if vendor is None:
            return
        for units, estimated in ((failure.billed_units, False), (failure.estimated_units, True)):
            if units:
                self._billed.setdefault(reservation.id, _Billed()).vendor.append(
                    VendorUse(
                        vendor=vendor,
                        units=units,
                        purpose=Purpose.CHAT,
                        occurred_at=now,
                        step_key=uuid.uuid4().hex,
                        estimated=estimated,
                    )
                )

    def record_calls(self, reservation: Reservation | None, calls: Sequence[ModelCall]) -> None:
        """Record the embedding calls a run made, each the moment it returned."""
        if reservation is not None:
            self._billed.setdefault(reservation.id, _Billed()).calls.extend(calls)

    async def close(
        self,
        subscription: Subscription,
        reservation: Reservation,
        *,
        succeeded: bool,
    ) -> None:
        """Charge the upload exactly, or release it (§18.5, §18.6, §29.2).

        **A failed ingestion never leaves a student charged**, which §29.2 lists as a test
        that is not optional: a run that did not succeed is released in full, and what it had
        been billed is recorded as Eulen's. Idempotent through the ledger, so a retried handler
        cannot charge or refund twice.
        """
        self._held.pop(reservation.id, None)
        billed = self._billed.pop(reservation.id, _Billed())
        calls = tuple(Recorded(call=call) for call in billed.calls)
        async with self.database.session() as session:
            if succeeded:
                await self.credits.settle(
                    session,
                    subscription,
                    reservation=reservation,
                    calls=calls,
                    vendor=billed.vendor,
                    audio=billed.audio,
                    at=datetime.now(UTC),
                )
                return
            await self.credits.release(
                session,
                subscription,
                reservation=reservation,
                calls=calls,
                vendor=billed.vendor,
                audio=billed.audio,
                at=datetime.now(UTC),
            )


__all__ = ["UploadMetering", "one_page_hold"]
