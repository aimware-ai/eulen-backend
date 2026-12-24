"""Presence: whether the people a student studies with are online, away, busy or offline (§16.6).

**Computed by the server, from what the student's own sessions do.** A session is a client holding
`GET /v1/presence/stream` open; while it does, it holds a short **lease** that it renews as it goes
(`LEASE`, every `RENEW_EVERY`). A session reports activity — the student typing, pointing,
scrolling or returning to the page — with `POST /v1/presence/activity`, at most about once a
minute. From those two facts and the student's chosen **mode** (`User.presence_mode`):

| Live sessions | Mode | Last activity | Shown as |
|---|---|---|---|
| none | any | any | offline |
| one or more | invisible | any | offline |
| one or more | busy | any | busy |
| one or more | automatic | within `presence_away_after_seconds` | online |
| one or more | automatic | longer ago | away |

Busy is shown only while connected: "here, but not to be interrupted" is untrue of someone who is
not here. Invisible is offline to everyone, the student included in what others see; the student's
own sessions are told their mode beside their state, so their interface can say "you appear
offline" rather than pretending they are.

**Every way a session ends is covered by the lease.** A tab closed cleanly releases its lease
within `RECONNECT_GRACE`, which is also what keeps a reconnect after a dropped connection, a page
reload or a deploy from flashing "offline": the new session's lease arrives inside the old one's
grace. A tab that vanished — a crashed browser, a laptop lid, a server killed mid-stream — simply
stops renewing, and its lease runs out after `LEASE`. Several tabs and devices are several leases:
the student is offline only when the last of them has gone.

**One atomic step decides, and remembers what was last shown** (`_STEP`, a Lua script). Every
change — a session joining, renewing or leaving, activity, a mode change, a deadline passing — runs
the same script, which reads the leases, the activity instant and the mode, decides the state,
records the next instant at which the state could change by itself (a lease running out, the away
threshold passing), and compares the state with the one last shown. Only a real change is
published, and each carries a **version** that only grows (`max(previous + 1, now in ms)`, from the
Redis clock), so a client applying changes that raced across two servers keeps the newest whatever
order they arrive in. Someone with no last shown state is offline to everyone already, so a hidden
person who connects changes nothing, and nobody is told that they did.

**Time-driven changes are found by a sweep** (`PresenceService.sweep`). The step records each
person's next deadline in one sorted set; every API process looks for passed deadlines every
`SWEEP_EVERY` and claims each with `ZREM`, so exactly one process recomputes a person, however many
are running.

**Delivery is a stream per viewer, resumable with `Last-Event-ID`.** A change is written to the
inbox of the person themselves and of everyone who shares a study group with them — the only
people who may see it (`study_groups.co_members`) — as one Redis Stream per viewer, trimmed to
`INBOX_LENGTH` and kept for `INBOX_TTL`. A viewer follows exactly one key through `StreamHub`,
whatever the number of their groups, and reconnects with the id of the last event they saw: if the
inbox still holds everything after it, they receive what they missed; if not — trimmed, expired,
flushed, or never seen — they receive a full **snapshot** first, then what follows. Either way they
end up with the current state of everyone they may see, which is all presence is. When who a
viewer may see changes — a group gains or loses a member, their plan starts or stops including
study groups — a `presence_refresh` marker in their inbox makes each of their streams send a fresh
snapshot, and a stream resuming from before the marker replays it.

**Redis is not the system of record for anything durable here.** The mode is a column
(`User.presence_mode`) with a mirror in Redis for the script; a missing mirror is read as invisible,
never as automatic, so a flushed Redis can hide someone but can never reveal someone who chose to
be hidden. Leases, activity and the last shown state are facts about the last minute and are
allowed to vanish: a flush shows everyone offline until their sessions next renew.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final

from redis.commands.core import AsyncScript
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import PresenceMode, User
from eulen.accounts.service import AccountDeparture, Aftermath
from eulen.agent import study_groups
from eulen.chat.streaming import FIELD, Event, EventKind
from eulen.data.engine import Database
from eulen.data.redis import BROKER_UNAVAILABLE, KeyRole, RedisConnection, namespaced_key

logger = logging.getLogger(__name__)

LEASE: Final = timedelta(seconds=45)
"""How long one session's presence lasts without being renewed. Three renewals' worth, so a single
late renewal — a busy event loop, a slow proxy — never shows a connected student offline."""

RENEW_EVERY: Final = timedelta(seconds=15)
"""How often a connected session renews its lease: once per keep-alive interval of the stream it
is held by (`chat.streaming.KEEP_ALIVE_SECONDS`)."""

RECONNECT_GRACE: Final = timedelta(seconds=20)
"""How long a session that closed keeps the student present. A page reload, a dropped connection
and a server deploy all reconnect well within it, so none of them shows as going offline; a tab
really closed shows offline twenty seconds later."""

SWEEP_EVERY: Final = timedelta(seconds=2)
"""How often each API process looks for deadlines that have passed. The latency of a lease
running out or the away threshold passing, on top of `LEASE` itself."""

SWEEP_BATCH: Final = 200
"""The most people one sweep claims at once. More are taken on the next sweep, two seconds later."""

INBOX_LENGTH: Final = 500
"""Roughly how many changes one viewer's inbox keeps. A viewer who missed more than this — away
for a long time with many people changing — is sent a snapshot instead, which is shorter anyway."""

INBOX_TTL: Final = timedelta(hours=1)
"""How long a viewer's inbox outlives its last change. A reconnect within it resumes; after it, a
snapshot."""

STATE_TTL: Final = timedelta(days=1)
"""How long the mode mirror, the activity instant and the last shown state outlive their last
write. Renewed on every step, so only a person nobody has computed for a day loses them — and a
person with no lease reads as offline whatever these say. A last shown state of offline is not
renewed: everyone who may see the person reads its version."""

ACTIVITY_EVERY: Final = timedelta(seconds=60)
"""How often a client is expected to report activity while the student is active: published so a
client paces itself, and far below the away threshold so one missed report changes nothing."""


AUDIENCE_RECHECK: Final = timedelta(seconds=60)
"""How often an open stream reads again whether its viewer's plan includes study groups, and
whether the account is still there. A plan changes rarely; a stream can stay open for days."""

UNPUBLISHED: Final = "!"
"""Marks a last shown state that was decided but could not be published (`_unpublished`)."""

RETRY_UNPUBLISHED_MS: Final = 1000
"""How soon a change that could not be published is decided and tried again."""


class PresenceState(StrEnum):
    """What a person's presence is shown as (§16.6)."""

    ONLINE = "online"
    AWAY = "away"
    BUSY = "busy"
    OFFLINE = "offline"


