"""What a stranger wrote, read in child processes under a deadline and a memory limit: a
fetched page's markup (`boundary.assess`) and a fetched PDF's text layer (`pdf.py`), which is
§21.4's pipeline run apart, and an uploaded file (`ingestion/apart.py`).

**Why a process and not a thread.** Reading a page — the block gate, the sanitiser, the
extractor — is CPU-bound Python, and in a thread it holds the interpreter lock the event loop
needs: measured 2026-12-04, a page of fifty thousand links held the loop for 329 ms in a thread,
and every stream, presence feed and request in the process waited. A thread also cannot be
stopped, so a page built to be slow held its worker for as long as it took. A child process
holds neither: the loop only waits on a pipe, and a child that overruns `deadline_seconds` is
killed and replaced, and the page is refused (`ReadRefusedError`). Nor can it take the memory of
the process that serves everyone: a child that reaches `memory_bytes` ends, and the page is
refused the same way.

**A few long-lived children, not one per page.** A child imports the reading stack once
(`preload`) — `trafilatura` and `lxml` take about a second to import, which would otherwise fall
inside the first page's deadline — and then reads one page at a time, so `processes` bounds both
the memory and the CPU that reading can take in one Eulen process. A caller that stops waiting
does not stop the read: the child finishes it, or reaches the deadline, and goes back to the
pool, so an abandoned read can neither leak a child nor leave one with a stale answer queued.

**Logs cross the pipe.** A record the reading stack logs in the child is sent back with the
result and handled by the parent's own logger of the same name, so it is formatted, redacted
and shipped exactly as if the page had been read in-process. Only the first `MAXIMUM_RECORDS` of a
call are, each cut at `MAXIMUM_RECORD_CHARACTERS`: ten kilobytes of PDF earned 400,000 warnings,
half a gigabyte to the process that asked (measured 2026-12-24), and some quote the file.

**A child is `python -m eulen.knowledge.external.reader`, not a `multiprocessing` process.**
`multiprocessing`'s spawn re-imports the parent's main module in every child, and a worker's is
`eulen.worker`: measured 2026-12-04, a child that imports it holds 281 MiB and takes 5.2 s to
start, against 58 MiB and 0.6 s for the reading stack alone. So the child is started as this
module, handed one end of a socket pair, and imports nothing but `preload`. It inherits this
process's environment, as a spawned child always did (`config.inherited_environment`).
"""

from __future__ import annotations

import asyncio
import gc
import logging
import pickle
import queue
import socket
import subprocess
import sys
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from importlib import import_module
from logging.handlers import QueueHandler
from multiprocessing.connection import Connection
from typing import Any, Final

from config import inherited_environment

logger = logging.getLogger(__name__)

STARTUP_SECONDS: Final = 120.0
"""How long a new child may take to import `preload` and report ready. Generous, because a
cold start on a busy host is slow and is not the page's fault; a child that never reports is
a deployment fault, raised rather than refused."""

MEMORY_BYTES: Final = 1024**3
"""The address space one child may hold, unless its reader says otherwise. A few kilobytes of PDF
can unpack into gigabytes, faster than a deadline stops it. The reading stack starts at 58 MiB and
a five-megabyte page adds at most 140 (measured 2026-12-24). Linux alone keeps such a limit:
Windows has none, and macOS refuses one below what every process maps."""

MAXIMUM_RECORDS: Final = 1000
"""The most records one call may send back."""

MAXIMUM_RECORD_CHARACTERS: Final = 10_000
"""The most of one record that is sent back, with the traceback it may end in."""

ANSWER_SHARE: Final = 8
"""One call may send back an eighth of the memory it may hold: what a file unpacks into is not to
fill the process that asked either. Of the 4 GB an uploaded file may be read in that is 512 MB, and
eight pages of forty megapixels, its longest honest answer, are 400 (measured 2026-12-24)."""

_READY: Final = "ready"

_MODULE: Final = "eulen.knowledge.external.reader"
"""What a child runs as (`python -m`): this module, whose `__main__` block serves."""


