"""What admission control does when the broker stops answering (§20, §20.5, §4.4).

Deliberately without Redis. `test_admission.py` runs against a real instance because the
semaphore's atomicity lives inside a Lua script; the claim here is a different one — what
the controller does when that script cannot be *run* — and a broker outage is not something
a healthy test Redis can be asked to produce on demand.

The defect this exists for is not that a broker error was possible. It is which error the
caller received because of it. `admit`'s `finally` awaited the release, so a
`redis.exceptions.ConnectionError` there replaced whatever the block was already raising: a
provider timeout reached `Turn` as a `ConnectionError`, which §20.5's breaker and
`metered.record_abandoned` both read as something else entirely. The breaker's `_RECORD` did
the same from the success path, where the billing line after it then never ran at all.

Containment is therefore asserted at each call site, and each test asserts the *outcome* the
call already had survives, not merely that nothing was raised.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from redis.exceptions import ConnectionError as BrokerConnectionError

from eulen.accounts.entitlements import QueuePriority
from eulen.data.redis import RedisConnection
from eulen.inference.admission import (
    _ABANDON,
    _ACQUIRE,
    _RECORD,
    _RELEASE,
    _RENEW,
    _STAND_DOWN,
    AdmissionController,
    Lease,
)

_SOURCES: dict[str, str] = {
    _ACQUIRE: "acquire",
    _RENEW: "renew",
    _RELEASE: "release",
    _STAND_DOWN: "stand down",
    _ABANDON: "abandon",
    _RECORD: "record",
}
"""Each script's source, named the way the log lines name what failed."""


class _Scripts:
    """A `RedisConnection` whose scripts answer plausibly, and fail when told to.

    The answers are the shapes the real scripts return, not a reimplementation of them:
    admission is granted or refused, a renewal succeeds, a breaker outcome leaves it
    closed, and the bookkeeping scripts return nothing the controller reads.
    """

    def __init__(
        self,
        *,
        grant: bool = True,
        outage: type[Exception] = BrokerConnectionError,
    ) -> None:
        self.grant = grant
        self.outage = outage
        self.stalled: set[str] = set()
        """Scripts that ran, and whose reply never comes back."""
        self.broken: set[str] = set()
        self.calls: list[str] = []
        self.tasks: dict[str, asyncio.Task[Any]] = {}

    @property
    def client(self) -> _Scripts:
        """What `RedisConnection.client` would be: the script registrar."""
        return self

    def register_script(self, source: str) -> Callable[..., Awaitable[Any]]:
        name = _SOURCES[source]

        async def run(*, keys: Sequence[str], args: Sequence[str]) -> Any:
            del keys, args
            self.calls.append(name)
            task = asyncio.current_task()
            if task is not None:
                self.tasks[name] = task
            if name in self.stalled:
                await asyncio.Event().wait()
            if name in self.broken:
                raise self.outage("the broker is not answering")
            if name == "acquire":
                return ("1" if self.grant else "0", "closed", "0", "1")
            if name == "renew":
                return 1
            if name == "record":
                return "closed"
            return 1

        return run


def _controller(
    scripts: _Scripts,
    *,
    lease: timedelta = timedelta(seconds=30),
    renew_every: timedelta = timedelta(seconds=15),
) -> AdmissionController:
    return AdmissionController(
        cast("RedisConnection", scripts),
        capacity=2,
        aging=timedelta(seconds=1),
        lease=lease,
        renew_every=renew_every,
        namespace="degradation",
    )


def _lease() -> Lease:
    return Lease(
        token="lease-0",
        priority=QueuePriority.STANDARD,
        queued=False,
        admitted_at=datetime.now(UTC),
    )


