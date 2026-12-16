"""`InlineQueue.settle`, the teardown every route test here ends with (§7.9).

`settle` waits for the turns a test started, and it has to keep the event loop turning while
it does: a turn's removal from `InlineQueue.running`, and the failure it records, both happen
in a done callback the loop runs one step after the turn ends. Since Python 3.12,
`asyncio.gather` over tasks that have all finished completes without yielding, so a `settle`
whose first look comes in the same loop step as a turn's last — the route returned once the
final event was published while the worker-side close was still running — once looped on
`gather` forever: the callback that would have emptied the set never ran, and neither did
`settle`'s own `asyncio.timeout`, until pytest-timeout killed the worker at 300 s.

The scenario is built deterministically here rather than raced: the turn's last step and
`settle`'s first are queued back to back. A spinning `settle` holds its event loop, so it runs
on a thread of its own and the test bounds it from outside.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from tests.eulen.chat.conftest import InlineQueue

BOUND_SECONDS = 10.0
"""Far longer than the few loop steps a settle over one finished turn takes, and than the
`SETTLE_SECONDS` the test gives it."""


class TurnFailedError(RuntimeError):
    """What the turn below raises on the worker."""


def test_settle_waits_for_a_turn_that_ends_in_its_own_first_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `settle`'s own bound, well inside the thread's: had `settle` yielded at all, it would
    # have failed by its own timeout rather than outlived this one.
    monkeypatch.setattr(InlineQueue, "SETTLE_SECONDS", 1.0)
    outcome: list[BaseException | None] = []

    async def turn() -> None:
        raise TurnFailedError

    async def scenario() -> None:
        task = asyncio.create_task(turn())
        InlineQueue.running.add(task)
        task.add_done_callback(InlineQueue._finished)
        # Queued directly behind the turn's only step, so `settle` first looks at
        # `running` after the turn has ended and before its done callback has run.
        await asyncio.create_task(InlineQueue.settle())

    def run() -> None:
        try:
            asyncio.run(scenario())
        except BaseException as raised:
            outcome.append(raised)
        else:
            outcome.append(None)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(BOUND_SECONDS)
    if worker.is_alive():
        # Emptying the set is the only thing that ends a spinning `settle`.
        InlineQueue.running.clear()
        worker.join()
        InlineQueue.failures.clear()
        pytest.fail(f"settle held its event loop past {BOUND_SECONDS}s over one finished turn")

    [raised] = outcome
    assert isinstance(raised, AssertionError)
    assert isinstance(raised.__cause__, TurnFailedError)
    assert not InlineQueue.running
    assert not InlineQueue.failures