@dataclass(frozen=True, slots=True)
class Shown:
    """A person's presence as last shown, and the version that showing carries."""

    state: PresenceState
    version: int


@dataclass(frozen=True, slots=True)
class Change:
    """One person's presence changed (or, `changed=False`, was confirmed unchanged)."""

    user_id: uuid.UUID
    changed: bool
    shown: Shown
    mode_known: bool = True
    """Whether the mode mirror was there when the step decided. `False` only after Redis lost it;
    the person then reads as offline until a session refills it (`FILL`)."""


def _key(*parts: str) -> str:
    return namespaced_key(KeyRole.PRESENCE, *parts)


DUE_KEY: Final = _key("due")
"""The sorted set of people whose presence can next change by itself, scored by when."""


def _lease_key(user_id: uuid.UUID) -> str:
    return _key("lease", str(user_id))


def _active_key(user_id: uuid.UUID) -> str:
    return _key("active", str(user_id))


def _mode_key(user_id: uuid.UUID) -> str:
    return _key("mode", str(user_id))


def _shown_key(user_id: uuid.UUID) -> str:
    return _key("shown", str(user_id))


def _participating_key(viewer: uuid.UUID) -> str:
    return _key("participating", str(viewer))


def inbox_key(viewer: uuid.UUID) -> str:
    """The Redis Stream a viewer's presence changes are written to — what their stream follows."""
    return _key("inbox", str(viewer))


