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
message — which is why `exists` tells "nothing yet" from "gone".

**Event ids are the stream's own ids**, not a counter this module keeps. Redis assigns a
monotonic `id` per entry and `XREAD` reads exclusively after one, so resumption is the
datastore's guarantee rather than arithmetic that could double-count a chunk under a
reconnect that raced a write.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final

from fastapi.responses import StreamingResponse
from redis.exceptions import ResponseError

from eulen.data.redis import BROKER_UNAVAILABLE, KeyRole, RedisConnection, namespaced_key
from eulen.services.diagrams import InlineDiagram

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

    ATTACHMENTS_PENDING = "attachments_pending"
    """The turn is waiting for files it carries to finish being read (§7.7).

    Emitted once, before anything else, on a turn whose message carries a file that has not
    finished ingestion. It exists for the reason `GROUNDING` does: §7.7 says such a turn waits on
    the file with a visible state and never silently answers without it, and a silent wait is the
    unexplained pause the competitive research found to be the sharpest complaint in this
    category. **Carries a count and nothing else** — never a filename, an engine or a stage.
    """

    DELTA = "delta"
    """A fragment of the answer.

    On an ungrounded turn these arrive as the provider produces them. On a grounded one
    they arrive after §10.12's verification has passed, because a citation that is stripped
    and regenerated cannot be un-read — see `chat/turn.py`. They may stop before the answer
    does (`AnswerStream`): on `done`, the message it names is the answer.

    A Deep Research report arrives the same way on its run's stream, and later still: after the
    citation check and after the transaction that delivered it, immediately before the run's
    `done`, so no fragment is ever of a report a Cancel then withheld. Joined, the fragments are
    exactly the delivered message's `content` — but the stream is a courtesy: on `done`, the
    message it names is the report, and the fragments before it may be missing or partial.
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

    DEEP_RESEARCH_SUGGESTED = "deep_research_suggested"
    """This turn reads as one that would benefit from a Deep Research pass, and the account's
    tier can act on it (§12.2, `EULEN_UX_BLUEPRINT.md` §6.3).

    The **auto-suggested** of §12.2's two doors: the router's second threshold crossed, and
    Eulen surfaces the choice rather than spending the tier-gated quota silently. Emitted at
    most once per turn, and **only when it is actionable** — the account can actually run a
    Deep Research pass (the score is asked for only where it can, `knowledge.routing`), so an
    Idle turn never carries it.

    Carries an empty payload. What to say, and whether to say it now, is the client's: the
    prompt names the cost and the two choices (§6.3), and pressing it still goes through the
    same endpoint requiring `confirmed`. A field carrying the raw score would be Eulen exposing
    a classifier's internal number on a surface the student reads.
    """

    SKILLS = "skills"
    """The skills this answer follows, by identifier (§15.6) — the student's and any Eulen picked.

    Emitted once, before generation, on a turn that follows at least one skill, so a student who
    asked for nothing in particular sees why their answer arrives with APA references before it
    does — on a grounded turn, before a verified answer is released at all. Carries
    `skills` and nothing else: identifiers a client names from `GET /v1/skills`, never a skill's
    instruction and never whether the model or the student chose it. The answer's own message
    carries the same list (`MessageResponse.skills`) once it is stored.
    """

    USAGE = "usage"
    """Token counts, emitted before completion (§9.3)."""

    BUDGET = "budget"
    """What the student has left, in both windows of both pools, once this generation has
    settled (§18.8).

    §18.8's first obligation: remaining budget is returned on every generation response, so
    the composer can surface a lighter signal once a window is mostly spent rather than at the
    wall. Emitted once, immediately before the stream's terminal event, whichever that is, and
    after the turn settled — so it already counts what this answer cost. Carries exactly what
    `GET /v1/usage` returns (`accounts.capabilities.usage_snapshot`), and never a price.

    **The asker's own account.** In a shared thread only the turn's author is sent it
    (`conductor.follow_generation`): the group watching a member's answer arrive reads the
    answer, not how much that member has left to spend."""

    RESEARCH_PROGRESS = "research_progress"
    """One Deep Research batch finished (§12.3, Phase 10).

    Carries `batches_completed` and the current confidence value — a number the
    architecture's own weights and threshold are stated in terms of, not internal
    mechanics of the kind §26.3 forbids disclosing. Published on the run's own stream,
    keyed by its id exactly as `generation_id` keys a chat turn's (§7.5's third
    reason for this mechanism to exist: "agent tasks produce results with no client
    attached at all", of which a Deep Research run is the first concrete case), and on
    the thread's activity stream, which is how a study group watching a shared thread sees a
    member's run (`GET /v1/threads/{id}/activity`).

    **Its shape only grows.** The run's own stream also carries the run's activity trail
    (`RESEARCH_TRAIL`) and, once the report is delivered, the report itself as `delta`s; this
    event is unchanged by either."""

    RESEARCH_TRAIL = "research_trail"
    """One step of a Deep Research run's activity trail (`eulen/agent/trail.py`): exactly the item
    `GET /v1/deep-research/{id}/trail` returns, `seq` and all.

    **Published on the run's own stream only**, never on the thread's activity stream: a run's
    steps arrive several a minute from tasks running at once, and the activity stream is what
    every participant of a shared thread follows for a run's progress, which `RESEARCH_PROGRESS`
    already gives them once a round. Reading and following a run stay its student's alone.

    **Student-facing by construction.** The sub-questions the run set, the queries it searched
    for, the titles of the sources it read, a sentence the run wrote for the student as each part
    of the work ended, and when it began writing — never a prompt, a model's reasoning, a model or
    provider, a tool's name, a budget, a score or an internal identifier (§26.3). A client must
    ignore a `kind` it does not know: the kinds may grow.

    **Positions are contiguous across steps and resets.** A client applies only the event at the
    position after the highest it holds, ignores any at or below it — a late copy from an executor
    that has since lost the run is one — and reads the trail again on a jump, which is a step the
    stream never carried, and once more when the run ends (`trail.DeepResearchTrailResponse`)."""

    RESEARCH_TRAIL_RESET = "research_trail_reset"
    """A resumed Deep Research run is redoing work it had not finished (`eulen/agent/trail.py`):
    drop every trail item held whose `seq` is greater than `after_seq`. Carries its own `seq`, in
    the trail's order, so a client that took a snapshot at a later position ignores it like any
    other step it already has. On the run's own stream only, like `RESEARCH_TRAIL`."""

    COUNCIL_TRAIL = "council_trail"
    """One step of a Council session's activity trail (`eulen/agent/council_trail.py`): exactly
    the item `GET /v1/council/sessions/{id}/trail` returns, `seq` and all.

    **Published on the session's own stream only**, as `RESEARCH_TRAIL` is on a run's: reading
    and following a session are its student's alone, and the rest of a shared thread sees the
    session on the thread's activity stream (`COUNCIL_PROGRESS`).

    **Student-facing by construction.** The perspectives convened, by their stable labels; each
    perspective's take and its review of the others as they are kept, each with one plain
    sentence where one could be shown; and when the answer began to be written — never a prompt,
    a role instruction, a model's reasoning, a model or provider, or an internal identifier
    (§26.3). A client must ignore a `kind` it does not know: the kinds may grow.

    **Positions are contiguous**, and the rule a client follows is `RESEARCH_TRAIL`'s: apply only
    the event at the position after the highest it holds, ignore any at or below it, and read the
    trail again on a jump and once more when the session ends. A step is written in the
    transaction that keeps the work it reports, so a resumed session never redoes a step and the
    trail has nothing to reset."""

    COUNCIL_PROGRESS = "council_progress"
    """A Council session in a thread was started or ended (§13.2): on the thread's activity
    stream, so every participant of a shared thread learns that a deliberation is under way and,
    when it ends, that its answer is in the thread.

    Carries `session_id`, `status` — `queued` or `running` when started, then `completed` (with
    the answer's `message_id`), `cancelled` or `failed` — and nothing about the deliberation
    itself, which stays its student's (`COUNCIL_TRAIL`)."""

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

    ACCEPTED = "accepted"
    """A submission was recorded (§7.9). Carries the request as `GET` would describe it.

    Always the first event of a submission's stream, whether the turn starts at once or
    waits: a client learns the request's id — which is what withdrawing or editing a queued
    message needs — before anything else happens.

    Sent once more, before any of the turn's own events, where the first found the submission
    still waiting and its turn has now started: the request as it then stands, so a client learns
    `generation_id`, `question_message_id` and `answer_message_id` without asking."""

    WAITING = "waiting"
    """The submission is queued behind the thread's running turn (§7.9), at `position`.

    **A thread's own queue, never §20.3's capacity queue.** The position is this thread's
    order of pending messages, which every participant can see; nothing here says how busy
    the service is, and no ETA is computed, exactly as `QUEUED` promises."""

    STOPPED = "stopped"
    """The generation was interrupted — stopped, or steered (§7.9). Terminal, like `DONE`.

    Carries the assistant message id, which holds what was already produced, and who
    interrupted it. What the student is charged is the work actually performed (§18.5)."""

    WITHDRAWN = "withdrawn"
    """The submission was pulled back before it started, and was never charged. Terminal.
    Carries the typed reason: by its author, by moderation, or access ended."""

    TURNS = "turns"
    """The thread's activity changed (§7.9): a snapshot of its running turn and its queue.

    Published on the thread's own activity stream, never on a generation's. A snapshot
    rather than a delta, so a client that missed one needs only the next."""

    FOLLOW_UPS = "follow_ups"
    """An answer's follow-up questions were written (§7.11): `message_id`, and `questions`, the
    same list `GET /v1/threads/{id}` now returns on that message.

    Published on the thread's activity stream, never on a generation's: the questions are
    written after the answer's `done`, by a job of their own, so the answer is never held back
    for them. Sent only when there is at least one; an answer with none sends nothing. A client
    that missed it reads the questions with the thread."""

    DIAGRAMS = "diagrams"
    """Which of the answer's diagram blocks may be drawn (§16.4.1).

    Emitted once, after the answer is complete and persisted and before `done` or
    `stopped`, and only when the answer has a block fenced as a diagram. Carries the
    message's own `diagrams` list — the same entries `GET /v1/threads/{id}` returns — so a
    client that watched the answer stream and one that reads it later show the same pictures
    (`POST /v1/diagrams/preview`). Until it arrives a client shows a diagram block as the code
    it is: the text has streamed, but a specification is judged only whole, and one that fails
    is never drawn."""

    PRESENCE = "presence"
    """One person's presence changed (§16.6): `user_id`, `state` (`online`, `away`, `busy` or
    `offline`) and a `version` that only grows, so a client keeps the highest it has seen whatever
    order changes arrive in. The person's own sessions are also sent their `mode`.

    Published only on a viewer's presence inbox (`agent.presence`), to the person and to the
    people they share a study group with, and never on any other stream."""

    PRESENCE_SNAPSHOT = "presence_snapshot"
    """Everyone a viewer may see, as last shown, and the viewer's own `mode` (§16.6): the first
    event of a presence stream that is not resuming. It carries the inbox position it is current
    as of, so a client that reconnects with it receives only what came after."""

    PICTURE = "picture"
    """A person's picture is no longer the one a viewer holds (§16.6): `user_id`, and `picture`,
    the one now shown (`{"id"}`) or null for initials. Sent on the presence stream of the person
    and of everyone who shares a study group with them, when an operator removes it; a client drops
    what it kept of the old one and reads the person again."""

    PRESENCE_REFRESH = "presence_refresh"
    """Internal to a viewer's presence inbox, never sent to a client (§16.6): who the viewer may
    see has changed, so each of their streams answers it with a fresh `presence_snapshot`, carrying
    this marker's position."""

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
        returns the last id it saw, and `StreamHub.follow` resumes exclusively after it.
        """
        lines = [f"event: {self.kind.value}"]
        if self.id is not None:
            lines.append(f"id: {self.id}")
        lines.append(f"data: {json.dumps(dict(self.data), ensure_ascii=False)}")
        return "\n".join(lines) + "\n\n"


TERMINAL: Final[frozenset[EventKind]] = frozenset(
    {EventKind.DONE, EventKind.ERROR, EventKind.STOPPED, EventKind.WITHDRAWN}
)
"""The events after which a generation's or a submission's stream says nothing more."""

KEEP_ALIVE: Final = ": keep-alive\n\n"
"""An SSE comment, sent while nothing has happened for `KEEP_ALIVE_SECONDS`.

