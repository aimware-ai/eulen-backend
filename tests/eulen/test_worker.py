"""The `worker` process: one queue per process, and which queues can start (§24.2).

Two claims this module holds up, and they are opposite sides of one fact about ARQ.

**A queue with jobs registered starts, and gets a `Procfile` entry.** Phase 3 registers
the first job — §5.1's disposable-domain list refresh, on the scheduled queue — so
exactly one worker entry is live.

**A queue with none cannot start, and must not have one.** ARQ raises on an empty
registry, so an uncommented entry would be a crash loop in a service Railway bills for.
The constraint is asserted rather than described, because a comment in a `Procfile`
claiming something about a library is a comment that rots.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import dataclasses
import inspect
import logging
import math
import os
import signal
import subprocess
import sys
import uuid
from collections.abc import Callable, Coroutine, Mapping, Sequence
from datetime import timedelta
from typing import Any, Self
from unittest.mock import AsyncMock
from urllib.parse import urlsplit, urlunsplit

import httpx2
import pytest
from arq import ArqRedis
from arq.connections import RedisSettings, create_pool
from arq.constants import in_progress_key_prefix
from arq.worker import Function, Retry, Worker, create_worker, func

from config import Environment, get_settings, load_settings
from config.base import AppSettings, ServiceRole
from eulen import worker as worker_module
from eulen.accounts.credits import admitted_work_ceiling
from eulen.accounts.jobs import sweep_expired_grants, sweep_holds, watch_identity_provider
from eulen.agent.jobs import run_council, run_deep_research
from eulen.agent.pictures import ingest_provider_picture
from eulen.agent.recovery import sweep_agent_runs
from eulen.agent.tasks import run_scheduled_task
from eulen.analytics.jobs import (
    deliver_memory_events,
    deliver_outbound_events,
    reconcile_cost_ledger,
    roll_usage_windows,
    run_account_export,
    snapshot_health,
)
from eulen.billing.jobs import (
    process_stripe_event,
    sweep_departed_plans,
    sweep_institutional_seats,
    sweep_stripe_events,
)
from eulen.blocks import BlockManifest, JobQueue
from eulen.chat.jobs import STATE_KEY as CONTEXT_CHAT
from eulen.chat.jobs import (
    embed_memory,
    extract_memory,
    generate_follow_ups,
    generate_title,
    maintain_work_record,
    run_turn,
    sweep_stalled_turns,
)
from eulen.chat.runtime import IngestionNotBuiltError
from eulen.data.engine import Database
from eulen.data.redis import (
    BROKER_UNAVAILABLE,
    NAMESPACE,
    KeyRole,
    RedisConnection,
    queue_client,
)
from eulen.knowledge.external.jobs import refresh_retractions
from eulen.knowledge.ingestion.jobs import (
    CONTEXT_INGESTION,
    INGESTION_JOB_TIMEOUT_SECONDS,
    IngestionJobs,
    ingest_attachment,
)
from eulen.knowledge.jobs import (
    read_stated_dois,
    sweep_stalled_ingestions,
    sweep_superseded_chunks,
)
from eulen.registry import MANIFESTS
from eulen.retention.jobs import (
    generate_weekly_recaps,
    record_activity,
    record_card_review,
    record_reading,
    send_study_reminders,
)
from eulen.security.jobs import (
    CONTEXT_DATABASE,
    CONTEXT_HTTP,
    CONTEXT_SETTINGS,
    refresh_disposable_domains,
)
from eulen.worker import (
    APPLICATION_CONTEXT_KEYS,
    ARQ_CONTEXT_KEYS,
    CLAIM_TTL,
    JOB_QUEUES,
    JOB_TIMEOUT_SECONDS,
    JOB_TIMEOUTS,
    KEEP_RESULT_SECONDS,
    MAX_TRIES,
    PIPELINE_JOBS,
    QUEUE_FUNCTIONS,
    READS_DUE_WORK_ID,
    SERVED_WITH,
    WAITS_FOR_ADMISSION,
    ContextKeyCollisionError,
    EmptyQueueRegistryError,
    UnknownQueueError,
    UnregisteredJobError,
    WorkerSettings,
    claimed,
    main,
    on_shutdown,
    on_startup,
    poll_through_outages,
    queue_discipline,
    queue_for,
    queue_of,
    resolve_queue,
    retry_delay,
    retrying,
    runs_the_pipeline,
    supervise,
    worker_functions,
    worker_queue,
    worker_settings,
)
from eulen.workspace.jobs import STATE_KEY as CONTEXT_WORKSPACE_JOBS
from eulen.workspace.jobs import (
    IngestorNotBuiltError,
    import_mendeley,
    import_reference_file,
    import_zotero,
    ingest_library_item,
    render_export,
    sweep_exports,
    sweep_reference_connections,
)
from tests.conftest import REPOSITORY_ROOT, unreachable_broker


def test_the_classes_of_work_are_section_24_1s_four() -> None:
    """§24.1 names four classes of work that cannot run on a request, and they differ in
    kind rather than in degree — a turn a student is watching, seconds, minutes, recurring.
    The book-library batch is hours and is the `ingest` process, not a fifth queue. The
    long-running class has two pools (`LONG_RUNNING_AGENT`), one process."""
    assert {queue.name for queue in JobQueue} == {
        "INTERACTIVE",
        "POST_TURN",
        "LONG_RUNNING",
        "LONG_RUNNING_AGENT",
        "SCHEDULED",
    }


def test_the_interactive_queue_carries_the_turns_alone() -> None:
    """§7.9: nothing may sit ahead of a turn a student is waiting on."""
    assert QUEUE_FUNCTIONS[JobQueue.INTERACTIVE] == (run_turn,)


def test_each_pool_runs_as_many_jobs_as_its_bound_allows(
    database_settings: AppSettings,
) -> None:
    """Where the work is a provider call, admission is the bound and a worker's slots must not
    be (§24.2). At ARQ's ten, post-turn work fell hours behind with provider slots free and
    Councils backed up without bound (REPORT §11). Long-running work is bounded by memory and
    keeps ARQ's ten, as does the scheduled class."""
    provider = database_settings.inference_max_concurrency

    assert queue_discipline(JobQueue.INTERACTIVE, database_settings) == {
        "max_jobs": database_settings.interactive_worker_max_jobs,
        "poll_delay": database_settings.interactive_worker_poll_delay_seconds,
    }
    assert queue_discipline(JobQueue.POST_TURN, database_settings) == {"max_jobs": provider}
    agent = queue_discipline(JobQueue.LONG_RUNNING_AGENT, database_settings)
    assert agent == {"max_jobs": math.ceil(provider / database_settings.council_panelist_count)}
    assert agent["max_jobs"] * database_settings.council_panelist_count >= provider
    for queue in (JobQueue.LONG_RUNNING, JobQueue.SCHEDULED):
        assert queue_discipline(queue, database_settings) == {}


def test_the_conversation_layer_is_given_the_registrys_own_answer() -> None:
    """`ChatRuntime.queue_of` is this, so a dispatch from `eulen/chat` names exactly the
    queue that registers the job."""
    assert queue_of("run_turn") == JobQueue.INTERACTIVE.value
    assert queue_of("extract_memory") == JobQueue.POST_TURN.value
    assert queue_of("run_council") == JobQueue.LONG_RUNNING_AGENT.value
    assert queue_of("run_deep_research") == JobQueue.LONG_RUNNING_AGENT.value


@pytest.mark.parametrize("queue", list(JobQueue), ids=lambda queue: queue.name)
def test_every_queue_sits_under_the_job_queue_prefix(queue: JobQueue) -> None:
    """§4.4's first role. The development Redis is shared with Track A, so an
    unnamespaced queue name is two products' work in one list."""
    assert queue.value.startswith(f"{NAMESPACE}:{KeyRole.JOB_QUEUE.value}:")


def test_queue_names_are_distinct() -> None:
    """Two classes sharing a queue is the starvation §24.2 separates them to prevent —
    a batch of ingestion jobs ahead of a post-turn memory write."""
    assert len({queue.value for queue in JobQueue}) == len(JobQueue)


def test_every_queue_has_a_registry_entry() -> None:
    """Per queue rather than global, which is what makes "one worker consumes one queue"
    enforceable: a job cannot be run by the wrong class of worker, because that worker
    never registered it."""
    assert set(QUEUE_FUNCTIONS) == set(JobQueue)


