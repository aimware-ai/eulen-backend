"""What a turn's control link and its stream reader do when the broker stops answering
(§7.5, §7.9, §20.5).

Deliberately without Redis, like `tests/eulen/inference/test_admission_degradation.py`. The
claim here is not what the broker does with a command but what these loops do when the
command cannot be *made* — a dropped socket is not something a healthy test Redis can be
asked to produce on demand.

The defect is the same one that module names: `redis.exceptions.RedisError` is what
`redis-py` raises once it has wrapped a failure, and a bare `OSError` escapes before that
wrapping — which is why `eulen.data.redis` names both in `BROKER_UNAVAILABLE`. A guard
written against one of them left three failure paths open: a Stop or a heartbeat read
ending the watcher task, a chat stream reader dying with it, and a turn's exit being
replaced by a broker error on its way out.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable
from typing import Any, cast

import pytest

from eulen.chat.conductor import TurnControl
from eulen.chat.streaming import StreamHub, _Follower
from eulen.data.redis import RedisConnection


class _Broker:
    """A `RedisConnection` whose commands answer, or stop answering, on demand.

    `client` is this object: every command these two classes issue is on the broker's own
    client, and what matters here is which of them fails, not how it is reached.
    """

    def __init__(self, *, outage: type[Exception] = OSError) -> None:
        self.outage = outage
        self.broken: set[str] = set()
        self.calls: list[str] = []

    @property
    def client(self) -> _Broker:
        return self

    async def _answer(self, name: str) -> None:
        self.calls.append(name)
        if name in self.broken:
            raise self.outage("the broker is not answering")

    async def get(self, key: str) -> str | None:
        del key
        await self._answer("get")
        return None

    async def set(self, key: str, value: str, *, ex: int) -> None:
        del key, value, ex
        await self._answer("set")

    async def delete(self, key: str) -> None:
        del key
        await self._answer("delete")

    async def xread(self, streams: Any, *, block: int, count: int) -> Any:
        del streams, block, count
        await self._answer("xread")
        return []


def _control(broker: _Broker) -> TurnControl:
    return TurnControl(
        cast("RedisConnection", broker),
        uuid.uuid4(),
        heartbeat_seconds=60.0,
        stall_seconds=60.0,
    )


async def _within(condition: Callable[[], bool], *, timeout: float = 5.0) -> None:
    """Wait for a condition rather than for a duration: both loops poll on their own
    schedule, so a fixed sleep would assert on how fast this machine schedules them."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if condition():
            return
        await asyncio.sleep(0.001)
    raise AssertionError("the path did not reach the expected state in time")


# ------------------------------------------------------------ the turn's control link ---


async def test_a_heartbeat_key_that_cannot_be_deleted_does_not_mask_the_turns_exit() -> None:
    """`__aexit__` runs while the body's own outcome is on its way out.

    `TurnControl` wraps a turn, so the exception `__aexit__` sees is the turn's result: a
    Stop arriving as `asyncio.CancelledError`, a provider failure as itself. A broker error
    raised from the best-effort delete replaced it, and the caller then degraded on
    something that never happened. The heartbeat key expires on its own, so the delete is
    worth exactly nothing when the broker cannot be reached.
    """
    broker = _Broker()
    broker.broken.add("delete")
    control = _control(broker)

    with pytest.raises(RuntimeError, match="the provider timed out"):
        async with control:
            raise RuntimeError("the provider timed out")

    assert broker.calls.count("delete") == 1


async def test_the_interrupt_watcher_keeps_watching_through_a_broken_socket(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A watcher that dies takes the Stop flag with it, and nothing would say so.

    The task has no waiter that would notice its exception, so an `OSError` escaping the
    poll ended the loop silently: the rest of the turn — possibly minutes of generation —
    ran with no interrupt ever checked again, and the heartbeat stopped telling the sweeper
    this worker was alive.
    """
    broker = _Broker()
    control = _control(broker)
    watcher: asyncio.Task[None] | None = None

    with caplog.at_level(logging.WARNING, logger="eulen.chat.conductor"):
        async with control:
            watcher = control._task
            assert watcher is not None
            broker.broken.add("get")
            # The first read is `__aenter__`'s; surviving one failure means a third call.
            await _within(lambda: broker.calls.count("get") >= 3)

    assert watcher is not None
    assert watcher.cancelled() or watcher.done(), "the exit still stops the watcher"
    assert "Turn control unreachable; retrying" in caplog.text


# ----------------------------------------------------------------- the stream reader ---


async def test_the_stream_reader_keeps_reading_after_a_broken_socket(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`_read` is one task serving every follower in the process (§7.5).

    An `OSError` escaping it ended the loop while followers still held their queues, so
    every watching client waited on a reader that no longer existed — the SSE connection
    stayed open and silent rather than dropping, which is the worst of both.
    """
    broker = _Broker()
    broker.broken.add("xread")
    hub = StreamHub(cast("RedisConnection", broker))
    hub._followers["eulen:test:stream"] = {_Follower(cursor="0-0", inbox=asyncio.Queue())}

    with caplog.at_level(logging.WARNING, logger="eulen.chat.streaming"):
        reading = asyncio.create_task(hub._read())
        try:
            await _within(lambda: broker.calls.count("xread") >= 2)
            assert not reading.done(), "a dropped socket must not end the reader"
        finally:
            reading.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reading

    assert "Stream read failed; retrying" in caplog.text
