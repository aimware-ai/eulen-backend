"""§7.5's reattachable generation stream, against a real Redis (§29.3, §32.27).

The plan's named verification: **a dropped SSE connection resumes without duplicate or
lost chunks.** That is one property with two halves, and both are asserted below — nothing
the client already saw is re-sent, and nothing it missed is skipped.

Real Redis rather than a fake, for the reason the credit buckets are tested that way: the
resumption guarantee is the datastore's (`XRANGE` is exclusive after an id), and a fake
that reimplemented it would be testing the fake.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
from redis.exceptions import NoPermissionError

from config import Environment, load_settings
from eulen.chat import streaming
from eulen.chat.streaming import (
    Event,
    EventKind,
    GenerationStream,
    NotificationStream,
    StreamHub,
    ThreadActivity,
    UnreadableStreamError,
)
from eulen.data.redis import RedisConnection
from tests.eulen.chat.conftest import recorded

pytestmark = pytest.mark.usefixtures("redis")


@pytest.fixture
def generation_id() -> str:
    """A fresh id per test, so nothing shares a key on the shared instance."""
    return f"test-{uuid.uuid4().hex}"


# --------------------------------------------------------------- the event vocabulary ---


def test_a_queued_event_carries_no_number_anywhere() -> None:
    """§20.3: no ETA, no queue position — because neither is ever computed.

    Asserted on the payload rather than on a docstring, because the rule is that the
    number is never *produced*: a client cannot render what does not exist, and this is
    what makes that structural rather than a UI convention.
    """
    event = streaming.queued()

    assert event.kind is EventKind.QUEUED
    assert dict(event.data) == {}


def test_an_event_renders_as_sse_with_its_id() -> None:
    """The `id:` line is what makes `Last-Event-ID` work at all."""
    event = streaming.Event(kind=EventKind.DELTA, data={"text": "hi"}, id="1-0")

    frame = event.sse()

    assert "event: delta" in frame
    assert "id: 1-0" in frame
    assert '"text": "hi"' in frame
    assert frame.endswith("\n\n")


def test_arabic_content_survives_the_wire_format() -> None:
    """§22.1: no surface is second-class in Arabic, including this one.

    `ensure_ascii=False`, so a student reading Arabic does not receive their own answer as
    escape sequences.
    """
    frame = streaming.delta("ما هو الانقسام المتساوي؟").sse()

    assert "الانقسام" in frame


def test_an_error_event_carries_a_code_and_no_provider_text() -> None:
    """§26.3 and §21.1: a typed code, never a provider's own message."""
    event = streaming.error("provider_unavailable")

    assert dict(event.data) == {"code": "provider_unavailable"}


# ------------------------------------------------- reattachment (§7.5, plan's check) ---


async def test_every_published_event_is_replayable(
    redis: RedisConnection, generation_id: str
) -> None:
    """The mirror is written before the client sees anything (§7.5)."""
    stream = GenerationStream(redis)
    for text in ("an", "swer"):
        await stream.publish(generation_id, streaming.delta(text))

    replayed = await recorded(stream, generation_id)

    assert [event.data["text"] for event in replayed] == ["an", "swer"]


async def test_a_reconnect_resumes_without_duplicates_or_gaps(
    redis: RedisConnection, generation_id: str
) -> None:
    """The plan's verification, as one assertion over both halves.

    A client reads three chunks, drops, and reconnects with the id of the last one it
    saw. What it receives next must be exactly the chunks it missed: re-sending the third
    would duplicate a word in the rendered answer, and skipping the fourth would lose one.
    """
    stream = GenerationStream(redis)
    hub = StreamHub(redis, block_ms=50)
    key = GenerationStream.key(generation_id)
    for text in ("one ", "two ", "three "):
        await stream.publish(generation_id, streaming.delta(text))

    dropped = hub.follow(key, after=None)
    try:
        seen = await _take(dropped, 3)
        await dropped.aclose()
        for text in ("four ", "five"):
            await stream.publish(generation_id, streaming.delta(text))
        reconnected = hub.follow(key, after=seen[-1].id)
        resumed = await _take(reconnected, 2)
        await reconnected.aclose()
    finally:
        await hub.close()

    assert [event.data["text"] for event in seen] == ["one ", "two ", "three "]
    assert [event.data["text"] for event in resumed] == ["four ", "five"]


