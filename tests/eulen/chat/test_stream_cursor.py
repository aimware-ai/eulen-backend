"""BLK-2: what a client's `Last-Event-ID` may become before it joins the shared stream read.

`StreamHub` serves every SSE stream a process follows from one `XREAD`, so a cursor that read
cannot use is not one client's problem: `abc`, `undefined` and `-1` once crashed the reader for
everyone, and an id Redis refuses once stalled it forever. These need no Redis — the cursor is
decided before any read — and `test_streaming.py` holds the reader's own isolation against a real
one.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any, cast

import pytest

from eulen.chat import streaming
from eulen.chat.streaming import (
    UNREADABLE_RETRY,
    StreamHub,
    UnreadableStreamError,
    ended_when_unreadable,
    resume_cursor,
)
from eulen.data.redis import RedisConnection

LARGEST: str = str(2**64 - 1)


@pytest.mark.parametrize(
    ("header", "cursor"),
    [
        (None, None),
        ("1700000000000-0", "1700000000000-0"),
        ("1700000000000-17", "1700000000000-17"),
        ("0-0", "0-0"),
        ("007-01", "7-1"),
        (f"{LARGEST}-{LARGEST}", f"{LARGEST}-{LARGEST}"),
        # What this server never sends, and so never a place it left a client.
        ("", None),
        ("abc", None),
        ("undefined", None),
        ("null", None),
        ("-1", None),
        ("1", None),
        ("1-", None),
        ("-1-0", None),
        ("1-2-3", None),
        ("1-0x1", None),
        ("1.5-0", None),
        (" 1-0", None),
        ("1-0 ", None),
        ("1-0\n", None),
        ("$", None),
        ("+", None),
        ("١-٠", None),  # Arabic-Indic digits: `int` would take them, Redis would not
        (f"{2**64}-0", None),
        (f"0-{2**64}", None),
        ("1" * 21 + "-0", None),
    ],
)
def test_a_cursor_is_a_stream_id_this_server_could_have_sent(
    header: str | None, cursor: str | None
) -> None:
    assert resume_cursor(header) == cursor


@pytest.mark.parametrize("after", ["abc", "-1", "007-01", f"{2**64}-0", ""])
async def test_the_shared_read_refuses_a_cursor_no_route_has_checked(after: str) -> None:
    """The hub's own guard: whatever a route forgets, a cursor that is not canonical never
    joins the read every other follower shares. Refused before Redis is touched."""
    hub = StreamHub(cast(RedisConnection, cast(Any, object())))
    events = hub.follow("eulen:test:any", after=after)

    with pytest.raises(ValueError, match="not a stream cursor"):
        await anext(events)


async def test_a_response_on_an_unreadable_stream_ends_telling_the_client_to_wait() -> None:
    """The client reconnects whenever a stream ends, within a second once it has heard anything;
    SSE's `retry:` field is how the server slows it while the stream cannot be read. And the
    response's own generator is closed, so what it does on the way out still runs."""
    closed: list[bool] = []

    async def frames() -> AsyncGenerator[str]:
        try:
            yield "event: turns\ndata: {}\n\n"
            raise UnreadableStreamError("eulen:stream:broken")
        finally:
            closed.append(True)

    sent = [frame async for frame in ended_when_unreadable(frames())]

    assert sent == ["event: turns\ndata: {}\n\n", UNREADABLE_RETRY]
    assert UNREADABLE_RETRY == "retry: 30000\n\n"
    assert closed == [True]


async def test_a_client_that_leaves_closes_the_response_beneath_the_wrapper() -> None:
    closed: list[bool] = []

    async def frames() -> AsyncGenerator[str]:
        try:
            while True:
                yield ": keep-alive\n\n"
        finally:
            closed.append(True)

    wrapped = ended_when_unreadable(frames())
    assert await anext(wrapped) == ": keep-alive\n\n"
    await wrapped.aclose()

    assert closed == [True]


@pytest.mark.parametrize(("failures", "seconds"), [(1, 0.2), (5, 3.2), (6, 5.0), (10_000, 5.0)])
def test_the_reader_backs_off_to_five_seconds_however_long_a_refusal_lasts(
    failures: int, seconds: float
) -> None:
    """An overnight refusal counts past a thousand failures; `0.1 * 2**1024` overflows a float,
    which would end the one reader every stream in the process depends on."""
    assert streaming._backoff(failures) == pytest.approx(seconds)