A queued submission can wait minutes for the turn ahead of it, and a proxy that sees no
bytes for that long closes the connection. A comment is ignored by every SSE client and
resets every idle timer between them."""

KEEP_ALIVE_SECONDS: Final = 15.0


async def frames(events: AsyncGenerator[Event | None]) -> AsyncGenerator[str]:
    """`events` in SSE wire format, a silence (`None`) as a `KEEP_ALIVE`.

    What a follower yields is an event, so a surface with a wire format of its own (the Eulen Kit)
    follows the same work by the same code; this is the app's."""
    async with contextlib.aclosing(events):
        async for event in events:
            yield KEEP_ALIVE if event is None else event.sse()


class EventStreamResponse(StreamingResponse):
    """A server-sent event stream, as every streaming route answers.

    Each such route also names it as its `response_class`, which is what makes the API description
    call the answer `text/event-stream` rather than JSON. FastAPI's own `EventSourceResponse` does
    not serve there: naming it makes FastAPI iterate whatever the handler returns, and these
    handlers return a response, so that a refusal is still an HTTP status."""

    media_type = "text/event-stream"


SSE_HEADERS: Final[dict[str, str]] = {
    "Cache-Control": "no-cache",
    # Proxies that buffer an SSE response defeat the whole point of one, and this is the
    # header the common ones honour. A generation that arrived all at once at the end
    # would be indistinguishable from a very slow non-streaming request.
    "X-Accel-Buffering": "no",
}