async def test_the_ordering_of_a_whole_turn_survives_replay(
    redis: RedisConnection, generation_id: str
) -> None:
    """§9.3's ordering reaches the client as it reached the runner: usage before done."""
    stream = GenerationStream(redis)
    await stream.publish(generation_id, streaming.queued())
    await stream.publish(generation_id, streaming.reasoning("thinking"))
    await stream.publish(generation_id, streaming.delta("answer"))
    await stream.publish(
        generation_id, streaming.usage(input_tokens=10, cached_input_tokens=0, output_tokens=3)
    )
    await stream.publish(generation_id, streaming.done(message_id="m"))

    kinds = [event.kind for event in await recorded(stream, generation_id)]

    assert kinds == [
        EventKind.QUEUED,
        EventKind.REASONING,
        EventKind.DELTA,
        EventKind.USAGE,
        EventKind.DONE,
    ]
    assert kinds.index(EventKind.USAGE) < kinds.index(EventKind.DONE)


async def test_reasoning_and_answer_travel_on_separate_channels(
    redis: RedisConnection, generation_id: str
) -> None:
    """**[DECIDED — founder, 2026-08-26]** a client renders a thinking view distinctly.

    The two must not be merged into one text stream, or a client could only show the
    trace by showing it as part of the answer.
    """
    stream = GenerationStream(redis)
    await stream.publish(generation_id, streaming.reasoning("first I consider"))
    await stream.publish(generation_id, streaming.delta("Mitosis is"))

    replayed = await recorded(stream, generation_id)

    assert replayed[0].kind is EventKind.REASONING
    assert replayed[1].kind is EventKind.DELTA


async def test_a_stream_with_nothing_in_it_is_distinguishable_from_one_that_expired(
    redis: RedisConnection, generation_id: str
) -> None:
    """§7.5: two states a reattaching client must be told apart.

    "Nothing yet" is worth waiting on; "expired an hour after it finished" means read the
    message instead — and the assembled content is in `messages` precisely so that answer
    exists.
    """
    stream = GenerationStream(redis)

    assert await stream.exists(generation_id) is False

    await stream.publish(generation_id, streaming.delta("x"))
    assert await stream.exists(generation_id) is True


# ----------------------------------------------------- the notification channel (§7.5) ---


async def test_notifications_replay_per_user(redis: RedisConnection) -> None:
    """§7.5's single authenticated `GET /v1/events` stream, keyed by student.

    Same mechanism as a generation's buffer, so reattachment works identically — which is
    the point of having one stream rather than a second connection lifecycle (§32.27).
    """
    stream = NotificationStream(redis)
    student = f"test-{uuid.uuid4().hex}"
    other = f"test-{uuid.uuid4().hex}"

    await stream.publish(student, streaming.done(message_id="theirs"))

    assert len(await recorded(stream, student)) == 1
    assert await recorded(stream, other) == []


async def test_a_notification_client_resumes_from_where_it_dropped(
    redis: RedisConnection,
) -> None:
    stream = NotificationStream(redis)
    hub = StreamHub(redis, block_ms=50)
    student = f"test-{uuid.uuid4().hex}"

    first = await stream.publish(student, streaming.done(message_id="one"))
    await stream.publish(student, streaming.done(message_id="two"))

    events = hub.follow(NotificationStream.key(student), after=first.id)
    try:
        [resumed] = await _take(events, 1)
    finally:
        await events.aclose()
        await hub.close()

    assert resumed.data["message_id"] == "two"


# ------------------------------------------------------------ following (§7.9) ---


async def _take(events: AsyncGenerator[Event | None], count: int) -> list[Event]:
    """The next `count` events a follower receives, keep-alives skipped, bounded in time."""
    taken: list[Event] = []
    async with asyncio.timeout(10):
        while len(taken) < count:
            event = await anext(events)
            if event is not None:
                taken.append(event)
    return taken


