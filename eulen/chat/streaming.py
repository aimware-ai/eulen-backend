"""SSE, the Redis Stream mirror, and reattachment by `Last-Event-ID` (§7.5, §32.27).

**Every emitted chunk is also appended to a Redis Stream keyed by `generation_id`**, and a
client that dropped its connection reconnects with `Last-Event-ID` to resume exactly where
it stopped. Three independently sufficient reasons, from §7.5: a Deep Research run takes
minutes and a student will change tabs; a queued turn must report its state over a
connection that may outlive a proxy timeout; and agent tasks produce results with no
client attached at all.

**SSE for everything, never WebSocket** (§32.27). All of this is server→client. A
WebSocket layer would add a second connection lifecycle, a second auth path and a second
set of proxy considerations for a product with no bidirectional need.

**Redis is not the system of record here either** (§4.4). The stream is a buffer that
expires an hour after completion (§7.5); the assembled content is written to `messages`
when the generation finishes, and *that* is what a thread is read from. A client that
reattaches after the stream has expired is told the generation is complete and reads the
message — which is why `replay` distinguishes "nothing yet" from "gone".

**Event ids are the stream's own ids**, not a counter this module keeps. Redis assigns a
monotonic `id` per entry and `XRANGE` resumes exclusively after one, so resumption is the
datastore's guarantee rather than arithmetic that could double-count a chunk under a
reconnect that raced a write.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any, Final

from eulen.data.redis import KeyRole, RedisConnection, namespaced_key

logger = logging.getLogger(__name__)

STREAM_TTL: Final = timedelta(hours=1)
"""How long a generation's stream survives after its last chunk (§7.5).

An hour, exactly as §7.5 specifies. Long enough that a student who closed a laptop mid-
answer can reattach after lunch; short enough that Redis holds a buffer rather than a
transcript, which `messages` already is.
"""

NOTIFICATION_TTL: Final = timedelta(days=7)
"""How long an undelivered notification waits for its student (§4.4, §17.4).

