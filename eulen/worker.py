"""The `worker` process: ARQ configuration and the queue classes (§24.2, §32.7).

ARQ, asyncio-native and Redis-backed. Eulen's job workload is overwhelmingly I/O-bound
async — provider calls, HTTP fetches, database round-trips — where one asyncio worker
process handles hundreds of concurrent jobs, and where a prefork model would need a
process per concurrent Deep Research run. Jobs are ordinary `async def` functions calling
the same services the API calls, so there is no sync bridge anywhere.

**One worker process consumes one queue** (§24.2). The classes are separated precisely so
they can be scaled against each other, and a process that drained all of them would undo
that: a batch of ingestion jobs would sit ahead of a post-turn memory write that has to
complete in seconds. Which queue a process serves is therefore an argument to its entry
point — `python -m eulen.worker scheduled` — and not an environment variable, on the same
reasoning `eulen/scheduler.py` records for `SERVICE_ROLE`: it is a fact about which
command was run, not configuration a deployment can get wrong silently. The one refinement
is a class with two pools: `worker-long-running` also serves `LONG_RUNNING_AGENT`, through a
second ARQ worker of its own in the same process (`SERVED_WITH`, `serve`).

**A queue with no registered functions cannot start**, because ARQ raises on an empty
registry. That is asserted in `tests/eulen/test_worker.py` rather than described, and it
is why the `Procfile` carries an entry per queue that has jobs and nothing for the ones
that do not: an entry pointing at something that cannot start is a crash loop, and on
Railway it is a crash loop in a service that bills for it. Phase 3 registered the first
job — §5.1's disposable-domain list refresh, on the scheduled queue. Phase 4 adds
§19.2's webhook processing to the post-turn queue and its sweeper to the scheduled one,
so a second worker entry goes live.

**Collaborators are built in `on_startup` and disposed in `on_shutdown`.** ARQ hands
every job one `ctx` dict and constructs it itself, so there is no constructor to inject
through; building the database engine and the HTTP client inside the running loop is also
what keeps a module import from opening a connection pool.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import signal
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any, Final

import httpx2
from arq import ArqRedis
from arq.constants import in_progress_key_prefix
from arq.typing import WorkerSettingsBase
from arq.worker import Function, Retry, Worker, create_worker, func

from config import get_settings
from config.base import AppSettings, ServiceRole
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService, admitted_work_ceiling
from eulen.accounts.events.streams import build_streams, register_streams
from eulen.accounts.events.tinybird import build_cost_ledger_stream
from eulen.accounts.jobs import CONTEXT_METERING
from eulen.agent.account_rows import AgentAccountRows
from eulen.agent.jobs import CONTEXT_AGENT, run_council, run_deep_research
from eulen.agent.pictures import CONTEXT_PICTURES, ProviderPictures
from eulen.agent.queries import AgentQueries
from eulen.agent.runtime import build_agent_runtime
from eulen.agent.tasks import CONTEXT_TASKS, TaskCollaborators, run_scheduled_task
from eulen.analytics.account_export import AccountRows
from eulen.analytics.jobs import (
    CONTEXT_ANALYTICS,
    AnalyticsJobs,
    reconcile_cost_ledger,
    roll_usage_windows,
)
from eulen.analytics.manifest import MANIFEST as ANALYTICS
from eulen.analytics.sender import OutboxSender
from eulen.billing.account_rows import BillingAccountRows
from eulen.billing.factories import build_gateway, build_overage_rate
from eulen.billing.jobs import (
    CONTEXT_BILLING,
    CONTEXT_SEATS,
)
from eulen.billing.runtime import BillingRuntime
from eulen.billing.seats import SeatLifecycle
from eulen.billing.service import EventProcessor
from eulen.blocks import (
    Job,
    JobQueue,
    assess_extensions,
    queue_functions,
    require_available,
    require_registered,
)
from eulen.chat.agent_reads import register_agent_reads
from eulen.chat.ingestion import AttachmentIngestor, AttachmentStore
from eulen.chat.jobs import STATE_KEY as CONTEXT_CHAT
from eulen.chat.jobs import (
    extract_memory,
    generate_follow_ups,
    generate_title,
    maintain_work_record,
    run_turn,
)
from eulen.chat.runtime import ChatRuntime, build_chat_runtime
from eulen.chat.streaming import GenerationStream, NotificationStream, ThreadActivity
from eulen.data import register_dependencies
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.redis import BROKER_UNAVAILABLE, RedisConnection, queue_client
from eulen.inference.runtime import build_inference_runtime, register_inference_dependency
from eulen.kit.account_rows import KitAccountRows
from eulen.knowledge.corpus import build_embedder
from eulen.knowledge.external.jobs import (
    CONTEXT_KNOWLEDGE,
    RETRACTION_JOB_TIMEOUT_SECONDS,
    RetractionSweep,
    refresh_retractions,
)
from eulen.knowledge.external.reader import MarkupReader
from eulen.knowledge.ingestion.jobs import (
    CONTEXT_INGESTION,
    INGESTION_JOB_TIMEOUT_SECONDS,
    IngestionJobs,
    ingest_attachment,
    warm_up,
)
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.runtime import build_ingestion_runtime
from eulen.knowledge.jobs import (
    CONTEXT_CORPUS_RETENTION,
    CONTEXT_INGESTION_SWEEP,
    CorpusRetention,
    IngestionSweep,
)
from eulen.knowledge.runtime import build_knowledge_runtime
from eulen.observability import configure_observability
from eulen.observability.health import DependencyRegistry
from eulen.registry import MANIFESTS
from eulen.retention.account_rows import RetentionAccountRows
from eulen.retention.jobs import (
    CONTEXT_RETENTION,
    RetentionJobs,
    generate_weekly_recaps,
    page_budget,
)
from eulen.security.jobs import (
    CONTEXT_DATABASE,
    CONTEXT_HTTP,
    CONTEXT_SETTINGS,
)
from eulen.services.diagrams import MermaidRenderer
from eulen.services.mail import build_mailer
from eulen.services.notifications import UnsubscribeLinks, build_notifier
from eulen.workspace.account_rows import WorkspaceAccountRows
from eulen.workspace.card_generation import TaskCards
from eulen.workspace.cards import DueCards, ReviewedCards
from eulen.workspace.chat_reads import ChatReads
from eulen.workspace.indexing import LibraryIndexer
from eulen.workspace.ingestion import LibraryIngestor, LibraryStore
from eulen.workspace.jobs import STATE_KEY as CONTEXT_WORKSPACE_JOBS
from eulen.workspace.jobs import (
    WorkspaceJobs,
    ingest_library_item,
)
from eulen.workspace.reading import PagesRead
from eulen.workspace.runtime import build_secret_box

logger = logging.getLogger(__name__)


ACCOUNT_ROWS: Final[tuple[AccountRows, ...]] = (
    AgentAccountRows(),
    WorkspaceAccountRows(),
    BillingAccountRows(),
    RetentionAccountRows(),
    KitAccountRows(),
)
"""The blocks' shares of §25.4's account export (D6(a)), handed to `AnalyticsJobs`.

