"""Fetched markup, read in child processes under a deadline (§21.4's pipeline, run apart).

**Why a process and not a thread.** Reading a page — the block gate, the sanitiser, the
extractor — is CPU-bound Python, and in a thread it holds the interpreter lock the event loop
needs: measured 2026-12-04, a page of fifty thousand links held the loop for 329 ms in a thread,
and every stream, presence feed and request in the process waited. A thread also cannot be
stopped, so a page built to be slow held its worker for as long as it took. A child process
holds neither: the loop only waits on a pipe, and a child that overruns `deadline_seconds` is
killed and replaced, and the page is refused (`ReadRefusedError`).

**A few long-lived children, not one per page.** A child imports the reading stack once
(`preload`) — `trafilatura` and `lxml` take about a second to import, which would otherwise fall
inside the first page's deadline — and then reads one page at a time, so `processes` bounds both
the memory and the CPU that reading can take in one Eulen process. A caller that stops waiting
does not stop the read: the child finishes it, or reaches the deadline, and goes back to the
pool, so an abandoned read can neither leak a child nor leave one with a stale answer queued.

**Logs cross the pipe.** A record the reading stack logs in the child is sent back with the
result and handled by the parent's own logger of the same name, so it is formatted, redacted
and shipped exactly as if the page had been read in-process.
"""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import pickle
import queue
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from importlib import import_module
from logging.handlers import QueueHandler
from multiprocessing.process import BaseProcess
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    # The common base of a POSIX `Connection` and a Windows `PipeConnection`, which is what
    # `Pipe()` returns on each.
    from multiprocessing.connection import _ConnectionBase

logger = logging.getLogger(__name__)

STARTUP_SECONDS: Final = 120.0
"""How long a new child may take to import `preload` and report ready. Generous, because a
cold start on a busy host is slow and is not the page's fault; a child that never reports is
a deployment fault, raised rather than refused."""

_READY: Final = "ready"


