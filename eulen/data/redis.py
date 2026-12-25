"""Redis: the connection, the six key-prefix roles, and the TTL rule (§4.4).

§4.4 gives one Redis instance six distinct jobs. They are listed there as a description
of what Redis is for; here they are a closed enum, and every key this backend writes is
built through `namespaced_key`, so the roles are a partition of the keyspace rather than
a convention six different phases each half-remember.

**Two rules from §4.4 are enforced rather than documented.**

*Every cached value carries an explicit TTL; nothing is cached without one.* `Cache.set`
takes `ttl` as a required keyword-only argument, so there is no call that omits it and
no default that could quietly become one. An unbounded cache entry is not a performance
choice — it is a stale entitlement or a stale capability state served after the fact it
described stopped being true.

*Redis is never the system of record.* Nothing in this module persists anything; it is a
cache, a queue substrate, and a stream buffer. The phases that add bucket balances
(§18.4) and generation chunks (§7.5) mirror them to Postgres, so a Redis flush degrades
to a re-read rather than to granted usage.

**The namespace is not decoration.** Every key sits under `eulen:`, which matters
concretely today: the development Redis instance is shared with Track A's backend at the
founder's direction, and a shared instance with unnamespaced keys is two products one
`DEL` apart. Nothing here issues `FLUSHDB`.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from enum import StrEnum
from typing import Any, Final
from urllib.parse import urlsplit
from uuid import uuid4

from arq import ArqRedis
from arq.constants import default_queue_name, job_key_prefix, result_key_prefix
from arq.jobs import Job
from redis.asyncio import Redis
from redis.asyncio.lock import Lock
from redis.exceptions import LockError, RedisError

from config.base import AppSettings, Environment

logger = logging.getLogger(__name__)

BROKER_UNAVAILABLE: Final[tuple[type[Exception], ...]] = (OSError, RedisError)
"""What an unreachable or failing broker actually raises, for every guard that degrades
around one.

**Both, because neither alone is what arrives.** `redis-py` wraps a refused connection, a
timeout and a dropped socket in its own `ConnectionError`/`TimeoutError`, which derive from
`RedisError` and **not** from `OSError` — measured, not assumed: an ARQ pool pointed at a
closed port raises `redis.exceptions.TimeoutError` from both `create_pool` and
`enqueue_job`. A guard written as `except OSError` therefore never catches a real outage;
it catches only the bare socket errors that escape before the client wraps them. Every
"the row stays pending" or "degrade rather than fail" promise around a broker call is only
true if it names this tuple."""

ANSWER_TIMEOUT: Final = timedelta(seconds=10)
"""How long a connection or a command waits for Redis before it is an outage
(`BROKER_UNAVAILABLE`). The client's own default is for ever, so a Redis that froze or was cut
off without closing its connections would hold every request that asked it anything. Far above
what any command here takes, the live streams' 250 ms blocking read (`chat.streaming`)
included."""

NAMESPACE: Final = "eulen"
"""Root of every key this backend owns."""

SEPARATOR: Final = ":"
"""Key segment separator. Redis' own convention, and what every Redis inspection tool
renders as a tree."""

_TLS_SCHEME: Final = "rediss"

_PRIVATE_NETWORK_DOMAIN: Final = "railway.internal"
"""Railway's private network. "All inter-service communication uses Wireguard encryption"
(docs.railway.com/networking/private-networking, read 2026-10-06), and a `*.railway.internal` name
resolves only inside a project's own environment — so a `redis://` URL to one never crosses a
network the application does not already trust, and the cleartext the TLS rule exists to refuse
never reaches a wire that is not encrypted anyway."""


def _is_encrypted_in_transit(url: str) -> bool:
    """Whether `url` reaches Redis over TLS or over Railway's encrypted private network."""
    parts = urlsplit(url)
    if parts.scheme == _TLS_SCHEME:
        return True
    host = (parts.hostname or "").lower()
    return host == _PRIVATE_NETWORK_DOMAIN or host.endswith(f".{_PRIVATE_NETWORK_DOMAIN}")


class KeyRole(StrEnum):
    """§4.4's six roles, one key prefix each.

    The values are short because they are on the wire in front of every key, on every
    call. The names are not.
    """

    JOB_QUEUE = "q"
    """ARQ job queues, separated by class so a batch of ingestion jobs cannot starve
    post-turn memory writes (§24.2). ARQ additionally keeps its own bookkeeping — job
    payloads, results, retries — under its own `arq:` prefix, which it does not let a
    caller move; only the queue names are Eulen's to place, and they are placed here."""

    CREDIT_BUCKET = "credit"
    """The atomic check-and-deduct token buckets of §18.4."""

    ADMISSION = "adm"
    """The inference priority queue and concurrency semaphore (§20.2)."""

    GENERATION_STREAM = "gen"
    """One Redis Stream per `generation_id`, so a dropped SSE connection can reattach
    (§7.5). TTL one hour after completion."""

    CACHE = "cache"
    """Routing-classifier results, entitlement snapshots, capability states (§4.4)."""

    PRESENCE = "presence"
    """Who is connected and how recently they were active, what each person's presence was last
    shown as, and each viewer's stream of changes to it (§16.6). Every key expires; presence is
    a fact about the last minute, and a flushed Redis shows everyone offline until their open
    sessions next renew, which is within a lease (`agent.presence`)."""


