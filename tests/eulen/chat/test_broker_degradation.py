"""What a turn's control link, its stream, its summary and the stream reader do when the broker
stops answering (§7.5, §7.9, §8.6, §20.5).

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
import json
import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any, cast

import pytest

from eulen.chat.compaction import Span, SummaryCache
from eulen.chat.conductor import TurnControl
from eulen.chat.streaming import (
    FIELD,
    AnswerStream,
    Event,
    EventKind,
    GenerationStream,
    StreamHub,
    _Follower,
    budget,
    delta,
    done,
)
from eulen.data.redis import Cache, RedisConnection


class _Broker:
    """A `RedisConnection` whose commands answer, or stop answering, on demand.

    `client` is this object: every command these two classes issue is on the broker's own
    client, and what matters here is which of them fails, not how it is reached.
    """

    def __init__(self, *, outage: type[Exception] = OSError) -> None:
        self.outage = outage
        self.broken: set[str] = set()
        self.calls: list[str] = []
        self.held: str | None = None
        """What `get` answers."""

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
        return self.held

    async def set(self, key: str, value: str, *, ex: Any) -> None:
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


async def test_a_turn_starts_though_its_stop_flag_cannot_be_read() -> None:
    """Whether it was already asked to stop is asked once before it starts. Raised from there, an
    outage of a second closed a turn that had everything it needed; the watcher asks again."""
    broker = _Broker()
    broker.broken.add("get")
    control = _control(broker)

    async with control:
        assert not control.interrupt.requested
        broker.broken.clear()
        broker.held = str(uuid.uuid4())
        await _within(lambda: control.interrupt.requested)

    assert str(control.interrupt.by) == broker.held


# ------------------------------------------------------------------ the answer's stream ---


class _Stream:
    """A generation's stream that takes events, or stops taking them, on demand."""

    def __init__(self) -> None:
        self.broken = False
        self.offered: list[list[EventKind]] = []

    async def publish_many(self, _generation_id: str, events: Sequence[Event]) -> list[Event]:
        self.offered.append([event.kind for event in events])
        if self.broken:
            raise ConnectionError("the broker is not answering")
        return [replace(event, id=f"{len(self.offered)}-0") for event in events]


async def test_an_outage_costs_an_answer_its_live_text_and_not_its_end(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The pieces after a lost one stay unsent even once the broker is back: a reader joins what
    it was sent, and the answer with a hole in it is one nobody wrote. The end is still offered,
    so the reader goes to the message."""
    stream = _Stream()
    live = AnswerStream(cast("GenerationStream", stream), uuid.uuid4())

    with caplog.at_level(logging.WARNING, logger="eulen.chat.streaming"):
        sent = await live.publish(delta("one "))
        stream.broken = True
        lost = [await live.publish(delta("two ")), await live.publish(delta("three "))]
        stream.broken = False
        lost.append(await live.publish(delta("four")))
        ending = await live.publish_many([budget({}), done(message_id="m")])

    assert sent.id == "1-0"
    assert [(event.data["text"], event.id) for event in lost] == [
        ("two ", None),
        ("three ", None),
        ("four", None),
    ]
    assert [event.kind for event in ending] == [EventKind.BUDGET, EventKind.DONE]
    assert stream.offered == [
        [EventKind.DELTA],
        [EventKind.DELTA],
        [EventKind.BUDGET, EventKind.DONE],
    ]
    assert caplog.text.count("An answer could not be streamed") == 1


async def test_an_end_nobody_can_be_told_of_does_not_fail_the_answer() -> None:
    """Whoever follows it reads the outcome from the generation's row (`follow_generation`)."""
    stream = _Stream()
    stream.broken = True
    live = AnswerStream(cast("GenerationStream", stream), uuid.uuid4())

    assert (await live.publish(done(message_id="m"))).id is None


# ---------------------------------------------------------------- the held summary ---


async def test_a_summary_that_cannot_be_held_or_fetched_costs_a_turn_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broker = _Broker()
    broker.broken.update(("get", "set"))
    summaries = SummaryCache(Cache(cast("RedisConnection", broker)))

    with caplog.at_level(logging.WARNING, logger="eulen.chat.compaction"):
        await summaries.set(Span("thread", 40, "digest"), "what was said")
        assert await summaries.latest("thread") is None

    assert broker.calls == ["set", "get"]
    assert len(caplog.records) == 2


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


async def test_the_stream_reader_passes_over_an_event_a_newer_release_wrote() -> None:
    """While a deployment replaces a release, the newer one writes to streams the older one is
    still reading. An event of a kind this process does not know is one it cannot show; it must
    not end the reader every follower shares."""

    class Newer(_Broker):
        async def xread(self, streams: Any, *, block: int, count: int) -> Any:
            await super().xread(streams, block=block, count=count)
            await asyncio.sleep(0)
            [(key, cursor)] = streams.items()
            entries = [("1-0", "of_a_newer_release"), ("2-0", "done")]
            return [
                (
                    key,
                    [
                        (entry_id, {FIELD: json.dumps({"kind": kind, "data": {}})})
                        for entry_id, kind in entries
                        if entry_id > cursor
                    ],
                )
            ]

    hub = StreamHub(cast("RedisConnection", Newer()))
    events = hub.follow("eulen:test:stream", after=None)
    try:
        event = await asyncio.wait_for(anext(events), timeout=5.0)
    finally:
        await events.aclose()
        await hub.close()

    assert event is not None
    assert (event.kind, event.id) == (EventKind.DONE, "2-0")