def _key(generation_id: str) -> str:
    return namespaced_key(KeyRole.GENERATION_STREAM, generation_id)


def _activity_key(thread_id: str) -> str:
    return namespaced_key(KeyRole.GENERATION_STREAM, "thread", thread_id)


def _parse(entry_id: str, fields: Mapping[str, str]) -> Event | None:
    """A stored entry as its event, or `None` for a kind this process does not know: a newer
    release publishes to the same streams while a deployment replaces the older one."""
    raw = fields.get(FIELD)
    if raw is None:  # pragma: no cover — every entry is written with the field
        return None
    parsed = json.loads(raw)
    try:
        kind = EventKind(parsed["kind"])
    except ValueError:
        logger.warning("Stream event of an unknown kind passed over", exc_info=True)
        return None
    return Event(kind=kind, data=parsed["data"], id=str(entry_id))


class GenerationStream:
    """One generation's chunk buffer, over the process's shared Redis connection.

    Holds no per-generation state; the key is derived from the id on every call, so two
    replicas writing and reading the same generation need no coordination beyond Redis
    itself.
    """

    def __init__(self, connection: RedisConnection) -> None:
        self._connection = connection

    @staticmethod
    def key(generation_id: str) -> str:
        """The Redis key a generation's events live under — what `StreamHub` follows."""
        return _key(generation_id)

    async def publish(self, generation_id: str, event: Event) -> Event:
        """Append one event and return it carrying the id it was stored under.

        The mirror is written **before** the event reaches the client, so an event a
        client saw is always an event a reattachment can replay. The other order would
        leave a window in which a chunk was delivered and then lost.
        """
        [stored] = await self.publish_many(generation_id, (event,))
        return stored

    async def publish_many(self, generation_id: str, events: Sequence[Event]) -> list[Event]:
        """Append `events` in order, in one round trip, each returned with its stored id.

        Pipelined rather than awaited one command at a time: a streamed answer used to
        cost two sequential round trips per token, which was most of what kept the
        interactive workers on a full core under load (`eval/launch/capacity_sim/REPORT.md`
        §4.2). Not a transaction: a reader sees entries in the order they were appended,
        which is all the stream promises.
        """
        if not events:
            return []
        key = _key(generation_id)
        pipeline = self._connection.client.pipeline(transaction=False)
        for event in events:
            payload = json.dumps(
                {"kind": event.kind.value, "data": dict(event.data)}, ensure_ascii=False
            )
            pipeline.xadd(key, {FIELD: payload})
        pipeline.pexpire(key, int(STREAM_TTL.total_seconds() * 1000))
        results = await pipeline.execute()
        return [
            Event(kind=event.kind, data=event.data, id=str(stored))
            for event, stored in zip(events, results[: len(events)], strict=True)
        ]

    async def exists(self, generation_id: str) -> bool:
        """Whether the buffer is still there.

        Distinguishes "this generation has produced nothing yet" from "its stream expired
        an hour after it finished" — two states a reattaching client must be told apart,
        because the first is worth waiting on and the second means read the message.
        """
        return bool(await self._connection.client.exists(_key(generation_id)))


