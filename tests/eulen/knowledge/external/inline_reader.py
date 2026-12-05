"""`MarkupReader`'s contract, run in the calling process.

For the tests about what the fetch ladder does with a judgement, not about where the judgement
is made: a child process per test would cost seconds of imports and test nothing those tests
assert. The reader itself is tested with real child processes (`test_reader.py`), and the
ladder through it end to end (`test_fetch.py`).
"""

from __future__ import annotations

from collections.abc import Callable


class InlineReader:
    async def run[A, R](self, function: Callable[[A], R], argument: A) -> R:
        return function(argument)

    async def close(self) -> None:
        return None