async def test_a_follower_receives_what_was_already_there_and_what_arrives(
    redis: RedisConnection, generation_id: str
) -> None:
    """One reader, live: a client following an answer from the start gets every event,
    those written before it joined and those written after, in order."""
    stream = GenerationStream(redis)
    hub = StreamHub(redis, block_ms=50)
    await stream.publish(generation_id, streaming.delta("an"))
    events = hub.follow(GenerationStream.key(generation_id), after=None)
    try:
        first = await _take(events, 1)
        await stream.publish(generation_id, streaming.delta("swer"))
        await stream.publish(generation_id, streaming.done(message_id="m"))
        rest = await _take(events, 2)
    finally:
        await events.aclose()
        await hub.close()

    assert [event.kind for event in first + rest] == [
        EventKind.DELTA,
        EventKind.DELTA,
        EventKind.DONE,
    ]
    assert [event.data.get("text") for event in first + rest][:2] == ["an", "swer"]


async def test_one_who_joins_while_a_read_waits_misses_nothing_written_before(
    redis: RedisConnection, generation_id: str
) -> None:
    """The read in flight began where the first follower stood. What it brings is not the next
    thing for one who has read nothing: a resumed answer would begin in its middle."""
    stream = GenerationStream(redis)
    hub = StreamHub(redis, block_ms=2000)
    key = GenerationStream.key(generation_id)
    await stream.publish(generation_id, streaming.delta("an"))
    first, second = hub.follow(key, after=None), hub.follow(key, after=None)
    try:
        await _take(first, 1)
        await asyncio.sleep(0.2)
        joining = asyncio.create_task(_take(second, 3))
        await asyncio.sleep(0.2)
        await stream.publish(generation_id, streaming.delta("swer"))
        await stream.publish(generation_id, streaming.done(message_id="m"))
        [next_for_first] = await _take(first, 1)
        found = await joining
    finally:
        await first.aclose()
        await second.aclose()
        await hub.close()

    assert next_for_first.data["text"] == "swer"
    assert [event.data.get("text") for event in found] == ["an", "swer", None]


async def test_two_followers_of_one_stream_each_keep_their_own_place(
    redis: RedisConnection, generation_id: str
) -> None:
    """One follows from the start, one reattaches after the first event: each receives
    exactly what it has not seen — no duplicate, no gap — over the one shared read."""
    stream = GenerationStream(redis)
    hub = StreamHub(redis, block_ms=50)
    seen = await stream.publish(generation_id, streaming.delta("one"))
    await stream.publish(generation_id, streaming.delta("two"))
    fresh = hub.follow(GenerationStream.key(generation_id), after=None)
    resumed = hub.follow(GenerationStream.key(generation_id), after=seen.id)
    try:
        from_start = await _take(fresh, 2)
        from_cursor = await _take(resumed, 1)
        await stream.publish(generation_id, streaming.delta("three"))
        from_start += await _take(fresh, 1)
        from_cursor += await _take(resumed, 1)
    finally:
        await fresh.aclose()
        await resumed.aclose()
        await hub.close()

    assert [event.data["text"] for event in from_start] == ["one", "two", "three"]
    assert [event.data["text"] for event in from_cursor] == ["two", "three"]


async def test_a_stream_redis_refuses_to_read_ends_its_followers_and_no_one_elses(
    redis: RedisConnection,
) -> None:
    """BLK-2: the read is shared, so a key Redis refuses (here, one holding a string, so `XREAD`
    answers `WRONGTYPE` for the whole request) once stalled every stream in the process — the
    refusal was retried as an outage, forever. Now that key's followers are ended and the rest are
    served: before, during and after the refusal."""
    stream = GenerationStream(redis)
    hub = StreamHub(redis, block_ms=50)
    healthy, broken = f"test-{uuid.uuid4().hex}", f"test-{uuid.uuid4().hex}"
    await redis.client.set(GenerationStream.key(broken), "not a stream", ex=60)
    await stream.publish(healthy, streaming.delta("before"))
    watching = hub.follow(GenerationStream.key(healthy), after=None)
    try:
        [before] = await _take(watching, 1)
        doomed = hub.follow(GenerationStream.key(broken), after=None)
        ended: list[Event] = []
        with pytest.raises(UnreadableStreamError):
            async with asyncio.timeout(10):
                ended = [event async for event in doomed if event is not None]
        await stream.publish(healthy, streaming.delta("after"))
        [after] = await _take(watching, 1)
        # A fresh follower after the eviction starts the reader's read cleanly too.
        late = hub.follow(GenerationStream.key(healthy), after=None)
        try:
            replay = await _take(late, 2)
        finally:
            await late.aclose()
    finally:
        await watching.aclose()
        await hub.close()
        await redis.client.delete(GenerationStream.key(broken))

    assert ended == [], "the unreadable stream's follower is ended, with nothing delivered"
    assert [before.data["text"], after.data["text"]] == ["before", "after"]
    assert [event.data["text"] for event in replay] == ["before", "after"]