class AnswerStream:
    """One answer's events, offered to whoever is watching and never required.

    The answer is its message (§4.4), so Redis failing costs a watcher the live text and not
    the answer. After a first failure only what ends the stream is offered: a piece published
    past one that was lost would read as an answer nobody wrote, and a Redis that takes a
    command and says nothing would cost every piece `ANSWER_TIMEOUT`.
    """

    def __init__(self, stream: GenerationStream, generation_id: uuid.UUID) -> None:
        self._stream = stream
        self._generation_id = str(generation_id)
        self._lost = False

    async def publish(self, event: Event) -> Event:
        """Append one event and return it: with the id it was stored under, if it was."""
        [offered] = await self.publish_many((event,))
        return offered

    async def publish_many(self, events: Sequence[Event]) -> list[Event]:
        """Append `events` in one round trip (`GenerationStream.publish_many`)."""
        if self._lost and not any(event.kind in TERMINAL for event in events):
            return list(events)
        try:
            return await self._stream.publish_many(self._generation_id, events)
        except BROKER_UNAVAILABLE:
            logger.warning(
                "An answer could not be streamed; it is read from its message",
                exc_info=True,
                extra={"generation_id": self._generation_id},
            )
            self._lost = True
            return list(events)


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
    def key(user_id: str) -> str:
        """The Redis key a student's channel lives under — what `StreamHub` follows."""
        return namespaced_key(KeyRole.GENERATION_STREAM, "events", user_id)

    async def publish(self, user_id: str, event: Event) -> Event:
        """Queue one notification for a student."""
        payload = json.dumps(
            {"kind": event.kind.value, "data": dict(event.data)}, ensure_ascii=False
        )
        client = self._connection.client
        stored = await client.xadd(self.key(user_id), {FIELD: payload})
        await client.pexpire(self.key(user_id), int(NOTIFICATION_TTL.total_seconds() * 1000))
        return Event(kind=event.kind, data=event.data, id=str(stored))

    async def publish_notification(
        self,
        user_id: str,
        *,
        notification_id: str,
        category: str,
        payload: Mapping[str, Any],
    ) -> None:
        """§17.4's in-app delivery: fill `eulen.services.notifications.NotificationPublisher`.

        The deliverer lives beneath the blocks and cannot import this layer, so it names
        this method as a protocol and the composition root passes this object (D3(a)).
        The *event* is built here rather than in the tier, because what one of these
        carries is this module's shape to decide — the tier hands over facts and a durable
        row that already exists.
        """
        await self.publish(
            user_id,
            notification_event(notification_id=notification_id, category=category, payload=payload),
        )


