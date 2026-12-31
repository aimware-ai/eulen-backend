"""Per-provider latency in the academic fan-out (C4, `FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §10).

The rung timed a provider from the moment it asked the pacer for leave until after the vendor-spend
write that follows an answer, so the one number it held mixed three things: how long Eulen's own
pacing made the provider wait, how long the vendor took, and how long Eulen took to file the
invoice. Only the middle one is a fact about the vendor. These tests hold the three apart, on a
clock the test drives, so the assertion is an equality rather than a tolerance on a wall clock.

The doubles are `test_hierarchy`'s own (`StubProvider`, `RefusingPacer`), and the fan-out is the
real `AcademicSource` — what is measured is the rung's bookkeeping, not a stand-in for it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest

from eulen.knowledge.external import academic
from eulen.knowledge.external.credibility import CredibilitySignals
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.pacing import PacingDecision
from eulen.knowledge.external.plans import ProviderPlan
from eulen.knowledge.external.query import QueryPlan
from tests.eulen.knowledge.external.test_hierarchy import (
    RefusingPacer,
    StubProvider,
    request,
)
from tests.eulen.knowledge.external.test_hierarchy import (
    academic as build_rung,
)

LOGGER = "eulen.knowledge.external.academic"
MESSAGE = "Academic fan-out complete"

pytestmark = pytest.mark.usefixtures("every_provider_planned")


class Clock:
    """The rung's `time` module, driven by the test.

    Patched over the module's own `time` name, not over `time.monotonic` itself: the event loop
    reads the real one, and freezing it would stop `asyncio.wait_for` from ever firing.
    """

    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class TimedProvider(StubProvider):
    """A provider that takes `seconds` of the test's clock to answer, then answers."""

    clock: Clock | None = None
    seconds: float = 0.0

    async def search(
        self,
        plan: QueryPlan,
        *,
        policy: ProviderPlan,
        language: str,
        limit: int,
        timeout: float,
    ) -> tuple[ExternalCandidate | CredibilitySignals, ...]:
        assert self.clock is not None
        self.clock.advance(self.seconds)
        return await super().search(
            plan, policy=policy, language=language, limit=limit, timeout=timeout
        )


class SlowGate:
    """§32.73's gate granting leave after the test's clock has advanced `seconds` — the wait a
    single-flight slot or an empty token bucket costs before a call may be made."""

    def __init__(self, clock: Clock, seconds: float) -> None:
        self._clock = clock
        self._seconds = seconds

    def reserve(self, vendor: str, **_kwargs: object) -> object:
        @asynccontextmanager
        async def _gate() -> AsyncIterator[PacingDecision]:
            self._clock.advance(self._seconds)
            yield PacingDecision(allowed=True)

        return _gate()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    driven = Clock()
    monkeypatch.setattr(academic, "time", driven)
    return driven