`analytics` sits beside `agent`, `workspace`, `billing` and `retention` and may not read their
tables, so each contributes its own; the export places them, in its own order, and refuses a set
that leaves a table it carries without a contributor. Composed here because the worker is where the
export runs."""

MAX_TRIES: Final = 5
"""Attempts before a job is abandoned.

§24.3 assumes at-least-once execution and requires every job to be idempotent, so a
retry is safe by design rather than by luck. Five bounded attempts with `retry_delay`'s
exponential backoff span roughly a minute of transient failure, which covers a provider
blip, a database failover or an upload still in flight without turning a genuine bug into
an unbounded retry loop. **The retrying is `retrying`'s, not ARQ's** — see there.
"""

RETRY_BASE_SECONDS: Final = 2.0
"""The first retry's delay; each later one doubles it."""

RETRY_CEILING_SECONDS: Final = 60.0
"""The longest any one retry waits, however many attempts came before it."""


def retry_delay(attempt: int) -> float:
    """How long to wait after failed attempt `attempt` (1-based): 2s, 4s, 8s, 16s…, capped."""
    return min(RETRY_BASE_SECONDS * 2.0 ** (attempt - 1), RETRY_CEILING_SECONDS)


CLAIM_TTL: Final = timedelta(seconds=60)
"""How long a running job's claim survives without being renewed.

ARQ marks a job it has picked up with an in-progress key, and another worker takes the job
over once that key lapses. ARQ sizes the key to the longest timeout a worker registers, so
one long-running job would make every job on that worker wait that long to be recovered
after a crash. `serve` makes it this instead, and each job renews its own (`claimed`): a
live job keeps its claim for as long as it runs, and a dead worker's jobs are taken over
within this."""

CLAIM_RENEW_INTERVAL: Final = timedelta(seconds=15)
"""How often a running job renews its claim: four times inside one `CLAIM_TTL`."""


@asynccontextmanager
async def claimed(ctx: dict[str, Any], *, stops: bool = True) -> AsyncIterator[None]:
    """Hold this job's ARQ claim, renewed every `CLAIM_RENEW_INTERVAL`, for the block.

    ARQ starts any queued job that has no claim, here or on another replica, and a job running
    twice at once does its work, and charges for it, twice. So one whose claim Redis will not
    renew is stopped before it lapses and runs again, as after a deploy. One that a second
    start cannot harm (`OUTLIVES_ITS_CLAIM`) goes on instead: `stops` is false.

    A context without ARQ's pool or job id — a job body called directly — holds no claim.
    """
    pool = ctx.get("redis")
    job_id = ctx.get("job_id")
    if not isinstance(pool, ArqRedis) or not isinstance(job_id, str):
        yield
        return
    key = in_progress_key_prefix + job_id
    milliseconds = int(CLAIM_TTL.total_seconds() * 1000)
    clock = asyncio.get_running_loop().time
    safe_for = (CLAIM_TTL - CLAIM_RENEW_INTERVAL).total_seconds()
    claim = asyncio.timeout(None)

    async def renew() -> None:
        safe_until = clock() + safe_for
        while True:
            await asyncio.sleep(CLAIM_RENEW_INTERVAL.total_seconds())
            asked = clock()
            try:
                await pool.psetex(key, milliseconds, b"1")
            except BROKER_UNAVAILABLE:
                logger.warning("Job claim renewal failed; retrying", exc_info=True)
                if stops:
                    claim.reschedule(safe_until)
            else:
                claim.reschedule(None)
                safe_until = asked + safe_for

    try:
        async with claim:
            renewing = asyncio.create_task(renew())
            try:
                yield
            finally:
                renewing.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await renewing
    except TimeoutError:
        if claim.expired():
            raise Retry from None
        raise


JOB_TIMEOUTS: Final[dict[Callable[..., Awaitable[Any]], int]] = {
    ingest_attachment: INGESTION_JOB_TIMEOUT_SECONDS,
    ingest_library_item: INGESTION_JOB_TIMEOUT_SECONDS,
    refresh_retractions: RETRACTION_JOB_TIMEOUT_SECONDS,
}
"""The jobs whose time limit is not `JOB_TIMEOUT_SECONDS`, and what it is.

The worker-wide ceiling is sized for the post-turn class; an upload that is a scanned book
chapter read a page at a time by a hosted service legitimately takes longer, and a job killed
mid-document is a student's action left open and their file `processing` until a sweep ends it. The
retraction sweep reads a feed of tens of thousands of notices."""


