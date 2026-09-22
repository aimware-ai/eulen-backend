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

import os
import subprocess
import sys
from typing import Any

import httpx2
import pytest
from arq.worker import Worker

from config import Environment, get_settings, load_settings
from config.base import AppSettings, ServiceRole
from eulen.agent.jobs import run_council, run_deep_research
from eulen.agent.tasks import run_scheduled_task
from eulen.analytics.jobs import (
    deliver_outbound_events,
    roll_usage_windows,
    run_account_export,
    snapshot_health,
)
from eulen.billing.jobs import process_stripe_event, sweep_stripe_events
from eulen.chat.jobs import embed_memory, extract_memory, generate_title
from eulen.data.engine import Database
from eulen.data.redis import NAMESPACE, KeyRole, RedisNotConfiguredError
from eulen.knowledge.external.jobs import refresh_retractions
from eulen.knowledge.ingestion.jobs import ingest_attachment, ingest_book_library
from eulen.knowledge.jobs import sweep_superseded_chunks
from eulen.retention.jobs import generate_weekly_recaps, record_activity
from eulen.security.jobs import (
    CONTEXT_DATABASE,
    CONTEXT_HTTP,
    CONTEXT_SETTINGS,
    refresh_disposable_domains,
)
from eulen.worker import (
    JOB_TIMEOUT_SECONDS,
    KEEP_RESULT_SECONDS,
    MAX_TRIES,
    QUEUE_FUNCTIONS,
    EmptyQueueRegistryError,
    JobQueue,
    UnknownQueueError,
    WorkerSettings,
    main,
    on_shutdown,
    on_startup,
    redis_settings,
    resolve_queue,
    worker_settings,
)
from eulen.workspace.jobs import (
    import_mendeley,
    import_reference_file,
    import_zotero,
    ingest_library_item,
    render_export,
)
from tests.conftest import REPOSITORY_ROOT


def test_the_four_classes_of_section_24_1_are_four() -> None:
    """§24.1 names four classes of work that cannot run on a request, and they differ in
    kind rather than in degree — seconds, minutes, recurring, hours."""
    assert {queue.name for queue in JobQueue} == {
        "POST_TURN",
        "LONG_RUNNING",
        "SCHEDULED",
        "BATCH",
    }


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
    rollup. Every one is a recurring system-owned row seeded by the dispatcher at startup
    (§24.4), and every one schedules its own successor before it does any work.

    §10.3.6's corpus retention sweep joins them: superseding a chunk rather than deleting
    one keeps a released answer's citation resolvable, and this is what stops the text it
    retains growing without bound. It is the one row on this queue seeded *due in a day*
    rather than immediately — nothing is wrong while it has not run.
    """
    assert QUEUE_FUNCTIONS[JobQueue.SCHEDULED] == (
        refresh_disposable_domains,
        sweep_stripe_events,
        refresh_retractions,
        run_scheduled_task,
        generate_weekly_recaps,
        deliver_outbound_events,
        snapshot_health,
        roll_usage_windows,
        sweep_superseded_chunks,
    )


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
    assert QUEUE_FUNCTIONS[JobQueue.POST_TURN] == (
        process_stripe_event,
        extract_memory,
        generate_title,
        embed_memory,
        record_activity,
    )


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
    assert QUEUE_FUNCTIONS[JobQueue.LONG_RUNNING] == (
        ingest_attachment,
        run_deep_research,
        run_council,
        ingest_library_item,
        import_zotero,
        import_mendeley,
        import_reference_file,
        render_export,
        run_account_export,
    )


def test_the_batch_queue_carries_the_book_library_alone() -> None:
    """§24.1's batch class is hours, from a separate image (§30.1).

    **Two queues rather than one, and that is §24.2 working**: a process draining both
    would put a batch of textbooks ahead of an upload somebody is looking at, which is
    precisely the starvation the split exists to prevent (§32.28).
    """
    assert QUEUE_FUNCTIONS[JobQueue.BATCH] == (ingest_book_library,)


def test_every_queue_class_now_has_work() -> None:
    """§24.1 names four classes and Phase 9 is the one that fills the last two.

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

    Every queue now carries work, so the guard is exercised against a registry emptied for
    the test — which is what keeps the refusal a tested path rather than a remembered one
    for the next phase that adds a class before it adds a job.
    """
    monkeypatch.setitem(QUEUE_FUNCTIONS, JobQueue.BATCH, ())

    with pytest.raises(EmptyQueueRegistryError) as raised:
        main(["batch"])

    assert "batch" in str(raised.value)


def test_arq_refuses_a_worker_with_no_functions() -> None:
    """The reason the `Procfile` keeps `worker` commented, asserted rather than believed.

    If ARQ ever stopped raising here, the entry could be uncommented and this test would
    say so by failing — which is the right way round. A comment in a `Procfile` claiming
    something about a library is a comment that rots; this does not.
    """
    with pytest.raises(RuntimeError, match="at least one function"):
        Worker(functions=[], queue_name=JobQueue.LONG_RUNNING.value)


def _procfile_entries() -> dict[str, str]:
    from tests.conftest import REPOSITORY_ROOT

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
    live_queues = {
        command.rsplit(" ", 1)[1] for name, command in entries.items() if name.startswith("worker")
    }

    assert live_queues == {
        queue.name.lower() for queue, functions in QUEUE_FUNCTIONS.items() if functions
    }


def test_the_always_on_roles_are_live() -> None:
    entries = _procfile_entries()

    assert "api" in entries
    assert "scheduler" in entries


def test_connection_settings_come_from_the_one_redis_url() -> None:
    """ARQ builds its own pool because it needs raw bytes for its pickled payloads while
    Eulen's own client decodes to text (§4.4). One URL, two pools, and no second
    variable to keep in step."""
    settings = load_settings(Environment.TEST).model_copy(
        update={"redis_url": "redis://localhost:6379/3"}
    )

    connection = redis_settings(settings)

    assert connection.host == "localhost"
    assert connection.port == 6379
    assert connection.database == 3


def test_connection_settings_refuse_an_unconfigured_redis() -> None:
    with pytest.raises(RedisNotConfiguredError):
        redis_settings(load_settings(Environment.TEST))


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
        assert context[CONTEXT_DATABASE].is_configured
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