class ThreadActivity:
    """One thread's activity — its running turn and its queue — for every reader (§7.9).

    The same Redis Stream mechanism as a generation's buffer, keyed by thread. What it
    carries is a `TURNS` snapshot after every change, so a participant watching a shared
    thread sees who is being answered and what is waiting without asking again, and a
    queued submission learns the moment its turn comes.
    """

    def __init__(self, connection: RedisConnection) -> None:
        self._connection = connection

    @staticmethod
    def key(thread_id: str) -> str:
        """The Redis key a thread's activity lives under — what `StreamHub` follows."""
        return _activity_key(thread_id)

    async def publish(self, thread_id: str, event: Event) -> Event:
        payload = json.dumps(
            {"kind": event.kind.value, "data": dict(event.data)}, ensure_ascii=False
        )
        client = self._connection.client
        stored = await client.xadd(_activity_key(thread_id), {FIELD: payload})
        await client.pexpire(_activity_key(thread_id), int(STREAM_TTL.total_seconds() * 1000))
        return Event(kind=event.kind, data=event.data, id=str(stored))

    async def latest(self, thread_id: str) -> str | None:
        """The id of the most recent entry, or `None` for a thread with no recent activity.

        What a follower interested only in what happens *next* starts after — read before
        the state it is about to wait on, so a change landing in between is never missed.

        While Redis is away nothing is recorded, so what comes next is what follows this
        moment, and `StreamHub` waits for it.
        """
        try:
            entries = await self._connection.client.xrevrange(_activity_key(thread_id), count=1)
        except BROKER_UNAVAILABLE:
            return f"{time.time_ns() // 1_000_000}-0"
        return str(entries[0][0]) if entries else None


def position(stream_id: str) -> tuple[int, int]:
    """Where an entry stands in its stream, for comparing two: ids do not sort as text."""
    milliseconds, _, sequence = stream_id.partition("-")
    return int(milliseconds), int(sequence or 0)


_STREAM_ID: Final = re.compile(r"([0-9]{1,20})-([0-9]{1,20})")
_STREAM_ID_PART_MAX: Final = 2**64 - 1
"""A Redis Stream id is two unsigned 64-bit integers; a larger part is refused by Redis."""


def resume_cursor(last_event_id: str | None) -> str | None:
    """A client's `Last-Event-ID` as a cursor `StreamHub.follow` can read from, or `None`.

    Every id this server sends is a Redis Stream id, `<milliseconds>-<sequence>`, so anything
    else — `undefined`, `abc`, `-1`, a part past 2^64-1 — is not a place this server ever
    left the client, and is ignored as if the header were absent: the client is given what an
    unresumed connection is given, as presence already treats an id it cannot vouch for. A 4xx
    instead would end the browser's automatic reconnection for good over a value it sent
    back unchanged. Returned in canonical form, so `007-01` and `7-1` are one cursor.
    """
    if last_event_id is None:
        return None
    match = _STREAM_ID.fullmatch(last_event_id)
    if match is None:
        return None
    milliseconds, sequence = int(match.group(1)), int(match.group(2))
    if milliseconds > _STREAM_ID_PART_MAX or sequence > _STREAM_ID_PART_MAX:
        return None
    return f"{milliseconds}-{sequence}"


@dataclass(slots=True, eq=False)
class _Follower:
    cursor: str
    inbox: asyncio.Queue[Event | None]
    """Events as they arrive, and `None` once the reader has evicted this follower."""


