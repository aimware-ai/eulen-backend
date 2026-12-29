"""What a student's upload costs to read, charged exactly (§7.7, §18.5, §18.6, §18.9).

One implementation for both doors a student's file comes through — a chat attachment and a
Library upload — because both admit the same action (`ATTACHMENT_PROCESSING`) and both
run the same pipeline, so what reading a file costs is one fact with one arithmetic.

**Nothing is taken before the file is read** (§18.5). The upload starts while the student's
windows have something left and is charged once it is read. What is asked before anything
is billed is only whether the most the file can cost to read — every page a billed OCR
engine could be asked for, every second of audio a transcription could be billed for
(`Pipeline.billing_bound`) — still fits under the 31-day cost ceiling, and the same for
embedding its chunks. Work that does not fit is not bought.

**Charged exactly what was billed.** The pages the OCR engine read, the seconds the provider
reports transcribing, the tokens the embeddings consumed — each at its catalogued price. An
upload that fails is charged nothing, and what it had been billed is recorded as Eulen's.

**What was billed is on the ledger the moment it is billed**, so a run that dies between the OCR
call and its chunks' write — a database error, a stopped worker — leaves its cost behind it.
**And a student buys a file once**: the next run of the same upload finds what the last one
bought, and what it has to buy again is Eulen's (`CreditService.record_work`, §18.9).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from itertools import count
from typing import Final

from eulen.accounts.credits import AudioUse, CreditService, Recorded, VendorUse
from eulen.accounts.ledger import ModelCall, Purpose, Reservation
from eulen.accounts.pricing.bounds import input_bound
from eulen.accounts.pricing.catalog import UnpricedVendorError
from eulen.accounts.pricing.units import charge_credits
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

_EMBEDDING: Final = "embedding"


def _clearance(reservation: Reservation, work: str) -> uuid.UUID:
    """The name of the clearance an upload is given for its reading or its embedding (`fits`).

    The same from every process that runs the upload, so the one that writes what the work
    cost closes what another opened, and a run resumed after one that died asks in its place.
    """
    return uuid.uuid5(reservation.id, work)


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
    """Charges for one process's uploads."""

    credits: CreditService
    database: Database
    ocr_engine: str | None
    transcription_model: str | None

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

    async def embeds(
        self,
        subscription: Subscription | None,
        reservation: Reservation | None,
        extraction: Extraction,
        model: str,
    ) -> bool:
        """Whether this file's chunks may be embedded: what that can cost fits under the cost
        ceiling, and the embedding provider's account is not over its daily spend ceiling
        (`eulen.accounts.fuse`). Otherwise the upload is indexed lexically."""
        if subscription is None or reservation is None:
            return True
        if await self.credits.fuse.closed(self.credits.model_account(model), datetime.now(UTC)):
            return False
        price = self.credits.meter.model_price(model, datetime.now(UTC))
        # Every attempt may be recorded (§32.110), so every attempt is counted.
        attempts = self.credits.settings.inference_max_retries + 1
        tokens = input_bound(sum(count_text(chunk.text) for chunk in extraction.chunks))
        embedding = charge_credits(price.cost_usd(input_tokens=tokens * attempts))
        return await self.fits(subscription, reservation, embedding, work=_EMBEDDING)

    async def paused(self, reservation: Reservation | None, bound: BillingBound) -> bool:
        """Whether a billed engine this file needs has reached its account's daily spend
        ceiling (§18.9, `eulen.accounts.fuse`) — the route is then unavailable for the rest
        of the UTC day, exactly as an unconfigured engine's is (§32.44).

        Without an action — a test driving the pipeline alone — nothing is billed to anyone,
        so nothing is paused: `fits`'s own contract."""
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

    async def still_to_buy(self, reservation: Reservation | None, bound: BillingBound) -> Decimal:
        """What reading a file at `bound` can still cost: its bound, less what an earlier run
        of the same upload bought and kept.

        A scan resumed from its kept pages (`checkpoint.ResumableEngine`) reads only the rest,
        and the pages it kept are on the ledger already, where the cost ceiling counts them.
        Asking for the whole file again would count them twice.
        """
        needed = self.bound_credits(bound)
        resumes = self.ocr_engine is not None and _keeps_pages(self.ocr_engine)
        if reservation is None or not bound.ocr_pages or not resumes or needed <= 0:
            return needed
        async with self.database.session() as session:
            kept = await self.credits.student_spend(session, reservation.id)
        return max(needed - kept, Decimal(0))

    async def fits(
        self,
        subscription: Subscription | None,
        reservation: Reservation | None,
        needed: Decimal,
        *,
        work: str = READING,
    ) -> bool:
        """Whether `needed` credits of `work` fit under the student's cost ceiling (§32.108).

        Cleared as a model call is (`CreditService.open_call`), so work that has been approved
        and not yet billed is counted against whatever asks next. The clearance is named by the
        upload and the work (`_clearance`): the write of what the work cost closes it, from
        whichever process makes it. One still standing when the same work is asked for again,
        or when the upload closes, belonged to a run that ended without that write: what it
        could have cost stays on the action's record.

        Without an action — a test driving the pipeline alone — there is nobody to ask for, and
        work that bills nothing has nothing to fit.
        """
        if subscription is None or reservation is None or needed <= 0:
            return True
        clearance = await self.credits.open_call(
            subscription,
            reservation_id=reservation.id,
            bound=needed,
            absorbed=False,
            now=datetime.now(UTC),
            exposure=_clearance(reservation, work),
        )
        return clearance.allowed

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
            work=READING,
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
        here is charged nothing, which makes them Eulen's, and so is a page nothing kept.
        """
        billed, estimated, name = failure.billed_units, failure.estimated_units, uuid.uuid4().hex
        if failure.engine == TRANSCRIPTION_ENGINE:
            seconds = _seconds(self.transcription_model, billed, estimated, name)
            await self._write(reservation, work=READING, audio=seconds)
        else:
            lost = not _keeps_pages(failure.engine)
            pages = _pages(failure.engine, billed, estimated, name, lost=lost)
            await self._write(reservation, work=READING, vendor=pages)

    async def record_calls(
        self, reservation: Reservation | None, calls: Sequence[ModelCall]
    ) -> None:
        """Write the embedding calls a run made, each answered one under its place in the file.

        A run that reports none after it was cleared says nothing about what it was billed."""
        place = count()
        await self._write(
            reservation,
            work=_EMBEDDING,
            reported=bool(calls),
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
        work: str,
        calls: Sequence[Recorded] = (),
        vendor: Sequence[VendorUse] = (),
        audio: Sequence[AudioUse] = (),
        reported: bool = True,
    ) -> None:
        """Write what `work` cost, which closes the clearance it was given (`fits`). Written
        where it cost nothing too: the clearance is then all there is to close. `reported`
        says the work said what it was billed; where it did not, its bound is kept."""
        if reservation is not None:
            cleared = (_clearance(reservation, work),)
            await self.credits.record_work(
                reservation.id,
                calls=calls,
                vendor=vendor,
                audio=audio,
                at=datetime.now(UTC),
                resolved=cleared if reported else (),
                unresolved=() if reported else cleared,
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
        that is not optional: a run that did not succeed is charged nothing, and what it had
        been billed becomes Eulen's. Idempotent through the ledger, so a retried handler
        cannot charge twice.

        A clearance still standing here is work that was approved and never said what it
        bought: a read stopped before it reported, an embedding that raised. Its bound stays
        on the action's record, as a model call's does when nobody saw it end (§32.108).
        """
        now = datetime.now(UTC)
        standing = [_clearance(reservation, work) for work in (READING, _EMBEDDING)]
        async with self.database.session() as session:
            if succeeded:
                await self.credits.settle(
                    session, subscription, reservation=reservation, at=now, unresolved=standing
                )
            else:
                await self.credits.release(
                    session, subscription, reservation=reservation, at=now, unresolved=standing
                )


__all__ = ["UploadMetering"]