async def _within(condition: Callable[[], bool], *, timeout: float = 5.0) -> None:
    """Wait for a condition rather than for a duration.

    The renewal and retention paths are background tasks, so a fixed sleep would be
    asserting on how fast this machine schedules them.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if condition():
            return
        await asyncio.sleep(0.001)
    raise AssertionError("the admission layer did not reach the expected state in time")


# ------------------------------------------------------------- the breaker's outcome ---


@pytest.mark.parametrize("succeeded", [True, False])
async def test_an_outcome_that_cannot_be_recorded_does_not_reach_the_caller(
    caplog: pytest.LogCaptureFixture, *, succeeded: bool
) -> None:
    """§20.5's breaker is a counter; the ledger is what the provider actually did.

    A failure here used to escape as a `ConnectionError` from a method whose caller had
    already finished the call it describes — replacing a provider timeout with a Redis one
    the breaker itself reads as a different kind of failure.
    """
    scripts = _Scripts()
    scripts.broken.add("record")
    admission = _controller(scripts)

    with caplog.at_level(logging.WARNING, logger="eulen.inference.admission"):
        if succeeded:
            await admission.record_success(_lease())
        else:
            await admission.record_failure(_lease())

    assert scripts.calls == ["record"]
    assert "A breaker outcome could not be recorded" in caplog.text


# ------------------------------------------------------------------- the lease paths ---


async def test_a_release_that_fails_leaves_the_blocks_own_failure_intact(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The case the masking was found on: `finally` raising replaces the block's error.

    A lease that cannot be released lapses with its TTL, which is already how a dead
    replica's slot comes back — so nothing is lost by letting the outage pass.
    """
    scripts = _Scripts()
    scripts.broken.add("release")
    admission = _controller(scripts)

    with (
        caplog.at_level(logging.WARNING, logger="eulen.inference.admission"),
        pytest.raises(RuntimeError, match="the provider timed out"),
    ):
        async with admission.admit(QueuePriority.STANDARD):
            raise RuntimeError("the provider timed out")

    assert "release" in scripts.calls
    assert "could not be released" in caplog.text


async def test_a_withdrawal_that_fails_leaves_the_waiters_own_exit_intact(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`_abandon` runs while the cancellation that ended the wait is on its way out.

    A broker error raised there replaced it, so a student's Stop surfaced as a Redis
    failure instead of the stop it was.
    """
    scripts = _Scripts(grant=False)
    scripts.broken.add("abandon")
    admission = _controller(scripts, renew_every=timedelta(seconds=5))

    async def left() -> None:
        raise RuntimeError("the client disconnected")

    with (
        caplog.at_level(logging.WARNING, logger="eulen.inference.admission"),
        pytest.raises(RuntimeError, match="the client disconnected"),
    ):
        async with admission.admit(QueuePriority.STANDARD, on_queued=left):
            pass  # pragma: no cover — the queue callback raises before this is reached

    assert "abandon" in scripts.calls
    assert "could not be withdrawn" in caplog.text


async def test_a_wait_ended_while_its_grant_was_on_the_way_gives_the_slot_back() -> None:
    """The script may have granted the slot before the caller stopped waiting for its answer.

    Nobody would use that lease and nobody would release it, so it held a unit of capacity
    until it lapsed. Releasing one that was never granted does nothing.
    """
    scripts = _Scripts()
    scripts.stalled.add("acquire")
    admission = _controller(scripts)

    async def call() -> None:
        async with admission.admit(QueuePriority.STANDARD):
            pass  # pragma: no cover — the grant never arrives

    waiting = asyncio.create_task(call())
    await _within(lambda: "acquire" in scripts.calls)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert scripts.calls == ["acquire", "abandon", "release"]


@pytest.mark.parametrize("outage", [BrokerConnectionError, OSError])
async def test_a_failed_renewal_leaves_a_live_call_running(
    caplog: pytest.LogCaptureFixture, *, outage: type[Exception]
) -> None:
    """A lease outlives three missed renewals, so a blip must not end the call.

    Both exception types: `redis-py` wraps a dropped socket in its own `ConnectionError`,
    which is not an `OSError`, and the bare socket error escapes before that wrapping —
    `BROKER_UNAVAILABLE` names both for exactly this reason.
    """
    scripts = _Scripts(outage=outage)
    scripts.broken.add("renew")
    admission = _controller(
        scripts, lease=timedelta(seconds=5), renew_every=timedelta(milliseconds=1)
    )
    finished = False

    with caplog.at_level(logging.WARNING, logger="eulen.inference.admission"):
        async with admission.admit(QueuePriority.STANDARD) as lease:
            await _within(lambda: "renew" in scripts.calls)
            finished = True

    assert finished
    assert lease.queued is False
    assert "Admission lease renewal failed" in caplog.text


async def test_a_retained_slot_that_cannot_be_stood_down_or_released_is_only_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The retained path runs as a background task; an exception there dies unretrieved.

    Both scripts fail here, so this covers both halves: the stand-down that stops a kept
    call being the half-open breaker's probe, and the release that returns the slot.
    """
    scripts = _Scripts()
    scripts.broken.update({"stand down", "release"})
    admission = _controller(scripts, renew_every=timedelta(seconds=5))

    with caplog.at_level(logging.WARNING, logger="eulen.inference.admission"):
        async with admission.admit(QueuePriority.STANDARD) as lease:
            admission.retain(lease, 0.01)

        await _within(lambda: "release" in scripts.calls)
        holding = scripts.tasks["release"]
        await asyncio.wait({holding}, timeout=5.0)

    assert holding.done()
    assert holding.exception() is None
    assert "could not stand down as probe" in caplog.text
    assert "could not be released" in caplog.text