class ReadRefusedError(RuntimeError):
    """A page was not read: it held its reader past the deadline, or its reader died on it."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class ReaderUnavailableError(RuntimeError):
    """A child process could not be started, or did not report ready within `STARTUP_SECONDS`."""


class _Kept(QueueHandler):
    """What a call logs, each record cut at `MAXIMUM_RECORD_CHARACTERS`."""

    def format(self, record: logging.LogRecord) -> str:
        return super().format(record)[:MAXIMUM_RECORD_CHARACTERS]


def _serve(connection: Connection[Any, Any], level: int, preload: tuple[str, ...]) -> None:
    """A child's whole life: import `preload`, report ready, then answer one call at a time.

    What a call made is let go of before the next one comes. A reader that catches its own
    `MemoryError` leaves its child alive, and the exception it raises holds everything it had made:
    without this, the next file found no room beside it.
    """
    records: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
    kept = _Kept(records)
    kept.addFilter(lambda _: records.qsize() < MAXIMUM_RECORDS)
    root = logging.getLogger()
    root.handlers[:] = [kept]
    root.setLevel(level)
    for name in preload:
        import_module(name)
    connection.send(_READY)
    while _serve_one(connection, records):
        gc.collect()


def _serve_one(
    connection: Connection[Any, Any], records: queue.SimpleQueue[logging.LogRecord]
) -> bool:
    """Answer one call. `False` if the child is to end: nobody will call again, or it is out of
    memory, and a new one starts with none of it held.

    The answer is `(("value", result) | ("error", exception), records)`, the records being what
    the call logged. An exception that cannot cross the pipe intact — one whose constructor
    takes other arguments than its message cannot be rebuilt from its pickle — is sent as a
    `RuntimeError` carrying its traceback, so the parent always learns what went wrong.
    """
    try:
        function, argument = connection.recv()
    except EOFError:
        return False
    outcome: tuple[str, Any]
    try:
        outcome = ("value", function(argument))
    except MemoryError:
        return False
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
    return True


def _portable(error: Exception) -> Exception:
    try:
        pickle.loads(pickle.dumps(error))
    except Exception:
        return RuntimeError("".join(traceback.format_exception(error)))
    return error


@dataclass(slots=True, eq=False)
class _Child:
    process: subprocess.Popen[bytes]
    connection: Connection[Any, Any]

    def alive(self) -> bool:
        """Whether an idle child can take a call. Its socket is read as well as its process:
        an idle child has sent everything it owes, so anything readable is the end of the
        stream, and that is what a child's death leaves — also where the process watched is a
        launcher that outlives the interpreter (a virtual environment's `python.exe` on
        Windows)."""
        if self.process.poll() is not None:
            return False
        try:
            return not self.connection.poll(0)
        except (EOFError, OSError):
            return False


class MarkupReader:
    """A pool of `processes` children that run a function on one argument, each call bounded by
    `deadline_seconds` and `memory_bytes` (the module docstring), and its answer by `ANSWER_SHARE`.

    The fetch ladder's is built with the knowledge runtime and closed with it (`close`).
    """

    def __init__(
        self,
        *,
        processes: int,
        deadline_seconds: float,
        memory_bytes: int = MEMORY_BYTES,
        preload: tuple[str, ...] = (),
    ) -> None:
        if processes < 1:
            raise ValueError("a reader needs at least one process")
        if deadline_seconds <= 0:
            raise ValueError("a reader's deadline must be positive")
        self._deadline = deadline_seconds
        self._memory_bytes = memory_bytes
        self._preload = preload
        self._capacity = asyncio.Semaphore(processes)
        self._idle: list[_Child] = []
        self._live: set[_Child] = set()
        self._calls: set[asyncio.Task[Any]] = set()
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
        try:
            result: R = await asyncio.shield(call)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if call.cancelled() and (current is None or current.cancelling() == 0):
                # `stop` ended the call, not this caller: the page was not read, and the
                # caller is told so as it is told of any other reader it cannot have.
                raise ReaderUnavailableError("the reader was stopped") from None
            raise
        return result

    async def stop(self) -> None:
        """Stop every child mid-read; a call still waiting is answered with
        `ReaderUnavailableError`, and the next one gets a new child."""
        for call in list(self._calls):
            call.cancel()
        await asyncio.gather(*self._calls, return_exceptions=True)

    async def close(self) -> None:
        """`stop`, then stop the idle children too, and take no more calls."""
        self._closed = True
        await self.stop()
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
            child = await self._send(function, argument)
            try:
                ready = await asyncio.to_thread(child.connection.poll, self._deadline)
                if not ready:
                    raise ReadRefusedError(f"not read within {self._deadline:g} seconds")
                outcome, records = await asyncio.to_thread(
                    _answer, child.connection, self._memory_bytes // ANSWER_SHARE
                )
            except ReadRefusedError:
                await self._discard(child)
                raise
            except (EOFError, OSError) as error:
                # The child died mid-read, out of memory or killed, or sent back too much. The
                # page is what it was reading, so the page is refused, and the next call gets a
                # new child.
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
        if len(records) >= MAXIMUM_RECORDS:
            logger.warning(
                "A reader logged as much as is kept, and may have logged more",
                extra={"reader_records": MAXIMUM_RECORDS},
            )
        kind, value = outcome
        if kind == "error":
            raise value
        return value

    async def _send(self, function: Callable[[Any], Any], argument: Any) -> _Child:
        """A child holding the call. An idle child that has since died (killed, or out of
        memory) is replaced before the page reaches it, and so is one whose pipe refuses the
        call: the page was never read, so it is not refused for its reader's death."""
        while self._idle:
            child = self._idle.pop()
            if child.alive():
                try:
                    await asyncio.to_thread(child.connection.send, (function, argument))
                except (EOFError, OSError):
                    await self._discard(child)
                    continue
                except BaseException:
                    # Not the child's fault (an argument that cannot be pickled, a cancelled
                    # caller), but it may hold half a call: it is stopped, never left running.
                    await self._discard(child)
                    raise
                return child
            await self._discard(child)
        child = await self._spawn()
        try:
            await asyncio.to_thread(child.connection.send, (function, argument))
        except (EOFError, OSError) as error:
            await self._discard(child)
            raise ReaderUnavailableError("a new reader process refused its first call") from error
        except BaseException:
            await self._discard(child)
            raise
        return child

    async def _spawn(self) -> _Child:
        try:
            child = await asyncio.to_thread(
                _launch, logging.getLogger().getEffectiveLevel(), self._preload, self._memory_bytes
            )
        except OSError as error:
            raise ReaderUnavailableError("a reader process could not be started") from error
        parent = child.connection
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