def test_the_scheduled_queue_carries_the_recurring_platform_work() -> None:
    """§24.1 puts list refreshes, outbox-style retries and the retraction refresh in the
    scheduled class, and §24.4 gives the system one mechanism to dispatch them through.

    Phase 3's disposable-domain refresh (§5.1), Phase 4's Stripe-event sweeper (§19.2) —
    which is what makes the webhook's dispatch an optimisation rather than a single point
    of loss — Phase 8's retraction sweep (§32.40), which is what makes "retracted
    sources are excluded from grounding entirely" stay true after the day Eulen first saw
    a paper — and Phase 10's scheduled-task dispatch (§14.2), the one job on this queue
    that is not a system-owned recurring sweep but a per-student row the generic
    due-work mechanism claims all the same.

    Phase 12 adds four: §17.3's weekly recap sweep, §23.3's outbox drain — the "outbox-
    style retries" §24.1 already anticipated — §25.3's metrics snapshot, and §4.5's usage
    rollup. §11.6's memory event log has a drain of its own beside §23.3's, so a memory write
    only records its event and never waits on the sink. Every one is a recurring system-owned
    row seeded by the dispatcher at startup (§24.4), and every one schedules its own successor
    before it does any work.

    §10.3.6's corpus retention sweep joins them: superseding a chunk rather than deleting
    one keeps a released answer's citation resolvable, and this is what stops the text it
    retains growing without bound. It is the one row on this queue seeded *due in a day*
    rather than immediately — nothing is wrong while it has not run.

    §18.5's hold sweep returns what metered work left open — a settled turn's retention, a
    hold a dead process stranded — and §25.2's nightly reconciliation compares the cost
    ledger with its analytical copy. The agent-run recovery sweep dispatches again the Deep
    Research runs and Council sessions that no worker holds and no job in the queue will pick
    up (`eulen/agent/recovery.py`). The identity watch inspects the key set the provider
    publishes (§5.2), because the provider rotates inside its own container and that document
    is the one thing a student's sign-in depends on that this deployment can observe.

    §16.4's export sweep moves a rendered export past its seven-day download window to
    `expired`, and ends a render no worker finished, so nothing sits `pending` for ever
    (§24.3). The reference-connection sweep is the newest: the deletion hook
    (`connections.departure`) removes a deleted account's reference-manager connections when
    the deletion runs, and this finds the ones it never saw — the row first, so the credential
    stops existing whether or not the vendor answers (`eulen/workspace/jobs.py`). The departure
    sweep does the same for a deleted account's own plan: the deletion asks Stripe to end it, and
    this asks again until Stripe has confirmed it will (`eulen/billing/departures.py`).

    §19.7's grant sweep ends each plan staff gave free once its date has passed
    (`eulen/accounts/grants.py`).
    """
    assert set(QUEUE_FUNCTIONS[JobQueue.SCHEDULED]) == {
        refresh_disposable_domains,
        sweep_stripe_events,
        sweep_institutional_seats,
        sweep_departed_plans,
        refresh_retractions,
        run_scheduled_task,
        generate_weekly_recaps,
        send_study_reminders,
        deliver_outbound_events,
        deliver_memory_events,
        snapshot_health,
        roll_usage_windows,
        sweep_superseded_chunks,
        sweep_stalled_ingestions,
        read_stated_dois,
        sweep_exports,
        sweep_reference_connections,
        sweep_stalled_turns,
        sweep_holds,
        sweep_agent_runs,
        reconcile_cost_ledger,
        watch_identity_provider,
        sweep_expired_grants,
    }


def test_the_post_turn_queue_carries_the_work_that_follows_an_answer() -> None:
    """§24.1's post-turn class is "seconds, must not block the response".

    That is the latency contract a payment already acknowledged needs on its way to a
    student's entitlements (§19.2), and it is the same contract the three jobs Phase 6
    adds are built around: §11.3 puts memory extraction "asynchronously, after the turn
    completes — never in the response path", and a title and an embedding are both work a
    student is already reading an answer while it happens.

    Phase 12's activity roll joins them (§17.2): it is one upsert keyed on the local day,
    and it belongs here rather than in the turn because a streak must never be something a
    student waits on.
    """
    assert set(QUEUE_FUNCTIONS[JobQueue.POST_TURN]) == {
        process_stripe_event,
        extract_memory,
        generate_title,
        embed_memory,
        maintain_work_record,
        # §7.11: the questions beneath a finished answer, at Eulen's own cost.
        generate_follow_ups,
        record_activity,
        record_card_review,
        record_reading,
        # §16.6: an identity provider's picture, fetched after the request that noticed it.
        ingest_provider_picture,
    }


def test_the_long_running_queue_carries_the_interactive_attachment_path() -> None:
    """§24.1's long-running class is minutes, with a student waiting.

    Phase 9's interactive attachment path is the first job in it: §7.7 makes ingestion
    asynchronous and an attachment usable in a turn only once it is `ready`, which is a
    latency contract measured in seconds-to-minutes rather than in the post-turn class's
    "must not block the response". Phase 10's Deep Research and Council runs join it for
    the same reason (§24.1: "Deep Research, Council, agent tasks... Minutes."), and Phase
    11's Library ingestion, reference-manager import and export renders join it for the
    same reason again (§24.1: "...attachment ingestion, exports, reference-manager
    import. Minutes.").

    Phase 12's account export joins them (§25.4): assembling one account's complete record
    is minutes of queries and a zip, and the one thing it must not be is a request-time
    operation.
    """
    assert set(QUEUE_FUNCTIONS[JobQueue.LONG_RUNNING]) == {
        ingest_attachment,
        ingest_library_item,
        import_zotero,
        import_mendeley,
        import_reference_file,
        render_export,
        run_account_export,
    }


def test_deep_research_and_council_have_a_pool_of_their_own() -> None:
    """§24.1's long-running class still — served by `worker-long-running` — but in a pool
    sized to the provider rather than to memory, so twenty-minute Councils neither back up
    behind ARQ's ten slots nor hold an upload a student is waiting on behind them."""
    assert QUEUE_FUNCTIONS[JobQueue.LONG_RUNNING_AGENT] == (run_deep_research, run_council)
    assert SERVED_WITH == {JobQueue.LONG_RUNNING: (JobQueue.LONG_RUNNING_AGENT,)}


def test_book_library_ingestion_is_a_process_not_a_queue() -> None:
    """§24.1's batch class is hours, from a separate image (§30.1), and that is the
    run-and-release `ingest` process — not a queue.

    It was once also a registered job on a `batch` queue that nothing enqueued, with the
    worker-wide 900-second limit, no visual embedder and its own copy of the ingestor's
    assembly. A second way to run the same pipeline that could not complete a book is a defect
    waiting for the day someone enqueued it, so there is one: `python -m eulen.knowledge.ingest`.
    """
    assert {queue.name for queue in JobQueue} == {
        "INTERACTIVE",
        "POST_TURN",
        "LONG_RUNNING",
        "LONG_RUNNING_AGENT",
        "SCHEDULED",
    }
    registered = {job.__qualname__ for functions in QUEUE_FUNCTIONS.values() for job in functions}
    assert "ingest_book_library" not in registered


def test_an_upload_ingestion_has_a_longer_time_limit_than_a_memory_write(
    settings: AppSettings,
) -> None:
    """A scanned upload is read a page at a time by a hosted service; the worker-wide limit
    sized for the post-turn class would kill it mid-document, with the student's credits held
    and their file `processing` until a sweep found it."""
    assert JOB_TIMEOUTS[ingest_attachment] == INGESTION_JOB_TIMEOUT_SECONDS
    assert INGESTION_JOB_TIMEOUT_SECONDS > JOB_TIMEOUT_SECONDS
    registered = {
        function.name: function.timeout_s
        for function in worker_functions(
            JobQueue.LONG_RUNNING, QUEUE_FUNCTIONS[JobQueue.LONG_RUNNING], settings
        )
    }
    assert registered["ingest_attachment"] == INGESTION_JOB_TIMEOUT_SECONDS
    assert registered["ingest_library_item"] == INGESTION_JOB_TIMEOUT_SECONDS


def test_the_retraction_sweep_has_time_to_read_the_whole_feed() -> None:
    """Tens of thousands of notices at Crossref's pace do not fit the worker-wide limit, and a
    sweep cut short every time would never learn all that is retracted (§32.40)."""
    assert JOB_TIMEOUTS[refresh_retractions] > JOB_TIMEOUT_SECONDS


def test_every_queue_class_now_has_work() -> None:
    """Every class has work — §24.1's four since Phase 9, and §7.9's turns since it.

    An empty tuple was an honest statement while it was true; asserting that none remains
    is what stops a later phase reintroducing one by accident and disabling a process.
    """
    assert all(QUEUE_FUNCTIONS[queue] for queue in JobQueue)


def test_the_shared_settings_class_registers_nothing_itself() -> None:
    """`functions` is supplied per process from `QUEUE_FUNCTIONS`, so starting a worker
    without choosing a queue fails at construction rather than silently draining one."""
    assert WorkerSettings.functions == ()


@pytest.mark.parametrize("queue", list(JobQueue), ids=lambda queue: queue.name)
def test_a_queue_resolves_from_its_entry_point_argument(queue: JobQueue) -> None:
    """`python -m eulen.worker scheduled`. An argument rather than an environment
    variable, on the same reasoning the scheduler records for its role: it is a fact
    about which command ran, not configuration a deployment can get wrong silently."""
    assert resolve_queue(queue.name.lower()) is queue
    assert resolve_queue(f"  {queue.name.upper()}  ") is queue


@pytest.mark.parametrize("argument", ["", "postturn", "everything", "post-turn"])
def test_an_unrecognised_queue_names_the_valid_ones(argument: str) -> None:
    with pytest.raises(UnknownQueueError) as raised:
        resolve_queue(argument)

    assert "scheduled" in str(raised.value)


@pytest.mark.parametrize("argv", [[], ["scheduled", "extra"]])
def test_the_entry_point_requires_exactly_one_queue(argv: list[str]) -> None:
    with pytest.raises(UnknownQueueError):
        main(argv)