A week, so a student who does not open Eulen over a weekend still sees what happened.
Longer than a generation's buffer because the two answer different questions: a chunk is
useful only while an answer is being read, while "your agent task finished" is useful
until it has been seen. Explicit because §4.4 admits no cached value without a TTL.
"""

FIELD: Final = "event"
"""The single stream field each entry carries, holding the serialized event."""


class EventKind(StrEnum):
    """What a generation's stream can say.

    Deliberately small. Each member is a distinct fact a client renders differently, and
    nothing here is a status a client would have to parse out of a payload.
    """

    QUEUED = "queued"
    """§20.3's genuine queued state — distinct from latency and from a usage block.

    **Carries no ETA and no queue position**, because neither is ever computed (§20.3).
    The payload is empty and that is the design: a status is never wrong when it never
    claims anything specific.
    """

    GROUNDING = "grounding"
    """Retrieval finished and the answer will be grounded in what it found (§10.12, §7.5).

    Emitted once, before generation, on a turn that retrieved something. It exists because
    §10.12's guarantee changes the shape of a grounded turn: a fabricated citation must
    never reach a student, so the answer is verified before any of it is released, and the
    student would otherwise watch an unexplained pause where an ungrounded turn starts
    typing immediately. The single sharpest complaint in this product category is a stop
    with no explanation (`EULEN_COMPETITIVE_LANDSCAPE.md`), and a silent wait is the same
    failure in a smaller size.

    **Carries a count and nothing else.** §26.3 forbids disclosing a retrieval tier, a silo
    identity or a tool name, and the count is none of those — it is the number of sources
    the citations beneath the answer will name, which the student is about to see anyway.
    """

    DELTA = "delta"
    """A fragment of the answer.

    On an ungrounded turn these arrive as the provider produces them. On a grounded one
    they arrive after §10.12's verification has passed, because a citation that is stripped
    and regenerated cannot be un-read — see `chat/turn.py`.
    """

    REASONING = "reasoning"
    """A fragment of the reasoning trace.

    A **separate channel** from `delta`, so a client renders a thinking view distinctly
    from the answer and nothing forces the two into one text stream.
    **[DECIDED — founder, 2026-08-26]** `EULEN_VOICE.md` §2.1 keeps Eulen from explaining
    how it works; showing the model's own thinking was decided to be a different thing
    from describing the architecture. The clause in `prompt.py` that forbids naming
    internals is what keeps the trace itself inside that line — it is an instruction, not
    a filter, so a trace is model-generated text like any other.
    """

    COURSE_CONTEXT_MISSING = "course_context_missing"
    """This turn was about a specific course, and Eulen does not know which (§10.2, §5.4).

    §10.2 names `is_course_specific` "the single fact that lets the client decide whether to
    resurface the onboarding nudge", and this is that fact reaching the client. Emitted at
    most once per turn, and **only when it is actionable**: the turn is course-specific
    *and* the account has no university or major on file. A student who filled their profile
    in has nothing to be nudged about, and a student asking a general question is not who the
    nudge is for — sending it to either would be the blocking onboarding §4.6.2 rules out,
    arriving as a suggestion.

    Carries an empty payload. What to say and whether to say it now is the client's
    (§5.4's nudge is never a block), and a field naming the missing profile keys would be
    Eulen deciding the copy from the wrong side of the API.
    """

    USAGE = "usage"
    """Token counts, emitted before completion (§9.3)."""

    RESEARCH_PROGRESS = "research_progress"
    """One Deep Research batch finished (§12.3, Phase 10).

    Carries `batches_completed` and the current confidence value — a number the
    architecture's own weights and threshold are stated in terms of, not internal
    mechanics of the kind §26.3 forbids disclosing. Published on the run's own stream,
    keyed by its id exactly as `generation_id` keys a chat turn's (§7.5's third
    reason for this mechanism to exist: "agent tasks produce results with no client
    attached at all", of which a Deep Research run is the first concrete case)."""

    NOTIFICATION = "notification"
    """One of §17.4's notifications, on the per-user channel (Phase 12).

    Carries the durable row's id, its category and its facts — never a rendered sentence.
    The authored bilingual copy is resolved from `users.preferred_language` where it is
    read (§22.1), and a stored sentence would freeze one language into a stream event that
    a client in the other language then has to ignore.

    **Published only on `NotificationStream`, never on a generation's own buffer.** A
    notification is a fact about the account rather than about one answer, and putting it
    on a generation's stream would deliver it exactly once, to whoever happened to be
    watching that turn.
    """

    DONE = "done"
    """The generation finished. Carries the assistant message id."""

    ERROR = "error"
    """The generation failed, with a typed code (§26.3) and never a provider's own text."""


@dataclass(frozen=True, slots=True)
class Event:
    """One thing that happened on a generation's stream."""

    kind: EventKind
    data: Mapping[str, Any]
    id: str | None = None
    """The Redis stream id this event was stored under, once it has been.

    `None` before the mirror assigns one. A client resumes from this value, so it is the
    datastore's id rather than anything this module invents.
    """

    def sse(self) -> str:
        """This event in SSE wire format.

        The `id:` line is what makes `Last-Event-ID` work at all — a client's browser
        returns the last id it saw, and `replay` resumes exclusively after it.
        """
        lines = [f"event: {self.kind.value}"]
        if self.id is not None:
            lines.append(f"id: {self.id}")
        lines.append(f"data: {json.dumps(dict(self.data), ensure_ascii=False)}")
        return "\n".join(lines) + "\n\n"


def _key(generation_id: str) -> str:
    return namespaced_key(KeyRole.GENERATION_STREAM, generation_id)


class GenerationStream:
    """One generation's chunk buffer, over the process's shared Redis connection.

    Holds no per-generation state; the key is derived from the id on every call, so two
    replicas writing and reading the same generation need no coordination beyond Redis
    itself.
    """

    def __init__(self, connection: RedisConnection) -> None:
        self._connection = connection

    async def publish(self, generation_id: str, event: Event) -> Event:
        """Append one event and return it carrying the id it was stored under.

        The mirror is written **before** the event reaches the client, so an event a
        client saw is always an event a reattachment can replay. The other order would
        leave a window in which a chunk was delivered and then lost.
        """
        payload = json.dumps(
            {"kind": event.kind.value, "data": dict(event.data)}, ensure_ascii=False
        )
        client = self._connection.client
        stored = await client.xadd(_key(generation_id), {FIELD: payload})
        await client.pexpire(_key(generation_id), int(STREAM_TTL.total_seconds() * 1000))
        return Event(kind=event.kind, data=event.data, id=str(stored))

    async def replay(self, generation_id: str, *, after: str | None) -> list[Event]:
        """Everything recorded since `after`, or everything where it is `None` (§7.5).

        Exclusive of `after`, which is what "resume exactly where it dropped" means: the
        last event the client acknowledged is the last one it has, and re-sending it would
        duplicate a chunk in the rendered answer.
        """
        start = f"({after}" if after else "-"
        entries = await self._connection.client.xrange(_key(generation_id), min=start)
        events: list[Event] = []
        for entry_id, fields in entries:
            raw = fields.get(FIELD)
            if raw is None:  # pragma: no cover — every entry is written with the field
                continue
            parsed = json.loads(raw)
            events.append(
                Event(
                    kind=EventKind(parsed["kind"]),
                    data=parsed["data"],
                    id=str(entry_id),
                )
            )
        return events

    async def exists(self, generation_id: str) -> bool:
        """Whether the buffer is still there.

        Distinguishes "this generation has produced nothing yet" from "its stream expired
        an hour after it finished" — two states a reattaching client must be told apart,
        because the first is worth waiting on and the second means read the message.
        """
        return bool(await self._connection.client.exists(_key(generation_id)))


class NotificationStream:
    """§7.5's single authenticated `GET /v1/events` channel, per user.

    **One SSE stream carries every asynchronous notification** — agent-task results,
    Council progress, recap ready, usage-window warnings (§7.5, §17.4). A WebSocket layer
    would add a second connection lifecycle, a second auth path and a second set of proxy
    considerations for a product whose realtime needs are entirely server→client (§32.27).

    The same Redis Stream mechanism as a generation's buffer, keyed by user rather than by
    generation, so reattachment works identically: a client reconnects with
    `Last-Event-ID` and receives exactly what it missed.

    **Phase 6 ships the channel; the notifications themselves arrive with the phases that
    produce them.** §17.4's catalogue is Phase 12's, and every one of its senders publishes
    here rather than opening a stream of its own — which is the reason this exists now
    rather than alongside the first notification.
    """

    def __init__(self, connection: RedisConnection) -> None:
        self._connection = connection

    @staticmethod
    def _key(user_id: str) -> str:
        return namespaced_key(KeyRole.GENERATION_STREAM, "events", user_id)

    async def publish(self, user_id: str, event: Event) -> Event:
        """Queue one notification for a student."""
        payload = json.dumps(
            {"kind": event.kind.value, "data": dict(event.data)}, ensure_ascii=False
        )
        client = self._connection.client
        stored = await client.xadd(self._key(user_id), {FIELD: payload})
        await client.pexpire(self._key(user_id), int(NOTIFICATION_TTL.total_seconds() * 1000))
        return Event(kind=event.kind, data=event.data, id=str(stored))

    async def since(self, user_id: str, *, after: str | None) -> list[Event]:
        """Everything queued since `after`, exclusive."""
        start = f"({after}" if after else "-"
        entries = await self._connection.client.xrange(self._key(user_id), min=start)
        return [
            Event(
                kind=EventKind(json.loads(fields[FIELD])["kind"]),
                data=json.loads(fields[FIELD])["data"],
                id=str(entry_id),
            )
            for entry_id, fields in entries
            if FIELD in fields
        ]


async def render(events: AsyncIterator[Event]) -> AsyncIterator[str]:
    """Turn a stream of events into SSE frames."""
    async for event in events:
        yield event.sse()


def queued() -> Event:
    """§20.3's event: a status, with nothing numeric in it anywhere."""
    return Event(kind=EventKind.QUEUED, data={})


def delta(text: str) -> Event:
    return Event(kind=EventKind.DELTA, data={"text": text})


def course_context_missing() -> Event:
    """§10.2's onboarding-nudge signal. See `EventKind.COURSE_CONTEXT_MISSING`."""
    return Event(kind=EventKind.COURSE_CONTEXT_MISSING, data={})


def grounding(*, passage_count: int) -> Event:
    """Retrieval found material and the answer is being written against it (§10.12).

    A count, never a source. See `EventKind.GROUNDING`.
    """
    return Event(kind=EventKind.GROUNDING, data={"passage_count": passage_count})


def reasoning(text: str) -> Event:
    return Event(kind=EventKind.REASONING, data={"text": text})


def usage(*, input_tokens: int, cached_input_tokens: int, output_tokens: int) -> Event:
    return Event(
        kind=EventKind.USAGE,
        data={
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_input_tokens,
            "output_tokens": output_tokens,
        },
    )


def research_progress(*, batches_completed: int, confidence: float) -> Event:
    """One Deep Research batch's own progress (§12.3, Phase 10)."""
    return Event(
        kind=EventKind.RESEARCH_PROGRESS,
        data={"batches_completed": batches_completed, "confidence": confidence},
    )


def notification_event(*, notification_id: str, category: str, payload: Mapping[str, Any]) -> Event:
    """§17.4's in-app delivery of one durable notification (Phase 12).

    Named with a suffix because `notification` alone would collide with the module's own
    vocabulary at every call site — `NotificationStream.publish(user, notification(...))`
    reads as though the stream were being handed itself.
    """
    return Event(
        kind=EventKind.NOTIFICATION,
        data={"id": notification_id, "category": category, "payload": dict(payload)},
    )


def done(*, message_id: str) -> Event:
    return Event(kind=EventKind.DONE, data={"message_id": message_id})


def error(code: str) -> Event:
    """A typed failure (§26.3).

    The code only. The authored, bilingual copy a student reads is resolved by the error
    layer from `users.preferred_language` (§22.1), and a provider's own message is exactly
    what §21.1 keeps out of anything durable.
    """
    return Event(kind=EventKind.ERROR, data={"code": code})
