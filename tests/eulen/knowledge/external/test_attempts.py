"""A refusal that states no wait is tried again — through the gate, every time (C4 close-out).

`ProviderPlan.attempts` exists for Semantic Scholar, whose gateway refuses a quarter to a half of
keyed requests whatever their spacing (`FREE_STACK_CORE_S2_PREREGISTRATION.md` §3). What these cases
hold is the rung's half of that contract: a retry is its own reservation, a stated wait is obeyed,
the budget bounds the attempts, and a gate that refuses a retry leaves the record saying the vendor
refused — not that Eulen chose not to ask.

The fan-out is the real `AcademicSource`; the gate is a double that scripts its decisions, because
the rung's response to a refusal is the subject and the broker's arithmetic is `test_pacing`'s.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from eulen.knowledge.external import plans
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.external.pacing import PacingDecision, PacingRefusal, ProviderPolicy
from eulen.knowledge.external.plans import ProviderPlan
from eulen.knowledge.external.providers import (
    ProviderRateLimitedError,
    ProviderRejectedError,
)
from eulen.knowledge.external.query import QueryPlan
from tests.eulen.knowledge.external.test_hierarchy import (
    StubProvider,
    request,
)
from tests.eulen.knowledge.external.test_hierarchy import (
    academic as build_rung,
)

LOGGER = "eulen.knowledge.external.academic"
MESSAGE = "Academic fan-out complete"
VENDOR = "arxiv"


@dataclass
class ScriptedProvider(StubProvider):
    """Raises the scripted errors in order, then answers with nothing."""

    failures: list[BaseException] = field(default_factory=list)

    async def search(
        self,
        plan: QueryPlan,
        *,
        policy: ProviderPlan,
        language: str,
        limit: int,
        timeout: float,
    ) -> tuple[ExternalCandidate, ...]:
        self.calls.append(plan.original)
        if self.failures:
            raise self.failures.pop(0)
        return ()


class ScriptedGate:
    """The pacing gate, deciding from a script, with the one row the rung asks it about."""

    def __init__(self, *decisions: bool, delay: float = 0.001) -> None:
        self._decisions = list(decisions)
        self.reservations = 0
        self._policy = ProviderPolicy(
            vendor=VENDOR,
            rate_per_second=1000.0,
            burst=8,
            rate_limit_penalty_seconds=delay,
        )

    def policy(self, vendor: str) -> ProviderPolicy:
        assert vendor == VENDOR
        return self._policy

    def reserve(self, vendor: str, **_kwargs: object) -> object:
        self.reservations += 1
        allowed = self._decisions.pop(0) if self._decisions else True

        @asynccontextmanager
        async def _gate() -> AsyncIterator[PacingDecision]:
            yield PacingDecision(
                allowed=allowed, refusal=None if allowed else PacingRefusal.COOLDOWN
            )

        return _gate()


def refusal(*, retry_after: str | None = None) -> ProviderRateLimitedError:
    return ProviderRateLimitedError(VENDOR, status=429, retry_after=retry_after)


@pytest.fixture(autouse=True)
def three_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        plans, "PRIMARY", (ProviderPlan(VENDOR, "en", 1.0, ("strict",), attempts=3),)
    )


def record_of(caplog: pytest.LogCaptureFixture) -> dict[str, Any]:
    records = [record for record in caplog.records if record.getMessage() == MESSAGE]
    assert len(records) == 1
    return records[0].__dict__


async def consult(
    provider: ScriptedProvider, gate: ScriptedGate, caplog: pytest.LogCaptureFixture
) -> dict[str, Any]:
    source = build_rung(provider, database=object(), pacer=gate)  # type: ignore[arg-type]
    with caplog.at_level(logging.INFO, logger=LOGGER):
        await source.search(request())
    return record_of(caplog)


async def test_a_refusal_that_states_no_wait_is_tried_again_through_the_gate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = ScriptedProvider(VENDOR, failures=[refusal(), refusal()])
    gate = ScriptedGate()

    fan_out = await consult(provider, gate, caplog)

    assert len(provider.calls) == 3
    assert gate.reservations == 3, "every attempt is a reservation of its own"
    assert fan_out["academic_dispositions"] == {"arxiv-en": "answered"}
    assert fan_out["academic_attempts"] == {"arxiv-en": 3}


async def test_a_first_try_that_answers_is_not_reported_as_retried(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = ScriptedProvider(VENDOR)

    fan_out = await consult(provider, ScriptedGate(), caplog)

    assert len(provider.calls) == 1
    assert fan_out["academic_attempts"] == {}


async def test_attempts_are_bounded_by_the_plan(caplog: pytest.LogCaptureFixture) -> None:
    provider = ScriptedProvider(VENDOR, failures=[refusal(), refusal(), refusal(), refusal()])
    gate = ScriptedGate()

    fan_out = await consult(provider, gate, caplog)

    assert len(provider.calls) == 3
    assert fan_out["academic_dispositions"] == {"arxiv-en": "failed"}
    assert fan_out["academic_failures"] == {"arxiv-en": "ProviderRateLimitedError"}
    assert fan_out["academic_attempts"] == {"arxiv-en": 3}


async def test_a_wait_the_vendor_states_is_obeyed_not_retried(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = ScriptedProvider(VENDOR, failures=[refusal(retry_after="30")])

    fan_out = await consult(provider, ScriptedGate(), caplog)

    assert len(provider.calls) == 1
    assert fan_out["academic_failures"] == {"arxiv-en": "ProviderRateLimitedError"}


async def test_a_rejected_key_is_never_retried(caplog: pytest.LogCaptureFixture) -> None:
    provider = ScriptedProvider(VENDOR, failures=[ProviderRejectedError(VENDOR, 403)])

    fan_out = await consult(provider, ScriptedGate(), caplog)

    assert len(provider.calls) == 1
    assert fan_out["academic_failures"] == {"arxiv-en": "ProviderRejectedError"}


async def test_a_retry_the_gate_refuses_ends_as_the_refusal_not_as_paced_out(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Another turn took the token. The vendor *was* asked once and said no; reporting `paced_out`
    would say Eulen never asked, which is the statement §10.11 forbids."""
    provider = ScriptedProvider(VENDOR, failures=[refusal()])
    gate = ScriptedGate(True, False)

    fan_out = await consult(provider, gate, caplog)

    assert len(provider.calls) == 1
    assert fan_out["academic_dispositions"] == {"arxiv-en": "failed"}
    assert fan_out["academic_failures"] == {"arxiv-en": "ProviderRateLimitedError"}


async def test_a_first_try_the_gate_refuses_is_still_paced_out(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = ScriptedProvider(VENDOR)

    fan_out = await consult(provider, ScriptedGate(False), caplog)

    assert provider.calls == []
    assert fan_out["academic_dispositions"] == {"arxiv-en": "paced_out"}


async def test_no_retry_is_made_when_the_share_cannot_hold_the_wait(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The provider's share is half the rung's deadline; a retry that has to sleep longer than
    what is left of it would be spent waiting."""
    provider = ScriptedProvider(VENDOR, failures=[refusal()])
    gate = ScriptedGate(delay=60.0)

    fan_out = await consult(provider, gate, caplog)

    assert len(provider.calls) == 1
    assert fan_out["academic_failures"] == {"arxiv-en": "ProviderRateLimitedError"}


def test_attempts_are_bounded_at_the_plan() -> None:
    with pytest.raises(ValueError, match="attempts"):
        ProviderPlan(VENDOR, "en", 1.0, ("strict",), attempts=0)
    with pytest.raises(ValueError, match="attempts"):
        ProviderPlan(VENDOR, "en", 1.0, ("strict",), attempts=plans.MAX_ATTEMPTS_CEILING + 1)