class Operation(StrEnum):
    """What one step does before it decides. Each is one atomic run of `_STEP`."""

    COMPUTE = "compute"
    """Nothing: decide from what is there (a passed deadline)."""

    JOIN = "join"
    """A session connected: take a lease, and fill the mode mirror if it is missing. Never
    overwrite it: the mode the session read when it authenticated may already be older than one
    chosen since, and only `MODE` (`set_mode`), which reads the stored mode under the account's
    row lock, writes over the mirror."""

    RENEW = "renew"
    """A connected session renews its lease, and the mode mirror's life with it. It never writes
    the mode: where the mirror is missing (a flushed or evicted Redis) the step says so, and the
    session fills it from the database (`FILL`) rather than from what it knew when it
    connected."""

    FILL = "fill"
    """Fill a missing mode mirror with the mode just read from the database. A mirror that exists
    is newer, or as new, and is left alone."""

    LEAVE = "leave"
    """A session closed: its lease shortens to the reconnect grace."""

    TOUCH = "touch"
    """The student was active in one of their sessions."""

    MODE = "mode"
    """The student chose a mode."""

    GONE = "gone"
    """The account was deleted: every lease ends, and the mode is invisible from now on."""


_STEP: Final = """
local lease, active, mode, shown, due = KEYS[1], KEYS[2], KEYS[3], KEYS[4], KEYS[5]
local user, op, connection = ARGV[1], ARGV[2], ARGV[3]
local away_ms, lease_ms, grace_ms, ttl_ms = tonumber(ARGV[4]), tonumber(ARGV[5]),
  tonumber(ARGV[6]), tonumber(ARGV[7])
local new_mode = ARGV[8]

local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)

if op == 'join' then
  redis.call('ZADD', lease, now + lease_ms, connection)
  redis.call('SET', mode, new_mode, 'NX', 'PX', ttl_ms)
elseif op == 'renew' then
  redis.call('ZADD', lease, now + lease_ms, connection)
  redis.call('PEXPIRE', mode, ttl_ms)
elseif op == 'fill' then
  redis.call('SET', mode, new_mode, 'NX', 'PX', ttl_ms)
elseif op == 'leave' then
  if redis.call('ZSCORE', lease, connection) then
    redis.call('ZADD', lease, 'LT', now + grace_ms, connection)
  end
elseif op == 'touch' then
  redis.call('SET', active, now, 'PX', ttl_ms)
elseif op == 'mode' then
  redis.call('SET', mode, new_mode, 'PX', ttl_ms)
elseif op == 'gone' then
  redis.call('DEL', lease, active)
  redis.call('SET', mode, 'invisible', 'PX', ttl_ms)
end

redis.call('ZREMRANGEBYSCORE', lease, '-inf', now)
redis.call('PEXPIRE', lease, ttl_ms)
local last = redis.call('ZRANGE', lease, -1, -1, 'WITHSCORES')
local current = redis.call('GET', mode)
local mode_known = current and 1 or 0
local seen = tonumber(redis.call('GET', active) or '0')

local state = 'offline'
local deadline = nil
if #last > 0 then
  deadline = tonumber(last[2])
  if current == 'busy' then
    state = 'busy'
  elseif current == 'automatic' then
    if now - seen < away_ms then
      state = 'online'
      deadline = math.min(deadline, seen + away_ms)
    else
      state = 'away'
    end
  end
end
if deadline then
  redis.call('ZADD', due, deadline, user)
else
  redis.call('ZREM', due, user)
end

local previous_state = nil
local previous_version = 0
local record = redis.call('GET', shown)
if record then
  local at = string.find(record, ':', 1, true)
  previous_state = string.sub(record, 1, at - 1)
  previous_version = tonumber(string.sub(record, at + 1))
elseif op ~= 'mode' then
  -- Nothing is recorded, which every reader takes for offline: saying so would tell them only
  -- that someone hidden is here. A choice of mode is always said, so that one made after Redis
  -- lost the record still hides a person who was being shown.
  previous_state = 'offline'
end
if previous_state == state then
  -- A last shown offline runs out by itself: its version, kept past that, would say that
  -- someone hidden is still connected.
  if state ~= 'offline' then
    redis.call('PEXPIRE', shown, ttl_ms)
  end
  return {0, state, previous_version, mode_known}
end
local version = math.max(previous_version + 1, now)
redis.call('SET', shown, state .. ':' .. version, 'PX', ttl_ms)
return {1, state, version, mode_known}
"""
"""Every presence change, in one atomic step. See the module docstring.

Lua rather than a transaction because the decision reads what it is about to write: the state it
compares with is the state the same step records, so two steps racing on one person are applied one
after the other, each seeing the other's result. Its clock is Redis's own (`TIME`), so leases and
versions written by different API processes are measured on one clock."""