class StreamHub:
    """Every stream this process is following, read over one connection (§7.5, §7.9).

    **One reader per process, not one per watching client.** A client following an answer
    or a thread's activity holds an SSE connection for as long as it watches — for a
    queued submission, possibly minutes. A blocking read per client would hold a Redis
    connection per client for as long; this issues a single `XREAD` across every key any
    follower in this process is watching, and hands each entry to the followers that have
    not seen it. Redis load is a function of the process, not of how many people watch.

    **Each follower keeps its own cursor.** Two clients may follow one stream from
    different points — one fresh, one reattaching with a `Last-Event-ID` — so each key is
    read from its earliest cursor and a follower drops what it already has.

    A new follower joins the read within `block_ms`. The loop exits when nobody follows
    anything and restarts on the next `follow`, so an idle process holds nothing open.

    **One follower can never stall the rest.** The read is shared, so a cursor the read cannot
    use would stop every stream this process serves: `follow` refuses one that is not a
    stream id (`resume_cursor` is how a route turns a client's header into one), and when
    Redis refuses the read each key is read alone: a key refused for what it holds
    (`WRONGTYPE`), or refused while another key reads, has its followers ended
    (`UnreadableStreamError`) and everyone else's read goes on. A refusal every key shares
    (`NOPERM` after an access-control change, a replica without its primary) is waited out like
    an outage rather than ending every stream.
    """

    def __init__(self, connection: RedisConnection, *, block_ms: int = 250) -> None:
        self._connection = connection
        self._block_ms = block_ms
        self._followers: dict[str, set[_Follower]] = {}
        self._task: asyncio.Task[None] | None = None

    async def follow(self, key: str, *, after: str | None) -> AsyncGenerator[Event | None]:
        """Every event on `key` after `after` (all of them where it is `None`) as it
        arrives — and `None` after each `KEEP_ALIVE_SECONDS` of silence, so the caller can
        keep its connection alive. Runs until the caller stops iterating, or until the reader
        evicts it because Redis refused to read `key` (see the class).

        `after` must be a stream id in canonical form, as `resume_cursor` returns one: it joins
        a read every other follower in this process shares. Raises `UnreadableStreamError` once
        Redis has refused to read `key` for what it holds; `ended_when_unreadable` is how a route
        turns that into the end of its response."""
        if after is not None and resume_cursor(after) != after:
            raise ValueError(f"not a stream cursor: {after!r}")
        follower = _Follower(cursor=after or "0-0", inbox=asyncio.Queue())
        self._followers.setdefault(key, set()).add(follower)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._read())
        try:
            while True:
                try:
                    event = await asyncio.wait_for(follower.inbox.get(), timeout=KEEP_ALIVE_SECONDS)
                except TimeoutError:
                    yield None
                    continue
                if event is None:
                    raise UnreadableStreamError(key)
                yield event
        finally:
            watching = self._followers.get(key)
            if watching is not None:
                watching.discard(follower)
                if not watching:
                    del self._followers[key]

    async def close(self) -> None:
        """Stop reading. For the process's own shutdown."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _read(self) -> None:
        failures = 0
        while self._followers:
            streams = {
                key: min((follower.cursor for follower in followers), key=position)
                for key, followers in self._followers.items()
                if followers
            }
            try:
                result = await self._connection.client.xread(
                    streams,  # type: ignore[arg-type]
                    block=self._block_ms,
                    count=500,
                )
            except ResponseError:
                # Redis refused the read. Where the refusal is one key's, the same read would be
                # refused for ever, so that key's followers are ended; where every key is
                # refused alike, it is waited out.
                if await self._evict_unreadable(streams):
                    continue
                failures += 1
                logger.warning(
                    "Stream read refused for every stream; retrying",
                    exc_info=True,
                    extra={"stream_read_attempt": failures},
                )
                await asyncio.sleep(_backoff(failures))
                continue
            except BROKER_UNAVAILABLE:
                failures += 1
                logger.warning(
                    "Stream read failed; retrying",
                    exc_info=True,
                    extra={"stream_read_attempt": failures},
                )
                await asyncio.sleep(_backoff(failures))
                continue
            failures = 0
            for key, entries in result or ():
                # One who joined while this read waited may stand before where it began: what lies
                # between is theirs to be given first, by the next read.
                began = position(streams[str(key)])
                followers = [
                    follower
                    for follower in self._followers.get(str(key), ())
                    if position(follower.cursor) >= began
                ]
                for entry_id, fields in entries:
                    read_to = str(entry_id)
                    event = _parse(read_to, fields)
                    for follower in followers:
                        if position(read_to) > position(follower.cursor):
                            follower.cursor = read_to
                            if event is not None:
                                follower.inbox.put_nowait(event)

    async def _evict_unreadable(self, streams: Mapping[str, str]) -> bool:
        """Read each key of a refused read alone, and end the followers of every key whose
        refusal is its own; whether any were ended.

        A key's refusal is its own where it is `WRONGTYPE` (the key holds something other than
        a stream), or where another key reads while it is refused — a `NOPERM` from an access
        rule that covers some keys and not this one, say. Where every key is refused for another
        reason (an access-control change, a replica without its primary) nothing tells one key
        from another, and the caller waits it out like an outage; so too an outage mid-way.
        """
        refused: dict[str, ResponseError] = {}
        readable = 0
        for key, cursor in streams.items():
            try:
                await self._connection.client.xread({key: cursor}, count=1)
            except ResponseError as error:
                refused[key] = error
            except BROKER_UNAVAILABLE:
                return False
            else:
                readable += 1
        ending = [key for key, error in refused.items() if readable or _refuses_key(error)]
        for key in ending:
            followers = self._followers.pop(key, set())
            logger.warning(
                "Stream unreadable; its followers were ended",
                exc_info=refused[key],
                extra={"stream_followers_ended": len(followers)},
            )
            for follower in followers:
                follower.inbox.put_nowait(None)
        return bool(ending)


def _backoff(failures: int) -> float:
    """Seconds to wait after `failures` failed reads in a row: doubling from a tenth of a second
    to five, the exponent capped so a refusal that lasts all night never overflows a float."""
    return min(0.1 * (1 << min(failures, 6)), 5.0)


def _refuses_key(error: ResponseError) -> bool:
    """Whether Redis refused a read for what one key holds (`WRONGTYPE`), which reading that
    key will repeat for ever, rather than for a reason every key shares."""
    return str(error).startswith("WRONGTYPE")


class UnreadableStreamError(RuntimeError):
    """Redis refuses to read the stream a follower was following (`StreamHub`)."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__("the stream cannot be read")