async def test_a_refusal_every_key_shares_is_waited_out_and_ends_no_one(
    redis: RedisConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal that is not about one key — `NOPERM` after an access-control change, say —
    refuses every key's read alike. Ending each key's followers for it would end every stream
    in the process at once; it is waited out like an outage, and the stream goes on."""
    stream = GenerationStream(redis)
    hub = StreamHub(redis, block_ms=50)
    key = f"test-{uuid.uuid4().hex}"
    real = redis.client.xread
    refusals = 3

    async def refusing(*args: object, **kwargs: object) -> object:
        nonlocal refusals
        if refusals > 0:
            refusals -= 1
            raise NoPermissionError("this user has no permissions to run the 'xread' command")
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(redis.client, "xread", refusing)
    await stream.publish(key, streaming.delta("still here"))
    events = hub.follow(GenerationStream.key(key), after=None)
    try:
        [received] = await _take(events, 1)
    finally:
        await events.aclose()
        await hub.close()

    assert refusals == 0
    assert received.data["text"] == "still here"


async def test_a_refusal_only_one_key_meets_ends_that_keys_followers_alone(
    redis: RedisConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `NOPERM` from an access rule that covers some keys and not one is that key's own, though
    it is not `WRONGTYPE`: another key reads while it is refused. Waiting it out would stall
    every stream for as long as the rule stands."""
    stream = GenerationStream(redis)
    hub = StreamHub(redis, block_ms=50)
    healthy, denied = f"test-{uuid.uuid4().hex}", f"test-{uuid.uuid4().hex}"
    denied_key = GenerationStream.key(denied)
    real = redis.client.xread

    async def guarded(streams: dict[str, str], *args: object, **kwargs: object) -> object:
        if any(denied_key in str(key) for key in streams):
            raise NoPermissionError("No permissions to access a key")
        return await real(streams, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(redis.client, "xread", guarded)
    await stream.publish(healthy, streaming.delta("before"))
    watching = hub.follow(GenerationStream.key(healthy), after=None)
    try:
        [before] = await _take(watching, 1)
        doomed = hub.follow(denied_key, after=None)
        with pytest.raises(UnreadableStreamError):
            async with asyncio.timeout(10):
                async for _ in doomed:
                    pass
        await stream.publish(healthy, streaming.delta("after"))
        [after] = await _take(watching, 1)
    finally:
        await watching.aclose()
        await hub.close()

    assert [before.data["text"], after.data["text"]] == ["before", "after"]


async def test_a_follower_on_another_stream_is_unaffected(redis: RedisConnection) -> None:
    stream = GenerationStream(redis)
    hub = StreamHub(redis, block_ms=50)
    mine, theirs = f"test-{uuid.uuid4().hex}", f"test-{uuid.uuid4().hex}"
    events = hub.follow(GenerationStream.key(mine), after=None)
    try:
        await stream.publish(theirs, streaming.delta("not mine"))
        await stream.publish(mine, streaming.delta("mine"))
        [received] = await _take(events, 1)
    finally:
        await events.aclose()
        await hub.close()

    assert received.data["text"] == "mine"


async def test_a_quiet_stream_is_kept_alive_rather_than_left_silent(
    redis: RedisConnection, generation_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued submission may wait minutes; a proxy that sees nothing for that long
    closes the connection. The follower is handed `None` so its caller can say so."""
    monkeypatch.setattr(streaming, "KEEP_ALIVE_SECONDS", 0.05)
    hub = StreamHub(redis, block_ms=50)
    events = hub.follow(GenerationStream.key(generation_id), after=None)
    try:
        async with asyncio.timeout(10):
            quiet = await anext(events)
    finally:
        await events.aclose()
        await hub.close()

    assert quiet is None
    assert streaming.KEEP_ALIVE.startswith(":") and streaming.KEEP_ALIVE.endswith("\n\n")


async def test_a_threads_activity_is_followed_from_its_latest_entry(
    redis: RedisConnection,
) -> None:
    """What a queued submission waits on: only what happens next, read from the id that
    was latest before it looked — so a change landing in between is never missed."""
    activity = ThreadActivity(redis)
    hub = StreamHub(redis, block_ms=50)
    thread_id = f"test-{uuid.uuid4().hex}"
    assert await activity.latest(thread_id) is None
    await activity.publish(thread_id, streaming.turns({"running": None, "queue": []}))
    latest = await activity.latest(thread_id)
    events = hub.follow(ThreadActivity.key(thread_id), after=latest)
    try:
        await activity.publish(thread_id, streaming.turns({"running": "next", "queue": []}))
        [received] = await _take(events, 1)
    finally:
        await events.aclose()
        await hub.close()

    assert received.kind is EventKind.TURNS
    assert received.data["running"] == "next"


async def test_a_threads_activity_starts_from_now_while_redis_is_away() -> None:
    """Its page is served from the database meanwhile, and whatever is recorded once Redis is
    back follows this moment."""
    settings = load_settings(Environment.TEST).model_copy(
        update={"redis_url": "redis://127.0.0.1:1/0"}
    )
    before = datetime.now(UTC)

    latest = await ThreadActivity(RedisConnection(settings)).latest("thread")

    assert latest is not None and streaming.resume_cursor(latest) == latest
    moment = datetime.fromtimestamp(streaming.position(latest)[0] / 1000, UTC)
    assert abs(moment - before) < timedelta(seconds=30)


def test_the_turn_events_carry_what_a_client_needs_and_nothing_numeric_about_capacity() -> None:
    """`waiting` is a place in the thread's own queue, which the student can see is a
    queue of their group's messages — never §20.3's capacity queue, whose position is
    never exposed."""
    assert streaming.waiting(position=2).data == {"position": 2}
    assert streaming.stopped(message_id="m", by="u").data == {"message_id": "m", "by": "u"}
    assert streaming.withdrawn(code="access_ended").data == {"code": "access_ended"}
    assert streaming.queued().data == {}
    assert {EventKind.DONE, EventKind.ERROR, EventKind.STOPPED, EventKind.WITHDRAWN} == set(
        streaming.TERMINAL
    )


# ------------------------------------------ fewer, larger writes (capacity, REPORT §4.2) ---


def test_merging_joins_only_adjacent_text_of_one_kind() -> None:
    events = [
        streaming.reasoning("first "),
        streaming.reasoning("I think"),
        streaming.delta("Mitosis "),
        streaming.delta("is"),
        streaming.usage(input_tokens=1, cached_input_tokens=0, output_tokens=2),
        streaming.delta(" two cells"),
    ]

    joined = streaming.merged(events)

    assert [event.kind for event in joined] == [
        EventKind.REASONING,
        EventKind.DELTA,
        EventKind.USAGE,
        EventKind.DELTA,
    ]
    assert [event.data.get("text") for event in joined] == [
        "first I think",
        "Mitosis is",
        None,
        " two cells",
    ]


def test_merging_nothing_is_nothing() -> None:
    assert streaming.merged([]) == []


async def test_a_batch_is_written_in_order_and_replays_identically(
    redis: RedisConnection, generation_id: str
) -> None:
    stream = GenerationStream(redis)
    published = await stream.publish_many(
        generation_id,
        [streaming.reasoning("hm"), streaming.delta("an"), streaming.delta("swer")],
    )

    replayed = await recorded(stream, generation_id)

    assert [event.id for event in published] == [event.id for event in replayed]
    assert [(event.kind, event.data) for event in replayed] == [
        (EventKind.REASONING, {"text": "hm"}),
        (EventKind.DELTA, {"text": "an"}),
        (EventKind.DELTA, {"text": "swer"}),
    ]
    assert await stream.publish_many(generation_id, []) == []