_MARK_UNPUBLISHED: Final = """
local shown, due = KEYS[1], KEYS[2]
local decided, marked, ttl_ms, user, retry_ms = ARGV[1], ARGV[2], tonumber(ARGV[3]), ARGV[4],
  tonumber(ARGV[5])
if redis.call('GET', shown) == decided then
  redis.call('SET', shown, marked, 'PX', ttl_ms)
end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
redis.call('ZADD', due, now + retry_ms, user)
return 1
"""
"""`_unpublished`, atomically: the record is marked only if it is still the change that failed to
be published, so a slow failure never overwrites a newer, already published decision."""

_EVENT_ID: Final = re.compile(r"\d{1,20}-\d{1,20}")


def _position(stream_id: str) -> tuple[int, int]:
    milliseconds, _, sequence = stream_id.partition("-")
    return int(milliseconds), int(sequence or 0)


def _parse_shown(record: str | None) -> Shown:
    if record is None:
        return Shown(PresenceState.OFFLINE, 0)
    state, _, version = record.removeprefix(UNPUBLISHED).partition(":")
    try:
        return Shown(PresenceState(state), int(version))
    except ValueError:
        return Shown(PresenceState.OFFLINE, 0)


def presence_event(user_id: uuid.UUID, shown: Shown, *, mode: PresenceMode | None) -> Event:
    """One person's presence, as a viewer's stream carries it. `mode` is sent only to the person
    themselves — nobody else learns whether "offline" was chosen."""
    data: dict[str, Any] = {
        "user_id": str(user_id),
        "state": shown.state.value,
        "version": shown.version,
    }
    if mode is not None:
        data["mode"] = mode.value
    return Event(kind=EventKind.PRESENCE, data=data)


