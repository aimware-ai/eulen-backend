"""Redis: the five roles, the namespace, the TTL rule, and TLS in production.

Every key this suite writes carries a per-run suffix and is deleted afterwards, and
nothing here flushes anything. That is not tidiness — the development instance is shared
with Track A's backend at the founder's direction, and a suite that flushed it would take
out another product's queue.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import timedelta

import pytest
from redis.exceptions import ConnectionError as BrokerGoneError
from redis.exceptions import TimeoutError as BrokerSilentError

from config import Environment, ProductionSettings, load_settings
from config.base import AppSettings
from eulen.data.redis import (
    BROKER_UNAVAILABLE,
    NAMESPACE,
    Cache,
    Claims,
    InsecureRedisUrlError,
    KeyRole,
    MissingTtlError,
    RedisConnection,
    RedisNotConfiguredError,
    namespaced_key,
    queue_client,
)


def test_the_six_roles_of_section_4_4_are_six() -> None:
    """§4.4 gives Redis six jobs. A seventh is an architecture change, not a convenience — as
    the sixth, presence (§16.6), was."""
    assert {role.name for role in KeyRole} == {
        "JOB_QUEUE",
        "CREDIT_BUCKET",
        "ADMISSION",
        "GENERATION_STREAM",
        "CACHE",
        "PRESENCE",
    }


def test_role_prefixes_are_distinct() -> None:
    """Two roles sharing a prefix is two roles sharing a keyspace, which is the whole
    thing the partition exists to prevent."""
    assert len({role.value for role in KeyRole}) == len(KeyRole)


def test_every_key_sits_under_the_eulen_namespace() -> None:
    """Concretely load-bearing today: the development instance is shared with Track A,
    and a shared instance with unnamespaced keys is two products one `DEL` apart."""
    key = namespaced_key(KeyRole.CACHE, "capability", "openalex")

    assert key == f"{NAMESPACE}:cache:capability:openalex"


def test_a_key_needs_at_least_one_segment() -> None:
    with pytest.raises(ValueError, match="at least one segment"):
        namespaced_key(KeyRole.CACHE)


def test_an_empty_segment_is_refused() -> None:
    """`eulen:cache::x` and `eulen:cache:x` are different keys a reader cannot tell
    apart, and an empty segment almost always means an identifier that was `None`."""
    with pytest.raises(ValueError, match="Empty key segment"):
        namespaced_key(KeyRole.CACHE, "thread", "")


def test_production_refuses_a_plaintext_redis_url() -> None:
    """§4.4 and §32.6 make the instance TLS-only.

    The credential is in the URL, so `redis://` puts it on the wire in cleartext along
    with every credit balance and generation chunk that follows it. Construction is the
    only point at which noticing is cheap.
    """
    settings = ProductionSettings(
        database_url="postgresql://user:secret@host/eulen",
        redis_url="redis://default:secret@host:6379",
        inference_api_key="provider-key",
        stripe_secret_key="stripe-key",
        stripe_webhook_secret="stripe-webhook",
        track_a_shared_secret="track-a",
        ingestion_ocr_endpoint="https://eulen.test.cognitiveservices.azure.com/",
        ingestion_ocr_api_key="ocr-key",
    )

    with pytest.raises(InsecureRedisUrlError) as raised:
        RedisConnection(settings)

    assert raised.value.scheme == "redis"


def _production(redis_url: str) -> ProductionSettings:
    return ProductionSettings(
        database_url="postgresql://user:secret@host/eulen",
        redis_url=redis_url,
        inference_api_key="provider-key",
        stripe_secret_key="stripe-key",
        stripe_webhook_secret="stripe-webhook",
        track_a_shared_secret="track-a",
        ingestion_ocr_endpoint="https://eulen.test.cognitiveservices.azure.com/",
        ingestion_ocr_api_key="ocr-key",
    )


@pytest.mark.parametrize(
    "url",
    [
        "rediss://default:secret@cache.example.com:6379",
        "redis://default:secret@redis.railway.internal:6379",
        "redis://default:secret@Redis.Railway.Internal:6379/0",
        "redis://default:secret@railway.internal:6379",
    ],
    ids=["tls", "railway-private", "railway-private-any-case", "railway-private-bare"],
)
def test_production_accepts_tls_or_railways_encrypted_private_network(url: str) -> None:
    """Railway's private network is Wireguard-encrypted, so a `redis://` URL to a
    `*.railway.internal` name puts nothing in cleartext on a network that is not already
    encrypted; the rule it relaxes is about the wire, not about the scheme."""
    assert RedisConnection(_production(url)).is_configured
    queue_client(_production(url))


@pytest.mark.parametrize("connect", [RedisConnection, queue_client], ids=["data", "queues"])
@pytest.mark.parametrize(
    "url",
    [
        "redis://default:secret@redis.railway.app:6379",
        "redis://default:secret@roundhouse.proxy.rlwy.net:6379",
        "redis://default:secret@redis.railway.internal.evil.example:6379",
        "redis://default:secret@notrailway.internal:6379",
        "redis://default:secret@127.0.0.1:6379",
    ],
    ids=["public-domain", "tcp-proxy", "suffix-spoof", "lookalike", "loopback"],
)
def test_production_still_refuses_a_plaintext_url_to_anywhere_else(
    url: str, connect: Callable[[AppSettings], object]
) -> None:
    """Only the private network's own names are exempt: Railway's public TCP proxy, a name that
    merely contains `railway.internal`, and a bare address all cross a network nobody encrypts.
    The job queues are reached on the same URL, and held to the same rule."""
    with pytest.raises(InsecureRedisUrlError):
        connect(_production(url))


def test_local_development_may_use_a_plaintext_redis() -> None:
    """A developer running Redis on `localhost` has no certificate, and requiring one
    would make the local path unreachable rather than secure."""
    settings = load_settings(Environment.LOCAL).model_copy(
        update={"redis_url": "redis://localhost:6379"}
    )

    assert RedisConnection(settings).is_configured


def test_an_unconfigured_redis_is_built_but_refuses_to_be_used() -> None:
    connection = RedisConnection(load_settings(Environment.TEST))

    assert not connection.is_configured
    with pytest.raises(RedisNotConfiguredError):
        _ = connection.client


async def test_closing_an_unconfigured_redis_is_harmless() -> None:
    await RedisConnection(load_settings(Environment.TEST)).close()


# ----------------------------------------------------------------- the job queues ---


def _at(url: str) -> AppSettings:
    return load_settings(Environment.TEST).model_copy(update={"redis_url": url})


def test_the_queues_are_reached_on_the_one_redis_url() -> None:
    client = queue_client(_at("redis://:p%40ss@localhost:6379/3"), "eulen:q:test")

    reached = client.connection_pool.connection_kwargs
    assert (reached["host"], reached["port"], reached["db"]) == ("localhost", 6379, 3)
    assert reached["password"] == "p@ss"
    assert client.default_queue_name == "eulen:q:test"


def test_the_queues_refuse_an_unconfigured_redis() -> None:
    with pytest.raises(RedisNotConfiguredError):
        queue_client(load_settings(Environment.TEST))


@contextlib.asynccontextmanager
async def _broker(port: int, *, drops: bool = False, knows: bool = False) -> AsyncIterator[None]:
    """As much of Redis as queueing one job needs. It can drop the connection a job arrives on,
    having written that job (`knows`) or not."""
    known = False

    async def command(reader: asyncio.StreamReader) -> bytes:
        parts = []
        for _ in range(int((await reader.readline())[1:])):
            size = int((await reader.readline())[1:])
            parts.append((await reader.readexactly(size + 2))[:-2])
        return parts[0].upper()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal known
        answers = {b"PSETEX": b"+QUEUED", b"ZADD": b"+QUEUED", b"EXEC": b"*2\r\n+OK\r\n:1"}
        with contextlib.suppress(ValueError):  # The client closed the connection.
            while (name := await command(reader)) != b"MULTI" or not drops:
                answer = b":%d" % known if name == b"EXISTS" else answers.get(name, b"+OK")
                writer.write(answer + b"\r\n")
            known = knows
        writer.close()

    async with await asyncio.start_server(serve, "127.0.0.1", port):
        yield


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def test_a_job_that_never_reached_redis_is_an_outage_and_not_a_duplicate() -> None:
    """ARQ answers both with `None`. Read as a duplicate, a lost job was a message nobody
    answered and a scheduled row deleted with nothing queued for it."""
    port = _free_port()
    client = queue_client(_at(f"redis://127.0.0.1:{port}"))
    async with _broker(port, drops=True), client:
        with pytest.raises(BROKER_UNAVAILABLE, match="before Redis had the job"):
            await client.enqueue_job("job", _queue_name="q")


async def test_a_job_written_as_the_connection_dropped_is_already_queued() -> None:
    port = _free_port()
    client = queue_client(_at(f"redis://127.0.0.1:{port}"))
    async with _broker(port, drops=True, knows=True), client:
        assert await client.enqueue_job("job", _queue_name="q", _job_id="one") is None


async def test_a_process_that_starts_without_redis_has_its_queue_once_redis_is_back() -> None:
    """The API opened its queue once, at startup: one that started during an outage dispatched
    nothing for as long as it lived."""
    port = _free_port()
    client = queue_client(_at(f"redis://127.0.0.1:{port}"))
    with pytest.raises(BROKER_UNAVAILABLE):
        await client.enqueue_job("job", _queue_name="q")
    async with _broker(port), client:
        assert await client.enqueue_job("job", _queue_name="q") is not None


async def test_a_redis_that_never_answers_is_an_outage_rather_than_a_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A frozen host, or a partition, accepts the command and says nothing more. Nothing else
    ends that wait, so a request would hold its place until the client gave up on it."""
    monkeypatch.setattr("eulen.data.redis.ANSWER_TIMEOUT", timedelta(milliseconds=100))

    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.close()

    async with await asyncio.start_server(silent, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        settings = load_settings(Environment.TEST).model_copy(
            update={"redis_url": f"redis://127.0.0.1:{port}"}
        )
        connection = RedisConnection(settings)
        with pytest.raises(BrokerSilentError):
            await asyncio.wait_for(connection.probe(), timeout=5)
        await connection.close()


async def test_a_claim_that_cannot_be_given_back_does_not_undo_the_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The broker goes away as the work ends: the work stands, and the lease ends by itself."""

    class Dropped:
        def __init__(self, *_: object, **__: object) -> None: ...

        async def acquire(self, *, blocking: bool) -> bool:
            return not blocking

        async def release(self) -> None:
            raise BrokerGoneError

    monkeypatch.setattr("eulen.data.redis.Lock", Dropped)
    settings = load_settings(Environment.LOCAL).model_copy(
        update={"redis_url": "redis://localhost:6379"}
    )

    async with Claims(RedisConnection(settings)).hold("test", "x", ttl=timedelta(1)) as held:
        assert held


async def test_the_probe_reaches_the_server(redis: RedisConnection) -> None:
    await redis.probe()


async def test_a_cached_value_round_trips_and_carries_its_expiry(
    redis: RedisConnection,
) -> None:
    """§4.4: every cached value carries an explicit TTL; nothing is cached without one.

    The expiry is read back off the server rather than trusted, because a `SET` whose
    TTL silently failed to apply is indistinguishable from one that worked until the
    entry outlives the fact it described.
    """
    cache = Cache(redis)
    segment = uuid.uuid4().hex

    try:
        await cache.set("test", segment, value="grounded", ttl=timedelta(seconds=30))

        assert await cache.get("test", segment) == "grounded"
        remaining = await redis.client.ttl(namespaced_key(KeyRole.CACHE, "test", segment))
        assert 0 < remaining <= 30
    finally:
        await cache.take("test", segment)


async def test_a_missing_value_reads_as_none(redis: RedisConnection) -> None:
    assert await Cache(redis).get("test", uuid.uuid4().hex) is None


async def test_a_taken_value_is_had_once(redis: RedisConnection) -> None:
    """`take` is a read and a removal in one step: a one-time value (an OAuth state, a completion
    handle) is had by exactly one of two callers racing for it."""
    cache = Cache(redis)
    segment = uuid.uuid4().hex

    await cache.set("test", segment, value="x", ttl=timedelta(seconds=30))
    first, second = await asyncio.gather(cache.take("test", segment), cache.take("test", segment))

    assert {first, second} == {"x", None}
    assert await cache.get("test", segment) is None


@pytest.mark.parametrize("ttl", [timedelta(0), timedelta(seconds=-1)])
async def test_a_non_expiring_ttl_is_refused(redis: RedisConnection, ttl: timedelta) -> None:
    """A non-positive TTL is an absent one arriving one step later.

    The absent case cannot be tested because it cannot be written: `ttl` is a required
    keyword-only argument, so there is no call that omits it. That is the enforcement;
    this is the part of it that a value can still get wrong.
    """
    with pytest.raises(MissingTtlError):
        await Cache(redis).set("test", uuid.uuid4().hex, value="x", ttl=ttl)