UNREADABLE_RETRY: Final = "retry: 30000\n\n"
"""What a response following an unreadable stream ends with: SSE's own field for how long a
client waits before reconnecting, set to the thirty seconds Eulen's client never waits beyond.

A stream Redis cannot read is not the client's to mend, and an operator's fix makes it readable
again, so the client is not told to stop: it is told to come back slowly. Without this a
client that had heard anything on the connection reconnects within a second, for ever, and
each reconnection costs a refused read."""


async def while_admitted(
    frames: AsyncGenerator[str], admitted: Callable[[], Awaitable[bool]]
) -> AsyncGenerator[str]:
    """`frames`, ended once the reader's account may no longer be used (§5.8).

    A stream outlives the request that was let in, and an operator can shut the account out
    meanwhile. So that is asked again before a frame is sent, at most once in
    `KEEP_ALIVE_SECONDS`; a quiet stream sends one that often.
    """
    checked = time.monotonic()
    try:
        async for frame in frames:
            if time.monotonic() - checked >= KEEP_ALIVE_SECONDS:
                if not await admitted():
                    return
                checked = time.monotonic()
            yield frame
    finally:
        await frames.aclose()


async def ended_when_unreadable(frames: AsyncGenerator[str]) -> AsyncGenerator[str]:
    """`frames`, ended with `UNREADABLE_RETRY` where the stream they follow cannot be read.

    Every SSE response that follows a stream is built over this. `frames` is closed with it, so
    its own cleanup runs when the client goes, as it would unwrapped."""
    try:
        async for frame in frames:
            yield frame
    except UnreadableStreamError:
        logger.info("A followed stream cannot be read; its client was told to wait")
        yield UNREADABLE_RETRY
    finally:
        await frames.aclose()


def queued() -> Event:
    """§20.3's event: a status, with nothing numeric in it anywhere."""
    return Event(kind=EventKind.QUEUED, data={})


def delta(text: str) -> Event:
    return Event(kind=EventKind.DELTA, data={"text": text})


_TEXT_KINDS: Final = frozenset({EventKind.DELTA, EventKind.REASONING})


def merged(events: Sequence[Event]) -> list[Event]:
    """`events` with each run of adjacent same-kind text fragments joined into one.

    Only `delta` and `reasoning` are joined, and only with their immediate neighbour of the
    same kind, so the concatenated text of each channel and the order of everything else
    are exactly what they were. A client appends fragments as they arrive, which is why
    fewer, longer fragments render identically.
    """
    joined: list[Event] = []
    for event in events:
        previous = joined[-1] if joined else None
        if (
            previous is not None
            and event.kind in _TEXT_KINDS
            and previous.kind is event.kind
            and previous.id is None
        ):
            joined[-1] = Event(
                kind=event.kind, data={"text": str(previous.data["text"]) + str(event.data["text"])}
            )
        else:
            joined.append(event)
    return joined


def attachments_pending(count: int) -> Event:
    """The turn is waiting on `count` files still being read (`EventKind.ATTACHMENTS_PENDING`)."""
    return Event(kind=EventKind.ATTACHMENTS_PENDING, data={"count": count})


def deep_research_suggested() -> Event:
    """§12.2's auto-suggested door. See `EventKind.DEEP_RESEARCH_SUGGESTED`."""
    return Event(kind=EventKind.DEEP_RESEARCH_SUGGESTED, data={})


def skills(identifiers: Sequence[str]) -> Event:
    """The skills this answer follows (`EventKind.SKILLS`)."""
    return Event(kind=EventKind.SKILLS, data={"skills": list(identifiers)})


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


