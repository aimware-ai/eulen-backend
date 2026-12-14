"""`PlatformWork.complete(admit_by=...)`: a deadline on being admitted, never on the call.

Admission queues rather than refuses (§20.1), so a platform caller with a budget of its own —
the weekly recap's page (`retention/jobs.py`) — needs a way to stop waiting. The property that
matters is the boundary: the deadline may end the wait, and must never cut off a call that was
admitted, because that call is billed by the provider and has to be recorded.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any

import pytest

from config import Environment, load_settings
from eulen.accounts.entitlements import QueuePriority
from eulen.accounts.models import Language
from eulen.accounts.reasoning import reasoning_levels
from eulen.inference.admission import Lease
from eulen.inference.client import Completion, Usage
from eulen.inference.metered import AdmissionDeadlineError, PlatformWork
from eulen.inference.wire import Message as WireMessage
from eulen.retention import recap as recaps
from tests.eulen.inference.conftest import ATTACHMENT_BYTE_BUDGET

REQUEST = recaps.build_request(
    recaps.Facts(
        week_start=date(2026, 8, 31),
        week_end=date(2026, 9, 6),
        days_studied=2,
        turns=4,
        streak_days=2,
        topics=(),
        task_results=(),
        milestones=(),
    ),
    Language.EN,
    reasoning_levels(load_settings(Environment.TEST)),
)


class Admission:
    """Admits at once, or — `saturated` — never, the way a full queue holds a waiter."""

    def __init__(self, *, saturated: bool) -> None:
        self.saturated = saturated
        self.successes = 0

    @asynccontextmanager
    async def admit(self, priority: QueuePriority, **_: Any) -> AsyncIterator[Lease]:
        if self.saturated:
            await asyncio.Event().wait()
        yield Lease(token="t", priority=priority, queued=False, admitted_at=datetime.now(UTC))

    async def record_success(self, _lease: Lease) -> None:
        self.successes += 1


class Provider:
    """Answers after `seconds`, counting the calls it was sent."""

    model = "test/model"

    def __init__(self, seconds: float = 0.0) -> None:
        self.seconds = seconds
        self.sent = 0

    async def complete(self, _request: Any) -> Completion:
        self.sent += 1
        await asyncio.sleep(self.seconds)
        return Completion(
            message=WireMessage.assistant("You studied two days."),
            usage=Usage(input_tokens=10, cached_input_tokens=0, output_tokens=5),
            finish_reason="stop",
            provider_request_id=None,
        )


def work(admission: Admission, provider: Provider) -> PlatformWork:
    return PlatformWork(
        client=provider,  # type: ignore[arg-type]
        structured=None,  # type: ignore[arg-type]
        admission=admission,  # type: ignore[arg-type]
        attachment_byte_budget=ATTACHMENT_BYTE_BUDGET,
    )


async def test_a_call_not_admitted_by_its_deadline_is_never_sent() -> None:
    provider = Provider()
    platform = work(Admission(saturated=True), provider)

    with pytest.raises(AdmissionDeadlineError):
        await platform.complete(REQUEST, admit_by=asyncio.get_running_loop().time() + 0.2)

    assert provider.sent == 0
    assert platform.calls == (), "nothing was sent, so nothing is recorded or billed"


async def test_an_admitted_call_runs_past_the_deadline_and_is_recorded() -> None:
    """The deadline bounds the wait only. Cutting off an admitted call would leave a call the
    provider bills that nothing records."""
    provider = Provider(seconds=0.4)
    admission = Admission(saturated=False)
    platform = work(admission, provider)

    completion = await platform.complete(REQUEST, admit_by=asyncio.get_running_loop().time() + 0.1)

    assert completion.finish_reason == "stop"
    assert len(platform.calls) == 1
    assert admission.successes == 1


async def test_no_deadline_waits_as_admission_always_has() -> None:
    platform = work(Admission(saturated=False), Provider())

    await platform.complete(REQUEST)

    assert len(platform.calls) == 1


def test_an_admission_deadline_is_still_a_timeout_to_a_caller_that_does_not_ask_why() -> None:
    assert issubclass(AdmissionDeadlineError, TimeoutError)