def retrying(
    job: Callable[..., Awaitable[Any]],
    *,
    timeout: timedelta | float | None = None,
    stops: bool = True,
) -> Function:
    """`job`, registered so that a failure is retried with backoff until its last attempt.

    **ARQ does not do this on its own, and this codebase assumed it did.** Measured against a
    real worker: a job raising an ordinary exception runs once and is abandoned, whatever
    `max_tries` says — only `arq.worker.Retry` is re-run, and only after the delay it carries,
    because ARQ has no backoff of its own. Every job here was written to "raise, and ARQ's
    bounded exponential backoff retries" — attachment and Library ingestion waiting for an
    upload still in flight, most visibly — so without this each of those failed for good on
    its first attempt, leaving its row `processing` and its action open.

    The last attempt re-raises the original error instead, so ARQ records the failure — and a
    job whose final attempt must leave a durable record (§24.3) recognises itself through
    `ctx["job_try"]` and takes its terminal path before raising at all. `Retry` raised by the
    job itself passes through untouched.

    The job runs under its renewed claim (`claimed`), and under `timeout` where one is given
    — ARQ's worker-wide `JOB_TIMEOUT_SECONDS` otherwise.
    """

    async def run(ctx: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        try:
            async with claimed(ctx, stops=stops):
                return await job(ctx, *args, **kwargs)
        except Retry:
            raise
        except Exception as error:
            attempt = int(ctx.get("job_try", 1))
            if attempt >= MAX_TRIES:
                raise
            delay = retry_delay(attempt)
            logger.warning(
                "Job attempt failed; it will be retried",
                exc_info=True,
                extra={
                    "job_name": job.__qualname__,
                    "job_try": attempt,
                    "retry_in_seconds": delay,
                },
            )
            raise Retry(defer=delay) from error

    run.__qualname__ = job.__qualname__
    run.__name__ = job.__name__
    run.__doc__ = job.__doc__
    return func(run, name=job.__qualname__, timeout=timeout)


def dispatched(job: Callable[[dict[str, Any]], Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """`job`, callable the way the due-work dispatcher calls every scheduled job.

    The dispatcher enqueues each due row's job with the row's id and its reference
    (`eulen/scheduler.py`, `Dispatcher._dispatch`). `run_scheduled_task` reads the id; the
    jobs that read a reference — the usage rollup and the recap sweep, whose successors carry
    the cursor between passes in it — are registered raw and listed in `READS_DUE_WORK_ID`. The
    recurring maintenance jobs, which find their own work, read neither. Those jobs took
    only `ctx`, so every one of them raised `TypeError` on every attempt and, rescheduling
    itself only on success, never ran again: the stalled-turn sweeper, the metering sweep,
    the outbox and the webhook sweep among them (`eval/launch/capacity_sim/REPORT.md` §6,
    F1). This accepts both and passes neither on.
    """

    async def run(
        ctx: dict[str, Any],
        _due_work_id: str | None = None,
        *,
        _due_work_reference: str | None = None,
    ) -> Any:
        return await job(ctx)

    run.__qualname__ = job.__qualname__
    run.__name__ = job.__name__
    run.__doc__ = job.__doc__
    return run


def worker_functions(queue: JobQueue, jobs: Sequence[Job], settings: AppSettings) -> list[Function]:
    """What a worker for `queue` registers: each of `jobs` — the queue's share of the enabled
    blocks' (`main`) — wrapped in `retrying`.

    A job that waits for provider capacity (`WAITS_FOR_ADMISSION`) is bounded by
    `admitted_work_ceiling` — the lifetime of the action it runs under — rather than by
    `JOB_TIMEOUT_SECONDS`, because waiting in §20.2's queue is the decided behaviour under
    load (§20.1), not a stuck job. A job with a limit of its own (`JOB_TIMEOUTS`) has that
    one. A scheduled job that does not read its due row's id is adapted to the dispatcher's
    call (`dispatched`).
    """
    ceiling = admitted_work_ceiling(settings)
    registered: list[Function] = []
    for job in jobs:
        callable_job = (
            dispatched(job) if queue is JobQueue.SCHEDULED and job not in READS_DUE_WORK_ID else job
        )
        timeout = ceiling if job in WAITS_FOR_ADMISSION else JOB_TIMEOUTS.get(job)
        registered.append(
            retrying(callable_job, timeout=timeout, stops=job not in OUTLIVES_ITS_CLAIM)
        )
    return registered


JOB_TIMEOUT_SECONDS: Final = 900
"""Ceiling on a single job that does not wait for provider capacity.

A job that exceeds it is not slow, it is stuck, and the honest failure state §14.1
requires is only reachable if something eventually declares it so. Jobs that do wait for
capacity are bounded by their action's lease instead (`worker_functions`): this used to apply to
them too, and under load it cancelled turns mid-answer and Council runs mid-deliberation for
having queued (`eval/launch/capacity_sim/REPORT.md` §4.3).
"""

ARQ_CONTEXT_KEYS: Final = frozenset({"redis", "job_id", "job_try", "enqueue_time", "score"})
"""The keys ARQ itself owns in the `ctx` dict, which application code must never write.

ARQ constructs the context and seeds it before `on_startup` runs: `redis` is the worker's
own `ArqRedis` pool (`arq.worker.Worker.main`), and `job_id`, `job_try`, `enqueue_time`
and `score` are merged in per job (`arq.worker.Worker.run_job`). Writing any of them
replaces something the framework put there for the jobs to use, and because ARQ reads its
pool from `self.pool` rather than back out of the context, the replacement is silent —
nothing raises, and the handle is simply gone. Named here so `_reserve_application_keys`
can refuse the collision at startup rather than leaving it to be noticed in production.
"""

_CONTEXT_REDIS: Final = "eulen_redis"
"""Key under which this process's own `RedisConnection` lives.

Private to the worker: it exists so `on_shutdown` can release the pool, and jobs
reach Redis through the collaborators built on top of it rather than through the raw
connection.

Deliberately **not** `"redis"`. That is ARQ's, and Eulen's client is a different object
for a different purpose — §4.4's text-decoding client against the framework's raw-bytes
pool. Two objects, two keys.
"""

CONTEXT_INFERENCE: Final = "inference"
"""Key under which this process's inference runtime lives, so shutdown can close it."""

_CONTEXT_READER: Final = "eulen_markup_reader"
"""Key under which the knowledge runtime's page-reading processes live, so shutdown can stop
them (`reader.MarkupReader`). Private to the worker, as `_CONTEXT_REDIS` is."""

KEEP_RESULT_SECONDS: Final = 3600
"""How long a job's result stays in Redis after it finishes.

Long enough for a client polling a long-running task to collect it, short enough that
Redis does not become the record of what ran. Redis is never the system of record
(§4.4); durable outcomes are written to Postgres by the job itself.
"""

APPLICATION_CONTEXT_KEYS: Final = frozenset(
    {
        CONTEXT_SETTINGS,
        CONTEXT_DATABASE,
        CONTEXT_HTTP,
        _CONTEXT_REDIS,
        _CONTEXT_READER,
        CONTEXT_BILLING,
        CONTEXT_SEATS,
        CONTEXT_METERING,
        CONTEXT_INFERENCE,
        CONTEXT_KNOWLEDGE,
        CONTEXT_CHAT,
        CONTEXT_INGESTION,
        CONTEXT_AGENT,
        CONTEXT_PICTURES,
        CONTEXT_TASKS,
        CONTEXT_WORKSPACE_JOBS,
        CONTEXT_RETENTION,
        CONTEXT_CORPUS_RETENTION,
        CONTEXT_INGESTION_SWEEP,
        CONTEXT_ANALYTICS,
    }
)
"""Every key `on_startup` writes, enumerated so the collision with ARQ's can be refused.

Each package that has jobs owns one key and declares its own name for it, which is what
keeps a job reading its collaborators without importing this module. The cost of that
arrangement is that no single place knew the whole set — so a key that happened to be
ARQ's could be added without anything noticing. This is that place.
"""


class ContextKeyCollisionError(RuntimeError):
    """`on_startup` was about to write over a key ARQ owns.

    A wiring defect rather than a runtime condition: it can only be reached by adding a
    context key that collides, and it is raised at startup so the process refuses to run
    instead of draining a queue with a framework handle it has destroyed.
    """

    def __init__(self, keys: frozenset[str]) -> None:
        self.keys = keys
        named = ", ".join(sorted(keys))
        super().__init__(
            f"The worker context keys {named} belong to ARQ. Writing them replaces what "
            "the framework put there for jobs to use; pick names of Eulen's own."
        )


def _reserve_application_keys() -> None:
    """Refuse a context key that is ARQ's before anything is written to it."""
    collisions = APPLICATION_CONTEXT_KEYS & ARQ_CONTEXT_KEYS
    if collisions:
        raise ContextKeyCollisionError(frozenset(collisions))


def worker_queue(ctx: dict[str, Any]) -> ArqRedis | None:
    """The pool ARQ built for this process, or `None` where the context carries none.

    ARQ seeds `ctx["redis"]` with its own `ArqRedis` before `on_startup` runs, and that
    pool's default queue is the one this process consumes — so a job enqueued through it
    lands on this worker's own queue without naming it (`arq.worker.Worker.main`). It is
    read rather than rebuilt: a second pool would be a second set of connections to the
    same Redis for no gain, and ARQ closes this one itself on shutdown.

    `None` is the honest answer for a context that never came from a running worker — a
    unit test calling `on_startup` directly. It degrades exactly as `ChatRuntime.queue`
    documents: post-turn follow-up work is skipped, never failed.
    """
    queue = ctx.get("redis")
    if isinstance(queue, ArqRedis):
        return queue
    logger.warning(
        "The worker context carries no ARQ pool; follow-up jobs will not be enqueued",
        extra={"queue_handle": type(queue).__name__},
    )
    return None


QUEUE_FUNCTIONS: Final[dict[JobQueue, tuple[Any, ...]]] = queue_functions(MANIFESTS)
"""Which jobs each queue serves, as every block's manifest declares them (`QueuedJob`).

Derived rather than written, so a job is listed once, by the block that owns it. The registry
is per queue rather than global, which is what makes "one worker consumes one queue"
enforceable: a job cannot be run by the wrong class of worker, because that worker never
registered it. Over every manifest, enabled or not, because it is also the map a dispatch is
named from (`JOB_QUEUES`); what one process registers is the enabled blocks' share of it, which
`main` derives the same way. An empty tuple is an honest statement that no block has put work
on that queue, and it is also what stops the corresponding process from starting.
"""

PIPELINE_JOBS: Final[frozenset[Callable[..., Awaitable[Any]]]] = frozenset(
    {ingest_attachment, ingest_library_item}
)
"""The jobs that run §10.3's ingestion pipeline: an attachment's and a Library upload's.

A worker builds the ingestion runtime only where one of these is registered (`on_startup`,
WP-R) — the long-running queue — because building it loads the document libraries to see that
they work, which no other queue's work touches. A job that reads the pipeline belongs here."""


def runs_the_pipeline(queues: Sequence[JobQueue] | None) -> bool:
    """Whether a worker serving `queues` runs one of `PIPELINE_JOBS` — as every manifest declares
    them, so a disabled block's job errs toward building. `None`, a caller that does not say
    which queues it serves (a test calling `on_startup` directly), builds everything."""
    if queues is None:
        return True
    return any(job in PIPELINE_JOBS for queue in queues for job in QUEUE_FUNCTIONS[queue])


WAITS_FOR_ADMISSION: Final[frozenset[Callable[..., Awaitable[Any]]]] = frozenset(
    {
        run_turn,
        extract_memory,
        generate_title,
        maintain_work_record,
        generate_follow_ups,
        run_deep_research,
        run_council,
        run_scheduled_task,
        generate_weekly_recaps,
    }
)
"""The jobs whose work passes through §20.2's admission, and so may legitimately wait: a turn, the
post-turn memory judge, title, work record and follow-up questions, Deep Research, Council, an
agent task's run and the weekly recap. A new job that calls the provider through
`MeteredInference` or `PlatformWork` belongs here, or `JOB_TIMEOUT_SECONDS` will cancel it for
having queued."""

OUTLIVES_ITS_CLAIM: Final[frozenset[Callable[..., Awaitable[Any]]]] = frozenset({run_turn})
"""The jobs that go on once their claim has lapsed (`claimed`). A turn claims its generation in
PostgreSQL first, so a second start finds nothing to do, and stopping the first would end an
answer somebody is reading."""

SERVED_WITH: Final[dict[JobQueue, tuple[JobQueue, ...]]] = {
    JobQueue.LONG_RUNNING: (JobQueue.LONG_RUNNING_AGENT,),
}
"""Queues a process serves beside the one its entry point names, each by an ARQ worker of
its own with its own concurrency (`serve`).

How a class gets a second pool without a second process: a process holds up to thirteen
Postgres connections whatever it runs, and the launch topology already uses 143 of the 185
there are (`OPERATIONS.md`, sizing). Its own entry point still runs a pool alone —
`python -m eulen.worker long_running_agent` — should one ever need scaling apart."""

READS_DUE_WORK_ID: Final[frozenset[Callable[..., Awaitable[Any]]]] = frozenset(
    {run_scheduled_task, roll_usage_windows, generate_weekly_recaps, reconcile_cost_ledger}
)
"""The scheduled jobs the dispatcher's injected arguments reach directly (`dispatched`).

`run_scheduled_task` reads the row id, and so does `roll_usage_windows`, as the name of the
pass its stream marker is kept under. `roll_usage_windows` and `generate_weekly_recaps`
read the row's reference, whose successor carries the cursor between their pages, and
`reconcile_cost_ledger` reads it for the day a retry row was scheduled for — the recurring
row names no day, and a retry must reconcile the day it exists for, not whichever day is
most recent by the time the stream reads again. All four are registered raw rather than
through the adapter, so both injected arguments are in their signatures."""

JOB_QUEUES: Final[dict[str, JobQueue]] = {
    function.__qualname__: queue
    for queue, functions in QUEUE_FUNCTIONS.items()
    for function in functions
}
"""The same registry read the other way: which queue each job is registered on.

Derived rather than written, so it cannot disagree with `QUEUE_FUNCTIONS`. Keyed on
`__qualname__` because that is the name ARQ registers a function under
(`arq.worker.func`), and therefore the name a caller has to enqueue it by.
"""


class UnregisteredJobError(KeyError):
    """A job was dispatched by a name no queue registers.

    A wiring defect: a job no worker registered is a job nothing will ever run, so the
    dispatch is refused rather than written to a list nothing reads. That is the failure
    ARQ's own default gives silently — an unnamed queue is `arq:queue`, which this system
    has no worker for — and it is the one this function exists to make impossible.
    """

    def __init__(self, job: str) -> None:
        self.job = job
        super().__init__(
            f"No queue registers a job named {job!r}. Declare it in its block's manifest "
            "(`QueuedJob`), or dispatch the name that is registered."
        )


def queue_of(job: str) -> str:
    """`queue_for`'s answer as the name ARQ takes — what `ChatRuntime.queue_of` is given, so
    the conversation layer names its dispatches from this registry without importing it."""
    return queue_for(job).value


def queue_for(job: str) -> JobQueue:
    """Which class of work a job belongs to.

    Every dispatch names its queue, because ARQ's default is its own `arq:queue` and no
    Eulen worker consumes that — an unnamed dispatch is a job written to a list nothing
    reads. Naming it from the registry rather than at the call site is what keeps the
    answer the same as the one the worker acted on when it registered the function.
    """
    try:
        return JOB_QUEUES[job]
    except KeyError as error:
        raise UnregisteredJobError(job) from error


class WorkerSettings(WorkerSettingsBase):
    """Job discipline shared by every worker, in the shape ARQ reads attributes from.

    A plain class rather than a dataclass or a settings model, because `arq.create_worker`
    reads class attributes off it directly. `functions`, `queue_name` and the Redis client
    are supplied per process by `serve` below and override what is here; what remains is
    the discipline §24.3 requires of every job regardless of which queue it runs on.
    """

    functions: tuple[Any, ...] = ()
    """Overridden per queue from the enabled blocks' registry (`main`). Empty here so that
    starting a worker without choosing a queue fails at construction rather than silently
    draining one."""

    queue_name: str = JobQueue.POST_TURN.value
    max_tries: int = MAX_TRIES
    job_timeout: int = JOB_TIMEOUT_SECONDS
    keep_result: int = KEEP_RESULT_SECONDS


async def on_startup(
    ctx: dict[str, Any],
    queues: Sequence[JobQueue] | None = None,
    served: frozenset[str] | None = None,
) -> None:
    """Build the collaborators every job in this process shares.

    **A disabled block's collaborators are not built** (`EULEN_MODULAR_MONOLITH.md` §5.3).
    `served` names the blocks the startup check passed, and is that check's answer when not
    given. Analytics is the one feature block a deployment can leave out: every other is needed
    by the kernel's own wiring, directly or through a block that is (`BlockManifest.needs`), so
    the check has already refused any deployment leaving one of them out.

    One database pool and one HTTP client per process, exactly as the `api` role does.
    Built here rather than at import so that a module import opens no sockets, and so
    that both live on the loop ARQ actually runs jobs on.

    The billing runtime is built from the same factories the API uses, so a plan change
    applied by a worker and one applied on a request are the same code reading the same
    configuration. Its `queue` is `None`: a worker processing an event has no reason to
    dispatch another one, and handing a job the means to enqueue itself is how a retry
    loop gets written by accident.

    **Nothing here writes a key ARQ owns.** The context this is handed is the framework's
    own, already carrying its pool and about to carry each job's identifiers, so every
    name written below is Eulen's and the guard refuses the process that gets that wrong.
    """
    _reserve_application_keys()
    queue = worker_queue(ctx)
    settings = worker_settings()
    if served is None:
        served = frozenset(block.name for block in require_available(MANIFESTS, settings))
    ctx[CONTEXT_SETTINGS] = settings
    ctx[CONTEXT_DATABASE] = Database(settings)
    # §21.4's honest identification, on the one client every outbound call shares — the same
    # reason and value as `eulen/main.py`. A worker reaches the academic providers too, so a
    # client that identified as nobody here would 403 against DOAJ's edge exactly as a bare
    # `httpx2` client does in the API process.
    ctx[CONTEXT_HTTP] = httpx2.AsyncClient(headers={"User-Agent": settings.fetch_user_agent})

    redis = RedisConnection(settings)
    ctx[_CONTEXT_REDIS] = redis
    gateway = build_gateway(settings, redis)
    # One bucket engine for the process: an overage grant and a metered spend move the same
    # Redis ledger, and registering its scripts twice would buy nothing.
    engine = BucketEngine(redis)

    # §11.3's memory judge and §18.3's titler run here, and both make model calls — so a
    # worker needs the same metered path the API has, built from the same factories
    # against the same configuration. Its `queue` is `None` for the reason the billing
    # runtime's is: handing a job the means to enqueue itself is how a retry loop gets
    # written by accident. The one exception is memory embedding, which the judge enqueues
    # for a fact it just wrote — so that queue is passed deliberately below.
    stream = build_cost_ledger_stream(settings, ctx[CONTEXT_HTTP])
    metering = CreditService(
        settings,
        engine,
        stream,
        database=ctx[CONTEXT_DATABASE],
        overage_purchasable=gateway.overage_price_id is not None and gateway.can_checkout,
    )
    # §18.5's metering sweep releases stranded actions through the same service.
    ctx[CONTEXT_METERING] = metering
    ctx[CONTEXT_BILLING] = BillingRuntime(
        gateway=gateway,
        processor=EventProcessor(gateway, build_overage_rate(settings), metering.movements),
        queue=None,
    )
    inference = build_inference_runtime(settings, ctx[CONTEXT_DATABASE], redis, metering)
    ctx[CONTEXT_INFERENCE] = inference
    knowledge = build_knowledge_runtime(
        settings, ctx[CONTEXT_DATABASE], redis, metering, ctx[CONTEXT_HTTP]
    )
    ctx[_CONTEXT_READER] = knowledge.reader
    # §32.40's retraction sweep runs here, on the scheduled queue. It is given the same
    # Crossref client the retrieval path uses rather than a second one, so both identify
    # Eulen with the same contact address in Crossref's polite pool (§21.4).
    # Its verification also asks OpenAlex, through the retrieval path's own provider, and files
    # the billed requests as Eulen's spend through the same metering service.
    ctx[CONTEXT_KNOWLEDGE] = RetractionSweep(
        database=ctx[CONTEXT_DATABASE],
        crossref=knowledge.crossref,
        openalex=knowledge.openalex,
        pacer=knowledge.pacer,
        metering=metering,
        interval=timedelta(hours=settings.retraction_refresh_hours),
    )
    # The superseded-chunk retention sweep, also on the scheduled queue, and the job that reads the
    # DOIs of files stored without them (§32.167). Each needs the database,
    # the bucket and nothing else: `knowledge/lifecycle.py` answers "is anything citing this" in
    # SQL, and "does any row name this page render" the same way — the bucket is only asked what
    # it holds, because a content address says nothing about who references it.
    storage = ObjectStorage(settings)
    ctx[CONTEXT_CORPUS_RETENTION] = CorpusRetention(
        database=ctx[CONTEXT_DATABASE],
        storage=storage,
        interval=timedelta(hours=settings.corpus_retention_sweep_hours),
        older_than_days=settings.corpus_retention_days,
        limit=settings.corpus_retention_sweep_limit,
    )
    # The stalled-ingestion sweep ends an upload nothing is working on, past the same lease the
    # stranded-action sweep releases its action at, so the two agree about when a job is dead.
    # The attachment half is `chat`'s row, so it is ended through chat's store (§4.3 B7).
    ctx[CONTEXT_INGESTION_SWEEP] = IngestionSweep(
        database=ctx[CONTEXT_DATABASE],
        horizon=timedelta(seconds=settings.metering_concurrency_lease_seconds),
        attachments=AttachmentStore(ctx[CONTEXT_DATABASE]),
        library=LibraryStore(ctx[CONTEXT_DATABASE]),
    )
    # §10.3's ingestion layer, shared by both of §24.1's ingestion jobs. Built once because
    # a structural parser holds a process with a loaded layout model and an OCR engine holds an
    # ONNX session; building either per job would reload the weights per job. **Only where an
    # ingestion job runs** (WP-R): building it loads the document libraries to see that they
    # work, so a worker serving none of `PIPELINE_JOBS` builds none, and every reader of it
    # fails loudly rather than finding nothing.
    ingestion = (
        build_ingestion_runtime(settings, ctx[CONTEXT_HTTP]) if runs_the_pipeline(queues) else None
    )
    if ingestion is None:
        logger.info("Ingestion runtime not built: this worker serves no ingestion job")
    ctx[CONTEXT_CHAT] = build_chat_runtime(
        settings,
        ctx[CONTEXT_DATABASE],
        redis,
        inference,
        knowledge,
        ingestion,
        storage,
        queue,
        queue_of,
        workspace=ChatReads(),
    )

    embedder = build_embedder(inference.gateway, settings.embedding_model)
    library_ingestor: LibraryIngestor | None = None
    if ingestion is not None:
        # One upload meter for both doors a student's file comes through — an attachment and
        # a Library upload admit the same action and run the same pipeline, so what reading
        # a file costs is charged in one place (`knowledge/ingestion/metering.py`).
        uploads = UploadMetering(
            credits=metering,
            database=ctx[CONTEXT_DATABASE],
            ocr_engine=ingestion.pipeline.ocr_engine_name,
            transcription_model=settings.transcription_model,
        )
        ctx[CONTEXT_INGESTION] = IngestionJobs(
            database=ctx[CONTEXT_DATABASE],
            queue_name=JobQueue.LONG_RUNNING.value,
            # The job needs its own retry ceiling: §24.3 requires a job that exhausts its
            # retries to write a durable failure record, and ARQ exposes no failure hook -- so
            # the last attempt has to recognise itself and take the terminal path rather than
            # raising into silence.
            max_tries=MAX_TRIES,
            attachments=AttachmentIngestor(
                database=ctx[CONTEXT_DATABASE],
                storage=storage,
                pipeline=ingestion.pipeline,
                grobid=ingestion.grobid,
                metering=uploads,
                english_configuration=settings.retrieval_text_search_config_en,
                arabic_configuration=settings.retrieval_text_search_config_ar,
                embedding_model=settings.embedding_model,
                embed=embedder,
            ),
        )
        library_ingestor = LibraryIngestor(
            database=ctx[CONTEXT_DATABASE],
            storage=storage,
            pipeline=ingestion.pipeline,
            grobid=ingestion.grobid,
            metering=uploads,
            english_configuration=settings.retrieval_text_search_config_en,
            arabic_configuration=settings.retrieval_text_search_config_ar,
            embedding_model=settings.embedding_model,
            embed=embedder,
        )

    # §12–§16.5, sharing every collaborator above rather than building a second
    # inference client, admission semaphore or knowledge registry (§0.3).
    agent_stream = GenerationStream(redis)
    agent_notifications = NotificationStream(redis)
    # §17.4's deliverer, shared by Council, agent tasks and §17's own jobs. One object,
    # because a notification that reached the stream from one construction and the mailer
    # from another would be two half-deliveries (`services/notifications.py`).
    mailer = build_mailer(settings, ctx[CONTEXT_HTTP])
    notifier = build_notifier(
        ctx[CONTEXT_DATABASE],
        agent_notifications,
        mailer,
        client_origin=settings.client_origin,
        unsubscribe=UnsubscribeLinks.from_settings(settings),
    )
    # §32.101's seat sweep: the seven-day notice goes out through the same deliverer, and the
    # fallback charge through the same gateway the webhook path records it with.
    ctx[CONTEXT_SEATS] = SeatLifecycle(
        database=ctx[CONTEXT_DATABASE],
        gateway=gateway,
        notifier=notifier,
        fallback_enabled=settings.institutional_card_fallback_enabled,
    )
    # §16.6: an identity provider's picture, fetched through the SSRF guard and re-encoded and
    # stored exactly as an upload is.
    ctx[CONTEXT_PICTURES] = ProviderPictures(
        database=ctx[CONTEXT_DATABASE], storage=storage, settings=settings
    )
    ctx[CONTEXT_AGENT] = build_agent_runtime(
        settings,
        ctx[CONTEXT_DATABASE],
        inference,
        knowledge,
        agent_stream,
        agent_notifications,
        notifier,
        ThreadActivity(redis),
        # The worker's own pool: a run the recovery sweep finds orphaned is dispatched
        # again from here, and a scheduled task that launches a Deep Research run
        # dispatches it (`agent/tasks.py`). Neither enqueues the job it is running.
        queue,
        queue_of=queue_of,
        max_tries=MAX_TRIES,
        # The embedder a chat turn ranks its retrieval with, so a run's searches have the
        # vector arm too; what each embedding cost is charged to the run (§18.9).
        embed=ctx[CONTEXT_CHAT].embed,
    )
    ctx[CONTEXT_TASKS] = TaskCollaborators(
        database=ctx[CONTEXT_DATABASE],
        client=inference.metered.client,
        structured=inference.metered.structured,
        admission=inference.metered.admission,
        knowledge=knowledge,
        notifications=agent_notifications,
        notifier=notifier,
        settings=settings,
        credits=metering,
        cards=TaskCards(),
        queue=queue,
        queue_of=queue_of,
        embed=ctx[CONTEXT_CHAT].embed,
    )

    # §16.1–§16.4, sharing the ingestion pipeline and Grobid client every ingestion job
    # already holds rather than loading a second structural parser (§32.28).
    diagrams = MermaidRenderer(
        browser_url=settings.diagram_render_browser_url,
        timeout_seconds=settings.diagram_render_timeout_seconds,
    )
    ctx[CONTEXT_WORKSPACE_JOBS] = WorkspaceJobs(
        database=ctx[CONTEXT_DATABASE],
        storage=storage,
        queue_name=JobQueue.LONG_RUNNING.value,
        ingestor=library_ingestor,
        http=ctx[CONTEXT_HTTP],
        english_configuration=settings.retrieval_text_search_config_en,
        arabic_configuration=settings.retrieval_text_search_config_ar,
        reference_manager_import_max_entries=settings.reference_manager_import_max_entries,
        zotero_client_id=settings.zotero_client_id,
        zotero_client_secret=settings.zotero_client_secret,
        mendeley_client_id=settings.mendeley_client_id,
        mendeley_client_secret=settings.mendeley_client_secret,
        mendeley_redirect_uri=settings.mendeley_redirect_uri,
        secrets=build_secret_box(settings),
        # A reference-manager import's entries are the student's material, so their
        # embeddings are the student's cost (`eulen.workspace.indexing`).
        indexer=LibraryIndexer(
            credits=metering,
            database=ctx[CONTEXT_DATABASE],
            embedding_model=settings.embedding_model,
            embed=embedder,
        ),
        # §22.4's record rung, over the client and pacing gate `build_knowledge_runtime`
        # already assembled, so an import's label comes from the same two registrants a turn's
        # candidates do rather than from a second pair of clients (§21.4).
        preprints=knowledge.preprints,
        # A Library upload's action is closed by its job, and the last attempt has to recognise
        # itself to close it rather than raise into silence.
        max_tries=MAX_TRIES,
        diagrams=diagrams,
        diagram_max_characters=settings.diagram_max_characters,
    )

    # §17's jobs. The notifier is built from the same three collaborators the `api`
    # process gives it — a notification that reached the stream from one process and the
    # mailer from another would be two half-deliveries (`services/notifications.py`).
    ctx[CONTEXT_RETENTION] = RetentionJobs(
        database=ctx[CONTEXT_DATABASE],
        notifier=notifier,
        # §18.9 Group A's path to the provider: the recap's phrasing call has no
        # triggering turn, so it goes through `MeteredInference.platform` on the same
        # metered layer everything else uses (§0.3).
        metered=inference.metered,
        # `workspace`'s counts, which `retention` may not import (D3(a)).
        cards=ReviewedCards(),
        pages=PagesRead(),
        due=DueCards(),
        # Inside the ceiling `worker_functions` cuts the sweep off at, so a page hands its
        # unfinished students on before its job could be cancelled.
        page_budget=page_budget(admitted_work_ceiling(settings)),
    )

    # §23 and §25.4. `register_streams` connects §4.5's retrieval-telemetry sink to the write
    # path a worker job takes — a turn and a scheduled task retrieve here — which is the same
    # registration the `api` process performs for its own paths.
    streams = build_streams(settings, ctx[CONTEXT_HTTP])
    register_streams(streams)

    # §17. The same registration the `api` process performs: a scheduled task's Dashboard
    # cards, the weekly recap's task lines and an export's title are all read in jobs that
    # run here, and `agent` is out of reach from the blocks by the layer contract
    # (`chat/agent_reads.py`).
    register_agent_reads(AgentQueries())
    if ANALYTICS.name in served:
        # §23.2's health snapshot reports what readiness probes (§25.5), so it is handed the same
        # four dependencies, registered over this process's own clients — the objects its jobs
        # actually use — rather than the API's global registry, which this process never fills.
        dependencies = DependencyRegistry()
        register_dependencies(
            settings, ctx[CONTEXT_DATABASE], redis, storage, registry=dependencies
        )
        register_inference_dependency(inference, registry=dependencies)
        ctx[CONTEXT_ANALYTICS] = AnalyticsJobs(
            database=ctx[CONTEXT_DATABASE],
            storage=storage,
            streams=streams,
            sender=OutboxSender(
                ctx[CONTEXT_HTTP],
                webhook_url=settings.track_a_webhook_url,
                secret=settings.track_a_shared_secret,
            ),
            credits=metering,
            account_rows=ACCOUNT_ROWS,
            redis=redis,
            dependencies=dependencies,
            admission=inference.metered.admission,
            # §18.8's disclosure ahead of the block reaches a student from the same pass that
            # reports their windows to Track A — two passes an hour apart could disagree, and
            # the one that did would be whichever ran second.
            notifier=notifier,
            # §24.3's terminal-failure rule reads the same number the queue retries on, so an
            # export is closed as `failed` by the attempt that is actually the last one.
            max_tries=MAX_TRIES,
        )

    # D5 for the extensions this process built (§5.3): each implementation's own answer, in one
    # line, and production stops here without one it cannot honestly run without — so a worker
    # that would accept a scanned upload and then refuse it never starts serving.
    assess_extensions(
        (block for block in MANIFESTS if block.name in served),
        (knowledge, ingestion, mailer, diagrams),
        settings,
    )


async def on_shutdown(ctx: dict[str, Any]) -> None:
    """Release what `on_startup` built."""
    # Unregistered before the HTTP client it holds is closed, so no in-flight job can
    # append to a stream over a client that is going away.
    register_streams(None)
    register_agent_reads(None)
    database = ctx.get(CONTEXT_DATABASE)
    if isinstance(database, Database):
        await database.dispose()
    chat = ctx.get(CONTEXT_CHAT)
    if isinstance(chat, ChatRuntime):
        await chat.hub.close()
    reader = ctx.get(_CONTEXT_READER)
    if isinstance(reader, MarkupReader):
        await reader.close()
    client = ctx.get(CONTEXT_HTTP)
    if isinstance(client, httpx2.AsyncClient):
        await client.aclose()
    inference = ctx.get(CONTEXT_INFERENCE)
    if inference is not None:
        await inference.metered.client.aclose()
        await inference.gateway.aclose()
    redis = ctx.get(_CONTEXT_REDIS)
    if isinstance(redis, RedisConnection):
        await redis.close()


class UnknownQueueError(ValueError):
    """The entry point was given a queue name that is not one of the work classes."""

    def __init__(self, name: str) -> None:
        self.name = name
        valid = ", ".join(queue.name.lower() for queue in JobQueue)
        super().__init__(f"{name!r} is not a work queue. Valid queues: {valid}.")


class EmptyQueueRegistryError(RuntimeError):
    """A worker was asked to serve a queue no enabled block puts jobs on.

    Raised here rather than left to ARQ, so the message names the queue and the reason
    instead of surfacing as a generic complaint about an empty function list from inside
    a library. Either no block declares work on the queue, or every block that does is
    disabled in this deployment.
    """

    def __init__(self, queue: JobQueue) -> None:
        self.queue = queue
        super().__init__(
            f"The {queue.name.lower()} queue has no jobs from an enabled block, so a worker "
            "for it would have nothing to do. Its Procfile entry stays out until a block "
            "puts work on it."
        )


def resolve_queue(name: str) -> JobQueue:
    """Turn an entry-point argument into one of the work classes."""
    try:
        return JobQueue[name.strip().upper()]
    except KeyError as error:
        raise UnknownQueueError(name) from error


def worker_settings() -> AppSettings:
    """Settings for this process, with the service role fixed rather than configured.

    The same reasoning `eulen/scheduler.py` records: the role answers "which process
    emitted this log line" during an incident, which is exactly when nobody can check
    what the environment was, so it is a fact about the entry point rather than a
    variable.
    """
    return get_settings().model_copy(update={"service_role": ServiceRole.WORKER})


def main(argv: Sequence[str] | None = None) -> int:
    """`python -m eulen.worker <queue>` (§30.1).

    The startup check runs before any queue is served: every enabled block must be able to run
    here (`eulen.blocks.require_available`), and the process registers the enabled blocks' jobs
    and no others — a disabled block's are not there — which `eulen.blocks.require_registered`
    checks before anything runs.
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1:
        raise UnknownQueueError(" ".join(arguments))

    queue = resolve_queue(arguments[0])
    queues = (queue, *SERVED_WITH.get(queue, ()))

    settings = worker_settings()
    configure_observability(settings)
    enabled = require_available(MANIFESTS, settings)
    registry = queue_functions(enabled)
    for served in queues:
        if not registry[served]:
            raise EmptyQueueRegistryError(served)
    require_registered(MANIFESTS, enabled, (job for jobs in registry.values() for job in jobs))
    logger.info(
        "Worker starting",
        extra={"work_queue": queue.name.lower(), "served_queues": [q.name.lower() for q in queues]},
    )
    asyncio.run(serve(queues, settings, registry, frozenset(block.name for block in enabled)))
    return 0


async def serve(
    queues: Sequence[JobQueue],
    settings: AppSettings,
    registry: Mapping[JobQueue, Sequence[Job]],
    blocks: frozenset[str],
) -> None:
    """Run one ARQ worker per queue in this process (`supervise`), each with its own jobs —
    `registry`'s, the enabled blocks' — and concurrency, all sharing one Redis pool and one
    `ctx`, so one database pool and one set of collaborators however many queues the process
    serves (`SERVED_WITH`). `blocks` names the enabled blocks, whose collaborators alone are
    built."""
    pool = queue_client(settings, queues[0].value)
    ctx: dict[str, Any] = {"redis": pool}
    workers = [
        create_worker(
            WorkerSettings,
            queue_name=served.value,
            functions=worker_functions(served, registry[served], settings),
            redis_pool=pool,
            ctx=ctx,
            handle_signals=False,
            **queue_discipline(served, settings),
        )
        for served in queues
    ]
    for worker in workers:
        worker.in_progress_timeout_s = CLAIM_TTL.total_seconds()
    warming: list[asyncio.Task[None]] = []

    async def startup(context: dict[str, Any]) -> None:
        await on_startup(context, queues, blocks)
        if (task := start_warm_up(queues, context)) is not None:
            warming.append(task)

    try:
        await supervise(workers, pool, ctx, startup=startup, shutdown=on_shutdown)
    finally:
        for task in warming:
            task.cancel()
        await asyncio.gather(*warming, return_exceptions=True)


def start_warm_up(queues: Sequence[JobQueue], ctx: dict[str, Any]) -> asyncio.Task[None] | None:
    """Start loading the structural parser's models, for the process that will use them
    (§32.89): the one serving the long-running queue, where uploads are ingested.

    Not the others: a post-turn or interactive worker would hold ~1.3 GB for work it never
    receives. The caller keeps the task, which is not awaited — see `jobs.warm_up`.
    """
    if JobQueue.LONG_RUNNING not in queues:
        return None
    return asyncio.create_task(warm_up(ctx))


Lifecycle = Callable[[dict[str, Any]], Awaitable[None]]

BROKER_RETRY_SECONDS: Final = 5.0
"""How long a worker that lost Redis waits before it polls again."""


async def poll_through_outages(worker: Worker) -> None:
    """Run `worker` until it is stopped, waiting out a Redis that does not answer.

    ARQ's loop ends on the first command Redis fails, and the platform restarts a process
    that ended with it only so many times: an outage longer than those restarts left the
    queue unread until somebody redeployed. The jobs already running are tasks of their own,
    so they go on for as long as their claims are good (`claimed`); one whose end Redis did
    not record is run again once its claim lapses.
    """
    while True:
        try:
            return await worker.async_run()
        except BROKER_UNAVAILABLE as error:
            logger.warning(
                "Redis is not answering; the worker will poll again",
                extra={
                    "work_queue": worker.queue_name,
                    "broker_error": type(error).__name__,
                    "retry_in_seconds": BROKER_RETRY_SECONDS,
                },
            )
        await asyncio.sleep(BROKER_RETRY_SECONDS)
        await _free_slots(worker)


async def _free_slots(worker: Worker) -> None:
    """Give `worker` back the slots an outage kept, before it polls again.

    ARQ takes a slot before it claims a job, and a claim Redis failed never returns it: after
    enough outages a worker would poll and take nothing. The jobs that ended meanwhile are
    collected here too, because ARQ's loop ends on each one whose end was not recorded.
    """
    ended = [worker.tasks.pop(job) for job, task in list(worker.tasks.items()) if task.done()]
    await asyncio.gather(*ended, return_exceptions=True)
    for _ in range(worker.job_counter - len(worker.tasks)):
        worker.job_counter -= 1
        worker.sem.release()


async def supervise(
    workers: Sequence[Worker],
    pool: ArqRedis,
    ctx: dict[str, Any],
    *,
    startup: Lifecycle,
    shutdown: Lifecycle,
) -> None:
    """What `arq.run_worker` does for one worker, done once for several sharing `pool` and
    `ctx`: build the collaborators, run every worker, cancel every running job on SIGTERM or
    SIGINT so ARQ redelivers it, wait for those to unwind, release the collaborators.

    A worker that stops on its own stops the others: a process half-serving its queues would
    look healthy while one of them went unread, and a failure is re-raised so the platform
    restarts the process rather than leaving it so. Redis not answering is no such failure
    (`poll_through_outages`).
    """
    loop = asyncio.get_running_loop()
    handled: list[signal.Signals] = []
    runs: dict[asyncio.Task[None], Worker] = {}
    stopped = False

    def stop(signum: signal.Signals) -> None:
        """ARQ's own shutdown, once for every worker: cancel its jobs, so ARQ redelivers
        them, and its polling."""
        nonlocal stopped
        if stopped:
            return
        stopped = True
        for run, worker in runs.items():
            worker.handle_sig(signum)
            run.cancel()

    try:
        await startup(ctx)
        for signum in (signal.SIGINT, signal.SIGTERM):
            # Absent on Windows, where an interrupt reaches `asyncio.run` instead and unwinds
            # through the `finally` below all the same.
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(signum, stop, signum)
                handled.append(signum)
        runs = {asyncio.create_task(poll_through_outages(worker)): worker for worker in workers}
        await asyncio.wait(runs, return_when=asyncio.FIRST_COMPLETED)
        stop(signal.SIGTERM)
        await asyncio.gather(*runs, return_exceptions=True)
        for run in runs:
            failure = None if run.cancelled() else run.exception()
            if failure is not None:
                raise failure
    finally:
        for signum in handled:
            loop.remove_signal_handler(signum)
        # A no-op after the path above; reached any other way — a cancellation of this
        # coroutine itself — the jobs still running are cancelled before they are awaited.
        stop(signal.SIGTERM)
        for worker in workers:
            await asyncio.gather(*worker.tasks.values(), return_exceptions=True)
            with contextlib.suppress(*BROKER_UNAVAILABLE):
                await pool.delete(worker.health_check_key)
        await shutdown(ctx)
        await pool.aclose(close_connection_pool=True)


def queue_discipline(queue: JobQueue, settings: AppSettings) -> dict[str, Any]:
    """What one pool overrides of `WorkerSettings` (§24.2, §7.9).

    §24.2's premise is one asyncio process running hundreds of I/O-bound jobs, and where the
    work is a provider call the bound is §20.2's admission in Redis, never a worker's slots:

    - **Interactive.** A student is watching every turn: `interactive_worker_max_jobs` at
      once, polled every `interactive_worker_poll_delay_seconds`.
    - **Post-turn.** A job makes at most one provider call at a time, so as many as the
      provider admits. At ARQ's ten the queue grew by 45 jobs a minute with 109 provider
      slots free, and memory extraction fell hours behind the conversation it learns from
      (`eval/launch/capacity_sim/REPORT.md` §11).
    - **Long-running agent.** A Council run makes `council_panelist_count` calls at once, so
      enough runs to fill every provider slot; more would only wait in admission.

    The long-running pool keeps ARQ's ten: it is bounded by memory (`JobQueue.LONG_RUNNING`).
    The scheduled class keeps ARQ's defaults too.
    """
    if queue is JobQueue.INTERACTIVE:
        return {
            "max_jobs": settings.interactive_worker_max_jobs,
            "poll_delay": settings.interactive_worker_poll_delay_seconds,
        }
    if queue is JobQueue.POST_TURN:
        return {"max_jobs": settings.inference_max_concurrency}
    if queue is JobQueue.LONG_RUNNING_AGENT:
        return {
            "max_jobs": math.ceil(
                settings.inference_max_concurrency / settings.council_panelist_count
            )
        }
    return {}


if __name__ == "__main__":
    sys.exit(main())