class PresenceService:
    """The presence of everyone, kept in Redis and published to who may see it (§16.6).

    One per process. Holds no per-person state of its own: every fact is in Redis and every
    decision is `_STEP`'s, so any number of API processes share it without coordination beyond the
    sweep's claim.
    """

    def __init__(
        self,
        database: Database,
        redis: RedisConnection,
        *,
        away_after: timedelta,
        lease: timedelta = LEASE,
        grace: timedelta = RECONNECT_GRACE,
        due_key: str = DUE_KEY,
    ) -> None:
        """`lease`, `grace` and `due_key` are the deployment's own unless a caller has a reason:
        a service whose timings differ must not share its deadlines with services that would
        decide them by other timings, so it is given a set of its own."""
        self._database = database
        self._redis = redis
        self._away_after = away_after
        self._lease = lease
        self._grace = grace
        self._due = due_key
        self._script: AsyncScript | None = None
        self._mark: AsyncScript | None = None
        self._sweeper: asyncio.Task[None] | None = None

    def _step(self) -> AsyncScript:
        """The registered step, loaded once per process, lazily — as the rate limiter's is — so
        building this service never needs Redis to be configured."""
        if self._script is None:
            self._script = self._redis.client.register_script(_STEP)
        return self._script

    def _mark_script(self) -> AsyncScript:
        if self._mark is None:
            self._mark = self._redis.client.register_script(_MARK_UNPUBLISHED)
        return self._mark

    # ----------------------------------------------------------------- the step ---

    async def _run(
        self,
        user_id: uuid.UUID,
        operation: Operation,
        *,
        connection: str = "",
        mode: PresenceMode | None = None,
    ) -> Change:
        changed, state, version, mode_known = await self._step()(
            keys=[
                _lease_key(user_id),
                _active_key(user_id),
                _mode_key(user_id),
                _shown_key(user_id),
                self._due,
            ],
            args=[
                str(user_id),
                operation.value,
                connection,
                int(self._away_after.total_seconds() * 1000),
                int(self._lease.total_seconds() * 1000),
                int(self._grace.total_seconds() * 1000),
                int(STATE_TTL.total_seconds() * 1000),
                (mode or PresenceMode.INVISIBLE).value,
            ],
        )
        return Change(
            user_id=user_id,
            changed=bool(int(changed)),
            shown=Shown(PresenceState(str(state)), int(version)),
            mode_known=bool(int(mode_known)),
        )

    async def _settle(
        self,
        change: Change,
        *,
        mode: PresenceMode | None = None,
        audience: set[uuid.UUID] | None = None,
    ) -> None:
        """Publish `change` if it is one; and, where `mode` is given, tell the person's own sessions
        their mode even if what others see did not move.

        **Who may see it is read after the state is decided**, so a change that never happens costs
        no query. If it cannot be read — the database did not answer, or this process's database
        has no such account, which happens only where two deployments share one Redis (and where a
        test suite's parallel workers do) — the change is put back rather than half-published
        (`_unpublished`)."""
        if not change.changed and mode is None:
            return
        try:
            if audience is None and change.changed:
                async with self._database.session() as session:
                    if await session.get(User, change.user_id) is None:
                        await self._unpublished(change)
                        return
                    audience = await study_groups.co_members(session, change.user_id)
        except Exception:
            logger.warning(
                "A presence change could not be addressed; it will be retried", exc_info=True
            )
            await self._unpublished(change)
            return
        others = (audience or set()) - {change.user_id} if change.changed else set()
        own = presence_event(change.user_id, change.shown, mode=mode)
        shared = presence_event(change.user_id, change.shown, mode=None)
        try:
            await self._publish([(change.user_id, own), *((viewer, shared) for viewer in others)])
        except Exception:
            # The step has already recorded the new state, so the next one would find nothing to
            # publish: the change is put back, to be decided and published again shortly.
            logger.warning(
                "A presence change could not be published; it will be retried", exc_info=True
            )
            if change.changed:
                await self._unpublished(change)

    async def _publish(self, deliveries: Sequence[tuple[uuid.UUID, Event]]) -> None:
        """Append each event to its viewer's inbox, in one round trip."""
        pipeline = self._redis.client.pipeline(transaction=False)
        for viewer, event in deliveries:
            key = inbox_key(viewer)
            payload = json.dumps({"kind": event.kind.value, "data": dict(event.data)})
            pipeline.xadd(key, {FIELD: payload}, maxlen=INBOX_LENGTH, approximate=True)
            pipeline.pexpire(key, int(INBOX_TTL.total_seconds() * 1000))
        await pipeline.execute()

    async def _unpublished(self, change: Change) -> None:
        """Mark `change` as decided but not yet published, and make its person due again shortly.

        The record keeps its state and version behind a `!`, which no state equals, so the next
        step finds a change and publishes it with a version above this one; a reader meanwhile
        sees the state it holds (`_parse_shown`). Only the record of this very decision is marked:
        one a later step has replaced is newer, and is left as it is.

        Best effort: if Redis cannot take even this, the person's next change, or their next
        deadline, decides and publishes again."""
        decided = f"{change.shown.state.value}:{change.shown.version}"
        try:
            await self._mark_script()(
                keys=[_shown_key(change.user_id), self._due],
                args=[
                    decided,
                    f"{UNPUBLISHED}{decided}",
                    int(STATE_TTL.total_seconds() * 1000),
                    str(change.user_id),
                    RETRY_UNPUBLISHED_MS,
                ],
            )
        except Exception:
            logger.warning("A presence change could not be put back for retry", exc_info=True)

    # ------------------------------------------------------------ what sessions do ---

    async def join(self, user_id: uuid.UUID, connection: str, mode: PresenceMode) -> None:
        """A session of `user_id` connected. `mode` is the stored mode as the request read it: it
        fills the mirror only where the mirror is missing (`Operation.JOIN`)."""
        await self._settle(
            await self._run(user_id, Operation.JOIN, connection=connection, mode=mode)
        )

    async def renew(self, user_id: uuid.UUID, connection: str) -> bool:
        """A connected session renews its lease (every `RENEW_EVERY`). Returns whether the mode
        mirror was there; where it was not, the caller reads the stored mode and `fill_mode`s it."""
        change = await self._run(user_id, Operation.RENEW, connection=connection)
        await self._settle(change)
        return change.mode_known

    async def fill_mode(self, user_id: uuid.UUID, mode: PresenceMode) -> None:
        """Refill a missing mode mirror with `mode`, just read from the database."""
        await self._settle(await self._run(user_id, Operation.FILL, mode=mode))

    async def leave(self, user_id: uuid.UUID, connection: str) -> None:
        """A session closed: the student stays present for `RECONNECT_GRACE`, then is not, unless
        another session of theirs is still connected or reconnects."""
        await self._settle(await self._run(user_id, Operation.LEAVE, connection=connection))

    async def touch(self, user_id: uuid.UUID) -> None:
        """The student was active."""
        await self._settle(await self._run(user_id, Operation.TOUCH))

    async def set_mode(self, user_id: uuid.UUID) -> tuple[PresenceMode, Shown]:
        """Mirror the mode stored on the student's row, which a request has just committed, and
        return it with what it shows. Every session of theirs is told, and everyone else sees the
        result if it changed what they see.

        **The mirror is written under the account's row lock, from the row as committed**, never
        from the mode a request asked for: two choices committed in one order and mirrored in the
        other would otherwise leave Redis holding the older one — someone who chose to be hidden,
        shown. Whichever request mirrors last reads the newest committed mode. A deleted account's
        mirror stays invisible."""
        async with self._database.session() as session:
            found = await session.execute(
                select(User.presence_mode, User.deleted_at)
                .where(User.id == user_id)
                .with_for_update(key_share=True)
            )
            row = found.one_or_none()
            mode = (
                PresenceMode.INVISIBLE
                if row is None or row.deleted_at is not None
                else PresenceMode(row.presence_mode)
            )
            change = await self._run(user_id, Operation.MODE, mode=mode)
        await self._settle(change, mode=mode)
        return mode, change.shown

    # ---------------------------------------------------------- who a viewer may see ---

    async def refresh(self, viewers: Sequence[uuid.UUID]) -> None:
        """Tell each of `viewers` that who they may see has changed — a study group gained or lost
        a member, or their plan now includes study groups or no longer does. Each stream of theirs
        answers with a fresh snapshot (`EventKind.PRESENCE_REFRESH`), and a stream that resumes
        from before it replays it, so a tab that was away when it happened catches up too.

        Best effort, logged: a viewer who misses it sees the newcomer at their next change or on
        their next fresh stream, which is how presence stood before it."""
        ordered = list(dict.fromkeys(viewers))
        if not ordered:
            return
        marker = Event(kind=EventKind.PRESENCE_REFRESH, data={})
        try:
            await self._publish([(viewer, marker) for viewer in ordered])
        except Exception:
            logger.warning("Presence viewers could not be told to refresh", exc_info=True)

    async def picture_changed(self, user_id: uuid.UUID, picture: uuid.UUID | None) -> None:
        """Tell `user_id` and everyone who may see them that the picture they show is now
        `picture` (null: initials), so no open stream goes on showing the one before it
        (`EventKind.PICTURE`).

        Best effort, logged: a viewer who misses it no longer receives the old picture's bytes
        anyway — the picture route answers `not_found` once it is gone, and a client asks it
        again before showing what it kept (`Cache-Control: no-cache`)."""
        event = Event(
            kind=EventKind.PICTURE,
            data={
                "user_id": str(user_id),
                "picture": None if picture is None else {"id": str(picture)},
            },
        )
        try:
            async with self._database.session() as session:
                audience = await study_groups.co_members(session, user_id)
            await self._publish(
                [(viewer, event) for viewer in sorted({user_id, *audience}, key=str)]
            )
        except Exception:
            logger.warning("A picture change could not be told to its viewers", exc_info=True)

    async def note_participating(self, viewer: uuid.UUID, participating: bool) -> bool:
        """Record whether `viewer`'s plan includes study groups, and return whether that differs
        from what was last recorded — or nothing was. Where it differs from a recorded value, every
        stream of theirs is told to `refresh`: what each one shows was decided under the other."""
        value = "1" if participating else "0"
        previous = await self._redis.client.set(
            _participating_key(viewer),
            value,
            px=int(INBOX_TTL.total_seconds() * 1000),
            get=True,
        )
        recorded = None if previous is None else str(previous)
        if recorded is not None and recorded != value:
            await self.refresh([viewer])
        return recorded != value

    # -------------------------------------------------------------- what viewers read ---

    async def shown(self, user_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Shown]:
        """How each of `user_ids` was last shown: offline for anyone never computed, or gone."""
        ordered = list(dict.fromkeys(user_ids))
        if not ordered:
            return {}
        records = await self._redis.client.mget([_shown_key(user_id) for user_id in ordered])
        return {
            user_id: _parse_shown(record) for user_id, record in zip(ordered, records, strict=True)
        }

    async def latest(self, viewer: uuid.UUID) -> str | None:
        """The id of the newest change in `viewer`'s inbox, or `None` where it holds none. Read
        before a snapshot is taken, so a change landing in between is delivered after it."""
        entries = await self._redis.client.xrevrange(inbox_key(viewer), count=1)
        return str(entries[0][0]) if entries else None

    async def resumable(self, viewer: uuid.UUID, last_event_id: str | None) -> bool:
        """Whether `viewer`'s inbox still holds everything after `last_event_id`.

        It does when the inbox exists and `last_event_id` lies between its oldest and newest
        entries: trimming removes the oldest, so an id at or after the oldest has lost nothing after
        it. An id the inbox cannot vouch for — trimmed past, expired, flushed, malformed, or newer
        than anything it holds — is answered with a snapshot instead."""
        if last_event_id is None or _EVENT_ID.fullmatch(last_event_id) is None:
            return False
        client = self._redis.client
        oldest = await client.xrange(inbox_key(viewer), count=1)
        newest = await client.xrevrange(inbox_key(viewer), count=1)
        if not oldest or not newest:
            return False
        point = _position(last_event_id)
        return _position(str(oldest[0][0])) <= point <= _position(str(newest[0][0]))

    async def visible_to(
        self, session: AsyncSession, viewer: uuid.UUID, *, participating: bool
    ) -> set[uuid.UUID]:
        """Whose presence `viewer` may see: their own, and — while their plan includes study groups
        (`study_group_membership`, §16.5's live gate) — everyone they share a live group with."""
        people = {viewer}
        if participating:
            people |= await study_groups.co_members(session, viewer)
        return people

    async def snapshot(
        self, viewer: uuid.UUID, mode: PresenceMode, *, participating: bool
    ) -> dict[str, Any]:
        """Everyone `viewer` may see, as last shown, and `viewer`'s own mode."""
        async with self._database.session() as session:
            people = await self.visible_to(session, viewer, participating=participating)
        shown = await self.shown(sorted(people, key=str))
        return {
            "mode": mode.value,
            "people": [
                {"user_id": str(user_id), "state": each.state.value, "version": each.version}
                for user_id, each in shown.items()
            ],
        }

    # ----------------------------------------------------------------------- the sweep ---

    async def sweep(self) -> int:
        """Decide again for everyone whose deadline has passed; return how many were claimed.

        `ZREM` is the claim: a person is recomputed by whichever process removes them first, and the
        step itself puts them back with their next deadline."""
        client = self._redis.client
        clock = await client.time()
        now = int(clock[0]) * 1000 + int(clock[1]) // 1000
        due = await client.zrangebyscore(self._due, "-inf", now, start=0, num=SWEEP_BATCH)
        claimed = 0
        for raw in due:
            if not await client.zrem(self._due, raw):
                continue
            claimed += 1
            try:
                await self._settle(await self._run(uuid.UUID(str(raw)), Operation.COMPUTE))
            except Exception:
                # Claimed but not decided: put the person back, so the claim is not what loses
                # their change, then let the sweep's own retry take over.
                with contextlib.suppress(Exception):
                    await client.zadd(self._due, {raw: now + RETRY_UNPUBLISHED_MS})
                raise
        return claimed

    async def _sweep_forever(self) -> None:
        failures = 0
        while True:
            try:
                await self.sweep()
                failures = 0
                await asyncio.sleep(SWEEP_EVERY.total_seconds())
            except asyncio.CancelledError:
                raise
            except BROKER_UNAVAILABLE:
                failures += 1
                logger.warning(
                    "Presence sweep failed; retrying",
                    exc_info=True,
                    extra={"presence_sweep_attempt": failures},
                )
                await asyncio.sleep(min(SWEEP_EVERY.total_seconds() * 2**failures, 30.0))
            except Exception:
                logger.exception("Presence sweep failed unexpectedly; retrying")
                await asyncio.sleep(SWEEP_EVERY.total_seconds())

    def start(self) -> None:
        """Begin sweeping in this process. Idempotent."""
        if self._redis.is_configured and (self._sweeper is None or self._sweeper.done()):
            self._sweeper = asyncio.create_task(self._sweep_forever())

    async def close(self) -> None:
        """Stop sweeping. For the process's own shutdown."""
        task, self._sweeper = self._sweeper, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # ---------------------------------------------------------------- account deletion ---

    def departure(self) -> AccountDeparture:
        """An account's presence ends with it: everyone who could see it is told it is offline.

        Who could see it is read inside the deletion's transaction — before the study-group
        departure that runs after this one takes the account out of its groups — and told after
        the deletion commits."""

        async def leave(session: AsyncSession, user_id: uuid.UUID, at: datetime) -> Aftermath:
            del at
            audience = await study_groups.co_members(session, user_id)

            async def aftermath() -> None:
                change = await self._run(user_id, Operation.GONE)
                await self._settle(change, audience=audience)
                await self._redis.client.delete(inbox_key(user_id))
                # The account's groups may have closed with it: people who shared only those no
                # longer see each other, and their streams are told so.
                await self.refresh(sorted(audience - {user_id}, key=str))

            return aftermath

        return leave


def snapshot_event(snapshot: Mapping[str, Any], *, after: str | None) -> Event:
    """The full picture a viewer starts from, carrying the inbox position it is current as of: a
    client reconnecting with that id resumes after it."""
    return Event(kind=EventKind.PRESENCE_SNAPSHOT, data=dict(snapshot), id=after)