class ReadRefusedError(RuntimeError):
    """A page was not read: it held its reader past the deadline, or its reader died on it."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class ReaderUnavailableError(RuntimeError):
    """A child process could not be started, or did not report ready within `STARTUP_SECONDS`."""


def _serve(connection: _ConnectionBase[Any, Any], level: int, preload: tuple[str, ...]) -> None:
    """A child's whole life: import `preload`, report ready, then answer one call at a time.

    Each answer is `(("value", result) | ("error", exception), records)`, the records being what
    the call logged. An exception that cannot cross the pipe intact — one whose constructor
    takes other arguments than its message cannot be rebuilt from its pickle — is sent as a
    `RuntimeError` carrying its traceback, so the parent always learns what went wrong.
    """
    records: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
    root = logging.getLogger()
    root.handlers[:] = [QueueHandler(records)]
    root.setLevel(level)
    for name in preload:
        import_module(name)
    connection.send(_READY)
    while True:
        try:
            function, argument = connection.recv()
        except EOFError:
            return
        outcome: tuple[str, Any]
        try:
            outcome = ("value", function(argument))
        except Exception as error:
            outcome = ("error", _portable(error))
        logged: list[logging.LogRecord] = []
        while not records.empty():
            logged.append(records.get_nowait())
        try:
            connection.send((outcome, logged))
        except Exception:
            failure = RuntimeError(traceback.format_exc())
            connection.send((("error", failure), logged))


def _portable(error: Exception) -> Exception:
    try:
        pickle.loads(pickle.dumps(error))
    except Exception:
        return RuntimeError("".join(traceback.format_exception(error)))
    return error


@dataclass(slots=True, eq=False)
class _Child:
    process: BaseProcess
    connection: _ConnectionBase[Any, Any]


class MarkupReader:
    """A pool of `processes` children that run a function on one argument, each call bounded by
    `deadline_seconds` (the module docstring).

    One instance per process, built with the knowledge runtime and closed with it (`close`).
    """

    def __init__(
        self, *, processes: int, deadline_seconds: float, preload: tuple[str, ...] = ()
    ) -> None:
        if processes < 1:
            raise ValueError("a reader needs at least one process")
        if deadline_seconds <= 0:
            raise ValueError("a reader's deadline must be positive")
        self._deadline = deadline_seconds
        self._preload = preload
        self._capacity = asyncio.Semaphore(processes)
        self._idle: list[_Child] = []
        self._live: set[_Child] = set()
        self._calls: set[asyncio.Task[Any]] = set()
        self._context = multiprocessing.get_context("spawn")
        self._closed = False

    async def run[A, R](self, function: Callable[[A], R], argument: A) -> R:
        """`function(argument)` in a child, or `ReadRefusedError` past the deadline.

        `function` must be importable by name (a module-level function) and `argument` and the
        result picklable. An exception `function` raises is raised here.
        """
        if self._closed:
            raise ReaderUnavailableError("the reader is closed")
        call = asyncio.create_task(self._call(function, argument))
        self._calls.add(call)
        call.add_done_callback(self._settled)
        result: R = await asyncio.shield(call)
        return result

    async def close(self) -> None:
        """Stop every child, including any mid-read; a call still waiting is refused."""
        self._closed = True
        for call in list(self._calls):
            call.cancel()
        await asyncio.gather(*self._calls, return_exceptions=True)
        children = list(self._live)
        self._idle.clear()
        self._live.clear()
        await asyncio.gather(*(asyncio.to_thread(_stop, child) for child in children))

    def _settled(self, call: asyncio.Task[Any]) -> None:
        """Forget a finished call, and take its outcome: one whose caller stopped waiting would
        otherwise be reported as an exception nobody retrieved."""
        self._calls.discard(call)
        if not call.cancelled():
            call.exception()

    async def _call(self, function: Callable[[Any], Any], argument: Any) -> Any:
        async with self._capacity:
            child = self._idle.pop() if self._idle else await self._spawn()
            try:
                await asyncio.to_thread(child.connection.send, (function, argument))
                ready = await asyncio.to_thread(child.connection.poll, self._deadline)
                if not ready:
                    raise ReadRefusedError(f"not read within {self._deadline:g} seconds")
                outcome, records = await asyncio.to_thread(child.connection.recv)
            except ReadRefusedError:
                await self._discard(child)
                raise
            except (EOFError, OSError) as error:
                # The child died mid-read: out of memory, or killed. The page is what it was
                # reading, so the page is refused, and the next call gets a new child.
                await self._discard(child)
                raise ReadRefusedError(f"its reader stopped ({type(error).__name__})") from error
            except BaseException:
                await self._discard(child)
                raise
            self._idle.append(child)
        for record in records:
            named = logging.getLogger(record.name)
            if named.isEnabledFor(record.levelno):
                named.handle(record)
        kind, value = outcome
        if kind == "error":
            raise value
        return value

    async def _spawn(self) -> _Child:
        parent, child_end = self._context.Pipe()
        process = self._context.Process(
            target=_serve,
            args=(child_end, logging.getLogger().getEffectiveLevel(), self._preload),
            name="eulen-markup-reader",
            daemon=True,
        )
        await asyncio.to_thread(process.start)
        child_end.close()
        child = _Child(process=process, connection=parent)
        self._live.add(child)
        try:
            ready = await asyncio.to_thread(parent.poll, STARTUP_SECONDS)
            message = await asyncio.to_thread(parent.recv) if ready else None
        except (EOFError, OSError) as error:
            await self._discard(child)
            raise ReaderUnavailableError("a reader process exited while starting") from error
        except BaseException:
            await self._discard(child)
            raise
        if message != _READY:
            await self._discard(child)
            raise ReaderUnavailableError(
                f"a reader process did not report ready within {STARTUP_SECONDS:g} seconds"
            )
        return child

    async def _discard(self, child: _Child) -> None:
        self._live.discard(child)
        await asyncio.to_thread(_stop, child)


def _stop(child: _Child) -> None:
    child.connection.close()
    if child.process.is_alive():
        child.process.kill()
    child.process.join()


__all__ = ["STARTUP_SECONDS", "MarkupReader", "ReadRefusedError", "ReaderUnavailableError"]
