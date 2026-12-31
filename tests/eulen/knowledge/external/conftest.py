"""Shared doubles for the retrieval rungs that now file vendor spend (§18.9, §25.2).

Every rung that reaches a paid provider takes a `CreditService`, because §0.3 puts nothing
in front of a provider except that service. Most of these tests are about ranking, pacing
and language verification and have no interest in the ledger — but they still have to hand
the rung something, and handing it the real service would drag Redis and Postgres into unit
tests that need neither.

`RecordingCredits` is that something, and it is deliberately more than a no-op: it keeps
what it was told, so a test that *is* about the ledger can assert on the same object the
other tests merely satisfy. One double, two uses, no second stub that quietly diverges from
what `record_vendor_call` actually takes.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from eulen.accounts.credits import CreditService
from eulen.accounts.events.activity import Activity
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import Action
from eulen.accounts.pricing.vendors import Vendor
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.knowledge.external import candidate_ranking, plans
from eulen.knowledge.external import materialise as materialise_module
from eulen.knowledge.external.credibility import CredibilityStore, known
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.models import SourceRecord
from eulen.knowledge.external.pacing import POLICIES, ProviderPacer, ProviderPolicy
from eulen.knowledge.external.preprint_resolution import PreprintResolver
from eulen.knowledge.passages import Passage


@dataclass(frozen=True, slots=True)
class RecordedVendorCall:
    """One `record_vendor_call`, as the rung made it."""

    vendor: Vendor
    units: int
    purpose: Purpose
    activity: Activity
    user_id: uuid.UUID | None
    reservation_id: uuid.UUID | None
    action: Action | None


@dataclass
class RecordingCredits:
    """A `CreditService` stand-in that remembers the vendor calls filed against it."""

    vendor_calls: list[RecordedVendorCall] = field(default_factory=list)
    fails: bool = False
    """Whether the recorder raises, so a test can prove a failed append never fails a turn."""

    async def record_vendor_call(
        self,
        *,
        vendor: Vendor,
        units: int,
        purpose: Purpose,
        at: datetime,
        activity: Activity = Activity.PRODUCT,
        user_id: uuid.UUID | None = None,
        reservation_id: uuid.UUID | None = None,
        action: Action | None = None,
    ) -> None:
        if self.fails:
            raise RuntimeError("the cost stream is unreachable")
        self.vendor_calls.append(
            RecordedVendorCall(
                vendor=vendor,
                units=units,
                purpose=purpose,
                activity=activity,
                user_id=user_id,
                reservation_id=reservation_id,
                action=action,
            )
        )

    def prices_vendor(self, vendor: Vendor, at: datetime) -> bool:
        """Every vendor is priced: the shipped catalog prices each one a rung here calls."""
        return True

    def as_service(self) -> CreditService:
        """The same object, typed as what the rungs declare they take.

        A cast rather than a subclass: `CreditService.__init__` wants settings, a bucket
        engine and a stream, and constructing all three to reach one method would make the
        double more expensive than the thing it stands in for. The cast is checked by the
        one method the rungs actually call, whose signature is copied above and which
        `mypy --strict` reads.
        """
        return cast("CreditService", self)


@pytest.fixture
def recording_credits() -> RecordingCredits:
    return RecordingCredits()


def widened_plan() -> tuple[plans.ProviderPlan, ...]:
    """The shipping plan plus every enrichment and parked provider, in that order.

    A test of the rung's *mechanics* — fusion, pacing, retraction, degradation — needs several
    providers and has no interest in which ones production names. The plan names two, so those tests
    name all of them: the mechanics under test are the same whichever providers are consulted, and
    the selection itself is `test_plans`'s business.
    """
    named = {policy.provider for policy in plans.PRIMARY}
    others = (
        policy
        for policy in (*plans.ENRICHMENT, *plans.PARKED)
        if policy.language == "en" and policy.provider not in named
    )
    return (*plans.PRIMARY, *others)


def unpaced(*, policies: Mapping[str, ProviderPolicy] = POLICIES) -> ProviderPacer:
    """A pacing gate that cannot refuse, for the tests whose subject is not the ceiling.

    Built on an unconfigured `RedisConnection`, which fails §32.73's gate open — §21.4's
    posture for an infrastructure control that cannot be consulted. The gate degrades to no
    ceiling rather than to no retrieval, so a test of the protocol, the language parameter or
    the sweep walk never spends its assertions on pacing.

    Pacing itself is exercised against a real broker in `test_pacing.py` and, for this stack,
    in `test_websearch_rung.py`. `policies` exists for the second: that file declares its stub
    vendor in §32.73's table, because the gate refuses a vendor it does not know. Everywhere
    else the default table is what a provider that actually ships would meet.
    """
    return ProviderPacer(
        RedisConnection(load_settings(Environment.TEST).model_copy(update={"redis_url": None})),
        policies=policies,
    )


@pytest.fixture
def every_provider_planned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plans, "PRIMARY", widened_plan())


class _SilentRegistrant:
    """A registrant that never answers."""

    async def content_types(self, dois: Sequence[str], *, timeout: float) -> dict[str, str]:
        await asyncio.Event().wait()
        return {}


def silent_registrants() -> PreprintResolver:
    return PreprintResolver(
        crossref=_SilentRegistrant(),  # type: ignore[arg-type]
        datacite=_SilentRegistrant(),  # type: ignore[arg-type]
        pacer=unpaced(),
    )


async def answers(session: AsyncSession, keys: Sequence[str]) -> dict[str, SourceRecord]:
    """What a later turn is told of these names, having been told nothing new itself."""
    return known(await CredibilityStore().linked(session, keys), [])


async def sweep(database: Database) -> None:
    """Every flag the scheduled verification can ask about is found withdrawn."""
    store, now = CredibilityStore(), datetime.now(UTC)
    async with database.session() as session:
        while held := await store.oldest_retractions(session, before=now, limit=500):
            cleared = {work.id for work in held}
            await store.settle_retractions(session, held, cleared, now=datetime.now(UTC))


@pytest.fixture(autouse=True)
def no_flag_waiting() -> Iterator[None]:
    """A flag one test could not file is not known to the next."""
    yield
    candidate_ranking._unfiled.clear()


@pytest.fixture
def slow_writes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A corpus that takes 50 ms over each paper, and the papers written to it."""
    written: list[str] = []
    real = materialise_module.materialise

    async def slow(
        session: AsyncSession, item: ExternalCandidate, **options: object
    ) -> tuple[Passage, ...]:
        written.append(item.title)
        await asyncio.sleep(0.05)
        return await real(session, item, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(materialise_module, "materialise", slow)
    return written