def fan_out(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    """The one record the fan-out logs per turn."""
    records = [record for record in caplog.records if record.getMessage() == MESSAGE]
    assert len(records) == 1
    return records[0]


def field_of(record: logging.LogRecord, name: str) -> Any:
    return record.__dict__[name]


async def test_call_time_is_the_vendors_and_wait_time_is_the_pacers(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """A provider that waited 250 ms for leave and then took 125 ms to answer is a fast vendor
    behind a busy gate — the reading one merged number could not give."""
    provider = TimedProvider("arxiv", clock=clock, seconds=0.125)
    source = build_rung(provider, database=object(), pacer=SlowGate(clock, 0.25))  # type: ignore[arg-type]

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await source.search(request())

    record = fan_out(caplog)
    assert field_of(record, "academic_wait_ms") == {"arxiv-en": 250}
    assert field_of(record, "academic_call_ms") == {"arxiv-en": 125}
    assert field_of(record, "academic_dispositions") == {"arxiv-en": "answered"}


async def test_the_vendor_spend_write_is_not_the_vendors_time(
    clock: Clock, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenAlex bills by the search, so an answered call is followed by a write to the ledger.
    That write is Eulen's, and 500 ms of it must not be read as 500 ms of OpenAlex."""
    provider = TimedProvider("openalex", clock=clock, seconds=0.125)
    source = build_rung(provider, database=object(), pacer=SlowGate(clock, 0.0))  # type: ignore[arg-type]

    async def slow_ledger(*_args: object, **_kwargs: object) -> None:
        clock.advance(0.5)

    monkeypatch.setattr(source, "_record_vendor_call", slow_ledger)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await source.search(request())

    assert field_of(fan_out(caplog), "academic_call_ms") == {"openalex-en": 125}


async def test_a_failed_provider_reports_its_time_and_its_exception_class(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """A vendor that takes 125 ms to fail is a slow vendor as much as one that answers, and the
    class name is what tells a rate limit from a rejected credential without a stack trace.
    Only the class: an exception's message can carry a response body (§21.1)."""

    @dataclass
    class FailingSlowly(TimedProvider):
        async def search(self, *args: Any, **kwargs: Any) -> tuple[ExternalCandidate, ...]:
            assert self.clock is not None
            self.clock.advance(self.seconds)
            raise RuntimeError("upstream said: secret-token-abc")

    provider = FailingSlowly("arxiv", clock=clock, seconds=0.125)
    source = build_rung(provider, database=object(), pacer=SlowGate(clock, 0.0))  # type: ignore[arg-type]

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await source.search(request())

    record = fan_out(caplog)
    assert field_of(record, "academic_dispositions") == {"arxiv-en": "failed"}
    assert field_of(record, "academic_call_ms") == {"arxiv-en": 125}
    assert field_of(record, "academic_failures") == {"arxiv-en": "RuntimeError"}
    assert "secret-token-abc" not in repr(record.__dict__["academic_failures"])


async def test_a_provider_that_outlasts_its_share_reports_the_time_it_held(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """A timeout is a disposition of its own, with no exception class to report — and its call
    time is what it held the fan-out for, which is the number that shows a tarpit."""

    @dataclass
    class Tarpit(TimedProvider):
        async def search(self, *args: Any, **kwargs: Any) -> tuple[ExternalCandidate, ...]:
            assert self.clock is not None
            self.clock.advance(self.seconds)
            await asyncio.sleep(30)
            return ()

    provider = Tarpit("arxiv", clock=clock, seconds=0.25)
    source = build_rung(provider, database=object(), pacer=SlowGate(clock, 0.0))  # type: ignore[arg-type]

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await source.search(request(deadline_seconds=0.5))

    record = fan_out(caplog)
    assert field_of(record, "academic_dispositions") == {"arxiv-en": "timed_out"}
    assert field_of(record, "academic_call_ms") == {"arxiv-en": 250}
    assert field_of(record, "academic_failures") == {}


async def test_a_paced_out_provider_has_a_wait_and_no_call(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing was asked of a refused provider, so it has no call time — absent, not zero, since
    a zero would read as a vendor that answered instantly."""
    provider = TimedProvider("arxiv", clock=clock, seconds=0.125)
    source = build_rung(provider, database=object(), pacer=RefusingPacer("arxiv"))  # type: ignore[arg-type]

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await source.search(request())

    record = fan_out(caplog)
    assert field_of(record, "academic_dispositions") == {"arxiv-en": "paced_out"}
    assert field_of(record, "academic_call_ms") == {}
    assert field_of(record, "academic_wait_ms") == {"arxiv-en": 0}
    assert field_of(record, "academic_paced_out") == ["arxiv-en"]


async def test_a_clean_fan_out_is_logged_at_info_so_a_healthy_stacks_drift_is_visible(
    clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """The line used to be DEBUG when every provider answered, which hid exactly the latency
    that climbs before a provider starts failing."""
    provider = TimedProvider("arxiv", clock=clock, seconds=0.125)
    source = build_rung(provider, database=object(), pacer=SlowGate(clock, 0.0))  # type: ignore[arg-type]

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await source.search(request())

    assert fan_out(caplog).levelno == logging.INFO