def test_starting_a_worker_for_an_empty_queue_says_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raised here rather than left to ARQ, so the message names the queue and the
    reason instead of surfacing as a generic complaint from inside a library.

    Every queue carries work, so the guard is exercised the one way a queue can still empty
    now that a worker registers the enabled blocks' jobs alone: every block with work on it
    disabled. That keeps the refusal a tested path rather than a remembered one.
    """

    def without_post_turn_work(
        manifests: Sequence[BlockManifest], settings: AppSettings
    ) -> tuple[BlockManifest, ...]:
        return tuple(
            manifest
            for manifest in manifests
            if all(entry.queue is not JobQueue.POST_TURN for entry in manifest.jobs)
        )

    monkeypatch.setattr(worker_module, "require_available", without_post_turn_work)
    monkeypatch.setattr(worker_module, "configure_observability", lambda settings: None)

    with pytest.raises(EmptyQueueRegistryError) as raised:
        main(["post_turn"])

    assert "post_turn" in str(raised.value)


def test_a_disabled_blocks_jobs_are_not_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    """A disabled block is absent from the worker too (founder, 2026-10-30): `main` registers
    the enabled blocks' jobs and hands `serve` their names, so `analytics` switched off — the
    block a deployment can disable (§5.3) — takes its sweeps off the scheduled queue and its
    export off the long-running one while every other block's work is still served, and the
    boot check passes on what is left."""
    served: list[tuple[Mapping[JobQueue, Sequence[Any]], frozenset[str]]] = []
    analytics = next(manifest for manifest in MANIFESTS if manifest.name == "analytics")
    jobs = {entry.job for entry in analytics.jobs}

    async def record(
        queues: tuple[JobQueue, ...],
        settings: AppSettings,
        registry: Mapping[JobQueue, Sequence[Any]],
        blocks: frozenset[str],
    ) -> None:
        served.append((registry, blocks))

    monkeypatch.setattr(
        worker_module,
        "MANIFESTS",
        tuple(
            dataclasses.replace(manifest, enabled=lambda _settings: False)
            if manifest is analytics
            else manifest
            for manifest in MANIFESTS
        ),
    )
    monkeypatch.setattr(worker_module, "configure_observability", lambda settings: None)
    monkeypatch.setattr(worker_module, "serve", record)

    assert main(["scheduled"]) == 0

    [(registry, blocks)] = served
    assert blocks == {manifest.name for manifest in MANIFESTS} - {"analytics"}
    assert set(registry[JobQueue.SCHEDULED]) == set(QUEUE_FUNCTIONS[JobQueue.SCHEDULED]) - jobs
    assert not jobs & set(registry[JobQueue.LONG_RUNNING])


def test_arq_refuses_a_worker_with_no_functions() -> None:
    """Why a queue no enabled block puts work on gets no `Procfile` entry, shown at the library.

    `main` raises `EmptyQueueRegistryError` for such a queue before `serve` builds any worker, so
    the entry stays out and nothing ever starts it. This asserts the failure that guard pre-empts —
    ARQ refuses a worker with no functions — rather than a comment claiming it. If ARQ ever stopped
    raising here, the guard would be standing in front of nothing, and this test would say so by
    failing.
    """
    with pytest.raises(RuntimeError, match="at least one function"):
        Worker(functions=[], queue_name=JobQueue.LONG_RUNNING.value)


def _procfile_entries() -> dict[str, str]:
    procfile = (REPOSITORY_ROOT / "Procfile").read_text(encoding="utf-8")
    live = [line for line in procfile.splitlines() if line.strip() and not line.startswith("#")]
    return {line.split(":", 1)[0].strip(): line.split(":", 1)[1].strip() for line in live}


def test_the_procfile_activates_exactly_the_queues_that_have_jobs() -> None:
    """The other half of the same fact, both ways round.

    An entry pointing at something that cannot start is a crash loop, and on Railway it
    is a crash loop in a service that bills for it. An entry *missing* for a queue that
    has work is work nothing runs.
    """
    entries = _procfile_entries()
    named = {
        resolve_queue(command.rsplit(" ", 1)[1])
        for name, command in entries.items()
        if name.startswith("worker")
    }
    live_queues = {
        queue.name.lower() for entry in named for queue in (entry, *SERVED_WITH.get(entry, ()))
    }

    assert live_queues == {
        queue.name.lower() for queue, functions in QUEUE_FUNCTIONS.items() if functions
    }


def test_the_always_on_roles_are_live() -> None:
    entries = _procfile_entries()

    assert "api" in entries
    assert "scheduler" in entries


def test_job_discipline_is_bounded_in_every_direction() -> None:
    """§24.3 assumes at-least-once execution, which is only safe if each bound is finite.

    Unbounded retries turn a genuine bug into an unbounded retry loop; an unbounded
    timeout means a stuck job is never declared stuck, and §14.1's honest failure state
    is only reachable if something eventually declares it.
    """
    assert 0 < MAX_TRIES < 10
    assert JOB_TIMEOUT_SECONDS > 0
    assert KEEP_RESULT_SECONDS > 0


# ------------------------------------------------------ what every job in a process shares ---


def test_only_the_long_running_queue_runs_the_ingestion_pipeline() -> None:
    """WP-R builds the ingestion runtime only where `PIPELINE_JOBS` run, so the set must be
    exactly the jobs that run the pipeline, and they must all sit on one queue — the one whose
    worker builds it."""
    assert {ingest_attachment, ingest_library_item} == PIPELINE_JOBS
    assert set(QUEUE_FUNCTIONS[JobQueue.LONG_RUNNING]) >= PIPELINE_JOBS

    assert runs_the_pipeline(None)
    assert runs_the_pipeline((JobQueue.LONG_RUNNING, JobQueue.LONG_RUNNING_AGENT))
    for queue in (JobQueue.INTERACTIVE, JobQueue.POST_TURN, JobQueue.SCHEDULED):
        assert not runs_the_pipeline((queue,)), queue.name
    assert not runs_the_pipeline((JobQueue.LONG_RUNNING_AGENT,))


@pytest.mark.parametrize(
    "queues",
    [(JobQueue.INTERACTIVE,), (JobQueue.POST_TURN,), (JobQueue.SCHEDULED,)],
    ids=lambda queues: queues[0].name,
)
async def test_a_worker_with_no_ingestion_job_builds_no_ingestion_runtime(
    monkeypatch: pytest.MonkeyPatch,
    database_settings: AppSettings,
    redis_url: str,
    queues: tuple[JobQueue, ...],
) -> None:
    """WP-R (founder, 2026-10-30): the interactive, post-turn and scheduled workers serve no job
    that runs the pipeline, so they build none — and every reader of it refuses loudly rather
    than finding nothing."""
    monkeypatch.setenv("DATABASE_URL", database_settings.database_url or "")
    monkeypatch.setenv("REDIS_URL", redis_url)
    get_settings.cache_clear()

    context: dict[str, Any] = {}
    try:
        await on_startup(context, queues)
        assert CONTEXT_INGESTION not in context
        assert context[CONTEXT_CHAT].ingestion is None
        with pytest.raises(IngestionNotBuiltError):
            context[CONTEXT_CHAT].require_ingestion()
        assert context[CONTEXT_WORKSPACE_JOBS].ingestor is None
        with pytest.raises(IngestorNotBuiltError):
            context[CONTEXT_WORKSPACE_JOBS].require_ingestor()
    finally:
        await on_shutdown(context)
        get_settings.cache_clear()


async def test_the_long_running_worker_builds_the_ingestion_runtime(
    monkeypatch: pytest.MonkeyPatch, database_settings: AppSettings, redis_url: str
) -> None:
    """The worker that runs `PIPELINE_JOBS` builds the pipeline once and hands the same one to
    both doors a file comes through, as before WP-R."""
    monkeypatch.setenv("DATABASE_URL", database_settings.database_url or "")
    monkeypatch.setenv("REDIS_URL", redis_url)
    get_settings.cache_clear()

    context: dict[str, Any] = {}
    try:
        await on_startup(context, (JobQueue.LONG_RUNNING, JobQueue.LONG_RUNNING_AGENT))
        ingestion = context[CONTEXT_CHAT].require_ingestion()
        assert isinstance(context[CONTEXT_INGESTION], IngestionJobs)
        assert context[CONTEXT_INGESTION].attachments.pipeline is ingestion.pipeline
        assert context[CONTEXT_WORKSPACE_JOBS].require_ingestor().pipeline is ingestion.pipeline
    finally:
        await on_shutdown(context)
        get_settings.cache_clear()


async def test_startup_builds_the_collaborators_a_job_needs(
    monkeypatch: pytest.MonkeyPatch, database_settings: AppSettings, redis_url: str
) -> None:
    """ARQ hands every job one `ctx` dict and constructs it itself, so there is no
    constructor to inject through. Building the database engine and the HTTP client here
    rather than at import is also what keeps a module import from opening a pool."""
    monkeypatch.setenv("DATABASE_URL", database_settings.database_url or "")
    monkeypatch.setenv("REDIS_URL", redis_url)
    get_settings.cache_clear()

    context: dict[str, Any] = {}
    try:
        await on_startup(context)
        assert isinstance(context[CONTEXT_DATABASE], Database)
        assert isinstance(context[CONTEXT_HTTP], httpx2.AsyncClient)
        assert isinstance(context[CONTEXT_SETTINGS], AppSettings)
        assert context[CONTEXT_DATABASE].engine is not None
    finally:
        await on_shutdown(context)
        get_settings.cache_clear()


async def test_shutdown_releases_what_startup_built(
    monkeypatch: pytest.MonkeyPatch, database_settings: AppSettings, redis_url: str
) -> None:
    """A worker that leaked a connection pool per deploy would exhaust the database's
    connection limit on the deploy that doubled its replicas."""
    monkeypatch.setenv("DATABASE_URL", database_settings.database_url or "")
    monkeypatch.setenv("REDIS_URL", redis_url)
    get_settings.cache_clear()

    context: dict[str, Any] = {}
    await on_startup(context)
    client = context[CONTEXT_HTTP]
    try:
        await on_shutdown(context)
    finally:
        get_settings.cache_clear()

    assert client.is_closed


async def test_shutdown_is_safe_against_a_startup_that_never_ran() -> None:
    """ARQ calls `on_shutdown` even when startup failed part-way, so it must not be the
    thing that turns a startup failure into an unreadable one."""
    await on_shutdown({})


def test_the_service_role_is_a_fact_about_the_entry_point() -> None:
    """`SERVICE_ROLE` is threaded into every log line so one stream is separable by role
    (§30.1). Leaving it to the environment would mean a deployment that forgot it
    produced a worker whose every line claims to be the API — and the whole point of the
    field is to answer "which process emitted this" during an incident, which is exactly
    when nobody can check what the environment was."""
    get_settings.cache_clear()
    try:
        assert worker_settings().service_role is ServiceRole.WORKER
    finally:
        get_settings.cache_clear()


def test_the_worker_process_starts(database_settings: AppSettings, redis_url: str) -> None:
    """`python -m eulen.worker scheduled` — the `Procfile` entry — actually runs.

    The same reasoning the scheduler's own subprocess test records: a `Procfile` line
    pointing at something that cannot start is a crash loop, and on Railway it is a crash
    loop in a service that bills for it. Asserting that the empty queues cannot start and
    *assuming* the scheduled one can would be half a check.

    Run as a real subprocess, so its coverage is not counted here — the value is that the
    deployment manifest is verified rather than believed.
    """
    environment = {
        **os.environ,
        "EULEN_ENV": Environment.LOCAL.value,
        "DATABASE_URL": database_settings.database_url or "",
        "REDIS_URL": redis_url,
        "PYTHONUNBUFFERED": "1",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "eulen.worker", "scheduled"],
        cwd=REPOSITORY_ROOT,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert process.stdout is not None

    started = False
    try:
        for _ in range(200):
            line = process.stdout.readline()
            if not line:
                break
            if "Worker starting" in line or "redis_version" in line:
                started = True
                break
        assert started, "the worker did not report starting"
        assert process.poll() is None, "the worker exited instead of running"
    finally:
        process.terminate()
        process.wait(timeout=30)


# ------------------------------------------- whose keys are whose in ARQ's `ctx` ---
#
# The defect this section exists for: `on_startup` wrote Eulen's own `RedisConnection`
# to `ctx["redis"]`, which is ARQ's, and read the queue back out of `ctx["redis_pool"]`,
# which is nothing's. Neither raised. The first replaced the framework's pool with an
# object of a different type; the second returned `None` every time, so every worker in
# production ran with `ChatRuntime.queue is None` and §11.4's embedding job — whose only
# producer is the memory judge running inside that same worker — was never enqueued.
#
# Both halves are asserted against a real ARQ worker rather than a hand-built dict,
# because a dict is exactly what the defect looked correct against.


def _queue_name_for_test() -> str:
    """A queue of this test's own, under §4.4's prefix.

    Unique per run because the development Redis is shared — with Track A, and with
    whatever else is pointed at it — so a fixed name would be two runs draining one list.
    """
    return f"{JobQueue.POST_TURN.value}:test:{uuid.uuid4().hex}"


JobFn = Callable[..., Coroutine[Any, Any, str]]


async def _drain(
    redis_url: str,
    queue_name: str,
    functions: dict[str, JobFn],
    *,
    lifecycle: bool,
) -> None:
    """Enqueue `probe` and run a real burst worker until the queue is empty.

    `burst=True` is what makes this a test rather than a process: the worker polls, runs
    what it finds, and returns — through the same `main`, `_poll_iteration` and `run_job`
    a deployed worker uses, so the context under test is the one ARQ actually builds.

    Registered through `arq.worker.func` with an explicit name because ARQ derives one
    from `__qualname__` otherwise, and these jobs are closures — a registry keyed on
    `_probe.<locals>.probe` would never match what the pool enqueued.
    """
    settings = RedisSettings.from_dsn(redis_url)
    pool = await create_pool(settings, default_queue_name=queue_name)
    try:
        await pool.enqueue_job("probe")
        worker = Worker(
            functions=[func(job, name=name) for name, job in functions.items()],
            queue_name=queue_name,
            redis_settings=settings,
            burst=True,
            poll_delay=0.05,
            max_tries=MAX_TRIES,
            on_startup=on_startup if lifecycle else None,
            on_shutdown=on_shutdown if lifecycle else None,
        )
        try:
            await worker.async_run()
        finally:
            await worker.close()
    finally:
        await pool.aclose()


def _probe(record: dict[str, Any]) -> JobFn:
    """A job that records the context it was handed."""

    async def probe(ctx: dict[str, Any], *_: str) -> str:
        record["ctx"] = dict(ctx)
        return "probed"

    return probe


def test_the_application_writes_no_key_arq_owns() -> None:
    """The invariant the whole section is about, stated once.

    Each package with jobs declares its own context key, which is what lets a job read
    its collaborators without importing the worker — and it is also why no single place
    knew the whole set until `APPLICATION_CONTEXT_KEYS` existed. This is that place, and
    this is the assertion that makes adding a colliding one a failing test rather than a
    silent loss of the framework's pool.
    """
    assert not (APPLICATION_CONTEXT_KEYS & ARQ_CONTEXT_KEYS)


def test_every_key_on_startup_writes_is_in_the_declared_set() -> None:
    """`APPLICATION_CONTEXT_KEYS` is what the collision guard reasons over; `on_startup` is
    what actually writes the context. This keeps the two in step **without a database**.

    `test_startup_leaves_arqs_pool_where_arq_put_it` proves the same agreement against a
    running worker, but it needs Postgres and Redis — so a key added to `on_startup` and not
    to the set would otherwise be caught only on a machine running both. `CONTEXT_CORPUS_
    RETENTION` was exactly that: written by `on_startup`, absent from the set, and the seam
    between two branches that each changed one side of it. Reading the source here makes the
    omission a red test on every run, on any machine.
    """
    tree = ast.parse((REPOSITORY_ROOT / "eulen" / "worker.py").read_text(encoding="utf-8"))
    written = {
        target.slice.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Subscript)
        and isinstance(target.value, ast.Name)
        and target.value.id == "ctx"
        and isinstance(target.slice, ast.Name)
    }
    assert written, "the scan found no `ctx[...]` writes in `eulen/worker.py`; it is stale"

    missing = {getattr(worker_module, name) for name in written} - APPLICATION_CONTEXT_KEYS
    assert not missing, (
        f"`on_startup` writes {sorted(missing)}, which `APPLICATION_CONTEXT_KEYS` does not "
        "declare; the collision guard cannot refuse a key it does not know about"
    )


async def test_the_keys_arq_owns_are_the_ones_it_actually_sets(redis_url: str) -> None:
    """`ARQ_CONTEXT_KEYS` read off a running worker rather than off the documentation.

    A constant naming another library's private arrangement is a constant that rots, and
    the cost of it rotting here is the defect this section exists for. So the set is
    compared against what ARQ puts in a real job's `ctx` — with no `on_startup`, so
    nothing of Eulen's is in it.
    """
    record: dict[str, Any] = {}
    await _drain(redis_url, _queue_name_for_test(), {"probe": _probe(record)}, lifecycle=False)

    assert set(record["ctx"]) == ARQ_CONTEXT_KEYS


async def test_startup_refuses_a_context_key_that_is_arqs(
    monkeypatch: pytest.MonkeyPatch, database_settings: AppSettings, redis_url: str
) -> None:
    """The guard, exercised against a registry made to collide.

    Raised before anything is written, so a process that would have destroyed ARQ's pool
    refuses to start instead of draining a queue with a handle it has replaced. Asserted
    with a forced collision because the real set has none — which is the point, and also
    why the refusal would otherwise be a path nobody ever ran.
    """
    monkeypatch.setenv("DATABASE_URL", database_settings.database_url or "")
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setattr(
        "eulen.worker.APPLICATION_CONTEXT_KEYS", APPLICATION_CONTEXT_KEYS | {"redis"}
    )
    get_settings.cache_clear()

    try:
        with pytest.raises(ContextKeyCollisionError) as raised:
            await on_startup({})
    finally:
        get_settings.cache_clear()

    assert raised.value.keys == frozenset({"redis"})
    assert "redis" in str(raised.value)


async def test_startup_leaves_arqs_pool_where_arq_put_it(
    monkeypatch: pytest.MonkeyPatch, database_settings: AppSettings, redis_url: str
) -> None:
    """The first half of the defect, from inside a running worker.

    `ctx["redis"]` is ARQ's `ArqRedis`, and Eulen's own `RedisConnection` is somewhere
    else entirely — two objects for two purposes (§4.4's text-decoding client against the
    framework's raw-bytes pool), and therefore two keys.
    """
    monkeypatch.setenv("DATABASE_URL", database_settings.database_url or "")
    monkeypatch.setenv("REDIS_URL", redis_url)
    get_settings.cache_clear()

    record: dict[str, Any] = {}
    try:
        await _drain(redis_url, _queue_name_for_test(), {"probe": _probe(record)}, lifecycle=True)
    finally:
        get_settings.cache_clear()

    context = record["ctx"]
    assert isinstance(context["redis"], ArqRedis)
    assert [key for key, value in context.items() if isinstance(value, RedisConnection)]
    # What `on_startup` actually wrote, against what it declares it writes. This is what
    # keeps `APPLICATION_CONTEXT_KEYS` honest: the guard can only refuse a collision among
    # the keys it knows about, so a key added to `on_startup` and not to that set would be
    # unguarded — and this is the test that fails when that happens.
    assert set(context) == ARQ_CONTEXT_KEYS | APPLICATION_CONTEXT_KEYS


async def test_a_job_can_enqueue_follow_up_work_onto_its_own_queue(
    monkeypatch: pytest.MonkeyPatch, database_settings: AppSettings, redis_url: str
) -> None:
    """The second half, and the one that was costing §11.4 its embeddings.

    §11.3's memory judge enqueues `embed_memory` for a fact it just wrote, and it is the
    only thing that ever enqueues it — so a worker whose runtime carries no queue does not
    degrade, it drops that job class entirely. The queue is therefore asserted to be a
    real pool, built for *this* worker. The judge names `embed_memory`'s queue through
    `ChatRuntime.queue_of`; what this proves is the handle it names it on — a pool that
    reaches the broker and that enqueued work actually runs from.

    Proved by running the follow-up rather than by inspecting the handle — the burst
    worker drains what the probe enqueued, so `enqueued` being filled is the second job
    having actually executed on the queue under test.
    """
    monkeypatch.setenv("DATABASE_URL", database_settings.database_url or "")
    monkeypatch.setenv("REDIS_URL", redis_url)
    get_settings.cache_clear()

    queue_name = _queue_name_for_test()
    record: dict[str, Any] = {}
    enqueued: list[str] = []

    async def probe(ctx: dict[str, Any], *_: str) -> str:
        runtime = ctx[CONTEXT_CHAT]
        record["queue"] = runtime.queue
        assert runtime.queue is not None
        await runtime.queue.enqueue_job("follow_up")
        return "probed"

    async def follow_up(ctx: dict[str, Any], *_: str) -> str:
        enqueued.append(str(ctx["job_id"]))
        return "followed"

    try:
        await _drain(
            redis_url, queue_name, {"probe": probe, "follow_up": follow_up}, lifecycle=True
        )
    finally:
        get_settings.cache_clear()

    assert isinstance(record["queue"], ArqRedis)
    assert record["queue"].default_queue_name == queue_name
    assert len(enqueued) == 1


def test_a_context_from_no_running_worker_carries_no_queue(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`None` rather than a second pool, and said out loud.

    The absence is a real state — `ChatRuntime.queue` is `ArqRedis | None` and §11.6's
    posture is that post-turn work is skipped, never failed — but it is also exactly what
    the defect looked like from the inside for two phases, so it is logged rather than
    absorbed.
    """
    with caplog.at_level("WARNING", logger="eulen.worker"):
        assert worker_queue({}) is None

    assert "no ARQ pool" in caplog.text


async def test_shutdown_releases_eulens_connection_and_leaves_arqs_alone(
    monkeypatch: pytest.MonkeyPatch, database_settings: AppSettings, redis_url: str
) -> None:
    """Moving the key must not have moved what `on_shutdown` releases.

    Eulen's own connection is still closed — a worker that leaked one per deploy would
    exhaust Redis's client limit on the deploy that doubled its replicas — and ARQ's pool
    is not, because ARQ closes that itself in `Worker.close()`. Closing it here would be a
    double close of a handle the framework still owns.
    """
    monkeypatch.setenv("DATABASE_URL", database_settings.database_url or "")
    monkeypatch.setenv("REDIS_URL", redis_url)
    get_settings.cache_clear()

    closed: list[RedisConnection] = []
    release = RedisConnection.close

    async def record_close(self: RedisConnection) -> None:
        closed.append(self)
        await release(self)

    pool_closes: list[ArqRedis] = []

    async def record_pool_close(self: ArqRedis, *arguments: Any, **keywords: Any) -> None:
        pool_closes.append(self)

    settings = load_settings(Environment.TEST).model_copy(update={"redis_url": redis_url})
    pool = queue_client(settings)
    context: dict[str, Any] = {"redis": pool}
    try:
        await on_startup(context)
        monkeypatch.setattr(RedisConnection, "close", record_close)
        monkeypatch.setattr(ArqRedis, "aclose", record_pool_close)
        await on_shutdown(context)
        monkeypatch.undo()
    finally:
        await pool.aclose()
        get_settings.cache_clear()

    assert len(closed) == 1
    assert pool_closes == []


# ------------------------------------------ every dispatch names the queue it means ---
#
# The second defect this module exists for, and the larger one. The API's client has no
# queue of its own, so its default is ARQ's `arq:queue` (`arq.constants`), and every dispatch
# there omitted `_queue_name` — so a turn's memory extraction, a Deep Research run, an
# attachment ingestion and a Stripe event were all written to a list no Eulen worker
# consumes. Nothing raised, because writing to a queue nobody reads is a successful write.
#
# The scheduler was the only dispatcher that named its queue (`eulen/scheduler.py`), which
# is why recurring work ran and nothing else did.


def test_every_registered_job_maps_to_the_queue_that_registers_it() -> None:
    """`JOB_QUEUES` is `QUEUE_FUNCTIONS` read the other way, and must stay so.

    Derived rather than written precisely so the two cannot disagree — a hand-kept second
    table is how a job ends up dispatched to a queue whose worker never registered it,
    which is the same "nothing will ever run this" outcome by a different route.
    """
    derived = {
        function.__qualname__: queue
        for queue, functions in QUEUE_FUNCTIONS.items()
        for function in functions
    }
    assert derived == JOB_QUEUES
    assert len(JOB_QUEUES) == sum(len(functions) for functions in QUEUE_FUNCTIONS.values())


@pytest.mark.parametrize("queue", list(JobQueue), ids=lambda queue: queue.name)
def test_a_registered_job_resolves_to_its_own_class(queue: JobQueue) -> None:
    for function in QUEUE_FUNCTIONS[queue]:
        assert queue_for(function.__qualname__) is queue


@pytest.mark.parametrize("job", ["", "embed_memories", "arq:queue", "ingest_attachments"])
def test_an_unregistered_job_is_refused_rather_than_dispatched(job: str) -> None:
    """A job no queue registers is a job nothing will ever run.

    Refusing the dispatch is what turns that into a visible failure instead of ARQ's own
    silent one — an unnamed queue is `arq:queue`, and a successful write to a list nothing
    reads looks exactly like work being done.
    """
    with pytest.raises(UnregisteredJobError) as raised:
        queue_for(job)

    assert raised.value.job == job


def _dispatch_sites() -> list[tuple[str, int, bool]]:
    """Every `.enqueue_job(...)` in `eulen/`, and whether it names its queue.

    Parsed rather than matched, because a regex over source counts the word in a comment
    and misses a call split across lines — and this assertion is only worth having if it
    is exact.
    """
    sites: list[tuple[str, int, bool]] = []
    for path in sorted((REPOSITORY_ROOT / "eulen").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            if not isinstance(function, ast.Attribute) or function.attr != "enqueue_job":
                continue
            named = any(keyword.arg == "_queue_name" for keyword in node.keywords)
            sites.append((path.relative_to(REPOSITORY_ROOT).as_posix(), node.lineno, named))
    return sites


def test_every_dispatch_in_the_application_names_its_queue() -> None:
    """The regression, asserted over the source rather than over one call path.

    A behavioural test proves the site it exercises and says nothing about the eleven it
    does not, and eleven of the twelve were wrong. So the claim is made about all of them
    at once: `_queue_name` is present at every dispatch, with no exemption.

    There used to be one — `eulen/chat/jobs.py`'s `embed_memory` dispatch, left to the
    worker pool's default queue because naming it would have meant importing the worker
    that imports it. The conversation layer now names its dispatches through the resolver
    the worker injects (`ChatRuntime.queue_of`, §7.9), so that one is named too.
    """
    unnamed = [(path, line) for path, line, named in _dispatch_sites() if not named]

    assert unnamed == []


DISPATCHING_MODULES: frozenset[str] = frozenset(
    {
        "eulen/agent/pictures.py",
        "eulen/agent/runs.py",
        "eulen/analytics/router.py",
        "eulen/billing/router.py",
        "eulen/chat/attachment_router.py",
        "eulen/chat/conductor.py",
        "eulen/chat/runtime.py",
        "eulen/data/redis.py",
        "eulen/knowledge/ingestion/jobs.py",
        "eulen/scheduler.py",
        "eulen/workspace/export_router.py",
        "eulen/workspace/jobs.py",
        "eulen/workspace/cards_router.py",
        "eulen/workspace/library_router.py",
        "eulen/workspace/reference_manager_router.py",
    }
)
"""Every module in `eulen/` that hands work to the broker."""


def test_the_parse_finds_every_module_that_dispatches() -> None:
    """A guard on the guard above: a parse that found nothing would also find nothing
    unnamed, and would pass while asserting the opposite of what it claims.

    Asserted as the exact set of dispatching modules rather than a count of call sites. A
    count moves whenever two sites are folded into one helper, which is a refactor rather
    than a regression, and says nothing about *where* the parse looked; the set fails on an
    empty parse, on a module the parse stopped seeing, and on a new dispatching module
    nobody acknowledged here.
    """
    assert {path for path, _, _ in _dispatch_sites()} == DISPATCHING_MODULES


async def test_a_dispatch_lands_on_eulens_queue_and_not_arqs(redis_url: str) -> None:
    """The same claim, once, against real Redis.

    The client is built exactly as `eulen/main.py` builds the API's, naming no queue, so
    what this measures is the defect's actual mechanism: the default that was silently in
    force at every API dispatch for as long as the routers omitted `_queue_name`.
    """
    settings = load_settings(Environment.TEST).model_copy(update={"redis_url": redis_url})
    pool = queue_client(settings)
    target = f"{queue_for('extract_memory').value}:test:{uuid.uuid4().hex}"
    try:
        assert pool.default_queue_name == "arq:queue"

        job = await pool.enqueue_job("extract_memory", str(uuid.uuid4()), _queue_name=target)
        assert job is not None
        try:
            assert await pool.zcard(target) == 1
            assert await pool.zscore("arq:queue", job.job_id) is None
        finally:
            await pool.zrem(target, job.job_id)
            await pool.delete(f"arq:job:{job.job_id}")
    finally:
        await pool.aclose()


# ------------------------------------------------------------------------ retrying ---


async def _run_burst(redis_url: str, functions: list[Function], job: str) -> None:
    """Enqueue `job` and drain it with a real burst worker, retries included."""
    settings = RedisSettings.from_dsn(redis_url)
    queue_name = f"{NAMESPACE}:test:{uuid.uuid4().hex}"
    pool = await create_pool(settings, default_queue_name=queue_name)
    try:
        await pool.enqueue_job(job)
        worker = Worker(
            functions=functions,
            queue_name=queue_name,
            redis_settings=settings,
            burst=True,
            poll_delay=0.05,
            max_tries=MAX_TRIES,
        )
        try:
            await worker.async_run()
        finally:
            await worker.close()
    finally:
        await pool.aclose()


async def test_arq_itself_never_retries_an_ordinary_exception(redis_url: str) -> None:
    """The premise `retrying` exists for, pinned so it cannot quietly change under us.

    Every job in this codebase was written to raise and be retried "by ARQ's bounded
    exponential backoff". Against a real worker a job raising an ordinary exception runs
    exactly once, whatever `max_tries` says.
    """
    attempts: list[int] = []

    async def flaky(ctx: dict[str, Any]) -> str:
        attempts.append(int(ctx["job_try"]))
        raise RuntimeError("the upload has not arrived yet")

    await _run_burst(redis_url, [func(flaky, name="flaky")], "flaky")

    assert attempts == [1]


async def test_a_failed_attempt_is_retried_until_the_job_succeeds(redis_url: str) -> None:
    """Registered through `retrying`, the same job is re-run — with backoff — until it works."""
    attempts: list[int] = []

    async def flaky(ctx: dict[str, Any]) -> str:
        attempts.append(int(ctx["job_try"]))
        if len(attempts) < 3:
            raise RuntimeError("the upload has not arrived yet")
        return "done"

    flaky.__qualname__ = "flaky"
    await _run_burst(redis_url, [retrying(flaky)], "flaky")

    assert attempts == [1, 2, 3]


async def test_the_last_attempt_raises_the_original_error() -> None:
    """So ARQ records the failure, and nothing is re-queued past the ceiling."""

    async def broken(ctx: dict[str, Any]) -> str:
        raise LookupError("still missing")

    wrapped = retrying(broken).coroutine

    with pytest.raises(Retry) as retried:
        await wrapped({"job_try": 1})
    assert isinstance(retried.value.__cause__, LookupError)
    assert retried.value.defer_score == retry_delay(1) * 1000

    with pytest.raises(LookupError):
        await wrapped({"job_try": MAX_TRIES})


async def test_a_retry_the_job_asked_for_itself_passes_through_unchanged() -> None:
    async def deferring(ctx: dict[str, Any]) -> str:
        raise Retry(defer=90)

    with pytest.raises(Retry) as retried:
        await retrying(deferring).coroutine({"job_try": 1})

    assert retried.value.defer_score == 90_000


def test_the_backoff_doubles_and_is_bounded() -> None:
    delays = [retry_delay(attempt) for attempt in range(1, 10)]

    assert delays[:4] == [2.0, 4.0, 8.0, 16.0]
    assert max(delays) == 60.0
    # Across the attempts the ceiling allows, the whole wait is about a minute (§24.3).
    assert sum(retry_delay(attempt) for attempt in range(1, MAX_TRIES)) == 30.0


@pytest.mark.parametrize("queue", [queue for queue in JobQueue if QUEUE_FUNCTIONS[queue]])
def test_every_job_a_worker_registers_is_wrapped_under_its_own_name(
    queue: JobQueue, settings: AppSettings
) -> None:
    """The name ARQ runs is the name `queue_for` dispatches by, and every one retries."""
    registered = worker_functions(queue, QUEUE_FUNCTIONS[queue], settings)

    assert [function.name for function in registered] == [
        job.__qualname__ for job in QUEUE_FUNCTIONS[queue]
    ]
    assert all(function.coroutine.__qualname__ == function.name for function in registered)


# ------------------------------------------------- the dispatcher's call (F1) ---


def test_every_scheduled_job_accepts_the_dispatchers_arguments() -> None:
    """The dispatcher passes every scheduled job its due row's id *and* its reference.

    Pinned here because the two drifted once: the maintenance jobs took only `ctx`, raised
    `TypeError` on every attempt, and — rescheduling themselves only on success — never ran
    again (`eval/launch/capacity_sim/REPORT.md` §6, F1). The jobs that read the reference
    today are the usage rollup and the recap sweep, whose successors carry their cursors in it.
    """
    for job in QUEUE_FUNCTIONS[JobQueue.SCHEDULED]:
        parameters = list(inspect.signature(job).parameters)
        if job in READS_DUE_WORK_ID:
            # Registered raw, so the call the dispatcher makes is the signature's own
            # problem: `ctx`, the row id positionally, the reference by its exact name.
            assert parameters[0] == "ctx", job.__qualname__
            assert len(parameters) == 3, job.__qualname__
            assert parameters[2] == "_due_work_reference", job.__qualname__
        else:
            assert parameters == ["ctx"], job.__qualname__


async def test_a_ctx_only_scheduled_job_runs_when_dispatched_with_its_row(
    redis_url: str, settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end on a real worker, enqueued exactly as the dispatcher enqueues."""
    ran: list[dict[str, Any]] = []

    async def maintenance(ctx: dict[str, Any]) -> str:
        ran.append(ctx)
        return "swept"

    functions = worker_functions(JobQueue.SCHEDULED, (maintenance,), settings)
    redis_settings_ = RedisSettings.from_dsn(redis_url)
    queue_name = f"{NAMESPACE}:test:{uuid.uuid4().hex}"
    pool = await create_pool(redis_settings_, default_queue_name=queue_name)
    try:
        due_work_id = str(uuid.uuid4())
        await pool.enqueue_job(
            maintenance.__qualname__,
            due_work_id,
            _queue_name=queue_name,
            _job_id=f"{maintenance.__qualname__}:{due_work_id}",
        )
        worker = Worker(
            functions=functions,
            queue_name=queue_name,
            redis_settings=redis_settings_,
            burst=True,
            poll_delay=0.05,
            max_tries=MAX_TRIES,
        )
        try:
            await worker.async_run()
        finally:
            await worker.close()
        assert worker.jobs_complete == 1
        assert worker.jobs_failed == 0
        assert worker.jobs_retried == 0
    finally:
        await pool.aclose()
    assert len(ran) == 1


# --------------------------------------------- timeouts that match the work (F2) ---


@pytest.mark.parametrize("queue", [queue for queue in JobQueue if QUEUE_FUNCTIONS[queue]])
def test_work_that_waits_for_capacity_is_bounded_by_its_hold(
    queue: JobQueue, settings: AppSettings
) -> None:
    """Under load, 900 s cancelled turns mid-answer and Council runs mid-deliberation for
    having queued (REPORT §4.3); a job that waits for capacity lives as long as its hold, and
    any other has the limit of its own (`JOB_TIMEOUTS`) or ARQ's worker-wide one."""
    ceiling = admitted_work_ceiling(settings).total_seconds()
    for job, function in zip(
        QUEUE_FUNCTIONS[queue],
        worker_functions(queue, QUEUE_FUNCTIONS[queue], settings),
        strict=True,
    ):
        if job in WAITS_FOR_ADMISSION:
            assert function.timeout_s == ceiling, job.__qualname__
        else:
            assert function.timeout_s == JOB_TIMEOUTS.get(job), job.__qualname__
    assert ceiling < settings.metering_concurrency_lease_seconds
    assert ceiling > JOB_TIMEOUT_SECONDS


def test_every_job_that_waits_for_capacity_is_registered() -> None:
    registered = {job for jobs in QUEUE_FUNCTIONS.values() for job in jobs}
    assert registered >= WAITS_FOR_ADMISSION
    assert {
        run_turn,
        extract_memory,
        generate_title,
        maintain_work_record,
        generate_follow_ups,
        run_council,
        run_deep_research,
        run_scheduled_task,
        generate_weekly_recaps,
    } == WAITS_FOR_ADMISSION


# --------------------------------------------------------- renewed claims (F2) ---


async def test_a_running_job_holds_a_short_renewed_claim(
    redis_url: str, settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ARQ sizes a job's claim to the longest timeout its worker registers. `serve` makes it
    `CLAIM_TTL`, so a crashed worker's jobs are taken over within that however long any job
    may run — and a live job, renewing its own, keeps its claim past it."""
    monkeypatch.setattr(worker_module, "CLAIM_RENEW_INTERVAL", timedelta(milliseconds=50))
    ttl_ms = int(CLAIM_TTL.total_seconds() * 1000)
    observed: list[int] = []

    async def long_job(ctx: dict[str, Any]) -> str:
        key = in_progress_key_prefix + ctx["job_id"]
        observed.append(await ctx["redis"].pttl(key))
        await ctx["redis"].pexpire(key, ttl_ms // 4)
        await asyncio.sleep(0.5)
        observed.append(await ctx["redis"].pttl(key))
        return "done"

    function = retrying(long_job, timeout=admitted_work_ceiling(settings))
    redis_settings_ = RedisSettings.from_dsn(redis_url)
    queue_name = f"{NAMESPACE}:test:{uuid.uuid4().hex}"
    pool = await create_pool(redis_settings_, default_queue_name=queue_name)
    try:
        await pool.enqueue_job(long_job.__qualname__, _queue_name=queue_name)
        worker = Worker(
            functions=[function],
            queue_name=queue_name,
            redis_settings=redis_settings_,
            burst=True,
            poll_delay=0.05,
        )
        worker.in_progress_timeout_s = CLAIM_TTL.total_seconds()
        try:
            await worker.async_run()
        finally:
            await worker.close()
        assert worker.jobs_complete == 1
    finally:
        await pool.aclose()
    taken, renewed = observed
    assert 0 < taken <= ttl_ms
    assert ttl_ms // 4 < renewed <= ttl_ms


async def test_a_job_called_directly_holds_no_claim() -> None:
    async with claimed({"job_try": 1}):
        pass


async def test_a_failed_renewal_does_not_stop_the_job(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A dropped socket is not a lost job, and must not become one.

    The renewal task has no waiter that would notice its exception: an `OSError` escaping
    `renew` — bare, before `redis-py` wraps it in its own `ConnectionError`, which is why
    `BROKER_UNAVAILABLE` names both — ended the renewal loop for the rest of the job while
    the job itself kept running. The claim then lapsed under it and another worker took the
    job over, running the same work twice.
    """
    monkeypatch.setattr(worker_module, "CLAIM_TTL", timedelta(seconds=2))
    monkeypatch.setattr(worker_module, "CLAIM_RENEW_INTERVAL", timedelta(seconds=0.5))
    renewal = AsyncMock(side_effect=[OSError("no answer"), *[True] * 9])
    monkeypatch.setattr(ArqRedis, "psetex", renewal)
    pool = ArqRedis()

    with caplog.at_level(logging.WARNING, logger="eulen.worker"):
        async with claimed({"redis": pool, "job_id": "job-1", "job_try": 1}):
            await asyncio.sleep(2.2)
    await pool.aclose()

    assert renewal.await_count >= 3
    assert "Job claim renewal failed; retrying" in caplog.text


async def test_a_job_is_stopped_before_a_claim_that_cannot_be_renewed_lapses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopped, not failed: `Retry` has ARQ run it again, as it does after a deploy."""
    monkeypatch.setattr(worker_module, "CLAIM_TTL", timedelta(seconds=2))
    monkeypatch.setattr(worker_module, "CLAIM_RENEW_INTERVAL", timedelta(seconds=0.5))
    monkeypatch.setattr(ArqRedis, "psetex", AsyncMock(side_effect=OSError("no answer")))
    began = asyncio.get_running_loop().time()
    pool = ArqRedis()

    with pytest.raises(Retry):
        async with claimed({"redis": pool, "job_id": "job-1", "job_try": 1}):
            await asyncio.sleep(30)
    await pool.aclose()

    assert 1.4 < asyncio.get_running_loop().time() - began < 2


async def test_an_answer_outlives_its_claim(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn cannot run twice, so without Redis it goes on: stopping it would end an answer
    somebody is reading."""
    monkeypatch.setattr(worker_module, "CLAIM_TTL", timedelta(seconds=0.4))
    monkeypatch.setattr(worker_module, "CLAIM_RENEW_INTERVAL", timedelta(seconds=0.1))
    monkeypatch.setattr(ArqRedis, "psetex", AsyncMock(side_effect=OSError("no answer")))

    async def answer(ctx: dict[str, Any]) -> str:
        await asyncio.sleep(0.8)
        return "answered"

    assert run_turn in worker_module.OUTLIVES_ITS_CLAIM
    monkeypatch.setattr(worker_module, "OUTLIVES_ITS_CLAIM", frozenset({answer}))
    [turn] = worker_functions(JobQueue.INTERACTIVE, [answer], api_settings)
    pool = ArqRedis()

    assert await turn.coroutine({"redis": pool, "job_id": "job-1", "job_try": 1}) == "answered"
    await pool.aclose()


# ------------------------------------------- several pools, one process (§24.2) ---


def _pool_worker(
    pool: ArqRedis, ctx: dict[str, Any], queue_name: str, job: JobFn, max_jobs: int
) -> Worker:
    return create_worker(
        WorkerSettings,
        queue_name=queue_name,
        functions=[func(job, name="job")],
        redis_pool=pool,
        ctx=ctx,
        handle_signals=False,
        poll_delay=0.05,
        max_jobs=max_jobs,
    )


def _takes_sigterm_on_a_running_loop() -> bool:
    """Whether this platform lets a live loop install the handler `supervise` uses.

    `supervise` takes SIGTERM through `asyncio`'s `add_signal_handler`, which a Windows
    Proactor loop does not implement — the product says so and relies on an interrupt reaching
    `asyncio.run` instead. Raising the signal there therefore *kills the interpreter* rather
    than running the handler, so the signal case is exercised only where it exists; the
    cancellation case below asserts the same redelivery guarantee on every platform, which is
    why the skip is a platform fact rather than a gap in coverage.
    """
    loop = asyncio.new_event_loop()
    try:
        loop.add_signal_handler(signal.SIGTERM, lambda: None)
    except NotImplementedError:
        return False
    try:
        loop.remove_signal_handler(signal.SIGTERM)
    finally:
        loop.close()
    return True


@pytest.mark.parametrize("interrupt", ["signal", "cancellation"])
async def test_one_process_serves_each_pool_with_one_context_and_redelivers(
    redis_url: str, interrupt: str
) -> None:
    """`supervise` runs one ARQ worker per queue: each has its own concurrency, every job
    sees the collaborators startup built once, and an interrupt — SIGTERM, or the
    cancellation an interrupt becomes when the platform has no handler to install — does what
    ARQ's own handler does for every pool: cancels the running jobs, which ARQ puts back on
    their queues.

    **Both mechanisms, because they are the same product path.** `supervise`'s `finally` is
    what cancels the running jobs, and it is reached by the signal handler or by a
    cancellation of the coroutine itself (the Windows route, per `supervise`'s own note). Only
    the signal case can prove the handler is wired; both prove the redelivery.
    """
    if interrupt == "signal" and not _takes_sigterm_on_a_running_loop():
        pytest.skip("this platform cannot take SIGTERM on a running loop")
    settings = RedisSettings.from_dsn(redis_url)
    first, second = (f"{NAMESPACE}:test:{uuid.uuid4().hex}" for _ in range(2))
    pool = await create_pool(settings, default_queue_name=first)
    observer = await create_pool(settings, default_queue_name=first)
    ctx: dict[str, Any] = {"redis": pool}
    seen: list[tuple[str, object]] = []
    running = asyncio.Event()
    lifecycle: list[str] = []

    async def startup(ctx: dict[str, Any]) -> None:
        lifecycle.append("startup")
        ctx["collaborators"] = object()

    async def shutdown(ctx: dict[str, Any]) -> None:
        lifecycle.append("shutdown")

    async def quick(ctx: dict[str, Any]) -> str:
        seen.append((ctx["job_id"], ctx["collaborators"]))
        return "done"

    async def held(ctx: dict[str, Any]) -> str:
        seen.append((ctx["job_id"], ctx["collaborators"]))
        running.set()
        await asyncio.sleep(60)
        return "never"

    workers = [_pool_worker(pool, ctx, first, quick, 3), _pool_worker(pool, ctx, second, held, 7)]
    # **Per-run job ids, for the reason `_run_burst`'s queue name is per-run.** ARQ keeps
    # `arq:job:*`, `arq:result:*` and `arq:retry:*` in its own un-namespaced keyspace — the
    # one part of Redis Eulen does not place (`eulen/data/redis.py`) — so an id reused across
    # runs meets a kept result, and `enqueue_job` then returns `None` without enqueuing
    # anything, or a stale retry counter past `max_tries` drops the job as already failed.
    # Against a fresh CI container that never showed; against a developer's shared Redis the
    # test timed out waiting for a job nobody had queued.
    quick_id, held_id = f"quick:{uuid.uuid4().hex}", f"held:{uuid.uuid4().hex}"
    try:
        queued = (
            await observer.enqueue_job("job", _queue_name=first, _job_id=quick_id),
            await observer.enqueue_job("job", _queue_name=second, _job_id=held_id),
        )
        assert all(entry is not None for entry in queued), "both jobs must reach a queue"
        supervising = asyncio.create_task(
            supervise(workers, pool, ctx, startup=startup, shutdown=shutdown)
        )
        async with asyncio.timeout(20):
            await running.wait()
            while len(seen) < 2:
                await asyncio.sleep(0.05)
        assert [worker.max_jobs for worker in workers] == [3, 7]
        assert {job for job, _ in seen} == {quick_id, held_id}
        assert seen[0][1] is seen[1][1], "one set of collaborators for every pool"

        if interrupt == "signal":
            signal.raise_signal(signal.SIGTERM)
            async with asyncio.timeout(20):
                await supervising
        else:
            supervising.cancel()
            async with asyncio.timeout(20):
                with pytest.raises(asyncio.CancelledError):
                    await supervising

        assert lifecycle == ["startup", "shutdown"]
        assert await observer.zscore(second, held_id) is not None, "the cancelled job is requeued"
        assert not await observer.exists(in_progress_key_prefix + held_id), "and claimable"
        assert all(worker.main_task is not None and worker.main_task.done() for worker in workers)
    finally:
        await observer.delete(first, second)
        await observer.aclose()


async def test_a_pool_that_fails_stops_the_others_and_the_failure_is_raised(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process half-serving its queues would look healthy while one went unread."""
    settings = RedisSettings.from_dsn(redis_url)
    first, second = (f"{NAMESPACE}:test:{uuid.uuid4().hex}" for _ in range(2))
    pool = await create_pool(settings, default_queue_name=first)
    ctx: dict[str, Any] = {"redis": pool}
    lifecycle: list[str] = []

    async def startup(ctx: dict[str, Any]) -> None:
        lifecycle.append("startup")

    async def shutdown(ctx: dict[str, Any]) -> None:
        lifecycle.append("shutdown")

    async def job(ctx: dict[str, Any]) -> str:
        return "done"

    workers = [_pool_worker(pool, ctx, first, job, 1), _pool_worker(pool, ctx, second, job, 1)]

    async def broken() -> None:
        await asyncio.sleep(0.2)
        raise RuntimeError("the pool's polling failed")

    monkeypatch.setattr(workers[0], "async_run", broken)

    with pytest.raises(RuntimeError, match="polling failed"):
        async with asyncio.timeout(20):
            await supervise(workers, pool, ctx, startup=startup, shutdown=shutdown)

    healthy = workers[1].main_task
    assert healthy is not None and healthy.cancelled()
    assert lifecycle == ["startup", "shutdown"]


async def test_an_outage_costs_a_worker_neither_its_polling_nor_a_slot(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The worker polls until Redis answers, and then has every slot it had. ARQ keeps the one
    it took for a job whose claim Redis failed: the scheduled worker has ten, so after ten
    outages it would have polled and taken nothing."""
    monkeypatch.setattr(worker_module, "BROKER_RETRY_SECONDS", 0.01)

    async def job(ctx: dict[str, Any]) -> str:
        return "done"

    pool = unreachable_broker()
    worker = _pool_worker(pool, {"redis": pool}, "q", job, 2)
    with pytest.raises(BROKER_UNAVAILABLE):
        await worker.start_jobs([b"job"])
    assert worker.job_counter == 1, "ARQ kept the slot"

    with caplog.at_level(logging.WARNING, logger="eulen.worker"):
        polling = asyncio.create_task(poll_through_outages(worker))
        async with asyncio.timeout(30):
            while len(caplog.records) < 2:
                await asyncio.sleep(0.05)
        assert not polling.done()
        polling.cancel()
        await asyncio.gather(polling, return_exceptions=True)
    await pool.aclose(close_connection_pool=True)

    assert polling.cancelled()
    assert worker.job_counter == 0
    assert caplog.records[0].getMessage().startswith("Redis is not answering")


class _Cable:
    """The connection between a worker and Redis, which a test can cut and join."""

    def __init__(self, redis_url: str) -> None:
        self._redis = urlsplit(redis_url)
        self._joined = True
        self._open: set[asyncio.StreamWriter] = set()

    async def lay(self) -> str:
        """The URL of its near end."""
        self._server = await asyncio.start_server(self._carry, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        credentials, at, _ = self._redis.netloc.rpartition("@")
        return urlunsplit(self._redis._replace(netloc=f"{credentials}{at}127.0.0.1:{port}"))

    def cut(self) -> None:
        self._joined = False
        for writer in self._open:
            writer.transport.abort()

    def join(self) -> None:
        self._joined = True

    def take_up(self) -> None:
        self._server.close()
        self.cut()

    async def _carry(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not self._joined:
            writer.transport.abort()
            return
        beyond = await asyncio.open_connection(self._redis.hostname, self._redis.port or 6379)
        self._open |= {writer, beyond[1]}

        async def pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            with contextlib.suppress(OSError):
                while data := await source.read(65536):
                    sink.write(data)
            sink.close()

        await asyncio.gather(pump(reader, beyond[1]), pump(beyond[0], writer))
        self._open -= {writer, beyond[1]}


class _CutOff:
    """A supervised worker whose Redis is behind a `_Cable`, with one job to hold and others to
    pass. `observer` reaches the same queue directly."""

    def __init__(self, redis_url: str, *, claim: timedelta) -> None:
        self.queue = f"{NAMESPACE}:test:{uuid.uuid4().hex}"
        self.cable = _Cable(redis_url)
        self.observer = self._client(redis_url)
        self.running, self.release, self.served = (asyncio.Event() for _ in range(3))
        self.started: list[str] = []
        self.finished: list[str] = []
        self.now = 0
        self._claim = claim

    def _client(self, url: str) -> ArqRedis:
        settings = load_settings(Environment.TEST)
        return queue_client(settings.model_copy(update={"redis_url": url}), self.queue)

    async def _job(self, ctx: dict[str, Any], name: str) -> str:
        async with claimed(ctx):
            self.started.append(name)
            self.now += 1
            try:
                if name == "long":
                    self.running.set()
                    await self.release.wait()
            finally:
                self.now -= 1
        self.finished.append(name)
        if name == "later":
            self.served.set()
        return name

    async def __aenter__(self) -> Self:
        async def lifecycle(ctx: dict[str, Any]) -> None:
            return None

        pool = self._client(await self.cable.lay())
        worker = _pool_worker(pool, ctx := {"redis": pool}, self.queue, self._job, 2)
        worker.in_progress_timeout_s = self._claim.total_seconds()
        self.supervising = asyncio.create_task(
            supervise([worker], pool, ctx, startup=lifecycle, shutdown=lifecycle)
        )
        self.long = await self.observer.enqueue_job("job", "long", _queue_name=self.queue)
        await self.running.wait()
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.supervising.cancel()
        await asyncio.gather(self.supervising, return_exceptions=True)
        self.cable.take_up()
        await self.observer.delete(self.queue)
        await self.observer.aclose()


async def test_a_worker_outlives_a_redis_that_goes_away(
    redis_url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A job that is running when Redis goes away finishes, and the queue is served again once
    Redis is back. The process used to end on the first command that failed, cancelling the
    answer it was writing, and the platform restarts one only three times."""
    monkeypatch.setattr(worker_module, "BROKER_RETRY_SECONDS", 0.05)

    async with asyncio.timeout(30), _CutOff(redis_url, claim=CLAIM_TTL) as worker:
        with caplog.at_level(logging.WARNING, logger="eulen.worker"):
            worker.cable.cut()
            while len(caplog.records) < 2:
                await asyncio.sleep(0.05)
        worker.release.set()
        await worker.observer.enqueue_job("job", "later", _queue_name=worker.queue)
        worker.cable.join()
        await worker.served.wait()

        assert worker.finished == ["long", "later"]
        assert not worker.supervising.done()


async def test_a_job_never_runs_beside_itself(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job is stopped before its claim lapses, and starts again once Redis is back. ARQ starts
    any queued job that has no claim: with the first run still going, a scheduled task was done
    twice at once, delivered twice and paid for twice."""
    claim = timedelta(seconds=4)
    monkeypatch.setattr(worker_module, "BROKER_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(worker_module, "CLAIM_TTL", claim)
    monkeypatch.setattr(worker_module, "CLAIM_RENEW_INTERVAL", claim / 4)

    async with asyncio.timeout(30), _CutOff(redis_url, claim=claim) as worker:
        assert worker.long is not None
        worker.running.clear()
        worker.cable.cut()
        while await worker.observer.exists(in_progress_key_prefix + worker.long.job_id):
            assert worker.started == ["long"]
            await asyncio.sleep(0.05)
        assert worker.now == 0, "nothing runs once its claim has lapsed"

        worker.cable.join()
        await worker.running.wait()
        worker.release.set()
        assert await worker.long.result(poll_delay=0.05) == "long"
        assert (worker.started, worker.finished) == (["long", "long"], ["long"])


def test_the_long_running_entry_point_serves_both_of_its_pools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served: list[tuple[JobQueue, ...]] = []

    async def record(
        queues: tuple[JobQueue, ...],
        settings: AppSettings,
        registry: Mapping[JobQueue, Sequence[Any]],
        blocks: frozenset[str],
    ) -> None:
        served.append(tuple(queues))

    monkeypatch.setattr(worker_module, "serve", record)
    monkeypatch.setattr(worker_module, "configure_observability", lambda settings: None)

    assert main(["long_running"]) == 0
    assert main(["long_running_agent"]) == 0
    assert main(["post_turn"]) == 0

    assert served == [
        (JobQueue.LONG_RUNNING, JobQueue.LONG_RUNNING_AGENT),
        (JobQueue.LONG_RUNNING_AGENT,),
        (JobQueue.POST_TURN,),
    ]


# --------------------------------------------- the structural parser's models (§32.89) ---


def _ingestion_context(warm_up: Callable[[], None]) -> dict[str, Any]:
    """A context whose pipeline's `warm_up` is the given function."""
    from types import SimpleNamespace

    pipeline = SimpleNamespace(warm_up=warm_up)
    return {
        CONTEXT_INGESTION: IngestionJobs(
            database=None,  # type: ignore[arg-type]
            attachments=SimpleNamespace(pipeline=pipeline),
            queue_name=JobQueue.LONG_RUNNING.value,
        )
    }


async def test_only_the_process_that_ingests_uploads_warms_the_structural_parser() -> None:
    """Docling's models are ~1.3 GB resident. The process that ingests takes them at start,
    so the first student's upload does not wait; a post-turn or interactive worker would hold
    them for work it never receives."""
    warmed: list[str] = []
    context = _ingestion_context(lambda: warmed.append("warm"))

    for queue in (JobQueue.SCHEDULED, JobQueue.INTERACTIVE, JobQueue.POST_TURN):
        assert worker_module.start_warm_up((queue,), context) is None
    assert warmed == []

    task = worker_module.start_warm_up(
        (JobQueue.LONG_RUNNING, JobQueue.LONG_RUNNING_AGENT), context
    )
    assert task is not None
    await task

    assert warmed == ["warm"]


async def test_a_warm_up_that_fails_is_logged_and_never_stops_the_worker(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Hugging Face outage at boot must not take down the process that also serves Deep
    Research and exports: the first document builds the parser itself, as it always did."""

    def unreachable() -> None:
        raise OSError("huggingface.co is unreachable")

    task = worker_module.start_warm_up((JobQueue.LONG_RUNNING,), _ingestion_context(unreachable))
    assert task is not None
    with caplog.at_level("WARNING"):
        await task

    assert any("could not be warmed" in record.getMessage() for record in caplog.records)


async def test_serve_puts_every_queue_of_the_process_on_one_pool_and_ctx(
    redis_settings_: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What `serve` composes, which is the half `supervise`'s own tests cannot see.

    One pool and one `ctx` for every queue the process serves: a second of either would give
    the queues different collaborators inside one process, which is the arrangement §24.2's
    `SERVED_WITH` exists to avoid. One ARQ worker per queue, the startup hook awaited with
    that shared context, the queues it serves (so it builds only what they run, WP-R) and the
    blocks the startup check passed (so it builds no disabled block's collaborators, §5.3),
    and the warm-up it starts cancelled when supervision ends rather
    than outliving the service it was started for (§32.89).
    """
    queue = JobQueue.LONG_RUNNING
    queues = (queue, *SERVED_WITH[queue])
    blocks = frozenset(block.name for block in MANIFESTS)
    started: list[tuple[dict[str, Any], Sequence[JobQueue] | None, frozenset[str] | None]] = []
    seen: dict[str, Any] = {}

    async def startup(
        context: dict[str, Any],
        served_queues: Sequence[JobQueue] | None = None,
        served: frozenset[str] | None = None,
    ) -> None:
        started.append((context, served_queues, served))

    async def shutdown(context: dict[str, Any]) -> None:
        return None

    async def supervised(
        workers: Sequence[Worker],
        pool: ArqRedis,
        ctx: dict[str, Any],
        *,
        startup: Callable[[dict[str, Any]], Any],
        shutdown: Callable[[dict[str, Any]], Any],
    ) -> None:
        await startup(ctx)
        seen.update(workers=list(workers), pool=pool, ctx=ctx)
        await shutdown(ctx)

    async def idle() -> None:
        await asyncio.sleep(3600)

    warming = asyncio.get_running_loop().create_task(idle())
    monkeypatch.setattr(worker_module, "on_startup", startup)
    monkeypatch.setattr(worker_module, "on_shutdown", shutdown)
    monkeypatch.setattr(worker_module, "supervise", supervised)
    monkeypatch.setattr(worker_module, "start_warm_up", lambda queues, ctx: warming)

    try:
        await worker_module.serve(queues, redis_settings_, QUEUE_FUNCTIONS, blocks)
    finally:
        pool = seen["pool"]
        await pool.aclose()

    assert [worker.queue_name for worker in seen["workers"]] == [queue.value for queue in queues]
    assert all(worker.pool is seen["pool"] for worker in seen["workers"])
    assert all(worker.ctx is seen["ctx"] for worker in seen["workers"])
    assert all(worker.functions for worker in seen["workers"])
    assert all(
        worker.in_progress_timeout_s == CLAIM_TTL.total_seconds() for worker in seen["workers"]
    ), "a job is claimed for no longer than it is renewed for"
    assert seen["ctx"]["redis"] is seen["pool"]
    assert started == [(seen["ctx"], queues, blocks)], (
        "the startup hook builds for the queues and the blocks served"
    )
    assert warming.cancelled()
