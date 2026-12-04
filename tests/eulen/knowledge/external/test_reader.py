"""The page reader's child processes: answers, deadlines, crashes and abandoned calls (BLK-3).

Real processes throughout: what is under test is exactly what a thread could not do — be
killed mid-read and replaced — so a double would test nothing.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

import pytest

from eulen.knowledge.external.reader import MarkupReader, ReaderUnavailableError, ReadRefusedError
from tests.eulen.knowledge.external import reader_calls


async def test_a_call_runs_in_a_child_and_returns_its_answer() -> None:
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        assert await reader.run(reader_calls.double, 21) == 42
        assert await reader.run(reader_calls.process_id, None) != os.getpid()
    finally:
        await reader.close()


async def test_one_child_answers_call_after_call() -> None:
    """A child imports the reading stack once and keeps it: the second call reuses it."""
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        first = await reader.run(reader_calls.process_id, None)
        second = await reader.run(reader_calls.process_id, None)
    finally:
        await reader.close()

    assert first == second


async def test_a_call_past_the_deadline_is_refused_and_its_child_replaced() -> None:
    reader = MarkupReader(processes=1, deadline_seconds=1)
    try:
        before = await reader.run(reader_calls.process_id, None)
        started = time.perf_counter()
        with pytest.raises(ReadRefusedError, match="not read within 1 seconds"):
            await reader.run(reader_calls.sleep_then_echo, 30.0)
        refused_after = time.perf_counter() - started
        after = await reader.run(reader_calls.process_id, None)
    finally:
        await reader.close()

    assert refused_after < 10
    assert after != before


async def test_a_child_that_dies_mid_call_is_refused_and_replaced() -> None:
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        with pytest.raises(ReadRefusedError, match="its reader stopped"):
            await reader.run(reader_calls.die, None)
        assert await reader.run(reader_calls.double, 4) == 8
    finally:
        await reader.close()


async def test_an_exception_in_the_child_is_raised_in_the_caller() -> None:
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        with pytest.raises(ValueError, match="bad markup"):
            await reader.run(reader_calls.raise_value_error, "bad markup")
        # And the child is still good: an exception is an answer, not a fault.
        assert await reader.run(reader_calls.double, 1) == 2
    finally:
        await reader.close()


async def test_an_exception_that_cannot_cross_the_pipe_arrives_as_its_traceback() -> None:
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        with pytest.raises(RuntimeError, match="TwoArgumentError: one and two"):
            await reader.run(reader_calls.raise_unportable, None)
        assert await reader.run(reader_calls.double, 3) == 6
    finally:
        await reader.close()


async def test_what_the_child_logs_is_logged_by_the_parent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        with caplog.at_level(logging.WARNING, logger="tests.reader_calls"):
            await reader.run(reader_calls.log_then_return, "hello")
    finally:
        await reader.close()

    [record] = [r for r in caplog.records if r.name == "tests.reader_calls"]
    assert record.getMessage() == "child says hello"
    assert record.reader_test_field == "hello"  # type: ignore[attr-defined]


async def test_a_caller_that_stops_waiting_leaves_no_stale_answer_behind() -> None:
    """A search cancels the reads still running at its deadline. The child must finish that
    read and return to the pool clean, or the next caller would receive the abandoned answer."""
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        abandoned = asyncio.create_task(reader.run(reader_calls.sleep_then_echo, 0.5))
        await asyncio.sleep(0.2)
        abandoned.cancel()
        with pytest.raises(asyncio.CancelledError):
            await abandoned
        assert await reader.run(reader_calls.double, 5) == 10
        assert await reader.run(reader_calls.double, 6) == 12
    finally:
        await reader.close()


async def test_reads_beyond_the_pool_wait_for_a_child() -> None:
    reader = MarkupReader(processes=2, deadline_seconds=30)
    try:
        answers = await asyncio.gather(*(reader.run(reader_calls.double, n) for n in range(6)))
        children = {await reader.run(reader_calls.process_id, None) for _ in range(4)}
    finally:
        await reader.close()

    assert answers == [0, 2, 4, 6, 8, 10]
    assert len(children) <= 2


async def test_a_closed_reader_stops_its_children_and_refuses_calls() -> None:
    reader = MarkupReader(processes=1, deadline_seconds=30)
    await reader.run(reader_calls.double, 1)
    running = asyncio.create_task(reader.run(reader_calls.sleep_then_echo, 30.0))
    await asyncio.sleep(0.2)

    await reader.close()

    with pytest.raises(asyncio.CancelledError):
        await running
    with pytest.raises(ReaderUnavailableError):
        await reader.run(reader_calls.double, 1)


@pytest.mark.parametrize(("processes", "deadline"), [(0, 1.0), (1, 0.0), (1, -1.0)])
def test_a_reader_needs_a_process_and_a_positive_deadline(processes: int, deadline: float) -> None:
    with pytest.raises(ValueError):
        MarkupReader(processes=processes, deadline_seconds=deadline)
