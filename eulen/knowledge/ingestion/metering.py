"""What a student's upload costs to read, held before it is spent and charged exactly
(§7.7, §18.5, §18.6, §18.9).

One implementation for both doors a student's file comes through — a chat attachment and a
Library upload — because both reserve the same action (`ATTACHMENT_PROCESSING`) and both
run the same pipeline, so what reading a file costs is one fact with one arithmetic.

**Held in steps, because the bytes arrive after the hold.** The upload endpoint holds a
one-page bound: nothing else can be known before the file exists. Once it does, and before
anything is billed, the hold is topped up to the most the file can cost to read — every page
a billed OCR engine could be asked for, every second of audio a transcription could be
billed for (`Pipeline.billing_bound`). Once it is read, it is topped up to what that reading
and embedding its chunks come to together. A top-up the student's window cannot hold ends the
work there, and nothing that cannot be charged is spent.

**Charged exactly what was billed.** The pages the OCR engine read, the seconds the provider
reports transcribing, the tokens the embeddings consumed — each at its catalogued price. An
upload that fails is released in full, and what it had been billed is recorded as Eulen's.

**What was billed is on the ledger the moment it is billed**, so a run that dies between the OCR
call and its chunks' write — a database error, a stopped worker — leaves its cost behind it.
**And a student buys a file once**: the next run of the same upload finds what the last one
bought, and what it has to buy again is Eulen's (`CreditService.record_work`, §18.9).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from itertools import count
from typing import Final

from eulen.accounts.credits import AudioUse, CreditService, Recorded, VendorUse
from eulen.accounts.ledger import ModelCall, Purpose, Reservation
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.catalog import UnpricedVendorError
from eulen.accounts.pricing.units import charge_credits, hold_credits, usd_of
from eulen.accounts.pricing.vendors import Vendor
from eulen.accounts.subscriptions import Subscription
from eulen.data.engine import Database
from eulen.inference.tokens import count_text
from eulen.knowledge.ingestion.azure_ocr import AZURE_DOCUMENT_INTELLIGENCE_ENGINE
from eulen.knowledge.ingestion.parsers import DocumentParseError
from eulen.knowledge.ingestion.pipeline import BillingBound, Extraction
from eulen.knowledge.ingestion.runtime import BILLED_OCR_ENGINES
from eulen.knowledge.ingestion.transcribe import TRANSCRIPTION_ENGINE

READING: Final = "reading"
"""The name a file's whole reading is bought under, whichever run of the upload buys it."""


def one_page_hold(metering: CreditService, ocr_engine: str | None, at: datetime) -> Decimal:
    """What an upload holds before its bytes exist: one page of billed OCR, or one credit.

    The smallest honest bound — the file may be a single image — and the one the job tops up
    from once it can measure the file. Never less than one credit, because a hold is positive
    and an upload that bills no page still embeds its chunks.
    """
    vendor = BILLED_OCR_ENGINES.get(ocr_engine or "")
    if vendor is None:
        return Decimal(1)
    return max(Decimal(1), hold_credits(usd_of(metering.vendor_credits(vendor, 1, at))))


def _units(billed: int, estimated: int, name: str) -> Iterator[tuple[int, str, bool]]:
    """What a reading was billed for, under `name`, then what it may have been billed for without
    an answer: an attempt of its own, and Eulen's (§32.110)."""
    if billed:
        yield billed, name, False
    if estimated:
        yield estimated, uuid.uuid4().hex, True


def _keeps_pages(engine: str) -> bool:
    """Whether a page `engine` read is kept for the upload's next run
    (`checkpoint.ResumableEngine`)."""
    return engine == AZURE_DOCUMENT_INTELLIGENCE_ENGINE


def _pages(
    engine: str, billed: int, estimated: int, name: str, *, lost: bool = False
) -> list[VendorUse]:
    """Pages an OCR engine read, where that engine bills for them."""
    vendor = BILLED_OCR_ENGINES.get(engine)
    if vendor is None:
        return []
    return [
        VendorUse(
            vendor=vendor,
            units=units,
            purpose=Purpose.CHAT,
            occurred_at=datetime.now(UTC),
            step_key=key,
            estimated=guessed,
            lost=lost,
        )
        for units, key, guessed in _units(billed, estimated, name)
    ]


