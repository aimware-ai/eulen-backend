"""§7.5's reattachable generation stream, against a real Redis (§29.3, §32.27).

The plan's named verification: **a dropped SSE connection resumes without duplicate or
lost chunks.** That is one property with two halves, and both are asserted below — nothing
the client already saw is re-sent, and nothing it missed is skipped.

Real Redis rather than a fake, for the reason the credit buckets are tested that way: the
resumption guarantee is the datastore's (`XRANGE` is exclusive after an id), and a fake
that reimplemented it would be testing the fake.
"""

from __future__ import annotations

import uuid

import pytest

from eulen.chat import streaming
from eulen.chat.streaming import EventKind, GenerationStream, NotificationStream
from eulen.data.redis import RedisConnection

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

    replayed = await stream.replay(generation_id, after=None)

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
    for text in ("one ", "two ", "three "):
        await stream.publish(generation_id, streaming.delta(text))

    seen = await stream.replay(generation_id, after=None)
    last_seen = seen[-1].id

    for text in ("four ", "five"):
        await stream.publish(generation_id, streaming.delta(text))

    resumed = await stream.replay(generation_id, after=last_seen)

    assert [event.data["text"] for event in resumed] == ["four ", "five"]
    assert (
        "".join([event.data["text"] for event in seen] + [event.data["text"] for event in resumed])
        == "one two three four five"
    )


async def test_reattaching_without_a_cursor_replays_the_whole_answer(
    redis: RedisConnection, generation_id: str
) -> None:
    """A client that never saw anything gets everything — a fresh tab mid-generation."""
    stream = GenerationStream(redis)
    for text in ("a", "b", "c"):
        await stream.publish(generation_id, streaming.delta(text))

    assert len(await stream.replay(generation_id, after=None)) == 3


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

    kinds = [event.kind for event in await stream.replay(generation_id, after=None)]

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

    replayed = await stream.replay(generation_id, after=None)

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

    assert len(await stream.since(student, after=None)) == 1
    assert await stream.since(other, after=None) == []


async def test_a_notification_client_resumes_from_where_it_dropped(
    redis: RedisConnection,
) -> None:
    stream = NotificationStream(redis)
    student = f"test-{uuid.uuid4().hex}"

    first = await stream.publish(student, streaming.done(message_id="one"))
    await stream.publish(student, streaming.done(message_id="two"))

    resumed = await stream.since(student, after=first.id)

    assert [event.data["message_id"] for event in resumed] == ["two"]
