"""A billed academic search clears the student's cost ceiling before it is made (§32.108).

What a vendor has been paid cannot be taken back, so a charge recorded afterwards cannot keep a
student under the ceiling. These drive the rung itself, with the ledger replaced by a recorder.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest

from eulen.accounts.credits import CallClearance, VendorUse
from eulen.accounts.pricing.vendors import Vendor
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.providers import ProviderRateLimitedError
from tests.eulen.knowledge.external.test_hierarchy import (
    RefusingPacer,
    StubProvider,
    request,
)
from tests.eulen.knowledge.external.test_hierarchy import (
    academic as build_rung,
)

pytestmark = pytest.mark.usefixtures("every_provider_planned")

EXPOSURE = uuid.uuid4()
RESERVATION = uuid.uuid4()


@dataclass
class Ledger:
    """What the rung tells metering, in place of a real ledger."""

    allowed: bool = True
    cleared: list[Vendor] = field(default_factory=list)
    charged: list[tuple[VendorUse | None, tuple[uuid.UUID, ...]]] = field(default_factory=list)
    concluded: list[bool] = field(default_factory=list)

    async def open_vendor_call(
        self,
        *,
        user_id: uuid.UUID,
        reservation_id: uuid.UUID,
        vendor: Vendor,
        units: int,
        now: datetime,
    ) -> CallClearance:
        assert (user_id, reservation_id, units) == (user_id, RESERVATION, 1)
        assert now.tzinfo is not None
        self.cleared.append(vendor)
        return CallClearance(allowed=self.allowed, exposure=EXPOSURE if self.allowed else None)

    async def record_use(
        self,
        *,
        reservation_id: uuid.UUID,
        vendor: VendorUse | None = None,
        resolved: Collection[uuid.UUID] = (),
    ) -> None:
        assert reservation_id == RESERVATION
        self.charged.append((vendor, tuple(resolved)))

    async def conclude_vendor_call(
        self, *, reservation_id: uuid.UUID, exposure: uuid.UUID, billed: bool
    ) -> None:
        assert (reservation_id, exposure) == (RESERVATION, EXPOSURE)
        self.concluded.append(billed)


async def _searched(provider: StubProvider, recorder: Ledger, *refused: str, **fields: Any) -> None:
    source = build_rung(provider, database=object(), pacer=RefusingPacer(*refused))  # type: ignore[arg-type]
    source._credits = recorder  # type: ignore[assignment]
    await source.search(request(**{"reservation_id": RESERVATION, **fields}))


async def test_a_billed_search_past_the_ceiling_never_reaches_the_vendor() -> None:
    provider, recorder = StubProvider("openalex"), Ledger(allowed=False)

    await _searched(provider, recorder)

    assert recorder.cleared == [Vendor.OPENALEX]
    assert provider.calls == []
    assert recorder.charged == []


async def test_an_answered_search_replaces_its_clearance_with_its_charge() -> None:
    provider, recorder = StubProvider("openalex"), Ledger()

    await _searched(provider, recorder)

    assert len(provider.calls) == 1
    [(use, resolved)] = recorder.charged
    assert use is not None
    assert use.vendor is Vendor.OPENALEX
    assert resolved == (EXPOSURE,)
    assert recorder.concluded == []


async def test_a_search_that_failed_may_have_been_billed() -> None:
    recorder = Ledger()

    await _searched(StubProvider("openalex", fails=True), recorder)

    assert recorder.charged == []
    assert recorder.concluded == [True]


async def test_a_search_the_vendor_refused_was_not_billed() -> None:
    @dataclass
    class RateLimited(StubProvider):
        async def search(self, *args: Any, **kwargs: Any) -> tuple[ExternalCandidate, ...]:
            raise ProviderRateLimitedError(self.provider_name, status=429, retry_after="60")

    recorder = Ledger()

    await _searched(RateLimited("openalex"), recorder)

    assert recorder.concluded == [False]


async def test_a_search_paced_out_after_clearance_never_left() -> None:
    provider, recorder = StubProvider("openalex"), Ledger()

    await _searched(provider, recorder, "openalex")

    assert provider.calls == []
    assert recorder.concluded == [False]


async def test_a_provider_that_bills_nothing_is_not_checked() -> None:
    provider, recorder = StubProvider("arxiv"), Ledger()

    await _searched(provider, recorder)

    assert len(provider.calls) == 1
    assert recorder.cleared == []


async def test_a_search_with_no_student_action_behind_it_is_not_checked() -> None:
    provider, recorder = StubProvider("openalex"), Ledger()

    await _searched(provider, recorder, reservation_id=None)

    assert recorder.cleared == []