def _seconds(model: str | None, billed: int, estimated: int, name: str) -> list[AudioUse]:
    """Seconds of a recording a model transcribed."""
    if model is None:
        return []
    return [
        AudioUse(
            model=model,
            seconds=units,
            occurred_at=datetime.now(UTC),
            step_key=key,
            estimated=guessed,
        )
        for units, key, guessed in _units(billed, estimated, name)
    ]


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

    def __post_init__(self) -> None:
        """Refuse to exist beside a billed OCR engine the catalog cannot price (§18.3).

        The same fail-closed rule `eulen.accounts.pricing.readiness` applies to a configured
        model: a per-page engine is configured deliberately, every scan it reads is billed, and a
        process that could not charge for those pages would either guess or give them away.
        Built at startup in both the API and the worker, so the refusal is a boot failure.
        """
        vendor, now = self._reader, datetime.now(UTC)
        if vendor is not None and not self.credits.prices_vendor(vendor, now):
            raise UnpricedVendorError(vendor, now)

    @property
    def _reader(self) -> Vendor | None:
        """Who bills for a page read here, or `None` where nobody does."""
        return BILLED_OCR_ENGINES.get(self.ocr_engine or "")

    def bound_credits(self, bound: BillingBound) -> Decimal:
        """What reading a file at `bound` can at most cost, in credits, at current prices."""
        now = datetime.now(UTC)
        total = Decimal(0)
        if self._reader is not None and bound.ocr_pages:
            total += self.credits.vendor_credits(self._reader, bound.ocr_pages, now)
        if bound.audio_seconds and self.transcription_model is not None:
            price = self.credits.meter.model_price(self.transcription_model, now)
            total += charge_credits(price.cost_usd_for_audio(bound.audio_seconds))
        return total

    async def hold_embedding(
        self,
        subscription: Subscription | None,
        reservation: Reservation | None,
        extraction: Extraction,
        model: str,
    ) -> bool:
        """Top the hold up to what this file's reading and embedding its chunks can cost together —
        or refuse, where the embedding provider's account is over its daily spend ceiling
        (`eulen.accounts.fuse`); the upload is then indexed lexically, as for any refusal.

        Together, because the hold taken before the file was read covers a page a born-digital
        file never needed, and because the sum is the same on every run of the upload: a retry
        holds nothing more."""
        if subscription is None or reservation is None:
            return True
        if await self.credits.fuse.closed(self.credits.model_account(model), datetime.now(UTC)):
            return False
        price = self.credits.meter.model_price(model, datetime.now(UTC))
        # Every attempt may be recorded (§32.110), so every attempt is held.
        attempts = self.credits.settings.inference_max_retries + 1
        tokens = input_bound(sum(count_text(chunk.text) for chunk in extraction.chunks))
        embedding = charge_credits(price.cost_usd(input_tokens=tokens * attempts))
        reading = self.bound_credits(
            BillingBound(
                ocr_pages=len(extraction.ocr_pages), audio_seconds=extraction.audio_seconds
            )
        )
        return await self.hold(subscription, reservation, reading + embedding)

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
        vendor = self._reader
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
        current = self._held.get(reservation.id, reservation.credits)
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

    async def record_extraction(
        self, reservation: Reservation | None, extraction: Extraction
    ) -> None:
        """Write the billed units one extraction bought: OCR pages and transcribed seconds.

        A scan's pages are kept as they are read (`checkpoint`), so a run that bought only the
        pages an earlier one had not is a purchase of its own. A whole reading is one purchase
        however often it is made, and an engine that keeps no pages makes no other.
        """
        engine, billed = extraction.ocr_engine, extraction.ocr_billed
        whole = billed == len(extraction.ocr_pages) or not _keeps_pages(engine)
        await self._write(
            reservation,
            vendor=_pages(
                engine,
                billed,
                extraction.ocr_estimated,
                READING if whole else uuid.uuid4().hex,
            ),
            audio=_seconds(
                extraction.document.billed_model,
                extraction.audio_seconds,
                extraction.estimated_audio_seconds,
                READING,
            ),
        )

    async def record_failure(
        self, reservation: Reservation | None, failure: DocumentParseError
    ) -> None:
        """Write what an engine had already been paid for when it failed, or was stopped.

        A hosted OCR service bills the pages it read before the one that failed. They are the
        student's only if a later run finds them kept and finishes the file: an upload that ends
        here is released in full, which makes them Eulen's, and so is a page nothing kept.
        """
        billed, estimated, name = failure.billed_units, failure.estimated_units, uuid.uuid4().hex
        if failure.engine == TRANSCRIPTION_ENGINE:
            seconds = _seconds(self.transcription_model, billed, estimated, name)
            await self._write(reservation, audio=seconds)
        else:
            lost = not _keeps_pages(failure.engine)
            pages = _pages(failure.engine, billed, estimated, name, lost=lost)
            await self._write(reservation, vendor=pages)

    async def record_calls(
        self, reservation: Reservation | None, calls: Sequence[ModelCall]
    ) -> None:
        """Write the embedding calls a run made, each answered one under its place in the file."""
        place = count()
        await self._write(
            reservation,
            calls=[
                Recorded(
                    call=call
                    if call.estimated
                    else replace(call, step_key=f"embedding:{next(place)}")
                )
                for call in calls
            ],
        )

    async def _write(
        self,
        reservation: Reservation | None,
        *,
        calls: Sequence[Recorded] = (),
        vendor: Sequence[VendorUse] = (),
        audio: Sequence[AudioUse] = (),
    ) -> None:
        if reservation is not None and (calls or vendor or audio):
            await self.credits.record_work(
                reservation.id, calls=calls, vendor=vendor, audio=audio, at=datetime.now(UTC)
            )

    async def close(
        self,
        subscription: Subscription,
        reservation: Reservation,
        *,
        succeeded: bool,
    ) -> None:
        """Charge the upload what it bought, or release it (§18.5, §18.6, §29.2).

        **A failed ingestion never leaves a student charged**, which §29.2 lists as a test
        that is not optional: a run that did not succeed is released in full, and what it had
        been billed becomes Eulen's. Idempotent through the ledger, so a retried handler
        cannot charge or refund twice.
        """
        self._held.pop(reservation.id, None)
        now = datetime.now(UTC)
        async with self.database.session() as session:
            if succeeded:
                await self.credits.settle(session, subscription, reservation=reservation, at=now)
            else:
                await self.credits.release(session, subscription, reservation=reservation, at=now)


__all__ = ["UploadMetering", "one_page_hold"]
