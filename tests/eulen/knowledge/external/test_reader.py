"""The page reader's child processes: answers, deadlines, crashes and abandoned calls (BLK-3).

Real processes throughout: what is under test is exactly what a thread could not do — be
killed mid-read and replaced — so a double would test nothing.
"""

from __future__ import annotations

import asyncio
import logging
import os
import pickle
import sys
import time
from collections.abc import Callable
from types import SimpleNamespace

import psutil
import pytest

from eulen.knowledge.external import reader as reader_module
from eulen.knowledge.external.reader import (
    MAXIMUM_RECORD_CHARACTERS,
    MAXIMUM_RECORDS,
    MEMORY_BYTES,
    MarkupReader,
    ReaderUnavailableError,
    ReadRefusedError,
)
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


@pytest.mark.parametrize("ending", [reader_calls.die, reader_calls.run_out_of_memory])
async def test_a_child_that_dies_mid_call_is_refused_and_replaced(
    ending: Callable[[object], None],
) -> None:
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        with pytest.raises(ReadRefusedError, match="its reader stopped"):
            await reader.run(ending, None)
        assert await reader.run(reader_calls.double, 4) == 8
    finally:
        await reader.close()


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux keeps a limit on a child's memory")
@pytest.mark.parametrize("memory", [MEMORY_BYTES, 2 * MEMORY_BYTES])
async def test_a_child_cannot_hold_more_than_its_memory(memory: int) -> None:
    reader = MarkupReader(processes=1, deadline_seconds=30, memory_bytes=memory)
    try:
        assert await reader.run(reader_calls.hold, memory // 2) == memory // 2
        with pytest.raises(ReadRefusedError, match="its reader stopped"):
            await reader.run(reader_calls.hold, memory)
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


async def test_a_page_cannot_flood_the_parent_with_what_it_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A small file can earn a warning for each of a million objects, and some quote it."""
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        with caplog.at_level(logging.WARNING):
            await reader.run(reader_calls.log_times, MAXIMUM_RECORDS + 1)
            await reader.run(reader_calls.log_then_return, "hello")
    finally:
        await reader.close()

    *flood, cut, after = [record.getMessage() for record in caplog.records]
    assert [int(line.split()[1]) for line in flood] == list(range(MAXIMUM_RECORDS))
    assert {len(line) for line in flood} == {MAXIMUM_RECORD_CHARACTERS}
    assert "may have logged more" in cut
    assert after == "child says hello"


async def test_an_answer_too_long_to_take_refuses_its_page_and_the_next_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reader_module, "ANSWER_SHARE", MEMORY_BYTES // 10_000)
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        assert len(await reader.run(reader_calls.bytes_of, 9_000)) == 9_000
        with pytest.raises(ReadRefusedError):
            await reader.run(reader_calls.bytes_of, 11_000)
        assert await reader.run(reader_calls.double, 4) == 8
    finally:
        await reader.close()


async def test_what_a_page_was_read_into_is_gone_before_the_next() -> None:
    """A reader may catch its own `MemoryError`, as Docling does. The exception it raises instead
    holds all it had made, and the next page was refused for want of room."""
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        with pytest.raises(ValueError, match="no room"):
            await reader.run(reader_calls.make_page_and_fail, None)
        assert await reader.run(reader_calls.pages_held, None) == 0
    finally:
        await reader.close()


async def test_a_child_is_gone_before_its_socket_is_closed() -> None:
    """A thread may be waiting on that socket for as long as the deadline allows. Closed first, its
    number goes to the next one this process opens, and the thread waits on that one instead."""
    reader = MarkupReader(processes=1, deadline_seconds=30)
    await reader.run(reader_calls.double, 1)
    [child] = reader._live
    close, ended = child.connection.close, []

    def watched() -> None:
        ended.append(child.process.poll() is not None)
        close()

    child.connection = SimpleNamespace(close=watched)  # type: ignore[assignment]
    await reader.close()

    assert ended == [True]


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

    # The page was not read, and its caller is told so rather than cancelled: a caller that
    # drops one page on an error would otherwise unwind as though it had itself been stopped.
    with pytest.raises(ReaderUnavailableError, match="stopped"):
        await running
    with pytest.raises(ReaderUnavailableError, match="closed"):
        await reader.run(reader_calls.double, 1)


async def test_a_caller_cancelled_while_waiting_is_cancelled() -> None:
    """The reverse of the above: a caller stopped by its own deadline sees its cancellation."""
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        waiting = asyncio.create_task(reader.run(reader_calls.sleep_then_echo, 5.0))
        await asyncio.sleep(0.2)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    finally:
        await reader.close()


async def test_an_idle_child_that_died_is_replaced_and_the_page_still_read() -> None:
    """A reader killed while idle (the out-of-memory killer, an operator) is no fact about the
    next page, which is read by a new child rather than refused."""
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        first = await reader.run(reader_calls.process_id, None)
        killed = psutil.Process(first)
        # On Windows a virtual environment's `python.exe` is a launcher whose own child is the
        # interpreter, and the child is gone only once both are: wait for the launcher too.
        launcher = killed.parent()
        gone = [killed] if launcher is None or launcher.pid == os.getpid() else [killed, launcher]
        killed.kill()
        await asyncio.to_thread(psutil.wait_procs, gone, 30)

        assert await reader.run(reader_calls.double, 7) == 14
        assert await reader.run(reader_calls.process_id, None) != first
    finally:
        await reader.close()


async def test_a_child_imports_its_preload_and_not_its_parents_main_module() -> None:
    """`multiprocessing` would re-import the parent's main module in each child — under the
    worker, the whole of `eulen.worker`."""
    reader = MarkupReader(
        processes=1, deadline_seconds=30, preload=("eulen.knowledge.external.boundary",)
    )
    try:
        found = await reader.run(
            reader_calls.loaded, ["eulen.knowledge.external.boundary", "eulen.worker", "eulen.main"]
        )
        main = await reader.run(reader_calls.main_module, None)
    finally:
        await reader.close()

    assert found == ["eulen.knowledge.external.boundary"]
    assert main == "eulen.knowledge.external.reader"


async def test_a_call_that_cannot_be_sent_stops_its_child_rather_than_leaking_it() -> None:
    """An argument that cannot be pickled fails in the parent, before any page is read; the
    idle child it was meant for is stopped, not left running outside the pool's bound."""
    reader = MarkupReader(processes=1, deadline_seconds=30)
    try:
        child = psutil.Process(await reader.run(reader_calls.process_id, None))
        with pytest.raises((pickle.PicklingError, AttributeError, TypeError)):
            await reader.run(reader_calls.double, lambda: None)  # type: ignore[arg-type]
        await asyncio.to_thread(psutil.wait_procs, [child], 30)

        assert not child.is_running()
        assert await reader.run(reader_calls.double, 2) == 4
    finally:
        await reader.close()


@pytest.mark.parametrize(("processes", "deadline"), [(0, 1.0), (1, 0.0), (1, -1.0)])
def test_a_reader_needs_a_process_and_a_positive_deadline(processes: int, deadline: float) -> None:
    with pytest.raises(ValueError):
        MarkupReader(processes=processes, deadline_seconds=deadline)