class RedisNotConfiguredError(RuntimeError):
    """A Redis operation was attempted with no `REDIS_URL` set.

    Reachable only in `local` and `test`; production narrows `redis_url` to required and
    exits during settings construction (§30.3).
    """

    def __init__(self) -> None:
        super().__init__(
            "REDIS_URL is not set, so there is no Redis to reach. Set it in the "
            "environment, or run only the paths that do not need one."
        )


class InsecureRedisUrlError(ValueError):
    """A production `REDIS_URL` is neither TLS nor on Railway's encrypted private network.

    §4.4 and §32.6 keep the connection encrypted in transit. The credential is in the URL, so a
    `redis://` connection across any other network puts it on the wire in cleartext along with
    every credit balance and generation chunk that follows it. Refusing at construction is the
    only point at which this is cheap to notice. A `redis://` URL to a `*.railway.internal` host
    is not that case: Railway encrypts its private network itself.
    """

    def __init__(self, scheme: str) -> None:
        self.scheme = scheme
        super().__init__(
            f"REDIS_URL uses {scheme!r} in production, and the connection must be encrypted. "
            "Use a rediss:// URL, or a *.railway.internal address on Railway's private network."
        )


class MissingTtlError(ValueError):
    """A cache write named a TTL that does not expire.

    A non-positive TTL is the same mistake as an absent one, one step later: Redis
    rejects it, and a caller who computed a deadline that has already passed meant to
    write something that lives for a moment, not something that lives forever.
    """

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(
            f"Cache write to {key!r} named a non-positive TTL. Every cached value "
            "carries an explicit, positive TTL (§4.4)."
        )


def namespaced_key(role: KeyRole, *parts: str) -> str:
    """Build a key under `eulen:<role>:`.

    Empty segments are rejected: `eulen:cache::x` and `eulen:cache:x` are different keys
    that a reader cannot tell apart, and an empty segment almost always means an
    identifier that was `None` where the caller expected a value.
    """
    if not parts:
        raise ValueError("A key needs at least one segment after its role.")
    if any(not part for part in parts):
        raise ValueError(f"Empty key segment in {parts!r}.")
    return SEPARATOR.join((NAMESPACE, role.value, *parts))


def _checked_url(settings: AppSettings) -> str | None:
    """`REDIS_URL`, refused in production where the connection would not be encrypted."""
    url = settings.redis_url
    if (
        url is not None
        and settings.environment is Environment.PRODUCTION
        and not _is_encrypted_in_transit(url)
    ):
        raise InsecureRedisUrlError(urlsplit(url).scheme)
    return url


class RedisConnection:
    """The process's Redis client.

    One connection pool per process, shared. Construction opens no socket — redis-py
    connects lazily — so this can be built against an unreachable Redis and reported as
    `failing` by readiness rather than preventing startup (§25.5).
    """

    def __init__(self, settings: AppSettings) -> None:
        self._client: Redis | None = None
        url = _checked_url(settings)
        if url is None:
            return

        self._client = Redis.from_url(
            url, decode_responses=True, socket_timeout=ANSWER_TIMEOUT.total_seconds()
        )
        """`decode_responses=True` because everything Eulen itself puts in Redis is
        text: cached JSON, bucket balances, stream chunks. The job queues have a client of
        their own (`queue_client`), whose pickled payloads are bytes."""

    @property
    def is_configured(self) -> bool:
        """Whether a `REDIS_URL` was supplied. No I/O, and no claim about reachability."""
        return self._client is not None

    @property
    def client(self) -> Redis:
        """The client. Raises rather than returning `None`."""
        if self._client is None:
            raise RedisNotConfiguredError
        return self._client

    async def probe(self) -> None:
        """Readiness probe: `PING` (§25.5)."""
        await self.client.ping()

    async def close(self) -> None:
        """Release the pool. Called at shutdown; safe when unconfigured."""
        if self._client is not None:
            await self._client.aclose()


class QueueClient(ArqRedis):
    """ARQ's client, which never takes a dropped connection for a job already queued.

    `enqueue_job` answers `None` where the job's id is taken, and every caller reads that as "a
    worker has it". ARQ answers `None` too where the connection drops while it writes the job,
    because redis-py reports that with the `WatchError` a competing enqueue raises. So a `None`
    is checked, and a job Redis does not know raises the outage it is (`BROKER_UNAVAILABLE`).
    """

    async def enqueue_job(
        self,
        function: str,
        *args: Any,
        _job_id: str | None = None,
        _queue_name: str | None = None,
        **kwargs: Any,
    ) -> Job | None:
        job_id = _job_id or uuid4().hex
        job = await super().enqueue_job(
            function, *args, _job_id=job_id, _queue_name=_queue_name, **kwargs
        )
        if job is None and not await self.exists(
            job_key_prefix + job_id, result_key_prefix + job_id
        ):
            raise ConnectionError("The connection dropped before Redis had the job.")
        return job