def budget(snapshot: Mapping[str, Any]) -> Event:
    """§18.8's remaining budget, as `GET /v1/usage` serialises it (`EventKind.BUDGET`)."""
    return Event(kind=EventKind.BUDGET, data=dict(snapshot))


def research_progress(
    *,
    batches_completed: int,
    confidence: float,
    run_id: str | None = None,
    status: str = "running",
    message_id: str | None = None,
) -> Event:
    """One Deep Research run's progress (§12.3, Phase 10).

    `run_id` names the run when the event travels on a channel that is not the run's own — the
    thread's activity stream, where every participant of a shared thread sees it — and `status`
    is `queued` or `running` when the run is started (the thread's stream only), `running`
    after each round, then `completed` (with the report's `message_id`), `cancelled` or
    `failed` once it has ended, so a watcher that only follows the thread learns of the run and
    its outcome too."""
    data: dict[str, Any] = {
        "batches_completed": batches_completed,
        "confidence": confidence,
        "status": status,
    }
    if run_id is not None:
        data["run_id"] = run_id
    if message_id is not None:
        data["message_id"] = message_id
    return Event(kind=EventKind.RESEARCH_PROGRESS, data=data)


def research_trail(item: Mapping[str, Any]) -> Event:
    """One step of a run's activity trail, as its read returns it (`EventKind.RESEARCH_TRAIL`)."""
    return Event(kind=EventKind.RESEARCH_TRAIL, data=dict(item))


def research_trail_reset(*, seq: int, after_seq: int) -> Event:
    """Drop the trail items after `after_seq` (`EventKind.RESEARCH_TRAIL_RESET`)."""
    return Event(kind=EventKind.RESEARCH_TRAIL_RESET, data={"seq": seq, "after_seq": after_seq})


def council_trail_event(item: Mapping[str, Any]) -> Event:
    """One step of a session's activity trail, as its read returns it
    (`EventKind.COUNCIL_TRAIL`)."""
    return Event(kind=EventKind.COUNCIL_TRAIL, data=dict(item))


def council_progress(*, session_id: str, status: str, message_id: str | None = None) -> Event:
    """A Council session started or ended, on its thread's activity stream
    (`EventKind.COUNCIL_PROGRESS`)."""
    data: dict[str, Any] = {"session_id": session_id, "status": status}
    if message_id is not None:
        data["message_id"] = message_id
    return Event(kind=EventKind.COUNCIL_PROGRESS, data=data)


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


def diagrams(entries: Sequence[InlineDiagram]) -> Event:
    """An answer's diagram blocks, judged (§16.4.1). See `EventKind.DIAGRAMS`."""
    return Event(
        kind=EventKind.DIAGRAMS,
        data={"diagrams": [entry.model_dump(mode="json") for entry in entries]},
    )


def done(*, message_id: str) -> Event:
    return Event(kind=EventKind.DONE, data={"message_id": message_id})


def error(code: str, details: Mapping[str, Any] | None = None) -> Event:
    """A typed failure (§26.3), with its machine-readable facts where it has any.

    The code, never copy. The authored, bilingual copy a student reads is resolved by the
    error layer from `users.preferred_language` (§22.1), and a provider's own message is
    exactly what §21.1 keeps out of anything durable. `details` is §26.3's `details`: for
    a window refusal, the window that bound and when it resets (§18.8).
    """
    data: dict[str, Any] = {"code": code}
    if details is not None:
        data["details"] = dict(details)
    return Event(kind=EventKind.ERROR, data=data)


def accepted(request: Mapping[str, Any]) -> Event:
    return Event(kind=EventKind.ACCEPTED, data={"request": dict(request)})


def waiting(*, position: int, resume_at: datetime | None = None) -> Event:
    """A submission's place in its thread's queue (§7.9) and, where it waits for its author's
    usage window (`users.auto_resume`), the instant it starts at the latest: a new plan or bought
    credits can make room sooner. ISO-8601 with an offset."""
    data: dict[str, Any] = {"position": position}
    if resume_at is not None:
        data["resume_at"] = resume_at.isoformat()
    return Event(kind=EventKind.WAITING, data=data)


def stopped(*, message_id: str, by: str) -> Event:
    return Event(kind=EventKind.STOPPED, data={"message_id": message_id, "by": by})


def withdrawn(*, code: str) -> Event:
    return Event(kind=EventKind.WITHDRAWN, data={"code": code})


def turns(snapshot: Mapping[str, Any]) -> Event:
    return Event(kind=EventKind.TURNS, data=dict(snapshot))


def follow_ups(*, message_id: str, questions: Sequence[str]) -> Event:
    return Event(
        kind=EventKind.FOLLOW_UPS, data={"message_id": message_id, "questions": list(questions)}
    )
