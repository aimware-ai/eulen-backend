"""The `worker` process: ARQ configuration and the queue classes (§24.2, §32.7).

ARQ, asyncio-native and Redis-backed. Eulen's job workload is overwhelmingly I/O-bound
async — provider calls, HTTP fetches, database round-trips — where one asyncio worker
process handles hundreds of concurrent jobs, and where a prefork model would need a
process per concurrent Deep Research run. Jobs are ordinary `async def` functions calling
the same services the API calls, so there is no sync bridge anywhere.

**This process has no functions registered yet, and therefore cannot start yet.** That is
not an oversight and it is not a placeholder: ARQ raises at construction when its
registry is empty, and `tests/eulen/test_worker.py` asserts exactly that. The `Procfile`
consequently keeps `worker` commented, on the same reasoning Phase 1 recorded for the
three roles it left commented — an entry pointing at something that cannot start is a
crash loop, and on Railway it is a crash loop in a service that bills for it. The phase
that adds the first job uncomments the line in the same change.

What *is* usable today is everything around the registry, and the scheduler already
depends on it: the queue classes, the connection settings, and the retry discipline
§24.3 requires of every job.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Final

from arq.connections import RedisSettings

from config.base import AppSettings
from eulen.data.redis import KeyRole, RedisNotConfiguredError, namespaced_key


class JobQueue(StrEnum):
    """§24.1's four classes of work, one queue each.

    Separated so a batch of ingestion jobs cannot starve post-turn memory writes
    (§24.2). The four are not arbitrary groupings — they have different latency
    requirements, and mixing them puts a memory write that must complete in seconds
    behind a Deep Research run that legitimately takes minutes.

    Values are namespaced keys, so all four sit under §4.4's job-queue prefix. ARQ keeps
    its own bookkeeping — job payloads, results, retries — under its own `arq:` prefix,
    which it does not let a caller relocate; the queue names are the part that is Eulen's
    to place.
    """

    POST_TURN = namespaced_key(KeyRole.JOB_QUEUE, "post_turn")
    """Memory lifecycle, streak and recap counters, analytics, ledger writes. Seconds,
    and must not block the response."""

    LONG_RUNNING = namespaced_key(KeyRole.JOB_QUEUE, "long_running")
    """Deep Research, Council, agent tasks, attachment ingestion, exports, reference-
    manager import. Minutes."""

    SCHEDULED = namespaced_key(KeyRole.JOB_QUEUE, "scheduled")
    """Work the due-work dispatcher hands over (§24.4)."""

    BATCH = namespaced_key(KeyRole.JOB_QUEUE, "batch")
    """Book-library ingestion. Hours, and run from a separate image (§30.1)."""


MAX_TRIES: Final = 5
"""Attempts before a job is abandoned.

§24.3 assumes at-least-once execution and requires every job to be idempotent, so a
retry is safe by design rather than by luck. Five bounded attempts with ARQ's
exponential backoff spans roughly a minute of transient failure, which covers a provider
blip or a database failover without turning a genuine bug into an unbounded retry loop.
"""

JOB_TIMEOUT_SECONDS: Final = 900
"""Ceiling on a single job.

Sized for the longest legitimate unit of work in §24.1's long-running class rather than
for the common case. A job that exceeds it is not slow, it is stuck, and the honest
failure state §14.1 requires is only reachable if something eventually declares it so.
"""

KEEP_RESULT_SECONDS: Final = 3600
"""How long a job's result stays in Redis after it finishes.

Long enough for a client polling a long-running task to collect it, short enough that
Redis does not become the record of what ran. Redis is never the system of record
(§4.4); durable outcomes are written to Postgres by the job itself.
"""


def redis_settings(settings: AppSettings) -> RedisSettings:
    """ARQ's connection settings, from the same `REDIS_URL` everything else uses.

    ARQ builds its own connection pool rather than sharing `RedisConnection`'s, because
    it needs raw bytes for its pickled payloads while Eulen's own client decodes to text
    (§4.4). One URL, two pools, and no second variable.
    """
    if settings.redis_url is None:
        raise RedisNotConfiguredError
    return RedisSettings.from_dsn(settings.redis_url)


class WorkerSettings:
    """The `worker` process's configuration, in the shape ARQ's CLI expects.

    `arq eulen.worker.WorkerSettings` reads the class attributes directly, which is why
    this is a plain class rather than a dataclass or a settings model.
    """

    functions: tuple[Any, ...] = ()
    """The job registry. Empty until a phase adds a job; see this module's docstring for
    why that keeps the `Procfile` entry commented rather than merely idle."""

    queue_name: str = JobQueue.POST_TURN.value
    """The queue this worker consumes. §24.2 separates queues by class, and a worker
    consumes one — running the classes on separate workers is what lets them be scaled
    against each other, which is the reason for separating them at all."""

    max_tries: int = MAX_TRIES
    job_timeout: int = JOB_TIMEOUT_SECONDS
    keep_result: int = KEEP_RESULT_SECONDS