def queue_client(settings: AppSettings, queue: str = default_queue_name) -> QueueClient:
    """The job queues' client, on the same `REDIS_URL` (§24.2).

    A pool of its own, because ARQ's pickled payloads are bytes and `RedisConnection` decodes to
    text. Like that one it opens no socket here, so a process that starts while Redis is away
    has its queue as soon as Redis is back. `queue` is where a job goes that names none.
    """
    url = _checked_url(settings)
    if url is None:
        raise RedisNotConfiguredError
    client: QueueClient = QueueClient.from_url(url, socket_timeout=ANSWER_TIMEOUT.total_seconds())
    client.default_queue_name = queue
    return client


class Cache:
    """§4.4's fifth role, with the TTL rule expressed in the signature.

    Deliberately small. This is a string cache with mandatory expiry, not a caching
    framework: there is no namespacing scheme beyond the key role, no serialization
    policy, and no invalidation strategy, because no caller exists yet to need one and
    each would be a guess about what the phases that do will want.
    """

    def __init__(self, connection: RedisConnection) -> None:
        self._connection = connection

    async def get(self, *parts: str) -> str | None:
        """Read a cached value, or `None` if it is absent or has expired."""
        key = namespaced_key(KeyRole.CACHE, *parts)
        value = await self._connection.client.get(key)
        return None if value is None else str(value)

    async def set(self, *parts: str, value: str, ttl: timedelta) -> None:
        """Write a cached value that expires.

        `ttl` is keyword-only and required. That is the whole enforcement mechanism for
        §4.4's rule, and it is enough: there is no way to call this function without
        having decided how long the answer stays true.
        """
        key = namespaced_key(KeyRole.CACHE, *parts)
        if ttl <= timedelta(0):
            raise MissingTtlError(key)
        await self._connection.client.set(key, value, ex=ttl)

    async def take(self, *parts: str) -> str | None:
        """Read a cached value and drop it in one step, or `None` if it is absent or expired.

        `GETDEL`, so two callers racing for one value cannot both have it: what a one-time value
        (an OAuth `state`, a completion handle) needs, and what a `get` then `delete` cannot give.
        """
        key = namespaced_key(KeyRole.CACHE, *parts)
        value = await self._connection.client.getdel(key)
        return None if value is None else str(value)


class Claims:
    """Short-lived distributed claims over §4.4's cache keyspace (§16.2, §16.3, §20.2).

    **What this is for.** Work a client can retry has to happen *once*: two requests that share
    an idempotency key must produce one model call, one charge and one artifact. The durable half
    of that is a unique constraint — the artifact itself carries the key, so a second write is
    impossible. The half a constraint cannot do is stop the second caller *before* it spends
    anything, because the artifact does not exist until the call has already been made. This is
    that half: a lease one caller holds for as long as the work lasts, so the other is told the
    work is in flight rather than buying a second answer.

    **Why Redis rather than a row.** A row inserted before the call would have to be committed
    before it, which leaves a stuck row behind every process that died mid-call and puts a
    migration, a table and a stale-recovery path behind what is a ten-minute lease. Redis already
    holds the metering buckets a call cannot proceed without (§18.4), so a Redis outage refuses
    the call before this is reached rather than after; a claim adds no dependency that was not
    already on the critical path.

    **A lease is not a lock, and the difference is deliberate.** The lease expires on its own, so
    a killed worker cannot leave work claimed for ever — the worst case is that the claim lapses
    and a retry runs, which is exactly what would have happened without it. And the release is
    ownership-checked: a caller whose lease already lapsed does not free the claim whoever holds
    it now, which is what `redis-py`'s `Lock` does with its own token.
    """

    def __init__(self, connection: RedisConnection) -> None:
        self._connection = connection

    @asynccontextmanager
    async def hold(self, *parts: str, ttl: timedelta) -> AsyncIterator[bool]:
        """Try to take the claim, yield whether this caller got it, and release it after.

        Yields `False` to a caller that did not get it — never blocks and never waits, because a
        waiting request holds a worker slot for as long as another request's model call takes,
        and the caller has a better answer available: the artifact, if the holder finished
        between the two, or "a running action" if it has not (§18.5's own refusal).

        `ttl` is keyword-only and required, for the reason `Cache.set`'s is: a claim with no
        expiry is work nobody can ever pick up again.
        """
        key = namespaced_key(KeyRole.CACHE, *parts)
        if ttl <= timedelta(0):
            raise MissingTtlError(key)
        lock = Lock(self._connection.client, key, timeout=ttl.total_seconds(), thread_local=False)
        held = bool(await lock.acquire(blocking=False))
        try:
            yield held
        finally:
            if held:
                try:
                    await lock.release()
                except LockError:
                    # The lease lapsed while the work ran, and it is no longer ours to release.
                    # Warning rather than raising: the work succeeded, and whoever holds the
                    # claim now is running against the same key and will store the same artifact.
                    logger.warning("A claim outlived its lease", extra={"claim_key": key})
                except BROKER_UNAVAILABLE:
                    # The work is done, and the lease ends by itself.
                    logger.warning("A claim could not be released", extra={"claim_key": key})