def _answer(connection: Connection[Any, Any], most: int) -> Any:
    """What the child answered. `OSError` if it is longer than `most` bytes, before any is read."""
    return pickle.loads(connection.recv_bytes(most))


def _launch(level: int, preload: tuple[str, ...], memory_bytes: int) -> _Child:
    """Start one child (`python -m eulen.knowledge.external.reader`) and hand it its end of a
    socket pair and its instructions over its standard input (`_child_main`).

    A socket rather than a pipe because a socket is what both platforms can hand to another
    process: by file descriptor on POSIX, and on Windows as the bytes `socket.share` makes for
    the child's process id, which is known only once the child exists.

    A child reads one thing at a time, so `numpy`, where a reading stack brings it, is told not to
    start a thread for every core: each would hold some of the memory the child is allowed.
    """
    ours, theirs = socket.socketpair()
    with theirs:
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", _MODULE],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                env=inherited_environment() | {"OPENBLAS_NUM_THREADS": "1"},
                pass_fds=() if sys.platform == "win32" else (theirs.fileno(),),
            )
        except BaseException:
            ours.close()
            raise
        child = _Child(process=process, connection=Connection(ours.detach()))
        try:
            handoff: dict[str, Any] = {
                "level": level,
                "preload": preload,
                "memory_bytes": memory_bytes,
            }
            # `sys.platform` tested directly, so the type checker of each platform knows which
            # branch is that platform's: `share` exists only on Windows.
            if sys.platform == "win32":
                handoff["share"] = theirs.share(process.pid)
            else:
                handoff["fd"] = theirs.fileno()
            with process.stdin as instructions:  # type: ignore[union-attr]  # stdin=PIPE
                instructions.write(pickle.dumps(handoff))
        except BaseException:
            _stop(child)
            raise
    return child


def _child_main() -> None:
    """A child's start: read its instructions, take its end of the socket pair, serve."""
    handoff = pickle.load(sys.stdin.buffer)
    if sys.platform == "linux":
        import resource

        memory = handoff["memory_bytes"]
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    if sys.platform == "win32":
        end = socket.fromshare(handoff["share"])
    else:
        end = socket.socket(fileno=handoff["fd"])
    _serve(Connection(end.detach()), handoff["level"], tuple(handoff["preload"]))


def _stop(child: _Child) -> None:
    """End the child, and close its socket only then. A thread may still wait on it for an answer:
    the end of the child wakes it, unless the socket's number has meanwhile gone to another."""
    if child.process.poll() is None:
        child.process.kill()
    child.process.wait()
    child.connection.close()


__all__ = [
    "ANSWER_SHARE",
    "MAXIMUM_RECORDS",
    "MAXIMUM_RECORD_CHARACTERS",
    "MEMORY_BYTES",
    "STARTUP_SECONDS",
    "MarkupReader",
    "ReadRefusedError",
    "ReaderUnavailableError",
]

if __name__ == "__main__":
    _child_main()
