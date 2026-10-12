"""`chat/turn.py`'s `_racing_batches`: a provider stream written in windows, not per token.

Pure asyncio, no services: what is asserted is the order, completeness and timing of what the
turn receives, which is what the client and the reattachment buffer are built from.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest

from eulen.chat.turn import Interrupt, _racing_batches, _StoppedError

WINDOW = 0.05


async def _tokens(count: int, *, every: float, then_fail: bool = False) -> AsyncIterator[int]:
    for index in range(count):
        await asyncio.sleep(every)
        yield index
    if then_fail:
        raise RuntimeError("the provider dropped the stream")


async def _collect(stream: AsyncIterator[list[int]]) -> list[list[int]]:
    return [batch async for batch in stream]


async def test_every_event_arrives_once_and_in_order() -> None:
    batches = await _collect(_racing_batches(_tokens(40, every=0.004), None, WINDOW))

    assert [item for batch in batches for item in batch] == list(range(40))
    assert len(batches) < 40, "events close together share a write"


async def test_a_quiet_stream_is_not_held_back() -> None:
    """An event arriving alone is released within one window, not when the next arrives."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    stream = _racing_batches(_tokens(2, every=WINDOW * 6), None, WINDOW)

    first = await anext(stream)
    elapsed = loop.time() - started
    await stream.aclose()

    assert first == [0]
    assert elapsed < WINDOW * 6 + WINDOW * 3


async def test_a_failure_is_raised_after_what_arrived_before_it_is_delivered() -> None:
    received: list[int] = []
    with pytest.raises(RuntimeError, match="dropped"):
        async for batch in _racing_batches(_tokens(3, every=0.001, then_fail=True), None, WINDOW):
            received.extend(batch)

    assert received == [0, 1, 2]


async def test_a_stop_ends_the_stream_without_waiting_for_the_window() -> None:
    interrupt = Interrupt()
    stream = _racing_batches(_tokens(1000, every=0.01), interrupt, 10.0)
    loop = asyncio.get_running_loop()

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        interrupt.request(uuid.uuid4())

    stopping = asyncio.create_task(stop_soon())
    started = loop.time()
    with pytest.raises(_StoppedError):
        await anext(stream)
    await stopping

    assert loop.time() - started < 1.0
